"""Phase 28 회귀 테스트: 이동 탐지 우연 일치 방지, 최소 기관/증권종류 조건, NEW_TO_POOL 불변식, 허용 오차 경계, 빈 캐시 무효화, 캐시 키 버전."""

import yaml
import pytest
from pathlib import Path

from src.sec_downloader import SecEdgarDownloader
from src.holdings import HoldingsManager
from src.changes import HoldingChangeRecord
from src.pool_aggregation import (
    StockAggregateFact,
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json,
)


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


def test_01_coincidental_unrelated_stocks_not_flagged_as_migration():
    """우연 일치 방지: 서로 무관한 두 종목이 두(또는 세) 기관에서 비슷한 비율로 변해도 이동 후보로 잡히지 않는다."""
    changes = [
        _chg("INST_A", "OLD_YETI", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 1000.0, 0.0),
        _chg("INST_A", "NEW_FERVO", "FERVO ENERGY CO", "NEW", 0.0, 1000.0),
        _chg("INST_B", "OLD_YETI", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 500.0, 0.0),
        _chg("INST_B", "NEW_FERVO", "FERVO ENERGY CO", "NEW", 0.0, 500.0),
        _chg("INST_C", "OLD_YETI", "YETI HLDGS INC", "NOT_IN_LATEST_REPORT", 200.0, 0.0),
        _chg("INST_C", "NEW_FERVO", "FERVO ENERGY CO", "NEW", 0.0, 200.0),
    ]
    prot, stats = apply_pool_wide_event_protection(changes)
    assert stats["cusip_migration_pairs_count"] == 0
    assert stats["split_with_cusip_change_pairs_count"] == 0
    assert all(r.event_flag is None for r in prot)


def test_02_min_institutions_and_distinct_title_of_class_excluded():
    """최소 기관 수(3곳 미만 배제)와 같은 발행사명이어도 증권 종류(titleOfClass)가 다르면 후보에서 제외된다."""
    # 1) 같은 발행사명·같은 증권종류지만 2개 기관만 해당 -> 3곳 미만 배제
    ch_two = [
        _chg("INST_A", "OLD1", "ALPHA CORP", "NOT_IN_LATEST_REPORT", 1000.0, 0.0, title="COM"),
        _chg("INST_A", "NEW1", "ALPHA CORP LTD", "NEW", 0.0, 1000.0, title="COM"),
        _chg("INST_B", "OLD1", "ALPHA CORP", "NOT_IN_LATEST_REPORT", 500.0, 0.0, title="COM"),
        _chg("INST_B", "NEW1", "ALPHA CORP LTD", "NEW", 0.0, 500.0, title="COM"),
    ]
    _, st_two = apply_pool_wide_event_protection(ch_two)
    assert st_two["cusip_migration_pairs_count"] == 0

    # 2) 3개 기관이고 같은 발행사명이지만 titleOfClass가 다름 (COM vs PFD) -> 배제
    ch_diff_cls = [
        _chg("INST_A", "OLD2", "BETA FUND", "NOT_IN_LATEST_REPORT", 1000.0, 0.0, title="SERIES A"),
        _chg("INST_A", "NEW2", "BETA FUND", "NEW", 0.0, 1000.0, title="SERIES B"),
        _chg("INST_B", "OLD2", "BETA FUND", "NOT_IN_LATEST_REPORT", 500.0, 0.0, title="SERIES A"),
        _chg("INST_B", "NEW2", "BETA FUND", "NEW", 0.0, 500.0, title="SERIES B"),
        _chg("INST_C", "OLD2", "BETA FUND", "NOT_IN_LATEST_REPORT", 300.0, 0.0, title="SERIES A"),
        _chg("INST_C", "NEW2", "BETA FUND", "NEW", 0.0, 300.0, title="SERIES B"),
    ]
    _, st_cls = apply_pool_wide_event_protection(ch_diff_cls)
    assert st_cls["cusip_migration_pairs_count"] == 0
    assert st_cls["cusip_change_pairs_count"] == 0


def test_03_new_to_pool_invariant_fails_if_prev_pool_shares_positive():
    """NEW_TO_POOL 불변식: is_new_to_pool=True인데 이전 분기 풀 전체 주식 수 합이 0보다 크면 빌드가 실패한다."""
    bad_fact = StockAggregateFact(
        cusip="999999999",
        name_of_issuer="BAD NEW CORP",
        total_active_holders=5,
        net_buyer_count=5,
        institutions_new=["A", "B", "C", "D", "E"],
        institutions_increased=[],
        institutions_decreased=[],
        institutions_maintained=[],
        institutions_not_in_report=[],
        total_comparable_managers=19,
        source_accessions=[],
        by_manager_type={},
        is_new_to_pool=True,
        prev_pool_shares=1000.0,
    )
    with pytest.raises(ValueError, match="NEW_TO_POOL 불변식 위반"):
        build_top_k_summary_json([bad_fact], comparable_managers_count=19)


def test_04_operational_and_proposed_tolerance_boundaries(tmp_path, monkeypatch):
    """운영 설정(abs=1000, rel=0.01%)의 대형기관 맹점과 단순 정책(abs=보고단위×5, rel=0)의 경계 동작을 검증한다."""
    cfg = yaml.safe_load(Path("config/site_config.yaml").read_text(encoding="utf-8"))["validation"]
    op_abs = float(cfg["value_abs_tolerance_usd"])
    op_rel = float(cfg["value_rel_tolerance_pct"])

    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    # 대형 기관 ($900B)에서 $50M 오차 발생 케이스
    big_xml = """<informationTable>
      <infoTable><nameOfIssuer>BIG</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>900000000000</value><shrsOrPrnAmt><sshPrnamt>1000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    big_primary = "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>900050000000</tableValueTotal></summaryPage></formData></edgarSubmission>"
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: big_xml)
    monkeypatch.setattr(hm.downloader, "get_13f_primary_xml", lambda c, a: big_primary)

    # 과거 25단계 설정(abs=1000, rel=0.01%)에서는 0.01%($90M) > $50M 이므로 DATA_ERROR가 가려짐
    _, chk_op = hm.build_snapshot_for_manager_period(
        "CITADEL ADVISORS LLC", ["0001423053"], "2026-09-30",
        [{"cik": "0001423053", "accession_number": "0001", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_abs_tolerance_usd=1000.0, value_rel_tolerance_pct=0.01, value_multiplier=1.0,
    )
    assert chk_op[0].is_data_error is False

    # 29단계 운영 설정(report_unit_abs_tolerance=5, rel=0.0)에서는 $50M 오차도 즉시 DATA_ERROR로 차단됨
    _, chk_prop = hm.build_snapshot_for_manager_period(
        "CITADEL ADVISORS LLC", ["0001423053"], "2026-09-30",
        [{"cik": "0001423053", "accession_number": "0001", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
        value_rel_tolerance_pct=op_rel, value_multiplier=1.0, report_unit_abs_tolerance=float(cfg.get("report_unit_abs_tolerance", 5.0)),
    )
    assert chk_prop[0].is_data_error is True


def test_05_empty_cache_invalidated_and_not_written(tmp_path, monkeypatch):
    """빈 파일(0B)·HTML 오류 응답은 캐시에 저장되지 않으며, 기존 0B 캐시는 읽기 시 무효화 후 재수집한다."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path / "raw"), cache_version="v2_v2")
    stale_cache = tmp_path / "raw" / "0001103804_0001103804-26-000004_infotable_v2_v2.xml"
    stale_cache.write_text("", encoding="utf-8")

    valid_xml = "<informationTable><infoTable><nameOfIssuer>OK</nameOfIssuer></infoTable></informationTable>"
    calls = {"n": 0}

    def fake_get(url: str) -> str:
        calls["n"] += 1
        if url.endswith("-index.html"):
            raise RuntimeError("no index")
        if url.endswith("/index.json"):
            return '{"directory":{"item":[{"name":"infotable.xml"}]}}'
        return valid_xml

    monkeypatch.setattr(dl, "get_with_retry", fake_get)
    res = dl.get_13f_infotable_xml("0001103804", "0001103804-26-000004")
    assert res == valid_xml
    assert calls["n"] >= 2
    assert stale_cache.stat().st_size > 0


def test_06_cache_version_bump_invalidates_old_cache(tmp_path, monkeypatch):
    """캐시 키에 다운로더·파서 버전이 포함되어 버전이 다르면 이전 캐시를 사용하지 않고 재수집한다."""
    raw = tmp_path / "raw"
    dl_v2 = SecEdgarDownloader(cache_dir=str(raw), cache_version="v2_v2")
    (raw / "0001103804_0001_infotable_v2_v2.xml").write_text("<informationTable><v>2</v></informationTable>", encoding="utf-8")
    assert "<v>2</v>" in dl_v2.get_13f_infotable_xml("0001103804", "0001")

    dl_v3 = SecEdgarDownloader(cache_dir=str(raw), cache_version="v3_v2")
    monkeypatch.setattr(dl_v3, "get_with_retry", lambda u: '{"directory":{"item":[{"name":"infotable.xml"}]}}' if u.endswith("index.json") else "<informationTable><v>3</v></informationTable>")
    assert "<v>3</v>" in dl_v3.get_13f_infotable_xml("0001103804", "0001")
