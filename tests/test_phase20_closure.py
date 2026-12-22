"""
Phase 20 Tests: 영속 LLM 카운터, 입력 해시 재사용, 상한 도달 시 이전 게시본 유지, 번들 비밀 검사, 운영자 알림, 중립 각주 라벨
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.build_static_site import PROJECT_ROOT
from src.fast_filings import FastAlertBuilder
from src.ops_runner import (
    check_and_consume_llm_quota,
    decide_on_quota_exceeded,
    notify_operator,
    should_reuse_llm_by_input_hash,
)


def test_20_01_persistent_daily_counter_survives_restart():
    """일일 호출 카운터가 영속 저장소(Blob)에 저장되고 다음 실행에서 이어진다."""
    store = {}
    fake_blob = MagicMock()
    fake_blob.get_blob.side_effect = lambda c, p: store.get(f"{c}/{p}")
    fake_blob.put_blob.side_effect = lambda c, p, data, **kw: store.__setitem__(f"{c}/{p}", data)

    assert check_and_consume_llm_quota(Path("unused.json"), daily_limit=2, blob_client=fake_blob) is True
    assert check_and_consume_llm_quota(Path("unused.json"), daily_limit=2, blob_client=fake_blob) is True
    # 3rd call (even from a fresh process reading the same Blob) must be blocked
    assert check_and_consume_llm_quota(Path("unused.json"), daily_limit=2, blob_client=fake_blob) is False


def test_20_02_same_input_hash_reuses_llm_zero_calls():
    """입력 해시가 이전 게시본과 같으면 LLM을 재호출하지 않는다(호출 0회)."""
    prev = {"status": "published", "input_json_hash": "abc123"}
    assert should_reuse_llm_by_input_hash("abc123", prev) is True
    assert should_reuse_llm_by_input_hash("def456", prev) is False


def test_20_03_quota_exceeded_preserves_previous_published_site():
    """일일 상한 도달 시 이전 게시본이 있으면 유지하고 폴백으로 덮어쓰지 않는다."""
    assert decide_on_quota_exceeded(has_previous_published=True) == "keep_previous"
    assert decide_on_quota_exceeded(has_previous_published=False) == "use_fallback"


def test_20_04_bundle_contains_no_env_or_secret_files(synth_facts_dir):
    """배포 번들 대상 디렉토리에 .env, 키, 연결 문자열 파일이 없어야 한다."""
    bundle_roots = [
        PROJECT_ROOT / "src",
        PROJECT_ROOT / "config",
        synth_facts_dir,
    ]
    for root in bundle_roots:
        for p in root.rglob("*"):
            if p.is_file():
                assert not p.name.startswith(".env")
                assert p.suffix.lower() not in (".pem", ".pfx", ".key")


def test_20_05_operator_alert_called_on_job_failure(tmp_path):
    """Job 실패 시 운영자 알림 함수가 호출되며 비밀 값이 마스킹된다."""
    sent = []
    notify_operator(
        "ERROR",
        "Job failed with key sk-secret-value-1234",
        alert_log_path=tmp_path / "alerts.jsonl",
        webhook_sender=lambda payload: sent.append(payload),
        secrets={"AZURE_OPENAI_API_KEY": "sk-secret-value-1234"},
    )
    assert len(sent) == 1
    assert "sk-secret-value-1234" not in sent[0]["content"]
    assert "***REDACTED***" in sent[0]["content"]


def test_20_06_footnote_neutral_label_and_confirmed_type_only():
    """각주 라벨은 중립 표현을 쓰며 주체 유형이 각주에 있을 때만 유형을 표시한다."""
    baker_text = (
        'As a result of their ownership interest in (i) Baker Biotech Capital, L.P. and (ii) 667, L.P. ("667"), '
        "Julian C. Baker and Felix J. Baker each may be deemed to have an indirect pecuniary interest in Common Stock held directly by 667."
    )
    out = FastAlertBuilder._summarize_footnote_one_line("F1", baker_text)
    assert "각주에 명시된 다른 주체 명의 보유분" in out
    assert "자회사" not in out


def test_20_07_footnote_full_entity_name_baker_biotech_extracted():
    """추출된 법인명이 원문의 전체 이름(Baker Biotech Capital, L.P., 667, L.P.)과 일치한다."""
    baker_text = (
        'As a result of their ownership interest in (i) Baker Biotech Capital, L.P. and (ii) 667, L.P. ("667"), '
        "Julian C. Baker and Felix J. Baker each may be deemed to have an indirect pecuniary interest in Common Stock held directly by 667."
    )
    out = FastAlertBuilder._summarize_footnote_one_line("F1", baker_text)
    assert "Baker Biotech Capital, L.P." in out
    assert "667, L.P." in out
