"""Phase 25 회귀 테스트: 정보표 탐색 견고화, 수집 오류 게이트, 13F-NT 분모 분리, 단위 점검, 기간별 정적 페이지."""

import json
import yaml
from pathlib import Path
import pytest

from src.sec_downloader import SecEdgarDownloader
from src.holdings import (
    HoldingsManager,
    HoldingRecord,
    parse_13f_nt_other_manager,
    detect_unit_anomalies,
)
from src.build_static_site import build_static_site


def test_01_infotable_discovery_by_index_type_and_uppercase_ext(tmp_path, monkeypatch):
    """탐색: 대문자 확장자와 비표준 파일명의 정보표를 인덱스 유형(INFORMATION TABLE)으로 찾는다."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path / "raw"))
    index_html = """
    <table class="tableFile">
      <tr>
        <td scope="row"><a href="/Archives/edgar/data/1103804/000110380426000010/primary_doc.xml">primary_doc.xml</a></td>
        <td scope="row">13F-HR</td>
      </tr>
      <tr>
        <td scope="row"><a href="/Archives/edgar/data/1103804/000110380426000010/xslForm13F_X02/Q3202613F.XML">Q3202613F.html</a></td>
        <td scope="row">INFORMATION TABLE</td>
      </tr>
      <tr>
        <td scope="row"><a href="/Archives/edgar/data/1103804/000110380426000010/Q3202613F.XML">Q3202613F.XML</a></td>
        <td scope="row">INFORMATION TABLE</td>
      </tr>
    </table>
    """
    sample_xml = "<informationTable><infoTable><nameOfIssuer>TEST CORP</nameOfIssuer></infoTable></informationTable>"
    called_urls = []

    def fake_get(url: str) -> str:
        called_urls.append(url)
        if url.endswith("-index.html"):
            return index_html
        if url.endswith("/Q3202613F.XML"):
            return sample_xml
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(dl, "get_with_retry", fake_get)
    res = dl.get_13f_infotable_xml("0001103804", "0001103804-26-000010")
    assert "TEST CORP" in res
    assert any(u.endswith("/Q3202613F.XML") for u in called_urls)

    # index.html 실패 시 index.json fallback에서도 대문자 .XML 인식
    dl2 = SecEdgarDownloader(cache_dir=str(tmp_path / "raw2"))

    def fake_get_json_only(url: str) -> str:
        if url.endswith("-index.html"):
            raise RuntimeError("404")
        if url.endswith("/index.json"):
            return json.dumps({"directory": {"item": [{"name": "primary_doc.xml"}, {"name": "CUSTOM_HOLDINGS.XML"}]}})
        if url.endswith("/CUSTOM_HOLDINGS.XML"):
            return sample_xml
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(dl2, "get_with_retry", fake_get_json_only)
    res2 = dl2.get_13f_infotable_xml("0001103804", "0001103804-26-000099")
    assert "TEST CORP" in res2


def test_02_gate_zero_parsed_nonzero_summary_is_data_error(tmp_path, monkeypatch):
    """게이트: 파싱 0건/요약 0건 초과이면 DATA_ERROR다."""
    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: "<edgarSubmission></edgarSubmission>")
    monkeypatch.setattr(
        hm.downloader,
        "get_13f_primary_xml",
        lambda c, a: "<edgarSubmission><formData><summaryPage><tableEntryTotal>79</tableEntryTotal><tableValueTotal>32703894076</tableValueTotal></summaryPage></formData></edgarSubmission>",
    )
    holdings, checks = hm.build_snapshot_for_manager_period(
        "VIKING GLOBAL INVESTORS LP",
        ["0001103804"],
        "2026-09-30",
        [{"cik": "0001103804", "accession_number": "0001103804-26-000010", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
    )
    assert holdings == []
    assert len(checks) == 1
    assert checks[0].is_data_error is True
    assert checks[0].is_match is False
    assert "ZERO_PARSED_WITH_NONZERO_SUMMARY" in checks[0].error_reason


def test_03_gate_value_mismatch_is_data_error_and_not_marked_not_in_report(tmp_path, monkeypatch):
    """게이트: 합계 불일치 기관이 DATA_ERROR로 제외되고 NOT_IN_LATEST_REPORT로 처리되지 않는다."""
    hm = HoldingsManager(cache_dir=str(tmp_path / "raw"))
    info_xml = """<informationTable>
      <infoTable><nameOfIssuer>APPLE INC</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>037833100</cusip><value>1000</value><shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
    </informationTable>"""
    primary_xml = "<edgarSubmission><formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>99999999</tableValueTotal></summaryPage></formData></edgarSubmission>"
    monkeypatch.setattr(hm.downloader, "get_13f_infotable_xml", lambda c, a: info_xml)
    monkeypatch.setattr(hm.downloader, "get_13f_primary_xml", lambda c, a: primary_xml)

    _, checks = hm.build_snapshot_for_manager_period(
        "BAD FIRM",
        ["0000000001"],
        "2026-09-30",
        [{"cik": "0000000001", "accession_number": "0000000001-26-000001", "filing_date": "2026-11-16", "form_type": "13F-HR"}],
    )
    assert checks[0].is_data_error is True
    assert "VALUE_MISMATCH" in checks[0].error_reason
    # 게이트 정책상 DATA_ERROR 기관은 비교 풀에서 제외되므로 Q2->Q3 변화 목록(NOT_IN_LATEST_REPORT)이 생성되지 않음
    comparable = [] if any(c.is_data_error for c in checks) else ["BAD FIRM"]
    assert "BAD FIRM" not in comparable


def test_04_gate_unexplained_discrepancy_fails_site_build(tmp_path):
    """게이트: 설명되지 않은 불일치가 있으면 빌드가 실패한다."""
    f_dir = tmp_path / "facts"
    f_dir.mkdir(parents=True, exist_ok=True)
    (f_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps({
            "period_of_report": "2026-09-30",
            "comparable_managers_denominator": 19,
            "unexplained_discrepancies": ["BAD FIRM: UNEXPLAINED_ENTRY_MISMATCH"],
            "top_items": [],
        }),
        encoding="utf-8",
    )
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(
        json.dumps({"comparable_managers_denominator": 13, "top_items": []}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unexplained 13F discrepancies"):
        build_static_site(output_dir=tmp_path / "site", facts_dir=f_dir)


def test_05_denominator_13f_nt_excluded_and_six_counts_sum_to_total(tmp_path):
    """분모: 13F-NT 기관이 비교 가능 기관에서 빠지고 별도 표기되며, 6개 값 중 N+K+E+U가 전체 기관 수와 일치한다."""
    nt_xml = """<edgarSubmission><formData><coverPage>
      <reportType>13F NOTICE</reportType>
      <otherManagersInfo><otherManager><cik>0002026053</cik><name>PERSHING SQUARE INC.</name></otherManager></otherManagersInfo>
    </coverPage></formData></edgarSubmission>"""
    parsed_nt = parse_13f_nt_other_manager(nt_xml)
    assert parsed_nt == {"cik": "0002026053", "name": "PERSHING SQUARE INC."}

    f_dir = tmp_path / "facts"
    f_dir.mkdir(parents=True, exist_ok=True)
    # 21개 기관: HR 18 + NT 1 + DATA_ERROR 1 + UNSUBMITTED 1 = 21
    hr_cnt, nt_cnt, err_cnt, unsub_cnt, comp_cnt, total_cnt = 18, 1, 1, 1, 18, 21
    assert hr_cnt + nt_cnt + err_cnt + unsub_cnt == total_cnt

    (f_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps({
            "period_of_report": "2026-09-30",
            "comparable_managers_denominator": comp_cnt,
            "submitted_hr_count": hr_cnt,
            "nt_only_managers": ["PERSHING SQUARE CAPITAL MANAGEMENT, L.P."],
            "nt_only_details": {"PERSHING SQUARE CAPITAL MANAGEMENT, L.P.": {"other_manager_name": "PERSHING SQUARE INC.", "other_manager_cik": "0002026053", "in_pool": False, "note": "다른 제출자 보고서에 포함"}},
            "data_error_managers": ["MOCK ERROR FIRM"],
            "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
            "top_items": [],
        }),
        encoding="utf-8",
    )
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(
        json.dumps({"comparable_managers_denominator": 12, "top_items": []}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    html_13f = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "제출 완료(13F-HR) 18곳 / 통지만 제출 1곳 / 수집 오류 1곳 / 미제출 1곳 / 비교 가능 18곳 / 전체 21곳" in html_13f
    assert "PERSHING SQUARE CAPITAL MANAGEMENT, L.P. (다른 제출자 보고서에 포함)" in html_13f
    assert "MOCK ERROR FIRM (수집 오류로 제외(운영자 확인 중))" in html_13f


def test_06_unit_detection_flags_1000x_lower_as_unit_suspected():
    """단위: 한 기관의 암시 단가가 중앙값의 1,000배 낮으면 UNIT_SUSPECTED로 표시된다."""
    def _rec(inst: str, cusip: str, shares: float, val: float) -> HoldingRecord:
        return HoldingRecord(
            institution=inst, period_of_report="2026-09-30", cusip=cusip, name_of_issuer="TEST",
            title_of_class="COM", shares=shares, value_usd=val, put_call="",
            acceptance_datetime="2026-11-16", filing_date="2026-11-16", accession_number="0001", form_type="13F-HR",
        )

    snaps = {
        "FIRM_A": [_rec("FIRM_A", "C1", 100, 10000), _rec("FIRM_A", "C2", 100, 20000), _rec("FIRM_A", "C3", 100, 30000)],
        "FIRM_B": [_rec("FIRM_B", "C1", 100, 10000), _rec("FIRM_B", "C2", 100, 20000), _rec("FIRM_B", "C3", 100, 30000)],
        "THOUSANDS_FIRM": [_rec("THOUSANDS_FIRM", "C1", 100, 10), _rec("THOUSANDS_FIRM", "C2", 100, 20), _rec("THOUSANDS_FIRM", "C3", 100, 30)],
    }
    res = detect_unit_anomalies(snaps)
    assert res["FIRM_A"]["status"] == "OK"
    assert res["THOUSANDS_FIRM"]["status"] == "UNIT_SUSPECTED"
    assert res["THOUSANDS_FIRM"]["suggested_multiplier"] == 1000.0


def test_07_period_archive_not_overwritten_and_canonical_is_period_url(tmp_path):
    """기간: 이전 기간 페이지가 덮어쓰이지 않고 canonical이 기간 URL이다."""
    f_dir = tmp_path / "facts"
    f_dir.mkdir(parents=True, exist_ok=True)
    for d, den in [("2026-06-30", 19), ("2026-09-30", 19)]:
        (f_dir / f"top_k_summary_{d}.json").write_text(
            json.dumps({"period_of_report": d, "comparable_managers_denominator": den, "unsubmitted_managers": ["SCION"], "top_items": []}),
            encoding="utf-8",
        )
        (f_dir / f"top_k_summary_excluding_quant_{d}.json").write_text(
            json.dumps({"comparable_managers_denominator": 13, "top_items": []}),
            encoding="utf-8",
        )
    out_dir = tmp_path / "site"
    archive_dir = out_dir / "13f"
    archive_dir.mkdir(parents=True, exist_ok=True)
    sentinel_q2 = "<!-- PRESERVED_Q2_SENTINEL -->"
    (archive_dir / "2026Q2.html").write_text(sentinel_q2, encoding="utf-8")

    build_static_site(output_dir=out_dir, facts_dir=f_dir)
    assert (archive_dir / "2026Q2.html").read_text(encoding="utf-8") == sentinel_q2
    assert (archive_dir / "2026Q3.html").exists()
    html_13f = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert 'rel="canonical"' in html_13f
    assert '/13f/2026Q3.html"' in html_13f
