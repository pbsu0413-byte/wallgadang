"""Phase 29 회귀 테스트: 식별자 변경 주석(soft flag) 양성/음성 재현율, 시리즈 배제, 동점 총개수 표기, 운영 허용오차 경계, 캐시 루트 요소 검증."""

import json
import yaml
from pathlib import Path

from src.sec_downloader import SecEdgarDownloader
from src.holdings import HoldingsManager, HoldingRecord
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json,
    annotate_similar_prev_cusips,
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


def test_01_positive_rebalance_migration_annotated_and_not_excluded():
    """양성 합성 사례: 여러 기관에서 구 CUSIP 소멸·신 CUSIP 신규·이름 유사·비율 상이(리밸런싱) 시 제외 대신 주석 대상이 된다."""
    prev_snaps = {
        "INST_A": [_rec("INST_A", "OLD_CARN", "CARNIVAL CORP", 1000.0)],
        "INST_B": [_rec("INST_B", "OLD_CARN", "CARNIVAL CORP", 2000.0)],
        "INST_C": [_rec("INST_C", "OLD_CARN", "CARNIVAL CORP", 3000.0)],
        "INST_D": [_rec("INST_D", "OLD_CARN", "CARNIVAL CORP", 500.0)],
    }
    curr_snaps = {
        "INST_A": [_rec("INST_A", "NEW_CARN", "CARNIVAL CORP LTD", 1200.0)],  # ratio 1.2
        "INST_B": [_rec("INST_B", "NEW_CARN", "CARNIVAL CORP LTD", 400.0)],   # ratio 0.2
        "INST_C": [_rec("INST_C", "NEW_CARN", "CARNIVAL CORP LTD", 4500.0)],  # ratio 1.5
        "INST_D": [_rec("INST_D", "OLD_CARN", "CARNIVAL CORP", 500.0)],
    }
    chgs = [
        _chg("INST_A", "OLD_CARN", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 1000, 0),
        _chg("INST_A", "NEW_CARN", "CARNIVAL CORP LTD", "NEW", 0, 1200),
        _chg("INST_B", "OLD_CARN", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 2000, 0),
        _chg("INST_B", "NEW_CARN", "CARNIVAL CORP LTD", "NEW", 0, 400),
        _chg("INST_C", "OLD_CARN", "CARNIVAL CORP", "NOT_IN_LATEST_REPORT", 3000, 0),
        _chg("INST_C", "NEW_CARN", "CARNIVAL CORP LTD", "NEW", 0, 4500),
        _chg("INST_D", "OLD_CARN", "CARNIVAL CORP", "MAINTAINED", 500, 500),
    ]
    prot, st = apply_pool_wide_event_protection(chgs)
    # 비율이 제각각이고 75%(<80%)만 전환되어 제외(MIGRATION/SET_REPLACED)되지 않고 NEW_TO_POOL에 유지된 뒤 주석 대상이 됨
    assert st["cusip_migration_pairs_count"] == 0
    aggs = aggregate_pool_changes(prot, total_comparable_managers=4, prev_snapshot_holdings=prev_snaps)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=4)
    ntp = summary["new_to_pool_items"]
    assert len(ntp) == 1 and ntp[0]["cusip"] == "NEW_CARN"
    annotate_similar_prev_cusips(ntp, prev_snaps, curr_snaps, min_similarity=0.70, min_institutions=2)
    assert ntp[0]["soft_similar_prev_cusip"]["old_cusip"] == "OLD_CARN"
    assert ntp[0]["soft_similar_prev_cusip"]["institutions_count"] == 3
    assert "이름이 비슷한 이전 분기 CUSIP(OLD_CARN)을 같은 기관 3곳이 보유했습니다" in ntp[0]["soft_similar_prev_cusip"]["note"]


def test_02_negative_unrelated_stocks_neither_annotated_nor_excluded():
    """음성 합성 사례: 서로 무관한 두 종목이 일부 기관에서 비슷한 수량 비율을 가져도 주석·제외 모두 대상이 아니다."""
    prev_snaps = {
        "INST_A": [_rec("INST_A", "OLD_YETI", "YETI HLDGS INC", 1000.0)],
        "INST_B": [_rec("INST_B", "OLD_YETI", "YETI HLDGS INC", 500.0)],
    }
    curr_snaps = {
        "INST_A": [_rec("INST_A", "NEW_FERVO", "FERVO ENERGY CO", 1000.0)],
        "INST_B": [_rec("INST_B", "NEW_FERVO", "FERVO ENERGY CO", 500.0)],
    }
    chgs = [
        _chg("INST_A", "OLD_YETI", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 1000, 0),
        _chg("INST_A", "NEW_FERVO", "FERVO ENERGY CO", "NEW", 0, 1000),
        _chg("INST_B", "OLD_YETI", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 500, 0),
        _chg("INST_B", "NEW_FERVO", "FERVO ENERGY CO", "NEW", 0, 500),
    ]
    prot, st = apply_pool_wide_event_protection(chgs)
    assert st["cusip_migration_pairs_count"] == 0
    aggs = aggregate_pool_changes(prot, total_comparable_managers=2, prev_snapshot_holdings=prev_snaps)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=2)
    annotate_similar_prev_cusips(summary["new_to_pool_items"], prev_snaps, curr_snaps, min_similarity=0.70, min_institutions=2)
    assert "soft_similar_prev_cusip" not in summary["new_to_pool_items"][0]


def test_03_distinct_etf_series_excluded_from_soft_annotation():
    """서로 다른 ETF/펀드 시리즈(DFA 등 titleOfClass 상이)는 이름이 같아도 주석 대상에서 제외된다."""
    prev_snaps = {
        "INST_A": [_rec("INST_A", "25239Y238", "DFA INVT DIMENSIONS GROUP IN", 1000.0, title="U.S. MIC CAP SHS")],
        "INST_B": [_rec("INST_B", "25239Y238", "DFA INVT DIMENSIONS GROUP IN", 500.0, title="U.S. MIC CAP SHS")],
    }
    curr_snaps = {
        "INST_A": [_rec("INST_A", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", 1000.0, title="U.S. SML CP VAL")],
        "INST_B": [_rec("INST_B", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", 500.0, title="U.S. SML CP VAL")],
    }
    chgs = [
        _chg("INST_A", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", "NEW", 0, 1000, title="U.S. SML CP VAL"),
        _chg("INST_B", "25239Y170", "DFA INVT DIMENSIONS GROUP IN", "NEW", 0, 500, title="U.S. SML CP VAL"),
    ]
    aggs = aggregate_pool_changes(chgs, total_comparable_managers=2, prev_snapshot_holdings=prev_snaps)
    summary = build_top_k_summary_json(aggs, comparable_managers_count=2)
    annotate_similar_prev_cusips(summary["new_to_pool_items"], prev_snaps, curr_snaps, min_similarity=0.70, min_institutions=2)
    assert "soft_similar_prev_cusip" not in summary["new_to_pool_items"][0]


def test_04_tie_display_total_and_new_cusip_heading_and_disclaimer(tmp_path):
    """컷 밖 동점을 포함한 '총 T개 중 M개 표시' 표기와 신규 CUSIP 제목·고정 문구가 렌더링된다."""
    changes = [
        _chg("A", "C01", "EX1", "INCREASED", 100, 200),
        _chg("A", "C02", "EX2", "INCREASED", 100, 200),
        _chg("A", "C03", "EX3", "INCREASED", 100, 200),
        _chg("A", "N01", "NEW1", "NEW", 0, 100),
    ]
    aggs = aggregate_pool_changes(changes, total_comparable_managers=19)
    summary = build_top_k_summary_json(aggs, k=2, comparable_managers_count=19)
    assert summary["tied_stocks_outside_cut_count"] == 1
    assert summary["top_items"][0]["rank_label"] == "순변화 +1 (공동 1위, 총 3개 중 2개 표시: 보유 기관 수·CUSIP 순)"

    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    summary["period_of_report"] = "2026-09-30"
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    f13 = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "총 3개 중 2개 표시: 보유 기관 수·CUSIP 순" in f13
    assert "이번 분기 13F 풀에 처음 나타난 CUSIP" in f13
    assert "신규 상장·분사·지주회사 재편·식별자 변경 등으로 처음 나타날 수 있으며 매수 결정과 무관할 수 있습니다." in f13


def test_05_operational_config_tolerance_boundaries(tmp_path, monkeypatch):
    """운영 설정(report_unit_abs_tolerance=5, rel=0)으로 Duquesne $1천 통과/$6천 DATA_ERROR, Citadel $50M DATA_ERROR를 검증한다."""
    val_cfg = yaml.safe_load(Path("config/site_config.yaml").read_text(encoding="utf-8"))["validation"]
    unit_tol = float(val_cfg["report_unit_abs_tolerance"])
    rel_tol = float(val_cfg["value_rel_tolerance_pct"])
    assert rel_tol == 0.0

    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    duq_xml = """<informationTable>
      <infoTable><nameOfIssuer>TEST</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>4470867</value><shrsOrPrnAmt><sshPrnamt>1000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: duq_xml)
    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>4470866</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    _, duq_pass = hm.build_snapshot_for_manager_period(
        "DUQUESNE FAMILY OFFICE LLC", ["0001536411"], "2026-09-30",
        [{"cik": "0001536411", "accession_number": "0001", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_rel_tolerance_pct=rel_tol, value_multiplier=1000.0, report_unit_abs_tolerance=unit_tol,
    )
    assert duq_pass[0].is_data_error is False

    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>4470861</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    _, duq_fail = hm.build_snapshot_for_manager_period(
        "DUQUESNE FAMILY OFFICE LLC", ["0001536411"], "2026-09-30",
        [{"cik": "0001536411", "accession_number": "0002", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_rel_tolerance_pct=rel_tol, value_multiplier=1000.0, report_unit_abs_tolerance=unit_tol,
    )
    assert duq_fail[0].is_data_error is True

    cit_xml = """<informationTable>
      <infoTable><nameOfIssuer>BIG</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>900000000000</value><shrsOrPrnAmt><sshPrnamt>1000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: cit_xml)
    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>900050000000</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    _, cit_fail = hm.build_snapshot_for_manager_period(
        "CITADEL ADVISORS LLC", ["0001423053"], "2026-09-30",
        [{"cik": "0001423053", "accession_number": "0003", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_rel_tolerance_pct=rel_tol, value_multiplier=1.0, report_unit_abs_tolerance=unit_tol,
    )
    assert cit_fail[0].is_data_error is True


def test_06_cache_root_element_validated_and_primary_doc_never_cached_as_infotable(tmp_path, monkeypatch):
    """캐시 읽기 시 루트 요소(informationTable)를 검증해 표지(edgarSubmission)면 무효화하고, 폴백 시에도 정보표 캐시에 저장하지 않는다."""
    raw = tmp_path / "raw"
    dl = SecEdgarDownloader(cache_dir=str(raw), cache_version="v2_v2")
    bad_cache = raw / "0001103804_0001_infotable_v2_v2.xml"
    bad_cache.write_text("<edgarSubmission><headerData/></edgarSubmission>", encoding="utf-8")

    # index.json에 primary_doc.xml만 있는 경우: 기존 잘못된 캐시는 무효화·삭제되고, primary_doc.xml은 정보표 캐시에 저장되지 않음
    monkeypatch.setattr(dl, "get_with_retry", lambda u: '{"directory":{"item":[{"name":"primary_doc.xml"}]}}' if u.endswith("index.json") else "")
    res = dl.get_13f_infotable_xml("0001103804", "0001")
    assert res == ""
    assert not bad_cache.exists()
    assert len(dl.cache_invalidations) == 1
