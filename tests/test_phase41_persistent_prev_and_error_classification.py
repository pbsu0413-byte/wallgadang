import json
import logging
import xml.etree.ElementTree as ET
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.build_static_site import build_static_site
from src.fast_filings import (
    FastFilingAlert,
    FastFilingsParser,
    Form4Transaction,
    ReportingOwnerInfo,
    classify_sec_error,
)
from src.run_e2e_azure import determine_exit_code
from src.run_fast_alerts import (
    PERSISTENT_ALERTS_BLOB,
    PERSISTENT_ALERTS_CONTAINER,
    load_previous_alerts,
    run_fast_alerts,
)
from src.sec_downloader import SecFileNotFoundError, SecTransientFetchError


def _make_sample_alert(inst_name: str, cik: str, acc: str, issuer: str, ticker: str) -> FastFilingAlert:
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


def _wrap_entry(alert, title):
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


def test_01_azure_partial_failure_preserves_persistent_state_not_bundle_snapshot(tmp_path, monkeypatch):
    """번들 스냅샷과 직전 실행 결과(ops-state)가 다를 때 부분 실패 후 직전 실행 결과 카드가 유지되고 원자적으로 저장된다."""
    import src.run_fast_alerts as rfa

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "institutions.yaml").write_text(
        json.dumps({
            "institutions": [
                {"name": "INST_01", "ciks": [{"cik": "0000000001"}]},
                {"name": "INST_02", "ciks": [{"cik": "0000000002"}]},
            ]
        }),
        encoding="utf-8",
    )

    out_dir = tmp_path / "data" / "processed" / "fast_alerts"
    out_dir.mkdir(parents=True)
    bundle_card = _wrap_entry(
        _make_sample_alert("INST_02", "0000000002", "0002-26-BUNDLE01", "BUNDLE CORP", "BND"),
        "BUNDLE SNAPSHOT",
    )
    (out_dir / "latest_fast_alerts.json").write_text(
        json.dumps([bundle_card], ensure_ascii=False), encoding="utf-8"
    )

    prev_run_card = _wrap_entry(
        _make_sample_alert("INST_02", "0000000002", "0002-26-PREVRUN2", "PREV RUN CORP", "PRV"),
        "PREVIOUS RUN CARD",
    )
    blob = InMemoryBlobClient(
        initial={
            (PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB): json.dumps(
                [prev_run_card], ensure_ascii=False
            ).encode("utf-8")
        }
    )

    monkeypatch.setattr(rfa, "PROJECT_ROOT", tmp_path)
    new_alert_ok = _make_sample_alert("INST_01", "0000000001", "0001-26-NEWRUN03", "NEW CORP", "NEW")

    def fake_fetch(self, name, ciks, since_date="2026-10-01", raise_on_error=False, skipped_out=None):
        if name == "INST_02":
            raise SecTransientFetchError("Failed to fetch ... after 5 attempts (last_error=HTTP 429).")
        return [new_alert_ok]

    with patch.object(rfa.FastFilingsParser, "fetch_recent_fast_alerts", fake_fetch):
        res = run_fast_alerts(since_date="2026-10-01", blob_client=blob)

    assert res["prev_cards_source"] == "ops-state/state/latest_fast_alerts.json"
    assert res["all_succeeded"] is False
    assert [f["name"] for f in res["failed_institutions"]] == ["INST_02"]

    saved_blob = json.loads(
        blob.store[(PERSISTENT_ALERTS_CONTAINER, PERSISTENT_ALERTS_BLOB)].decode("utf-8")
    )
    accs = {e["alert"]["accession_number"] for e in saved_blob}
    assert "0002-26-PREVRUN2" in accs  # 직전 실행 결과 유지
    assert "0001-26-NEWRUN03" in accs  # 성공 기관 신규 카드 반영
    assert "0002-26-BUNDLE01" not in accs  # 번들 스냅샷으로 되돌아가지 않음

    # 원자적 저장 확인: 임시 blob 쓰기 -> 최종 blob 쓰기 -> 임시 blob 삭제
    put_paths = [
        p for op, c, p in blob.ops
        if op == "put" and c == PERSISTENT_ALERTS_CONTAINER and p.startswith(PERSISTENT_ALERTS_BLOB)
    ]
    del_paths = [
        p for op, c, p in blob.ops
        if op == "delete" and c == PERSISTENT_ALERTS_CONTAINER and p.startswith(PERSISTENT_ALERTS_BLOB)
    ]
    assert len(put_paths) == 2
    assert put_paths[0].startswith(f"{PERSISTENT_ALERTS_BLOB}.tmp.")
    assert put_paths[1] == PERSISTENT_ALERTS_BLOB
    assert del_paths == [put_paths[0]]


def test_02_azure_persistent_read_failure_falls_back_to_bundle_snapshot_with_warn(tmp_path, caplog):
    """Azure 영속 저장소 읽기 실패 시 WARN을 남기고 번들 스냅샷으로 대체한다."""
    snap = tmp_path / "latest_fast_alerts.json"
    snap.write_text(json.dumps([{"alert": {"accession_number": "SNAP-1"}}]), encoding="utf-8")

    blob = MagicMock()
    blob.get_blob.side_effect = RuntimeError("Storage timeout")

    with caplog.at_level(logging.WARNING):
        entries, source = load_previous_alerts(snap, blob_client=blob)

    assert source == "bundle_snapshot_fallback"
    assert len(entries) == 1
    assert entries[0]["alert"]["accession_number"] == "SNAP-1"
    assert any("falling back to bundle snapshot" in rec.message for rec in caplog.records)


def test_03_error_classification_404_and_parse_error_exit_0_vs_429_exit_2(tmp_path, monkeypatch):
    """404와 XML 파싱 오류는 skipped(종료 코드 0), 429/5xx/타임아웃/연결 오류 재시도 소진만 실패(종료 코드 2)로 분류한다."""
    import src.run_fast_alerts as rfa

    # 분류기 단위 검증
    resp_404 = MagicMock(status_code=404)
    resp_429 = MagicMock(status_code=429)
    resp_503 = MagicMock(status_code=503)
    assert classify_sec_error(SecFileNotFoundError("HTTP 404")) == "skip_404"
    assert classify_sec_error(requests.exceptions.HTTPError(response=resp_404)) == "skip_404"
    assert classify_sec_error(ET.ParseError("not well-formed")) == "skip_parse_error"
    assert classify_sec_error(json.JSONDecodeError("bad", "", 0)) == "skip_parse_error"
    assert classify_sec_error(SecTransientFetchError("HTTP 429 exhausted")) == "transient_failure"
    assert classify_sec_error(requests.exceptions.HTTPError(response=resp_429)) == "transient_failure"
    assert classify_sec_error(requests.exceptions.HTTPError(response=resp_503)) == "transient_failure"
    assert classify_sec_error(requests.exceptions.Timeout("read timed out")) == "transient_failure"
    assert classify_sec_error(requests.exceptions.ConnectionError("reset")) == "transient_failure"

    # 통합 검증 (A): 404 + 깨진 XML -> skipped 기록, failed_institutions 0건 -> 종료 코드 0
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "institutions.yaml").write_text(
        json.dumps({"institutions": [{"name": "INST_A", "ciks": [{"cik": "0000000001"}]}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(rfa, "PROJECT_ROOT", tmp_path)

    sub_payload = {
        "filings": {
            "recent": {
                "form": ["4", "4"],
                "filingDate": ["2026-11-18", "2026-11-18"],
                "accessionNumber": ["0001-26-000404", "0001-26-000BAD"],
                "acceptanceDateTime": ["2026-11-18T10:00:00Z", "2026-11-18T11:00:00Z"],
            }
        }
    }

    def fake_get_with_retry(self, url, max_retries=5):
        if "000126000404" in url:
            raise SecFileNotFoundError(f"HTTP 404: {url}")
        if url.endswith("index.json"):
            return json.dumps({"directory": {"item": [{"name": "form4.xml"}]}})
        return "<broken-xml"

    with (
        patch.object(rfa.FastFilingsParser, "__init__", lambda self: setattr(self, "downloader", MagicMock()) or setattr(self, "code_map", {})),
    ):
        pass

    parser_inst = FastFilingsParser()
    parser_inst.downloader.get_company_submissions = MagicMock(return_value=sub_payload)
    parser_inst.downloader.get_with_retry = lambda url, max_retries=5: fake_get_with_retry(parser_inst.downloader, url, max_retries)

    with patch.object(rfa, "FastFilingsParser", return_value=parser_inst):
        res_ok = run_fast_alerts(since_date="2026-10-01")

    assert res_ok["all_succeeded"] is True
    assert res_ok["failed_institutions"] == []
    reasons = {s["reason"] for s in res_ok["skipped_filings"]}
    assert "not_found" in reasons
    assert "parse_error" in reasons
    report_404 = {"steps": {"sec_collection": {"status": "ok"}, "publish": {"status": "published"}}}
    assert determine_exit_code(report_404, {"exit_nonzero_on_sec_failure": True}) == 0

    # 통합 검증 (B): 429 재시도 소진 -> failed_institutions 기록 -> 종료 코드 2
    parser_429 = FastFilingsParser()
    parser_429.downloader.get_company_submissions = MagicMock(
        side_effect=SecTransientFetchError("Failed to fetch after 5 attempts (last_error=HTTP 429).")
    )
    with patch.object(rfa, "FastFilingsParser", return_value=parser_429):
        res_429 = run_fast_alerts(since_date="2026-10-01")

    assert res_429["all_succeeded"] is False
    assert [f["name"] for f in res_429["failed_institutions"]] == ["INST_A"]
    report_429 = {
        "steps": {"sec_collection": {"status": "partial_failure_reused_previous"}, "publish": {"status": "published"}}
    }
    assert determine_exit_code(report_429, {"exit_nonzero_on_sec_failure": True}) == 2


def test_04_13f_pages_timestamp_source_and_missing_field_fallback(tmp_path):
    """합성 픽스처 검증: collected_at_kst가 있으면 그대로 표시하고, 없는 기간 파일은 '수집 시각 미기록'을 표시한다."""
    f_dir = tmp_path / "facts_synth"
    f_dir.mkdir()
    q3_kst = "2026-11-24 09:52:26 KST"
    q3_payload = {
        "period_of_report": "2026-09-30",
        "collected_at_kst": q3_kst,
        "comparable_managers_denominator": 20,
        "submitted_hr_count": 20,
        "nt_only_count": 0,
        "data_error_count": 0,
        "unsubmitted_count": 1,
        "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
        "top_items": [],
    }
    q2_payload = {
        "period_of_report": "2026-06-30",
        "comparable_managers_denominator": 20,
        "submitted_hr_count": 20,
        "nt_only_count": 0,
        "data_error_count": 0,
        "unsubmitted_count": 1,
        "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
        "amendment_notes": ["PERSHING SQUARE CAPITAL MANAGEMENT, L.P.: 정정본(신규 보유 추가형, 2026-11-16 제출) 반영"],
        "top_items": [],
    }
    (f_dir / "top_k_summary_2026-09-30.json").write_text(json.dumps(q3_payload, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-09-30.json").write_text(
        json.dumps({**q3_payload, "comparable_managers_denominator": 14}, ensure_ascii=False), encoding="utf-8"
    )
    (f_dir / "top_k_summary_2026-06-30.json").write_text(json.dumps(q2_payload, ensure_ascii=False), encoding="utf-8")
    (f_dir / "top_k_summary_excluding_quant_2026-06-30.json").write_text(
        json.dumps({**q2_payload, "comparable_managers_denominator": 14}, ensure_ascii=False), encoding="utf-8"
    )

    out_site = tmp_path / "site"
    build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated="2026-11-19 00:30:00 UTC")

    f13_html = (out_site / "13f.html").read_text(encoding="utf-8")
    f13_q3_html = (out_site / "13f" / "2026Q3.html").read_text(encoding="utf-8")
    f13_q2_html = (out_site / "13f" / "2026Q2.html").read_text(encoding="utf-8")

    assert f"<span>13F 수집 기준 시각 <strong>{q3_kst}</strong></span>" in f13_html
    assert f"<span>13F 수집 기준 시각 <strong>{q3_kst}</strong></span>" in f13_q3_html
    assert "<span>13F 수집 기준 시각 <strong>수집 시각 미기록</strong></span>" in f13_q2_html
    assert "정정본(신규 보유 추가형, 2026-11-16 제출) 반영" in f13_q2_html
