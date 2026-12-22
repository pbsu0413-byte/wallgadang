import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.build_static_site import build_static_site
from src.ops_runner import run_ops_pipeline


def test_01_sec_success_is_not_stale_and_records_data_collected_at(tmp_path):
    """SEC 수집 성공 시 data_collected_at이 이번 시각으로 기록되고 is_stale=False다(주말 54시간 공백 후 포함)."""
    out_site = tmp_path / "site"
    blob = MagicMock()
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=54)).strftime("%Y-%m-%d %H:%M:%S UTC")
    blob.get_blob.return_value = json.dumps({"data_collected_at": old_ts}).encode("utf-8")
    blob.list_blobs.return_value = []

    res = run_ops_pipeline(
        site_dir=out_site,
        backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock",
        manifest_file=out_site / "manifest.json",
        alert_log_file=tmp_path / "alerts.jsonl",
        blob_client=blob,
        sec_collection_succeeded=True,
    )
    assert res["manifest"]["validation_summary"]["is_stale"] is False
    assert res["manifest"]["data_collected_at"] != old_ts
    assert "Form 4 마지막 수집 시각" in (out_site / "index.html").read_text(encoding="utf-8")


def test_02_sec_failure_over_72h_is_stale_and_preserves_prev_data_collected_at(tmp_path):
    """SEC 수집이 72시간 초과 실패(75시간 전 data_collected_at)하면 is_stale=True이고 이전 data_collected_at을 유지한다."""
    out_site = tmp_path / "site"
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=75)).strftime("%Y-%m-%d %H:%M:%S UTC")
    blob = MagicMock()
    blob.get_blob.side_effect = lambda cont, name: (
        json.dumps({"data_collected_at": old_ts, "generated_at": "2026-11-19 00:00:00 UTC"}).encode("utf-8")
        if cont == "$web" and name == "manifest.json"
        else None
    )
    blob.list_blobs.return_value = []

    res = run_ops_pipeline(
        site_dir=out_site,
        backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock",
        manifest_file=out_site / "manifest.json",
        alert_log_file=tmp_path / "alerts.jsonl",
        blob_client=blob,
        sec_collection_succeeded=False,
    )
    assert res["manifest"]["validation_summary"]["is_stale"] is True
    assert res["manifest"]["data_collected_at"] == old_ts
    from src.build_static_site import _format_kst_display
    assert _format_kst_display(old_ts) in (out_site / "index.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("fail_kind", ["http_429", "http_503", "timeout", "empty_response"])
def test_03_sec_failure_4_types_preserve_cards_log_error_and_continue_publish(tmp_path, monkeypatch, fail_kind):
    """429/5xx/타임아웃/빈 응답 각각에서 (a) 기존 카드 유지, (b) data_collected_at 미갱신, (c) ERROR 알림, (d) 게시 계속."""
    import src.run_e2e_azure as e2e
    import src.run_fast_alerts as rfa

    alerts_dir = tmp_path / "data" / "processed" / "fast_alerts"
    alerts_dir.mkdir(parents=True)
    alerts_path = alerts_dir / "latest_fast_alerts.json"
    existing_cards = [
        {
            "alert": {
                "accession_number": "0001-26-000001",
                "source_accession": "0001-26-000001",
                "collected_at": "2026-11-24 00:00:00 UTC",
                "is_fixture": False,
            },
            "card": {"title": "KEEP ME"},
        }
    ]
    alerts_path.write_text(json.dumps(existing_cards), encoding="utf-8")
    facts_dir = tmp_path / "data" / "processed" / "facts"
    facts_dir.mkdir(parents=True)
    (facts_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps({"period_of_report": "2026-09-30", "collected_at_kst": "2026-11-24 09:52:26 KST", "top_items": []}),
        encoding="utf-8",
    )
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "site_config.yaml").write_text("ops:\n  prompt_version: v1\n", encoding="utf-8")

    monkeypatch.setattr(e2e, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(e2e, "SITE_CONFIG_PATH", cfg_dir / "site_config.yaml")

    def fake_run_fast():
        if fail_kind == "http_429":
            raise RuntimeError("HTTP 429 Too Many Requests")
        if fail_kind == "http_503":
            raise RuntimeError("HTTP 503 Service Unavailable")
        if fail_kind == "timeout":
            raise TimeoutError("SEC request timed out")
        # empty_response: overwrites file with empty list
        alerts_path.write_text("[]", encoding="utf-8")

    captured_ops_kwargs = {}

    def fake_ops_pipeline(**kwargs):
        captured_ops_kwargs.update(kwargs)
        return {"status": "published", "reused_by_hash": False, "sync_result": {"dry_run": True}}

    with (
        patch.object(e2e, "load_secrets_from_keyvault_or_env", return_value={"used_keyvault": False, "keys_present": []}),
        patch.object(rfa, "run_fast_alerts", side_effect=fake_run_fast),
        patch.object(e2e, "get_pipeline_hash_inputs", return_value=[]),
        patch.object(e2e, "compute_inputs_hash", return_value="h1"),
        patch.object(e2e, "should_reuse_llm_by_input_hash", return_value=False),
        patch.object(e2e, "run_ops_pipeline", side_effect=fake_ops_pipeline),
    ):
        rep = e2e.run_e2e()

    # (a) 기존 latest_fast_alerts.json과 카드 유지
    restored = json.loads(alerts_path.read_text(encoding="utf-8"))
    assert restored == existing_cards
    # (b) sec_collection_succeeded=False 전달 -> data_collected_at 미갱신
    assert captured_ops_kwargs["sec_collection_succeeded"] is False
    # (c) 운영자 알림 로그에 ERROR 기록
    alert_log = tmp_path / "data" / "ops" / "operator_alerts.jsonl"
    assert alert_log.exists()
    assert '"level": "ERROR"' in alert_log.read_text(encoding="utf-8")
    # (d) 빌드와 게시는 계속됨
    assert rep["status"] == "succeeded"
    assert rep["steps"]["publish"]["status"] == "published"
    assert rep["steps"]["sec_collection"]["status"] == "failed_reused_previous"
