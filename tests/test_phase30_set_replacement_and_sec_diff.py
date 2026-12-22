"""Phase 30 회귀 테스트: 증권 클래스 범주화, ETF CHANGE 배제, 기관 집합 기반 교체(CUSIP_SET_REPLACED), SEC 13(f) 목록 교체 차집합, about 한계 고지."""

import json
from src.holdings import HoldingRecord
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    classify_security_category,
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json,
    annotate_similar_prev_cusips,
    compute_sec_13f_list_replacements,
)
from src.build_static_site import build_static_site


def _rec(inst: str, cusip: str, name: str, shares: float, title: str = "COM") -> HoldingRecord:
    return HoldingRecord(
        institution=inst, period_of_report="2026-09-30", cusip=cusip, name_of_issuer=name,
        title_of_class=title, shares=shares, value_usd=shares * 10.0, put_call="",
        acceptance_datetime="2026-11-16", filing_date="2026-11-16", accession_number="0001", form_type="13F-HR",
    )


def _chg(inst: str, cusip: str, name: str, ctype: str, prev_sh: float, curr_sh: float, title: str = "COM") -> HoldingChangeRecord:
    return HoldingChangeRecord(
        institution=inst, cusip=cusip, name_of_issuer=name, change_type=ctype,
        prev_shares=prev_sh, curr_shares=curr_sh, shares_diff=curr_sh - prev_sh,
        shares_change_pct=100.0 if ctype == "NEW" else -100.0,
        prev_weight=0.01, curr_weight=0.01, weight_diff=0.0,
        prev_value_usd=prev_sh * 10.0, curr_value_usd=curr_sh * 10.0, title_of_class=title,
    )


def test_01_security_category_etf_excluded_from_change_and_soft_shows_diff_class():
    """펀드·ETF·트러스트는 CHANGE 후보에서 제외되고, 소프트 주석은 ADS vs SHS 차이를 배제하지 않고 표시 정보로 남긴다."""
    assert classify_security_category("COM", "ALIGHT INC") == "보통주"
    assert classify_security_category("SPONSORED ADS", "TEVA") == "예탁증서"
    assert classify_security_category("FT VEST US", "FIRST TR EXCHNG TRADED FD") == "펀드·ETF 시리즈"

    etf_chgs = [
        _chg("CITADEL", "33740U307", "FIRST TR EXCHNG TRADED FD", "NOT_IN_LATEST_REPORT", 1000, 0, title="FT VEST US"),
        _chg("CITADEL", "33740F748", "FIRST TR EXCHNG TRADED FD", "NEW", 0, 1000, title="FT VEST US"),
    ]
    _, st = apply_pool_wide_event_protection(etf_chgs)
    assert st["cusip_change_pairs_count"] == 0

    prev_snaps = {
        "A": [_rec("A", "881624209", "TEVA PHARMACEUTICAL INDS LTD", 1000, title="SPONSORED ADS")],
        "B": [_rec("B", "881624209", "TEVA PHARMACEUTICAL INDS LTD", 2000, title="SPONSORED ADS")],
    }
    curr_snaps = {
        "A": [_rec("A", "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", 800, title="SHS")],
        "B": [_rec("B", "M8769Q102", "TEVA PHARMACEUTICAL INDS LTD", 1500, title="SHS")],
    }
    ntp = [{"cusip": "M8769Q102", "name_of_issuer": "TEVA PHARMACEUTICAL INDS LTD", "institutions_new": ["A", "B"]}]
    annotate_similar_prev_cusips(ntp, prev_snaps, curr_snaps)
    assert ntp[0]["soft_similar_prev_cusip"]["old_cusip"] == "881624209"
    assert "증권 종류 다름: 구 SPONSORED ADS, 신 SHS" in ntp[0]["soft_similar_prev_cusip"]["note"]


def test_02_set_based_replacement_positive_with_varying_ratios():
    """양성: 기관마다 수량 비율이 달라도 >=80%가 구 CUSIP 0주+신 CUSIP 신규+이름유사+동일범주면 식별자 변경 의심으로 분리된다."""
    prev_snaps = {
        "A": [_rec("A", "143658300", "CARNIVAL CORP", 1000, title="COMMON STOCK")],
        "B": [_rec("B", "143658300", "CARNIVAL CORP", 2000, title="COMMON STOCK")],
        "C": [_rec("C", "143658300", "CARNIVAL CORP", 3000, title="COMMON STOCK")],
    }
    chgs = [
        _chg("A", "143658300", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 1000, 0, title="COMMON STOCK"),
        _chg("A", "G2004J103", "CARNIVAL CORP LTD", "NEW", 0, 1200, title="COMMON SHARES"),  # 1.2x
        _chg("B", "143658300", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 2000, 0, title="COMMON STOCK"),
        _chg("B", "G2004J103", "CARNIVAL CORP LTD", "NEW", 0, 400, title="COMMON SHARES"),   # 0.2x
        _chg("C", "143658300", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 3000, 0, title="COMMON STOCK"),
        _chg("C", "G2004J103", "CARNIVAL CORP LTD", "NEW", 0, 4500, title="COMMON SHARES"),  # 1.5x
    ]
    prot, st = apply_pool_wide_event_protection(chgs)
    assert st["set_replaced_pairs_count"] == 1
    aggs = aggregate_pool_changes(prot, total_comparable_managers=3, prev_snapshot_holdings=prev_snaps)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=3)
    assert summary["top_items"] == []
    assert summary["new_to_pool_items"] == []
    assert any(x["cusip"] == "G2004J103" and x["event_flag"] == "CUSIP_SET_REPLACED" for x in summary["cusip_change_suspect_items"])


def test_03_set_based_replacement_negative_unrelated_and_partial_retention():
    """음성: 무관한 종목이 비슷한 비율을 가져도 비대상이며, 구 CUSIP이 일부 기관에서 계속 보유(<80% 이탈)되어도 비대상이다."""
    # 1) 무관한 종목
    unrel = [
        _chg("A", "OLD_U", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 1000, 0),
        _chg("A", "NEW_U", "FERVO ENERGY CO", "NEW", 0, 1000),
        _chg("B", "OLD_U", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 500, 0),
        _chg("B", "NEW_U", "FERVO ENERGY CO", "NEW", 0, 500),
        _chg("C", "OLD_U", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 200, 0),
        _chg("C", "NEW_U", "FERVO ENERGY CO", "NEW", 0, 200),
    ]
    _, st_u = apply_pool_wide_event_protection(unrel)
    assert st_u["set_replaced_pairs_count"] == 0

    # 2) 구 CUSIP을 일부 기관(2/5 = 40%만 이탈, 60% 계속 보유)이 유지하는 경우 -> < 80% 이므로 비대상
    partial = [
        _chg("A", "OLD_P", "ACME CORP", "NOT_IN_LATEST_REPORT", 1000, 0),
        _chg("A", "NEW_P", "ACME CORP NEW", "NEW", 0, 1000),
        _chg("B", "OLD_P", "ACME CORP", "NOT_IN_LATEST_REPORT", 1000, 0),
        _chg("B", "NEW_P", "ACME CORP NEW", "NEW", 0, 1000),
        _chg("C", "OLD_P", "ACME CORP", "MAINTAINED", 1000, 1000),
        _chg("D", "OLD_P", "ACME CORP", "INCREASED", 1000, 1500),
        _chg("E", "OLD_P", "ACME CORP", "DECREASED", 1000, 800),
    ]
    _, st_p = apply_pool_wide_event_protection(partial)
    assert st_p["set_replaced_pairs_count"] == 0


def test_04_sec_13f_list_diff_and_about_page_notice(tmp_path):
    """SEC 13(f) 연속 분기 차집합에서 삭제·신규 추가 교체 쌍을 계산하고, about.html에 오류 가능 고지가 포함된다."""
    q1 = tmp_path / "q1.txt"
    q2 = tmp_path / "q2.txt"
    q1.write_text("143658300*CARNIVAL CORP                 COMMON STOCK                   E\n", encoding="utf-8")
    q2.write_text("G2004J103*CARNIVAL CORP LTD             COMMON SHARES                  E\n", encoding="utf-8")
    rep = compute_sec_13f_list_replacements(q1, q2)
    assert rep["replaced_new_to_old"].get("G2004J103") == "143658300"

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary = {
        "period_of_report": "2026-09-30",
        "comparable_managers_denominator": 19,
        "top_items": [],
        "new_to_pool_items": [{"cusip": "G2004J103", "name_of_issuer": "CARNIVAL CORP LTD", "net_change_score": 7, "current_holders_count": "19곳 중 7곳 보유", "net_flow_description": "desc", "sec_list_replaced_from": "143658300"}],
    }
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    assert "13(f) 목록에서 교체됨" not in (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "신규·변경 표시는 자동 규칙에 의한 것으로 오류가 있을 수 있습니다." in (out_dir / "about.html").read_text(encoding="utf-8")
