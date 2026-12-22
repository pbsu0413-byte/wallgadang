import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

import yaml

from src.ops_runner import check_is_stale, run_ops_pipeline


def test_01_stale_weekday_6h_weekend_54h_false_and_75h_true():
    """평일 6시간(False), 주말 54시간(False), 75시간(True) 경계를 72시간 기준으로 판정한다."""
    cfg = yaml.safe_load(open("config/site_config.yaml", "r", encoding="utf-8"))
    assert cfg["ops"]["stale_threshold_hours"] == 72

    # 평일 6시간 간격 -> False
    now_wk = datetime(2026, 11, 18, 6, 0, 0, tzinfo=timezone.utc)
    is_st, el = check_is_stale("2026-11-18 00:00:00 UTC", now_utc=now_wk, threshold_hours=72)
    assert is_st is False and el == 6.0

    # 주말 54시간 공백 (금 18:00 UTC -> 월 00:00 UTC) -> False
    now_mon = datetime(2026, 11, 23, 0, 0, 0, tzinfo=timezone.utc)
    is_st_wknd, el_wknd = check_is_stale("2026-11-20 18:00:00 UTC", now_utc=now_mon, threshold_hours=72)
    assert is_st_wknd is False and el_wknd == 54.0

    # 75시간 경과 -> True
    now_late = datetime(2026, 11, 23, 21, 0, 0, tzinfo=timezone.utc)
    is_st_75, el_75 = check_is_stale("2026-11-20 18:00:00 UTC", now_utc=now_late, threshold_hours=72)
    assert is_st_75 is True and el_75 == 75.0


def test_02_missing_manifest_is_not_stale_and_logs_warning(tmp_path):
    """직전 manifest.json이 없으면 is_stale=False로 처리하고 운영자 경고 로그를 남긴다."""
    out_site = tmp_path / "site"
    alt_log = tmp_path / "alerts.jsonl"
    blob = MagicMock()
    blob.get_blob.return_value = None
    blob.list_blobs.return_value = []

    res = run_ops_pipeline(
        site_dir=out_site,
        backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock",
        manifest_file=out_site / "manifest.json",
        alert_log_file=alt_log,
        blob_client=blob,
        sec_collection_succeeded=False,
    )
    assert res["manifest"]["validation_summary"]["is_stale"] is False
    assert alt_log.exists()
    assert "not found" in alt_log.read_text(encoding="utf-8")


def test_03_corrupted_or_error_manifest_is_not_stale_and_logs_warning(tmp_path):
    """직전 manifest.json 읽기 실패/손상 시 is_stale=False로 처리하고 운영자 경고 로그를 남긴다."""
    out_site = tmp_path / "site"
    alt_log = tmp_path / "alerts.jsonl"
    blob = MagicMock()
    blob.get_blob.side_effect = RuntimeError("network timeout")
    blob.list_blobs.return_value = []

    res = run_ops_pipeline(
        site_dir=out_site,
        backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock",
        manifest_file=out_site / "manifest.json",
        alert_log_file=alt_log,
        blob_client=blob,
        sec_collection_succeeded=False,
    )
    assert res["manifest"]["validation_summary"]["is_stale"] is False
    assert alt_log.exists()
    assert "read failed" in alt_log.read_text(encoding="utf-8")
