"""Phase 26 회귀 테스트: NEW_TO_POOL 분리, 1:1 플래그 단위(2*쌍), 단위 설정 모순/허용오차 원단위, 병합 전 행 수 게이트."""

import json
from pathlib import Path

from src.holdings import HoldingsManager, HoldingRecord, detect_unit_anomalies
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    StockAggregateFact,
    apply_pool_wide_event_protection,
    build_top_k_summary_json,
)
from src.build_static_site import build_static_site


def _make_agg(cusip: str, name: str, net_score: int, holders: int, is_ntp: bool) -> StockAggregateFact:
    return StockAggregateFact(
        cusip=cusip,
        name_of_issuer=name,
        net_buyer_count=net_score,
        total_active_holders=holders,
        is_new_to_pool=is_ntp,
        institutions_new=["INST_A"] * max(0, net_score) if is_ntp else [],
        institutions_increased=[] if is_ntp else ["INST_A"] * max(0, net_score),
        institutions_decreased=[],
        institutions_maintained=[],
        institutions_not_in_report=[],
        total_comparable_managers=19,
        source_accessions=[],
        by_manager_type={},
    )


def test_01_new_to_pool_excluded_from_existing_and_shown_with_unconfirmed_note(tmp_path):
    """신규 증권: NEW_TO_POOL 증권이 기존 보유 종목 변화 목록에 포함되지 않고 별도 목록에 원인 미확인 문구와 함께 표시된다."""
    facts = [
        _make_agg("111111111", "EXISTING CORP", net_score=4, holders=6, is_ntp=False),
        _make_agg("222222222", "BRAND NEW ADR", net_score=10, holders=10, is_ntp=True),
    ]
    summary = build_top_k_summary_json(facts, comparable_managers_count=19, unsubmitted_managers=["SCION"])
    assert [it["cusip"] for it in summary["top_items"]] == ["111111111"]
    assert [it["cusip"] for it in summary["new_to_pool_items"]] == ["222222222"]
    assert "원인 미확인" in summary["new_to_pool_reason_note"]
    assert "매수 결정과 무관할 수 있습니다." in summary["new_to_pool_reason_note"]

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary["period_of_report"] = "2026-09-30"
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    html_13f = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "기존 보유 종목의 변화" in html_13f
    assert "이번 분기 13F 풀에 처음 나타난 CUSIP" in html_13f
    assert "매수 결정과 무관할 수 있습니다." in html_13f
    assert "BRAND NEW ADR" in html_13f


def test_02_one_to_one_flags_cusip_count_equals_twice_pair_count():
    """플래그: 1:1 매칭 플래그(MIGRATION, CHANGE)의 CUSIP 수가 쌍 수의 2배이며, Q2·Q3 모두 동일 정의를 쓴다."""
    def _chg(inst: str, cusip: str, name: str, ctype: str, prev_sh: float, curr_sh: float) -> HoldingChangeRecord:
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
            title_of_class="COM",
        )

    changes = [
        # Migration pair across 3 institutions: OLD_MIG -> NEW_MIG
        _chg("INST_1", "OLD_MIG1", "MIGRATION CORP", "NOT_IN_LATEST_REPORT", 1000.0, 0.0),
        _chg("INST_1", "NEW_MIG1", "MIGRATION CORP LTD", "NEW", 0.0, 1000.0),
        _chg("INST_2", "OLD_MIG1", "MIGRATION CORP", "NOT_IN_LATEST_REPORT", 500.0, 0.0),
        _chg("INST_2", "NEW_MIG1", "MIGRATION CORP LTD", "NEW", 0.0, 500.0),
        _chg("INST_3", "OLD_MIG1", "MIGRATION CORP", "NOT_IN_LATEST_REPORT", 250.0, 0.0),
        _chg("INST_3", "NEW_MIG1", "MIGRATION CORP LTD", "NEW", 0.0, 250.0),
        # Institution-level rename pair: OLD_CHG -> NEW_CHG
        _chg("INST_4", "OLD_CHG1", "ACME CORPORATION", "NOT_IN_LATEST_REPORT", 2000.0, 0.0),
        _chg("INST_4", "NEW_CHG1", "ACME CORPORATION NEW", "NEW", 0.0, 2000.0),
    ]
    _, stats = apply_pool_wide_event_protection(changes)
    assert stats["cusip_migration_count"] == 2 * stats["cusip_migration_pairs_count"] == 2
    assert stats["cusip_change_count"] == 2 * stats["cusip_change_pairs_count"] == 2


def test_03_unit_config_contradiction_triggers_unit_suspected_for_data_error():
    """단위: 설정(value_multiplier=1000) 적용 후에도 중앙값 대비 1000배 어긋나면 UNIT_SUSPECTED(DATA_ERROR)가 된다."""
    def _rec(inst: str, cusip: str, shares: float, val: float) -> HoldingRecord:
        return HoldingRecord(
            institution=inst, period_of_report="2026-09-30", cusip=cusip, name_of_issuer="TEST",
            title_of_class="COM", shares=shares, value_usd=val, put_call="",
            acceptance_datetime="2026-11-16", filing_date="2026-11-16", accession_number="0001", form_type="13F-HR",
        )

    # 이미 달러 단위로 보고한 기관에 잘못 multiplier=1000을 적용하면 1000배 높아져 UNIT_SUSPECTED가 됨
    snaps = {
        "NORMAL_A": [_rec("NORMAL_A", "C1", 100, 10000), _rec("NORMAL_A", "C2", 100, 20000), _rec("NORMAL_A", "C3", 100, 30000)],
        "NORMAL_B": [_rec("NORMAL_B", "C1", 100, 10000), _rec("NORMAL_B", "C2", 100, 20000), _rec("NORMAL_B", "C3", 100, 30000)],
        "MISCONFIGURED": [_rec("MISCONFIGURED", "C1", 100, 10000 * 1000), _rec("MISCONFIGURED", "C2", 100, 20000 * 1000), _rec("MISCONFIGURED", "C3", 100, 30000 * 1000)],
    }
    res = detect_unit_anomalies(snaps)
    assert res["MISCONFIGURED"]["status"] == "UNIT_SUSPECTED"


def test_04_tolerance_applied_in_scaled_usd_units(tmp_path, monkeypatch):
    """단위: 합계 대조가 허용 오차(1000 USD)를 보정된 원 단위(USD)로 환산해 적용한다."""
    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    info_xml = """<informationTable>
      <infoTable><nameOfIssuer>TEST</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>100</value><shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    # 천 달러 단위에서 요약과 2 차이 -> *1000 하면 $2,000 USD 차이 (> $1,000 허용 오차) -> DATA_ERROR
    primary_xml = "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>102</tableValueTotal></summaryPage></formData></edgarSubmission>"
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: info_xml)
    monkeypatch.setattr(hm.downloader, "get_13f_primary_xml", lambda c, a: primary_xml)

    _, checks = hm.build_snapshot_for_manager_period(
        "THOUSANDS_FIRM",
        ["0001536411"],
        "2026-09-30",
        [{"cik": "0001536411", "accession_number": "0001536411-26-000011", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_abs_tolerance_usd=1000.0,
        value_rel_tolerance_pct=0.0,
        value_multiplier=1000.0,
    )
    assert checks[0].is_data_error is True
    assert "VALUE_MISMATCH" in checks[0].error_reason


def test_05_raw_entries_mismatch_table_entry_total_is_data_error(tmp_path, monkeypatch):
    """행 수: 병합 전 원본 행 수가 tableEntryTotal과 다르면 DATA_ERROR가 된다."""
    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    info_xml = """<informationTable>
      <infoTable><nameOfIssuer>TEST</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>1000</value><shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    primary_xml = "<edgarSubmission><formData><summaryPage><tableEntryTotal>5</tableEntryTotal><tableValueTotal>1000</tableValueTotal></summaryPage></formData></edgarSubmission>"
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: info_xml)
    monkeypatch.setattr(hm.downloader, "get_13f_primary_xml", lambda c, a: primary_xml)

    _, checks = hm.build_snapshot_for_manager_period(
        "ROW_MISMATCH_FIRM",
        ["0000000001"],
        "2026-09-30",
        [{"cik": "0000000001", "accession_number": "0000000001-26-000001", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
    )
    assert checks[0].is_data_error is True
    assert "UNEXPLAINED_ENTRY_MISMATCH" in checks[0].error_reason
