"""
Phase 47 Tests: 게시 전·번들 생성 전 실제 산출물 검사(validate_production_artifacts) 합성 단위 테스트
- 운영 data/processed에 의존하지 않고 tmp_path 기반 합성 입력으로 정상/위반 케이스를 검증한다.
"""

import json
from pathlib import Path

import pytest

from src.build_bundle import build_bundle
from src.ops_runner import validate_production_artifacts


def _make_valid_artifacts(root: Path):
    facts_dir = root / "facts"
    alerts_dir = root / "fast_alerts"
    facts_dir.mkdir(parents=True, exist_ok=True)
    alerts_dir.mkdir(parents=True, exist_ok=True)

    alerts_path = alerts_dir / "latest_fast_alerts.json"
    alerts_path.write_text(
        json.dumps(
            [
                {
                    "section": "breaking",
                    "alert": {
                        "accession_number": "0001193125-26-000123",
                        "source_accession": "0001193125-26-000123",
                        "collected_at": "2026-11-25 00:00:00 UTC",
                        "is_fixture": False,
                        "issuer_name": "SAMPLE CORP",
                        "transaction_codes": ["P"],
                    },
                    "card": {"headline": "SAMPLE CORP Form 4"},
                }
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    summary_path = facts_dir / "top_k_summary_2026-09-30.json"
    summary_path.write_text(
        json.dumps(
            {
                "period_of_report": "2026-09-30",
                "as_of_date": "2026-09-30",
                "collected_at_kst": "2026-11-24 09:52:26 KST",
                "top_items": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return facts_dir, alerts_path


def test_47_01_valid_synthetic_artifacts_pass(tmp_path):
    """정상 합성 산출물 입력은 위반 0건으로 통과해야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    violations = validate_production_artifacts(facts_dir=facts_dir, alerts_path=alerts_path)
    assert violations == []


def test_47_02_missing_source_accession_or_collected_at_detected(tmp_path):
    """source_accession 또는 collected_at 누락 시 위반을 반환해야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    data = json.loads(alerts_path.read_text(encoding="utf-8"))
    data[0]["alert"]["source_accession"] = ""
    data[0]["alert"]["collected_at"] = ""
    alerts_path.write_text(json.dumps(data), encoding="utf-8")

    violations = validate_production_artifacts(facts_dir=facts_dir, alerts_path=alerts_path)
    assert any("alert_missing_source_accession" in v for v in violations)
    assert any("alert_missing_collected_at" in v for v in violations)


def test_47_03_is_fixture_true_detected(tmp_path):
    """is_fixture=True 인 속보 항목은 위반으로 탐지되어야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    data = json.loads(alerts_path.read_text(encoding="utf-8"))
    data[0]["alert"]["is_fixture"] = True
    alerts_path.write_text(json.dumps(data), encoding="utf-8")

    violations = validate_production_artifacts(facts_dir=facts_dir, alerts_path=alerts_path)
    assert any("alert_is_fixture_not_false" in v for v in violations)


def test_47_04_fixture_sentinel_detected_in_alerts_and_facts(tmp_path):
    """FIXTURE_SENTINELS(FIXTURE-, 999999.99 등)가 속보 또는 13F 산출물에 있으면 위반을 반환해야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    data = json.loads(alerts_path.read_text(encoding="utf-8"))
    data[0]["card"]["headline"] = "FIXTURE-SENTINEL-TEST"
    alerts_path.write_text(json.dumps(data), encoding="utf-8")

    summary_path = facts_dir / "top_k_summary_2026-09-30.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["note"] = "price=999999.99"
    summary_path.write_text(json.dumps(summary), encoding="utf-8")

    violations = validate_production_artifacts(facts_dir=facts_dir, alerts_path=alerts_path)
    assert any("fixture_sentinel_in_alerts" in v for v in violations)
    assert any("fixture_sentinel_in_facts" in v for v in violations)


def test_47_05_secret_patterns_forbidden_files_and_personal_email_detected(tmp_path):
    """시크릿 키, 연결 문자열, .env/.pem 파일, 개인 이메일이 포함되면 위반을 반환해야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    extra_dir = tmp_path / "extra"
    extra_dir.mkdir()
    (extra_dir / ".env.local").write_text("DUMMY=1", encoding="utf-8")
    (extra_dir / "leaked.txt").write_text(
        "key=sk-1234567890ABCDEFGHIJKL\n"
        "conn=DefaultEndpoints" "Protocol=https;AccountKey=AAAAAAAAAAAAAAAAAAAAAAAAAAAA==\n"
        "mail=operator.person@gmail.com\n",
        encoding="utf-8",
    )

    violations = validate_production_artifacts(
        facts_dir=facts_dir,
        alerts_path=alerts_path,
        extra_scan_dirs=[extra_dir],
    )
    assert any("forbidden_secret_file: .env.local" in v for v in violations)
    assert any("secret_pattern_detected(leaked.txt)" in v for v in violations)
    assert any("personal_email_detected(leaked.txt)" in v for v in violations)


def test_47_06_missing_13f_collected_at_kst_or_period_detected(tmp_path):
    """최신 13F 파일에 collected_at_kst 또는 period_of_report가 누락되면 위반을 반환해야 한다."""
    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    summary_path = facts_dir / "top_k_summary_2026-09-30.json"
    summary_path.write_text(json.dumps({"top_items": []}), encoding="utf-8")

    violations = validate_production_artifacts(facts_dir=facts_dir, alerts_path=alerts_path)
    assert any("latest_13f_missing_period_of_report" in v for v in violations)
    assert any("latest_13f_missing_collected_at_kst" in v for v in violations)


def test_47_07_build_bundle_refuses_to_create_tar_on_artifact_violation(tmp_path, monkeypatch):
    """validate_production_artifacts가 위반을 반환하면 build_bundle은 오류를 내고 tar.gz를 생성하지 않아야 한다."""
    import src.ops_runner as ops_runner

    monkeypatch.setattr(
        ops_runner,
        "validate_production_artifacts",
        lambda **kwargs: ["fixture_sentinel_in_alerts: FIXTURE-"],
    )
    out_dir = tmp_path / "dist_blocked"
    with pytest.raises(ValueError, match="production artifact validation failed"):
        build_bundle(out_dir=out_dir)

    assert not (out_dir / "app-bundle.tar.gz").exists()


def test_47_08_run_e2e_aborts_publish_and_notifies_error_on_artifact_violation(tmp_path, monkeypatch):
    """run_e2e에서 산출물 검증 실패 시 게시(run_ops_pipeline)를 중단하고 ERROR 알림만 남긴 뒤 예외를 발생시켜야 한다."""
    import src.run_e2e_azure as e2e
    import src.run_fast_alerts as rfa

    facts_dir, alerts_path = _make_valid_artifacts(tmp_path)
    monkeypatch.setattr(e2e, "assert_no_test_modules_loaded", lambda: None)
    monkeypatch.setattr(e2e, "PROJECT_ROOT", tmp_path)
    # Place expected relative paths under tmp_path/data/processed/
    (tmp_path / "data" / "processed").mkdir(parents=True, exist_ok=True)
    facts_dir.rename(tmp_path / "data" / "processed" / "facts")
    alerts_path.parent.rename(tmp_path / "data" / "processed" / "fast_alerts")

    monkeypatch.setattr(rfa, "load_previous_alerts", lambda path, blob_client=None: ([], "none"))
    monkeypatch.setattr(
        rfa,
        "run_fast_alerts",
        lambda **kwargs: {"prev_cards_source": "none", "skipped_filings": [], "persistent_skipped_errors": []},
    )
    monkeypatch.setattr(
        e2e,
        "validate_production_artifacts",
        lambda **kwargs: ["secret_pattern_detected(latest_fast_alerts.json): sk-..."],
    )

    publish_called = []
    monkeypatch.setattr(e2e, "run_ops_pipeline", lambda **kwargs: publish_called.append(True))

    notified = []
    monkeypatch.setattr(
        e2e,
        "notify_operator",
        lambda level, msg, **kwargs: notified.append((level, msg)),
    )

    with pytest.raises(RuntimeError, match="Pre-publish artifact validation failed"):
        e2e.run_e2e(force_llm=False, simulate_failure=False, health_check=False)

    assert publish_called == [], "run_ops_pipeline must NOT be called when artifact validation fails"
    assert any(lvl == "ERROR" and "Pre-publish artifact validation failed" in msg for lvl, msg in notified)
