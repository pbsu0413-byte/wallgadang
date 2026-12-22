import json
from unittest.mock import patch

from src.build_static_site import _render_13f_stock_card, build_static_site
from src.changes import HoldingChangeRecord
from src.holdings import HoldingsManager
from src.pool_aggregation import aggregate_pool_changes, build_top_k_summary_json
from src.sec_downloader import SecEdgarDownloader


_VALID_INFO_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">'
    '<infoTable><nameOfIssuer>TEST CORP</nameOfIssuer><titleOfClass>COM</titleOfClass>'
    '<cusip>000000100</cusip><value>1000</value>'
    '<shrsOrPrnAmt><sshPrnamt>100</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>'
    '<investmentDiscretion>SOLE</investmentDiscretion><votingAuthority><Sole>100</Sole><Shared>0</Shared><None>0</None></votingAuthority>'
    '</infoTable></informationTable>'
)

_VALID_PRIMARY_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenf/primary">'
    '<formData><summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>1000</tableValueTotal></summaryPage></formData>'
    '</edgarSubmission>'
)


def test_01_incremental_reuses_existing_cache_and_downloads_only_new_accession(tmp_path):
    """기존 캐시는 재사용하고 새 접수번호만 다운로드한다."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path))
    cik = "0001234567"
    acc_old = "0001234567-26-000001"
    acc_new = "0001234567-26-000002"

    (tmp_path / f"{cik}_{acc_old}_infotable_{dl.cache_version}.xml").write_text(_VALID_INFO_XML, encoding="utf-8")

    calls = []

    def fake_get(url):
        calls.append(url)
        if url.endswith("-index.html"):
            return ""
        if url.endswith("index.json"):
            return json.dumps({"directory": {"item": [{"name": "infotable.xml"}]}})
        return _VALID_INFO_XML

    with patch.object(dl, "get_with_retry", side_effect=fake_get):
        res_old = dl.get_13f_infotable_xml(cik, acc_old)
        assert res_old == _VALID_INFO_XML
        assert calls == []  # 기존 캐시 재사용으로 HTTP 요청 없음

        res_new = dl.get_13f_infotable_xml(cik, acc_new)
        assert res_new == _VALID_INFO_XML
        assert len(calls) == 3  # 새 접수번호만 index.html + index.json + infotable.xml 다운로드
        assert (tmp_path / f"{cik}_{acc_new}_infotable_{dl.cache_version}.xml").exists()


def test_02_amendment_updates_only_amended_manager_snapshot(tmp_path):
    """정정본(13F-HR/A)이 들어오면 해당 기관 스냅샷만 갱신되고 기존 기관 캐시는 유지된다."""
    hm = HoldingsManager(cache_dir=str(tmp_path))
    dl = hm.downloader

    cik_a = "0001111111"
    cik_b = "0002222222"
    acc_a_hr = "0001111111-26-000001"
    acc_a_amend = "0001111111-26-000002"
    acc_b_hr = "0002222222-26-000001"

    # 기관 A 원 제출본 + 기관 B 제출본은 이미 캐시에 존재
    (tmp_path / f"{cik_a}_{acc_a_hr}_infotable_{dl.cache_version}.xml").write_text(_VALID_INFO_XML, encoding="utf-8")
    (tmp_path / f"{cik_a}_{acc_a_hr}_primary_doc_{dl.cache_version}.xml").write_text(_VALID_PRIMARY_XML, encoding="utf-8")
    (tmp_path / f"{cik_b}_{acc_b_hr}_infotable_{dl.cache_version}.xml").write_text(_VALID_INFO_XML, encoding="utf-8")
    (tmp_path / f"{cik_b}_{acc_b_hr}_primary_doc_{dl.cache_version}.xml").write_text(_VALID_PRIMARY_XML, encoding="utf-8")

    amended_info = _VALID_INFO_XML.replace("TEST CORP", "AMENDED CORP").replace("<sshPrnamt>100</sshPrnamt>", "<sshPrnamt>250</sshPrnamt>")
    calls = []

    def fake_get(url):
        calls.append(url)
        if url.endswith("-index.html"):
            return ""
        if url.endswith("index.json"):
            return json.dumps({"directory": {"item": [{"name": "infotable.xml"}]}})
        if url.endswith("primary_doc.xml"):
            return _VALID_PRIMARY_XML
        return amended_info

    with patch.object(dl, "get_with_retry", side_effect=fake_get):
        hs_b, _ = hm.build_snapshot_for_manager_period(
            "INST B", [cik_b], "2026-09-30",
            [{"cik": cik_b, "form_type": "13F-HR", "filing_date": "2026-11-14", "acceptance_datetime": "2026-11-14T16:00:00Z", "accession_number": acc_b_hr, "period_of_report": "2026-09-30"}],
        )
        assert calls == []
        assert hs_b[0].name_of_issuer == "TEST CORP"

        hs_a, _ = hm.build_snapshot_for_manager_period(
            "INST A", [cik_a], "2026-09-30",
            [
                {"cik": cik_a, "form_type": "13F-HR", "filing_date": "2026-11-14", "acceptance_datetime": "2026-11-14T16:00:00Z", "accession_number": acc_a_hr, "period_of_report": "2026-09-30"},
                {"cik": cik_a, "form_type": "13F-HR/A", "filing_date": "2026-11-18", "acceptance_datetime": "2026-11-18T12:00:00Z", "accession_number": acc_a_amend, "period_of_report": "2026-09-30"},
            ],
        )
        assert len(calls) > 0
        assert all(acc_a_amend.replace("-", "") in u for u in calls)
        assert hs_a[0].name_of_issuer == "AMENDED CORP"
        assert hs_a[0].shares == 250.0


def test_03_mismatched_cache_version_triggers_redownload(tmp_path):
    """캐시 버전 키(v2_v2)가 맞지 않으면 구버전 캐시를 무시하고 재다운로드한다."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path))
    cik = "0009999999"
    acc = "0009999999-26-000001"
    (tmp_path / f"{cik}_{acc}_infotable_v1.xml").write_text(_VALID_INFO_XML, encoding="utf-8")

    calls = []

    def fake_get(url):
        calls.append(url)
        if url.endswith("-index.html"):
            return ""
        if url.endswith("index.json"):
            return json.dumps({"directory": {"item": [{"name": "infotable.xml"}]}})
        return _VALID_INFO_XML

    with patch.object(dl, "get_with_retry", side_effect=fake_get):
        res = dl.get_13f_infotable_xml(cik, acc)
        assert res == _VALID_INFO_XML
        assert len(calls) == 3
        assert (tmp_path / f"{cik}_{acc}_infotable_{dl.cache_version}.xml").exists()


def test_04_card_shows_title_of_class_cusip_and_missing_sec_list_fact(tmp_path):
    """카드·변경 의심 섹션에 titleOfClass와 CUSIP이 함께 표시되고, 13(f) 목록 미확인 사실이 렌더링된다."""
    item = {
        "cusip": "02079K602",
        "name_of_issuer": "ALPHABET INC",
        "title_of_class": "DEP SHS RP1/20 B",
        "net_change_score": 6,
        "current_holders_count": "19곳 중 6곳 보유",
        "net_flow_description": "desc",
        "institutions_new": ["A", "B"],
        "in_sec_13f_list": False,
    }
    card_html = _render_13f_stock_card(item, 19)
    assert "ALPHABET INC" in card_html
    assert "DEP SHS RP1/20 B" in card_html
    assert "02079K602" in card_html
    assert "SEC 13(f) 목록에서 확인되지 않음" in card_html


def test_05_unified_tie_rank_format_even_when_all_tied_shown():
    """T == M인 경우에도 '순변화 +N (공동 k위, 총 T개 중 M개 표시)' 형식으로 통일된다."""
    recs = [
        HoldingChangeRecord("A", "C1", "ALPHA", "INCREASED", 100, 200, 100, 100.0, 0.0, 0.0, 0.0, 0.0, 0.0, title_of_class="COM"),
        HoldingChangeRecord("A", "C2", "BETA", "INCREASED", 100, 200, 100, 100.0, 0.0, 0.0, 0.0, 0.0, 0.0, title_of_class="COM"),
    ]
    facts = aggregate_pool_changes(recs, total_comparable_managers=19)
    summary = build_top_k_summary_json(facts, comparable_managers_count=19)
    assert summary["top_items"][0]["rank_label"] == "순변화 +1 (공동 1위, 총 2개 중 2개 표시)"
    assert summary["top_items"][1]["rank_label"] == "순변화 +1 (공동 1위, 총 2개 중 2개 표시)"


def test_06_korean_issuer_mapping_uses_cusip_key_not_name():
    """13F 한국어 매핑은 CUSIP 키만 사용하며, 미매핑 예탁증서(02079K602)는 영문 원문으로 표시된다."""
    from src.build_static_site import _display_issuer

    assert "알파벳 (구글, Class A)" in _display_issuer("ALPHABET INC", cusip="02079K305")
    dep_disp = _display_issuer("ALPHABET INC", cusip="02079K602")
    assert "알파벳" not in dep_disp
    assert dep_disp == "ALPHABET INC"
