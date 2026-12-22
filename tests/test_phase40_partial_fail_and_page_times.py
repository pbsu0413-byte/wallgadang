import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.build_static_site import _format_kst_display, build_static_site
from src.fast_filings import FastFilingAlert, Form4Transaction, ReportingOwnerInfo
from src.ops_runner import MANIFEST_ALLOWED_FIELDS, run_ops_pipeline
from src.run_e2e_azure import determine_exit_code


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


def test_01_partial_429_preserves_failed_institution_and_updates_succeeded(tmp_path, monkeypatch):
    """21개 기관 중 일부가 429로 실패하고 나머지가 성공하면 실패 기관 이전 카드는 유지되고 성공 기관은 갱신된다."""
    import src.run_fast_alerts as rfa

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    inst_list = [{"name": f"INST_{i:02d}", "ciks": [{"cik": f"00000000{i:02d}"}]} for i in range(1, 22)]
    (cfg_dir / "institutions.yaml").write_text(
        json.dumps({"institutions": inst_list}), encoding="utf-8"
    )

    out_dir = tmp_path / "data" / "processed" / "fast_alerts"
    out_dir.mkdir(parents=True)
    prev_entry_failed = {
        "section": "listed_breaking",
        "hidden_by_config": False,
        "dialogue_origin": "code_template",
        "alert": asdict(_make_sample_alert("INST_03", "0000000003", "0003-26-000001", "OLD CORP", "OLD")),
        "card": {"title": "KEEP INST_03"},
        "is_valid": True,
        "validation_failures": [],
        "markdown": "### KEEP INST_03",
    }
    prev_entry_ok = {
        "section": "listed_breaking",
        "hidden_by_config": False,
        "dialogue_origin": "code_template",
        "alert": asdict(_make_sample_alert("INST_01", "0000000001", "0001-26-000001", "STALE CORP", "STL")),
        "card": {"title": "REPLACE INST_01"},
        "is_valid": True,
        "validation_failures": [],
        "markdown": "### REPLACE INST_01",
    }
    (out_dir / "latest_fast_alerts.json").write_text(
        json.dumps([prev_entry_failed, prev_entry_ok], ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(rfa, "PROJECT_ROOT", tmp_path)

    new_alert_ok = _make_sample_alert("INST_01", "0000000001", "0001-26-000099", "NEW CORP", "NEW")

    def fake_fetch(self, name, ciks, since_date="2026-10-01", raise_on_error=False):
        if name in ("INST_03", "INST_17"):
            raise RuntimeError("HTTP 429 Too Many Requests")
        if name == "INST_01":
            return [new_alert_ok]
        return []

    with patch.object(rfa.FastFilingsParser, "fetch_recent_fast_alerts", fake_fetch):
        res = rfa.run_fast_alerts(since_date="2026-10-01")

    assert res["all_succeeded"] is False
    assert res["total_institutions"] == 21
    assert res["succeeded_count"] == 19
    failed_names = [f["name"] for f in res["failed_institutions"]]
    assert failed_names == ["INST_03", "INST_17"]
    assert res["preserved_count"] == 1

    saved = json.loads((out_dir / "latest_fast_alerts.json").read_text(encoding="utf-8"))
    accs = {e["alert"]["accession_number"] for e in saved}
    assert "0003-26-000001" in accs  # 실패 기관 INST_03 이전 카드 유지
    assert "0001-26-000099" in accs  # 성공 기관 INST_01 신규 카드로 갱신
    assert "0001-26-000001" not in accs  # 성공 기관 이전 카드는 교체됨


def test_02_partial_sec_failure_keeps_data_collected_at_logs_error_and_not_in_manifest(tmp_path, monkeypatch):
    """부분 실패 시 data_collected_at 미갱신, 운영자 ERROR 로그에 실패 기관명 기록, manifest에는 미노출, 게시는 계속."""
    import src.run_e2e_azure as e2e
    import src.run_fast_alerts as rfa

    alerts_dir = tmp_path / "data" / "processed" / "fast_alerts"
    alerts_dir.mkdir(parents=True)
    alerts_path = alerts_dir / "latest_fast_alerts.json"
    alerts_path.write_text(
        json.dumps(
            [
                {
                    "alert": {
                        "accession_number": "0003-26-000001",
                        "source_accession": "0003-26-000001",
                        "collected_at": "2026-11-24 00:00:00 UTC",
                        "is_fixture": False,
                    },
                    "card": {"title": "KEEP"},
                }
            ]
        ),
        encoding="utf-8",
    )
    facts_dir = tmp_path / "data" / "processed" / "facts"
    facts_dir.mkdir(parents=True)
    (facts_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps({"period_of_report": "2026-09-30", "collected_at_kst": "2026-11-24 09:52:26 KST", "top_items": []}),
        encoding="utf-8",
    )
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "site_config.yaml").write_text(
        "ops:\n  prompt_version: v1\n  exit_nonzero_on_sec_failure: true\n", encoding="utf-8"
    )

    monkeypatch.setattr(e2e, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(e2e, "SITE_CONFIG_PATH", cfg_dir / "site_config.yaml")

    old_ts = (datetime.now(timezone.utc) - timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S UTC")
    out_site = tmp_path / "site"
    blob = MagicMock()
    blob.get_blob.side_effect = lambda cont, name: (
        json.dumps({"data_collected_at": old_ts}).encode("utf-8")
        if cont == "$web" and name == "manifest.json"
        else None
    )
    blob.list_blobs.return_value = []

    def real_ops_with_tmp_paths(**kwargs):
        return run_ops_pipeline(
            site_dir=out_site,
            backup_dir=tmp_path / "bak",
            lock_file=tmp_path / "lock",
            manifest_file=out_site / "manifest.json",
            alert_log_file=tmp_path / "data" / "ops" / "operator_alerts.jsonl",
            blob_client=blob,
            sec_collection_succeeded=kwargs.get("sec_collection_succeeded", True),
        )

    with (
        patch.object(e2e, "load_secrets_from_keyvault_or_env", return_value={"used_keyvault": False, "keys_present": []}),
        patch.object(
            rfa,
            "run_fast_alerts",
            return_value={
                "total_alerts": 1,
                "failed_institutions": [{"name": "BERKSHIRE HATHAWAY INC", "ciks": ["0001067983"], "error": "429"}],
                "all_succeeded": False,
            },
        ),
        patch.object(e2e, "get_pipeline_hash_inputs", return_value=[]),
        patch.object(e2e, "compute_inputs_hash", return_value="h1"),
        patch.object(e2e, "should_reuse_llm_by_input_hash", return_value=False),
        patch.object(e2e, "run_ops_pipeline", side_effect=real_ops_with_tmp_paths),
    ):
        report = e2e.run_e2e()

    assert report["steps"]["sec_collection"]["status"] == "partial_failure_reused_previous"
    assert report["steps"]["sec_collection"]["failed_institutions"] == ["BERKSHIRE HATHAWAY INC"]
    assert report["steps"]["publish"]["status"] == "published"

    # 운영자 알림 로그에 ERROR + 실패 기관명 기록
    alert_log = (tmp_path / "data" / "ops" / "operator_alerts.jsonl").read_text(encoding="utf-8")
    assert '"level": "ERROR"' in alert_log
    assert "BERKSHIRE HATHAWAY INC" in alert_log

    # manifest.json: data_collected_at 미갱신 + 실패 기관명 미노출 + 허용 필드만 존재
    manifest = json.loads((out_site / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["data_collected_at"] == old_ts
    assert set(manifest.keys()) <= MANIFEST_ALLOWED_FIELDS
    assert "BERKSHIRE HATHAWAY INC" not in json.dumps(manifest, ensure_ascii=False)

    # 종료코드 2 반환 (게시 후)
    assert determine_exit_code(report, {"exit_nonzero_on_sec_failure": True}) == 2
    assert determine_exit_code(report, {"exit_nonzero_on_sec_failure": False}) == 0


def test_03_page_specific_kst_timestamps_and_13f_excludes_form4_time(tmp_path):
    """페이지별 KST 시각 분리(합성 facts 픽스처): form4는 Form 4만, 13f/분기 페이지는 13F만(Form 4 미표시), 홈은 둘 다 표시."""
    f_dir = tmp_path / "facts"
    f_dir.mkdir()
    synth_q3_kst = "2026-11-24 09:52:26 KST"
    for p_date, c_kst in [("2026-06-30", None), ("2026-09-30", synth_q3_kst)]:
        payload = {
            "period_of_report": p_date,
            "comparable_managers_denominator": 20,
            "submitted_hr_count": 20,
            "nt_only_count": 0,
            "data_error_count": 0,
            "unsubmitted_count": 1,
            "unsubmitted_managers": ["SCION ASSET MANAGEMENT, LLC"],
            "top_items": [],
        }
        if c_kst:
            payload["collected_at_kst"] = c_kst
        (f_dir / f"top_k_summary_{p_date}.json").write_text(json.dumps(payload), encoding="utf-8")
        (f_dir / f"top_k_summary_excluding_quant_{p_date}.json").write_text(
            json.dumps({**payload, "comparable_managers_denominator": 14}), encoding="utf-8"
        )

    out_site = tmp_path / "site"
    form4_utc = "2026-11-19 00:30:00 UTC"
    form4_kst = _format_kst_display(form4_utc)
    assert form4_kst == "2026-11-19 09:30:00 KST"

    build_static_site(output_dir=out_site, facts_dir=f_dir, last_updated=form4_utc)

    index_html = (out_site / "index.html").read_text(encoding="utf-8")
    form4_html = (out_site / "form4.html").read_text(encoding="utf-8")
    f13_html = (out_site / "13f.html").read_text(encoding="utf-8")
    f13_q3_html = (out_site / "13f" / "2026Q3.html").read_text(encoding="utf-8")
    f13_q2_html = (out_site / "13f" / "2026Q2.html").read_text(encoding="utf-8")

    # 홈(index.html): Form 4 + 13F KST 둘 다 표시
    assert "Form 4 마지막 수집 시각" in index_html
    assert form4_kst in index_html
    assert "13F 수집 기준 시각" in index_html
    assert synth_q3_kst in index_html

    # Form 4 페이지: Form 4 KST만 표시
    assert "Form 4 마지막 수집 시각" in form4_html
    assert form4_kst in form4_html
    assert "13F 수집 기준 시각" not in form4_html

    # 13F 페이지(최신 + 아카이브): 13F 기준 시각만 표시, Form 4 시각 절대 미표시
    for html_text in (f13_html, f13_q3_html, f13_q2_html):
        assert "13F 수집 기준 시각" in html_text
        assert "Form 4 마지막 수집 시각" not in html_text
        assert form4_kst not in html_text
        assert form4_utc not in html_text

    assert synth_q3_kst in f13_html
    assert synth_q3_kst in f13_q3_html
    assert "수집 시각 미기록" in f13_q2_html


def test_04_exit_code_zero_on_full_success_and_two_on_sec_failure():
    """SEC 수집 전부 성공 시 0, 전체/부분 실패 시 설정에 따라 2 또는 0 반환."""
    ok_report = {"steps": {"sec_collection": {"status": "ok"}, "publish": {"status": "published"}}}
    fail_report = {"steps": {"sec_collection": {"status": "failed_reused_previous"}, "publish": {"status": "published"}}}
    partial_report = {
        "steps": {"sec_collection": {"status": "partial_failure_reused_previous"}, "publish": {"status": "published"}}
    }

    assert determine_exit_code(ok_report, {"exit_nonzero_on_sec_failure": True}) == 0
    assert determine_exit_code(fail_report, {"exit_nonzero_on_sec_failure": True}) == 2
    assert determine_exit_code(partial_report, {"exit_nonzero_on_sec_failure": True}) == 2
    assert determine_exit_code(fail_report, {"exit_nonzero_on_sec_failure": False}) == 0
    assert determine_exit_code(partial_report, {"exit_nonzero_on_sec_failure": False}) == 0
