"""
Phase 48 Tests: run_e2e_azure.main() 최상위 예외 포착, 종료 코드 규약(0/1/2/3/4),
경보 정규식('"exit_code":\\s*[1-9]') 일치, 시크릿 마스킹, 콘솔 ERROR 로그 검증
"""

import json
import re
from pathlib import Path

import pytest

import src.ops_runner as ops_runner
import src.run_e2e_azure as e2e

ALERT_KQL_REGEX = re.compile(r'"exit_code":\s*[1-9]')


def _setup_minimal_project(tmp_path: Path, monkeypatch):
    facts_dir = tmp_path / "data" / "processed" / "facts"
    alerts_dir = tmp_path / "data" / "processed" / "fast_alerts"
    cfg_dir = tmp_path / "config"
    facts_dir.mkdir(parents=True)
    alerts_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    (cfg_dir / "site_config.yaml").write_text(
        "ops:\n  prompt_version: v1\n  exit_nonzero_on_sec_failure: true\n",
        encoding="utf-8",
    )
    (alerts_dir / "latest_fast_alerts.json").write_text(
        json.dumps(
            [
                {
                    "alert": {
                        "accession_number": "0001-26-000001",
                        "source_accession": "0001-26-000001",
                        "collected_at": "2026-11-25 00:00:00 UTC",
                        "is_fixture": False,
                    },
                    "card": {"title": "OK"},
                }
            ]
        ),
        encoding="utf-8",
    )
    (facts_dir / "top_k_summary_2026-09-30.json").write_text(
        json.dumps(
            {
                "period_of_report": "2026-09-30",
                "collected_at_kst": "2026-11-24 09:52:26 KST",
                "top_items": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(e2e, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(e2e, "SITE_CONFIG_PATH", cfg_dir / "site_config.yaml")
    monkeypatch.setattr(e2e, "assert_no_test_modules_loaded", lambda: None)
    monkeypatch.setattr(
        e2e,
        "load_secrets_from_keyvault_or_env",
        lambda kv: {"used_keyvault": False, "keys_present": []},
    )
    return facts_dir, alerts_dir / "latest_fast_alerts.json"


def test_48_01_artifact_validation_violation_exits_3_and_matches_alert_regex(tmp_path, monkeypatch, capsys):
    """검증 위반 -> 종료 코드 3 + stdout JSON 줄이 경보 정규식과 일치 + stderr에만 트레이스백."""
    import src.run_fast_alerts as rfa

    _setup_minimal_project(tmp_path, monkeypatch)
    monkeypatch.setattr(rfa, "load_previous_alerts", lambda path, blob_client=None: ([], "none"))
    monkeypatch.setattr(
        rfa,
        "run_fast_alerts",
        lambda **kwargs: {"prev_cards_source": "none", "skipped_filings": [], "persistent_skipped_errors": []},
    )
    monkeypatch.setattr(
        e2e,
        "validate_production_artifacts",
        lambda **kwargs: ["fixture_sentinel_in_alerts: FIXTURE-"],
    )
    publish_called = []
    monkeypatch.setattr(e2e, "run_ops_pipeline", lambda **kwargs: publish_called.append(True))

    code = e2e.main([])
    captured = capsys.readouterr()

    assert code == 3
    assert publish_called == []
    payload = json.loads(captured.out.strip())
    assert payload["exit_code"] == 3
    assert payload["failure"] == "artifact_validation"
    assert ALERT_KQL_REGEX.search(captured.out) is not None
    assert "Traceback" not in captured.out
    assert "Traceback" in captured.err
    assert "[OPERATOR_ALERT][ERROR]" in captured.err


def test_48_02_unhandled_exception_exits_1_and_matches_alert_regex(monkeypatch, capsys):
    """일반 미처리 예외 -> 종료 코드 1 + stdout JSON 줄이 경보 정규식과 일치."""
    monkeypatch.setattr(e2e, "run_e2e", lambda **kwargs: (_ for _ in ()).throw(ValueError("unexpected crash")))

    code = e2e.main([])
    captured = capsys.readouterr()

    assert code == 1
    payload = json.loads(captured.out.strip())
    assert payload["exit_code"] == 1
    assert payload["failure"] == "unhandled_exception"
    assert ALERT_KQL_REGEX.search(captured.out) is not None
    assert "Traceback" not in captured.out
    assert "Traceback" in captured.err


def test_48_03_storage_or_publish_error_exits_4_and_matches_alert_regex(tmp_path, monkeypatch, capsys):
    """저장소·게시 단계 오류 mock -> 종료 코드 4 + stdout JSON 줄이 경보 정규식과 일치."""
    import src.run_fast_alerts as rfa

    _setup_minimal_project(tmp_path, monkeypatch)
    monkeypatch.setattr(rfa, "load_previous_alerts", lambda path, blob_client=None: ([], "none"))
    monkeypatch.setattr(
        rfa,
        "run_fast_alerts",
        lambda **kwargs: {"prev_cards_source": "none", "skipped_filings": [], "persistent_skipped_errors": []},
    )
    monkeypatch.setattr(
        e2e,
        "run_ops_pipeline",
        lambda **kwargs: (_ for _ in ()).throw(OSError("Blob HTTP 503 Service Unavailable")),
    )

    code = e2e.main([])
    captured = capsys.readouterr()

    assert code == 4
    payload = json.loads(captured.out.strip())
    assert payload["exit_code"] == 4
    assert payload["failure"] == "storage_or_publish"
    assert ALERT_KQL_REGEX.search(captured.out) is not None
    assert "Traceback" in captured.err


def test_48_04_sec_failure_keeps_exit_2_and_normal_keeps_exit_0(tmp_path, monkeypatch, capsys):
    """기존 규약 유지: SEC 수집 실패 -> 종료 코드 2(경보 매치), 정상 -> 종료 코드 0(경보 미매치)."""
    _setup_minimal_project(tmp_path, monkeypatch)

    # SEC failure -> exit 2
    monkeypatch.setattr(
        e2e,
        "run_e2e",
        lambda **kwargs: {"status": "succeeded", "steps": {"sec_collection": {"status": "failed_reused_previous"}}},
    )
    code_sec = e2e.main([])
    out_sec = capsys.readouterr().out
    assert code_sec == 2
    assert json.loads(out_sec)["exit_code"] == 2
    assert ALERT_KQL_REGEX.search(out_sec) is not None

    # Normal success -> exit 0
    monkeypatch.setattr(
        e2e,
        "run_e2e",
        lambda **kwargs: {"status": "succeeded", "steps": {"sec_collection": {"status": "ok"}}},
    )
    code_ok = e2e.main([])
    out_ok = capsys.readouterr().out
    assert code_ok == 0
    assert json.loads(out_ok)["exit_code"] == 0
    assert ALERT_KQL_REGEX.search(out_ok) is None


def test_48_05_error_message_and_console_operator_alert_sanitize_secrets(monkeypatch, capsys):
    """stdout JSON 메시지와 notify_operator 콘솔 ERROR 로그에 비밀 키·접속 문자열이 노출되지 않아야 한다."""
    fake_sk = "sk-1234567890ABCDEFGHIJKLMN"
    fake_conn = "DefaultEndpoints" "Protocol=https;AccountName=demo;AccountKey=AAAAAAAAAAAAAAAAAAAAAAAAAAAA=="
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", fake_sk)

    monkeypatch.setattr(
        e2e,
        "run_e2e",
        lambda **kwargs: (_ for _ in ()).throw(
            e2e.StorageOrPublishError(f"upload failed with {fake_sk} and {fake_conn}")
        ),
    )
    code = e2e.main([])
    captured = capsys.readouterr()

    assert code == 4
    payload = json.loads(captured.out.strip())
    assert fake_sk not in payload["message"]
    assert "AAAAAAAAAAAAAAAAAAAAAAAAAAAA==" not in payload["message"]
    assert "***REDACTED***" in payload["message"]

    # notify_operator ERROR console line check
    ops_runner.notify_operator("ERROR", f"secret leak test {fake_sk} {fake_conn}")
    err_out = capsys.readouterr().err
    assert "[OPERATOR_ALERT][ERROR]" in err_out
    assert fake_sk not in err_out
    assert "AAAAAAAAAAAAAAAAAAAAAAAAAAAA==" not in err_out
