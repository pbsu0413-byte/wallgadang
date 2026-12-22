"""Phase 27 회귀 테스트: NEW_TO_POOL/NEW_TO_VIEW 구분, 비율 일정성 이동 탐지, 시리즈 배제, 접미어 정규화, 동점 묶음, 환산 문구, 단위 모순 DATA_ERROR, 허용 오차 경계."""

import json
from src.holdings import HoldingsManager, HoldingRecord, detect_unit_anomalies
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    normalize_issuer_name,
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json,
)
from src.build_static_site import build_static_site


def _chg(inst: str, cusip: str, name: str, ctype: str, prev_sh: float, curr_sh: float, title: str = "COM") -> HoldingChangeRecord:
    return HoldingChangeRecord(
        institution=inst,
        cusip=cusip,
        name_of_issuer=name,
        change_type=ctype,
        prev_shares=prev_sh,
        curr_shares=curr_sh,
        shares_diff=curr_sh - prev_sh,
        shares_change_pct=100.0 if ctype == "NEW" else -100.0,
        prev_weight=0.01,
        curr_weight=0.01,
        weight_diff=0.0,
        prev_value_usd=prev_sh * 10.0,
        curr_value_usd=curr_sh * 10.0,
        title_of_class=title,
    )


def test_01_new_to_pool_vs_new_to_view_separation(tmp_path):
    """NEW_TO_POOL과 NEW_TO_VIEW를 구분하고, 퀀트 제외 보기에서 이전 분기 다른 보기 보유 기관 수를 표시한다."""
    changes = [
        _chg("ACTIVE_1", "C_TRUE_NEW", "TRUE NEW ADR", "NEW", 0.0, 100.0),
        _chg("ACTIVE_1", "C_VIEW_NEW", "QUANT HELD IN Q2", "NEW", 0.0, 200.0),
    ]
    full_prev_holders = {"C_TRUE_NEW": 0, "C_VIEW_NEW": 3}
    aggs = aggregate_pool_changes(changes, total_comparable_managers=13, full_pool_prev_holders=full_prev_holders)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=13)
    assert [x["cusip"] for x in summary["new_to_pool_items"]] == ["C_TRUE_NEW"]
    assert [x["cusip"] for x in summary["new_to_view_items"]] == ["C_VIEW_NEW"]
    assert summary["new_to_view_items"][0]["other_view_prev_holders_count"] == 3

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary["period_of_report"] = "2026-09-30"
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    html_13f = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "이 보기에서 이전 분기에 보유 기관이 없던 종목" in html_13f
    assert "전체 풀 이전 분기 보유 3곳" in html_13f


def test_02_constant_ratio_migration_and_split_with_cusip_change():
    """비율이 1이 아니어도 기관별 (신/구) 비율이 일정하면 이동 후보(SPLIT_WITH_CUSIP_CHANGE)로 탐지한다."""
    changes = [
        _chg("INST_A", "OLD_REV", "ACME HOLDINGS", "NOT_IN_LATEST_REPORT", 1000.0, 0.0),
        _chg("INST_A", "NEW_REV", "ACME HOLDINGS NEW", "NEW", 0.0, 100.0),
        _chg("INST_B", "OLD_REV", "ACME HOLDINGS", "NOT_IN_LATEST_REPORT", 2500.0, 0.0),
        _chg("INST_B", "NEW_REV", "ACME HOLDINGS NEW", "NEW", 0.0, 250.0),
        _chg("INST_C", "OLD_REV", "ACME HOLDINGS", "NOT_IN_LATEST_REPORT", 5000.0, 0.0),
        _chg("INST_C", "NEW_REV", "ACME HOLDINGS NEW", "NEW", 0.0, 500.0),
    ]
    prot, stats = apply_pool_wide_event_protection(changes)
    assert stats["split_with_cusip_change_pairs_count"] == 1
    assert all(r.event_flag == "SPLIT_WITH_CUSIP_CHANGE" for r in prot)


def test_03_different_etf_series_excluded_from_migration_and_change():
    """같은 운용사 아래 서로 다른 시리즈(titleOfClass가 다른 펀드·ETF)는 이동 후보에서 제외한다."""
    changes = [
        _chg("INST_A", "25239Y238", "DFA INVT DIMENSIONS GROUP IN", "NOT_IN_LATEST_REPORT", 1000.0, 0.0, title="U.S. MIC CAP SHS"),
        _chg("INST_A", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", "NEW", 0.0, 1000.0, title="U.S. SML CP VAL"),
        _chg("INST_B", "25239Y238", "DFA INVT DIMENSIONS GROUP IN", "NOT_IN_LATEST_REPORT", 500.0, 0.0, title="U.S. MIC CAP SHS"),
        _chg("INST_B", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", "NEW", 0.0, 500.0, title="U.S. SML CP VAL"),
    ]
    prot, stats = apply_pool_wide_event_protection(changes)
    assert stats["cusip_migration_pairs_count"] == 0
    assert stats["cusip_change_pairs_count"] == 0
    assert all(r.event_flag is None for r in prot)


def test_04_suffix_normalization_matches_short_names():
    """접미어 정규화(INC, CORP, NEW 등) 후 짧은 종목명도 CUSIP_CHANGE_SUSPECTED로 매칭된다."""
    assert normalize_issuer_name("ACME CORP") == "ACME"
    assert normalize_issuer_name("ACME CORP NEW") == "ACME"
    changes = [
        _chg("INST_1", "OLD1", "ACME CORP", "NOT_IN_LATEST_REPORT", 1000.0, 0.0),
        _chg("INST_1", "NEW1", "ACME CORP NEW", "NEW", 0.0, 1000.0),
    ]
    prot, stats = apply_pool_wide_event_protection(changes)
    assert stats["cusip_change_pairs_count"] == 1
    assert all(r.event_flag is None for r in prot)


def test_05_tied_ranks_grouped_and_fx_disclaimer_updated(tmp_path):
    """동점 항목은 공동 순위로 묶여 표시되고, 환율 문구는 거래액(달러) 기준이며 13F에 분기말 평가금액 문구가 없다."""
    changes = [
        _chg("A", "C1", "ALPHA", "INCREASED", 100, 200),
        _chg("B", "C1", "ALPHA", "INCREASED", 100, 200),
        _chg("A", "C2", "BETA", "INCREASED", 100, 200),
        _chg("A", "C3", "GAMMA", "INCREASED", 100, 200),
    ]
    aggs = aggregate_pool_changes(changes, total_comparable_managers=19)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=19)
    assert summary["top_items"][0]["rank_label"] == "1위"
    assert summary["top_items"][1]["rank_label"] == "순변화 +1 (공동 2위, 총 2개 중 2개 표시)"
    assert summary["top_items"][2]["rank_label"] == "순변화 +1 (공동 2위, 총 2개 중 2개 표시)"

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary["period_of_report"] = "2026-09-30"
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    idx_html = (out_dir / "index.html").read_text(encoding="utf-8")
    f13_html = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "순변화 +1 (공동 2위, 총 2개 중 2개 표시)" in idx_html
    assert "거래액(달러)을" in idx_html
    assert "분기말 평가금액" not in idx_html
    assert "분기말 평가금액" not in f13_html


def test_06_unit_contradiction_triggers_data_error_exclusion():
    """설정(value_unit)과 보정 후 데이터가 모순되면 UNIT_SUSPECTED -> DATA_ERROR로 비교 풀에서 제외한다."""
    def _rec(inst: str, cusip: str, val: float) -> HoldingRecord:
        return HoldingRecord(
            institution=inst, period_of_report="2026-09-30", cusip=cusip, name_of_issuer="TEST",
            title_of_class="COM", shares=100.0, value_usd=val, put_call="",
            acceptance_datetime="2026-11-16", filing_date="2026-11-16", accession_number="0001", form_type="13F-HR",
        )

    snaps = {
        "FIRM_A": [_rec("FIRM_A", "C1", 10000), _rec("FIRM_A", "C2", 20000), _rec("FIRM_A", "C3", 30000)],
        "FIRM_B": [_rec("FIRM_B", "C1", 10000), _rec("FIRM_B", "C2", 20000), _rec("FIRM_B", "C3", 30000)],
        "BAD_UNIT": [_rec("BAD_UNIT", "C1", 10000 * 1000), _rec("BAD_UNIT", "C2", 20000 * 1000), _rec("BAD_UNIT", "C3", 30000 * 1000)],
    }
    res = detect_unit_anomalies(snaps)
    data_errors = [k for k, v in res.items() if v["status"] == "UNIT_SUSPECTED"]
    comparable = [k for k in snaps if k not in data_errors]
    assert data_errors == ["BAD_UNIT"]
    assert "BAD_UNIT" not in comparable


def test_07_duquesne_1k_pass_and_2k_data_error_tolerance_boundary(tmp_path, monkeypatch):
    """Duquesne(multiplier=1000) 기준 $1천 차이는 $1,000 USD 이하로 통과하고, $2천 차이는 $2,000 USD 초과로 DATA_ERROR가 된다."""
    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    info_xml = """<informationTable>
      <infoTable><nameOfIssuer>TEST</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>4470867</value><shrsOrPrnAmt><sshPrnamt>1000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: info_xml)

    # 1) $1 difference in thousands -> $1,000 USD <= $1,000 -> PASS (not DATA_ERROR)
    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>4470866</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    _, chk_pass = hm.build_snapshot_for_manager_period(
        "DUQUESNE FAMILY OFFICE LLC", ["0001536411"], "2026-09-30",
        [{"cik": "0001536411", "accession_number": "0001536411-26-000011", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_abs_tolerance_usd=1000.0, value_rel_tolerance_pct=0.0, value_multiplier=1000.0,
    )
    assert chk_pass[0].is_data_error is False

    # 2) $2 difference in thousands -> $2,000 USD > $1,000 -> DATA_ERROR
    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>4470865</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    _, chk_fail = hm.build_snapshot_for_manager_period(
        "DUQUESNE FAMILY OFFICE LLC", ["0001536411"], "2026-09-30",
        [{"cik": "0001536411", "accession_number": "0001536411-26-000011", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_abs_tolerance_usd=1000.0, value_rel_tolerance_pct=0.0, value_multiplier=1000.0,
    )
    assert chk_fail[0].is_data_error is True
    assert "VALUE_MISMATCH" in chk_fail[0].error_reason
