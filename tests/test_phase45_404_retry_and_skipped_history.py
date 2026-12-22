import json
import logging
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest

from src.fast_filings import (
    FastFilingAlert,
    FastFilingsParser,
    Form4Transaction,
    ReportingOwnerInfo,
)
from src.run_e2e_azure import determine_exit_code
from src.run_fast_alerts import (
    PERSISTENT_ALERTS_BLOB,
    PERSISTENT_ALERTS_CONTAINER,
    PERSISTENT_SKIPPED_BLOB,
    run_fast_alerts,
)
from src.sec_downloader import SecEdgarDownloader, SecFileNotFoundError


class InMemoryBlobClient:
    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.ops = []

    def get_blob(self, container, blob_path):
        self.ops.append(("get", container, blob_path))
        return self.store.get((container, blob_path))

    def put_blob(self, container, blob_path, data, content_type="application/octet-stream"):
        self.ops.append(("put", container, blob_path))
        self.store[(container, blob_path)] = data

    def delete_blob(self, container, blob_path):
        self.ops.append(("delete", container, blob_path))
        return self.store.pop((container, blob_path), None) is not None


def _make_alert(inst_name: str, cik: str, acc: str, issuer: str = "CORP A", ticker: str = "CRA") -> FastFilingAlert:
    tx = Form4Transaction(
        table_type="Table I (일반 보유)",
        is_derivative=False,
        transaction_date="2026-11-17",
        transaction_code="P",
        transaction_code_label="장내 매수 (코드 P)",
        action_type="A",
        security_title="Common Stock",
        shares=1000.0,
        price_per_share=50.0,
        shares_after_transaction=10000.0,
        direct_or_indirect="D",
        nature_of_ownership="",
        footnote_ids=[],
        business_lag_days=1,
        is_delayed_row=False,
    )
    return FastFilingAlert(
        alert_type="FORM_4",
        document_type="4",
        is_amendment=False,
        institution_name=inst_name,
        institution_cik=cik,
        tracked_role_category="(a) 보고자",
        issuer_cik="0000000001",
        issuer_name=issuer,
        issuer_ticker=ticker,
        is_unlisted_no_ticker=False,
        security_titles=["Common Stock"],
        reporting_owners=[inst_name],
        owner_details=[ReportingOwnerInfo(name=inst_name, cik=cik, relationships=["10% 주주"])],
        filing_date="2026-11-18",
        acceptance_datetime="2026-11-18T12:00:00.000Z",
        trade_date="2026-11-17",
        business_lag_days=1,
        deadline_status="기한 내",
        is_delayed_filing=False,
        calendar_lag_days=1,
        transaction_codes=["P"],
        code_summaries={
            "P": {
                "code": "P",
                "label": "장내 매수 (코드 P)",
                "total_shares": 1000.0,
                "weighted_avg_price": 50.0,
                "count": 1,
                "action_types": ["A"],
            }
        },
        accession_number=acc,
        source_url=f"https://www.sec.gov/Archives/edgar/data/1/{acc.replace('-', '')}",
        source_accession=acc,
        collected_at="2026-11-18 12:00:00 UTC",
        is_fixture=False,
        table1_transactions=[tx],
        table2_transactions=[],
        footnotes={},
    )


def _wrap_entry(alert, title="CARD"):
    return {
        "section": "listed_breaking",
        "hidden_by_config": False,
        "dialogue_origin": "code_template",
        "alert": asdict(alert),
        "card": {"title": title},
        "is_valid": True,
        "validation_failures": [],
        "markdown": f"### {title}",
    }


def _setup_tmp_project(tmp_path, monkeypatch, institutions):
    import src.run_fast_alerts as rfa

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    (cfg_dir / "institutions.yaml").write_text(
        json.dumps({"institutions": institutions}), encoding="utf-8"
    )
    (cfg_dir / "site_config.yaml").write_text(
        "ops:\n  skipped_consecutive_error_threshold: 3\n  exit_nonzero_on_sec_failure: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rfa, "PROJECT_ROOT", tmp_path)
    return rfa


def test_01_404_retry_succeeds_on_listed_filing_and_logs_safe_headers(tmp_path, caplog):
    """등재 서류의 404 후 200 -> 2회 제한 재시도(3s, 10s)로 수집 성공, 비밀 없는 404 헤더 로깅."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path), rate_limit_per_sec=1000.0)
    resp_404 = MagicMock(
        status_code=404,
        headers={"Date": "Tue, 24 Nov 2026 08:15:48 GMT", "Server": "AkamaiGHost", "Cache-Control": "no-cache", "Set-Cookie": "SECRET_COOKIE"},
    )
    resp_200 = MagicMock(status_code=200, text='{"ok": true}')
    sleep_calls = []

    with (
        patch("src.sec_downloader.requests.get", side_effect=[resp_404, resp_200]),
        patch("src.sec_downloader.time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        caplog.at_level(logging.WARNING),
    ):
        txt = dl.get_with_retry("https://www.sec.gov/test/index.json", retry_404_delays=(3.0, 10.0))

    assert txt == '{"ok": true}'
    assert 3.0 in sleep_calls
    assert any("AkamaiGHost" in r.message for r in caplog.records)
    assert all("SECRET_COOKIE" not in r.message for r in caplog.records)


def test_02_unlisted_url_404_fails_immediately_without_retry(tmp_path):
    """제출 목록에 없는 URL(retry_404_delays=None)의 404는 재시도 없이 즉시 SecFileNotFoundError."""
    dl = SecEdgarDownloader(cache_dir=str(tmp_path), rate_limit_per_sec=1000.0)
    resp_404 = MagicMock(status_code=404, headers={"Server": "SEC"})
    mock_get = MagicMock(return_value=resp_404)

    with patch("src.sec_downloader.requests.get", mock_get), patch("src.sec_downloader.time.sleep"):
        with pytest.raises(SecFileNotFoundError):
            dl.get_with_retry("https://www.sec.gov/old/missing.xml")

    assert mock_get.call_count == 1  # 재시도 0회


def test_03_404_three_times_skips_preserves_prev_card_and_warns(tmp_path, monkeypatch, caplog):
    """404 3회(초기 + 2회 재시도) -> 건너뜀 + 이전 카드 유지 + WARN(종료 코드 0)."""
    rfa = _setup_tmp_project(tmp_path, monkeypatch, [{"name": "INST_A", "ciks": [{"cik": "0001040273"}]}])
    prev_card = _wrap_entry(_make_alert("INST_A", "0001040273", "0000899140-26-001214", "TP FUND", "NONE"), "KEEP TP")
    blob = InMemoryBlobClient(
        initial={
            (PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB): json.dumps([prev_card]).encode("utf-8")
        }
    )

    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["4"],
                    "filingDate": ["2026-11-05"],
                    "accessionNumber": ["0000899140-26-001214"],
                    "acceptanceDateTime": ["2026-11-05T23:23:35Z"],
                }
            }
        }
    )
    resp_404 = MagicMock(status_code=404, headers={"Date": "Tue, 24 Nov 2026 08:15:48 GMT", "Server": "SEC"})

    with (
        patch.object(rfa, "FastFilingsParser", return_value=parser),
        patch("src.sec_downloader.requests.get", return_value=resp_404) as mock_get,
        patch("src.sec_downloader.time.sleep"),
        caplog.at_level(logging.WARNING),
    ):
        res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)

    assert mock_get.call_count == 3  # 초기 1회 + 2회 재시도
    assert res["all_succeeded"] is True  # 1회차 건너뜀은 종료 코드 0
    assert len(res["skipped_filings"]) == 1
    assert res["skipped_filings"][0]["accession"] == "0000899140-26-001214"
    assert res["preserved_count"] == 1
    saved = json.loads(blob.store[(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB)].decode("utf-8"))
    assert [e["alert"]["accession_number"] for e in saved] == ["0000899140-26-001214"]
    assert any("Skipped 1 unique" in r.message for r in caplog.records)


def test_04_prev_card_removed_with_warn_when_accession_disappears_from_submissions(tmp_path, monkeypatch, caplog):
    """이전 카드의 접수번호가 현재 제출 목록(submissions)에서 사라지면 제거하고 WARN을 남긴다."""
    rfa = _setup_tmp_project(tmp_path, monkeypatch, [{"name": "INST_A", "ciks": [{"cik": "0001040273"}]}])
    old_card = _wrap_entry(_make_alert("INST_A", "0001040273", "0000899140-26-999999", "GONE CORP", "GON"), "GONE")
    blob = InMemoryBlobClient(
        initial={
            (PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB): json.dumps([old_card]).encode("utf-8")
        }
    )

    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={"filings": {"recent": {"form": [], "filingDate": [], "accessionNumber": [], "acceptanceDateTime": []}}}
    )
    with patch.object(rfa, "FastFilingsParser", return_value=parser), caplog.at_level(logging.WARNING):
        res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)

    assert res["removed_missing_from_submissions"] == ["0000899140-26-999999"]
    saved = json.loads(blob.store[(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB)].decode("utf-8"))
    assert saved == []
    assert any("no longer present in submissions; removed" in r.message for r in caplog.records)


def test_05_same_accession_3_consecutive_failures_triggers_exit_2_and_clears_on_success(tmp_path, monkeypatch):
    """같은 접수번호가 연속 3회 실패하면 persistent_skipped_errors -> 종료 코드 2, 이후 성공하면 이력에서 제거."""
    rfa = _setup_tmp_project(tmp_path, monkeypatch, [{"name": "INST_A", "ciks": [{"cik": "0001336528"}]}])
    blob = InMemoryBlobClient()

    def make_parser(fail_parse: bool):
        parser = FastFilingsParser()
        parser.downloader.get_company_submissions = MagicMock(
            return_value={
                "filings": {
                    "recent": {
                        "form": ["4"],
                        "filingDate": ["2026-11-05"],
                        "accessionNumber": ["0001140361-26-042135"],
                        "acceptanceDateTime": ["2026-11-05T22:08:32Z"],
                    }
                }
            }
        )
        parser.get_form4_xml_url = MagicMock(return_value="https://www.sec.gov/form4.xml")
        parser._downloader_get = MagicMock(return_value="<xml/>")
        if fail_parse:
            parser.parse_form4_xml = MagicMock(return_value=None)
        else:
            parser.parse_form4_xml = MagicMock(
                return_value=_make_alert("INST_A", "0001336528", "0001140361-26-042135")
            )
        return parser

    # 1회차, 2회차: WARN만, persistent_skipped_errors 없음
    for run_idx in (1, 2):
        with patch.object(rfa, "FastFilingsParser", return_value=make_parser(fail_parse=True)):
            res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)
        assert res["skipped_state"]["0001140361-26-042135"]["consecutive_failures"] == run_idx
        assert res["persistent_skipped_errors"] == []
        assert res["all_succeeded"] is True

    # 3회차: 연속 3회 -> persistent_skipped_errors 발생 -> 종료 코드 2
    with patch.object(rfa, "FastFilingsParser", return_value=make_parser(fail_parse=True)):
        res3 = run_fast_alerts(since_date="2026-10-01", blob_client=blob)
    assert res3["skipped_state"]["0001140361-26-042135"]["consecutive_failures"] == 3
    assert len(res3["persistent_skipped_errors"]) == 1
    assert res3["all_succeeded"] is False
    report_err = {"steps": {"sec_collection": {"status": "partial_failure_reused_previous"}}}
    assert determine_exit_code(report_err, {"exit_nonzero_on_sec_failure": True}) == 2

    # 4회차: 성공 -> skipped_filings.json 이력에서 자동 제거
    with patch.object(rfa, "FastFilingsParser", return_value=make_parser(fail_parse=False)):
        res4 = run_fast_alerts(since_date="2026-10-01", blob_client=blob)
    assert "0001140361-26-042135" not in res4["skipped_state"]
    saved_skip = json.loads(blob.store[(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_SKIPPED_BLOB)].decode("utf-8"))
    assert saved_skip == {}


def test_06_duplicate_accession_across_two_ciks_counts_as_one_skipped(tmp_path, monkeypatch):
    """두 CIK(Pershing 0001336528, 0002026053) 아래 같은 접수번호가 건너뛰어져도 고유 1건으로 센다."""
    rfa = _setup_tmp_project(
        tmp_path,
        monkeypatch,
        [{"name": "PERSHING", "ciks": [{"cik": "0001336528"}, {"cik": "0002026053"}]}],
    )
    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={
            "filings": {
                "recent": {
                    "form": ["4"],
                    "filingDate": ["2026-11-05"],
                    "accessionNumber": ["0001140361-26-042135"],
                    "acceptanceDateTime": ["2026-11-05T22:08:32Z"],
                }
            }
        }
    )
    parser.get_form4_xml_url = MagicMock(return_value="https://www.sec.gov/form4.xml")
    parser._downloader_get = MagicMock(return_value="<xml/>")
    parser.parse_form4_xml = MagicMock(return_value=None)

    with patch.object(rfa, "FastFilingsParser", return_value=parser):
        res = run_fast_alerts(since_date="2026-10-01")

    assert len(res["skipped_filings"]) == 1
    assert res["skipped_filings"][0]["accession"] == "0001140361-26-042135"


def test_07_single_fallback_warn_when_preloaded_prev_passed_from_e2e(tmp_path, monkeypatch, caplog):
    """run_e2e_azure -> run_fast_alerts 경로에서 영속 파일 부재 시 폴백 WARN이 정확히 1줄만 출력된다."""
    rfa = _setup_tmp_project(tmp_path, monkeypatch, [{"name": "INST_A", "ciks": [{"cik": "0001040273"}]}])
    alerts_dir = tmp_path / "data" / "processed" / "fast_alerts"
    alerts_dir.mkdir(parents=True, exist_ok=True)
    snap_path = alerts_dir / "latest_fast_alerts.json"
    snap_path.write_text("[]", encoding="utf-8")

    blob = InMemoryBlobClient()  # 영속 파일 없음
    parser = FastFilingsParser()
    parser.downloader.get_company_submissions = MagicMock(
        return_value={"filings": {"recent": {"form": [], "filingDate": [], "accessionNumber": [], "acceptanceDateTime": []}}}
    )

    with patch.object(rfa, "FastFilingsParser", return_value=parser), caplog.at_level(logging.WARNING):
        # run_e2e_azure처럼 1회 로드 후 preloaded_prev로 전달
        preloaded = rfa.load_previous_alerts(snap_path, blob_client=blob)
        res = run_fast_alerts(since_date="2026-10-01", blob_client=blob, preloaded_prev=preloaded)

    fallback_warns = [r for r in caplog.records if "falling back to bundle snapshot" in r.message]
    assert len(fallback_warns) == 1
    assert res["prev_cards_source"] == "bundle_snapshot_fallback"
