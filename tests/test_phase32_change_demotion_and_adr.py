import json

from src.build_static_site import build_static_site
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    aggregate_pool_changes,
    apply_pool_wide_event_protection,
    build_top_k_summary_json,
    issuer_name_similarity,
)


def _rec(inst, cusip, name, change_type, prev_sh=0, curr_sh=0, title="COM"):
    return HoldingChangeRecord(
        institution=inst,
        cusip=cusip,
        name_of_issuer=name,
        change_type=change_type,
        prev_shares=prev_sh,
        curr_shares=curr_sh,
        shares_diff=curr_sh - prev_sh,
        shares_change_pct=0.0,
        prev_weight=0.0,
        curr_weight=0.0,
        weight_diff=0.0,
        prev_value_usd=0.0,
        curr_value_usd=0.0,
        title_of_class=title,
    )


def test_01_change_demoted_no_exclusion_and_no_site_display(tmp_path):
    """CUSIP_CHANGE_SUSPECTED는 감사 통계에만 남고 목록 제외·사이트 표시에 영향을 주지 않는다."""
    recs = [
        _rec("INST_1", "OLD100001", "ACME CORP", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0),
        _rec("INST_1", "NEW100001", "ACME CORP NEW", "NEW", prev_sh=0, curr_sh=1000),
    ]
    prot, stats = apply_pool_wide_event_protection(recs)
    assert stats["cusip_change_pairs_count"] == 1
    assert all(r.event_flag is None for r in prot)

    facts = aggregate_pool_changes(prot, total_comparable_managers=19)
    summary = build_top_k_summary_json(facts, comparable_managers_count=19, protection_stats=stats)
    assert summary["excluded_flagged_stocks_count"] == 0
    assert summary["cusip_change_suspect_items"] == []
    assert [it["cusip"] for it in summary["new_to_pool_items"]] == ["NEW100001"]

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary["period_of_report"] = "2026-09-30"
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    html = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "CUSIP_CHANGE_SUSPECTED" not in html
    assert 'data-section="cusip-change-suspects"' not in html


def test_02_adr_common_enabled_by_default_config_and_partial_rejected():
    """운영 설정(set_replacement_allow_adr_common=true)에서 Teva형 ADR->보통주 전환을 분리하고 부분 잔류는 분리하지 않는다."""
    recs_pos = []
    for i, mult in enumerate([1.0, 1.0, 1.0, 1.0, 1.0]):
        inst = f"INST_{i}"
        recs_pos.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0, title="SPONSORED ADS"))
        recs_pos.append(_rec(inst, "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", "NEW", prev_sh=0, curr_sh=int(1000 * mult), title="SHS"))

    prot, stats = apply_pool_wide_event_protection(recs_pos)  # allow_adr_common=None -> site_config.yaml(true)
    assert stats["set_replaced_pairs_count"] == 1
    assert len(stats["set_replaced_adr_pairs"]) == 1
    assert all(r.event_flag == "SECURITY_CLASS_CHANGE_SUSPECTED" for r in prot)

    facts = aggregate_pool_changes(prot, total_comparable_managers=19)
    summary = build_top_k_summary_json(facts, comparable_managers_count=19, protection_stats=stats)
    assert summary["top_items"] == []
    assert summary["new_to_pool_items"] == []
    assert len(summary["cusip_change_suspect_items"]) == 2
    assert all(
        it.get("display_label") == "증권 종류 변경 의심 (예탁증서→보통주 전환 가능, 원인 미단정)"
        for it in summary["cusip_change_suspect_items"]
    )

    # 음성: 5곳 중 2곳이 구 ADR을 계속 보유(60% < 80%) -> 분리하지 않음
    recs_neg = []
    for i in range(5):
        inst = f"INST_{i}"
        if i < 3:
            recs_neg.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0, title="SPONSORED ADS"))
            recs_neg.append(_rec(inst, "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", "NEW", prev_sh=0, curr_sh=1000, title="SHS"))
        else:
            recs_neg.append(_rec(inst, "881624209", "TEVA PHARMACEUTICAL INDS LTD", "MAINTAINED", prev_sh=1000, curr_sh=1000, title="SPONSORED ADS"))
    prot_neg, stats_neg = apply_pool_wide_event_protection(recs_neg)
    assert stats_neg["set_replaced_pairs_count"] == 0
    assert all(r.event_flag is None for r in prot_neg)


def test_03_roman_numeral_series_rejected():
    """로마숫자·시리즈 접미가 다르면 다른 증권으로 처리한다."""
    assert issuer_name_similarity("CHURCHILL CAP CORP XI", "CHURCHILL CAP CORP XIII") == 0.0
    assert issuer_name_similarity("VIKING ACQUISITION CORP I", "VIKING ACQUISITION CORP II") == 0.0
    assert issuer_name_similarity("ALPHA CORP CL A", "ALPHA CORP CL B") == 0.0

    recs = []
    for i in range(4):
        inst = f"INST_{i}"
        recs.append(_rec(inst, "G2131A108", "CHURCHILL CAP CORP XI", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0))
        recs.append(_rec(inst, "G2132G104", "CHURCHILL CAP CORP XIII", "NEW", prev_sh=0, curr_sh=1000))
    prot, stats = apply_pool_wide_event_protection(recs)
    assert stats["set_replaced_pairs_count"] == 0
    assert stats["cusip_change_pairs_count"] == 0
    assert all(r.event_flag is None for r in prot)


def test_04_suspect_section_only_contains_set_replaced_and_adr():
    """변경 의심 섹션에는 CUSIP_SET_REPLACED와 SECURITY_CLASS_CHANGE_SUSPECTED만 포함된다."""
    recs = [
        _rec("A", "OLDSET001", "ALPHA CORP", "NOT_IN_LATEST_REPORT", prev_sh=100, curr_sh=0),
        _rec("A", "NEWSET001", "ALPHA CORP", "NEW", prev_sh=0, curr_sh=100),
        _rec("B", "OLDSET001", "ALPHA CORP", "NOT_IN_LATEST_REPORT", prev_sh=200, curr_sh=0),
        _rec("B", "NEWSET001", "ALPHA CORP", "NEW", prev_sh=0, curr_sh=300),
        _rec("C", "OLDSET001", "ALPHA CORP", "NOT_IN_LATEST_REPORT", prev_sh=400, curr_sh=0),
        _rec("C", "NEWSET001", "ALPHA CORP", "NEW", prev_sh=0, curr_sh=500),
        _rec("D", "OLDONE001", "BETA CORP", "NOT_IN_LATEST_REPORT", prev_sh=1000, curr_sh=0),
        _rec("D", "NEWONE001", "BETA CORP NEW", "NEW", prev_sh=0, curr_sh=1000),
    ]
    prot, stats = apply_pool_wide_event_protection(recs)
    facts = aggregate_pool_changes(prot, total_comparable_managers=19)
    summary = build_top_k_summary_json(facts, comparable_managers_count=19, protection_stats=stats)
    flags = {it["event_flag"] for it in summary["cusip_change_suspect_items"]}
    assert flags <= {"CUSIP_SET_REPLACED", "SECURITY_CLASS_CHANGE_SUSPECTED"}
    assert "CUSIP_CHANGE_SUSPECTED" not in flags
