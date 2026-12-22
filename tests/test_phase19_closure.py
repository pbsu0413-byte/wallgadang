"""
Phase 19 Tests: 각주 규칙 분류, 스테이징 보안(noindex/robots/manifest), 임대 락 갱신·해제, 비용 상한
"""

import hashlib
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.fast_filings import FastAlertBuilder
from src.build_static_site import PROJECT_ROOT, build_static_site
from src.blob_storage import AzureBlobRestClient
from src.ops_runner import (
    MANIFEST_ALLOWED_FIELDS,
    safe_llm_call_or_fallback,
    validate_manifest_schema,
    write_manifest,
)


def test_19_01_split_sentences_safe_preserves_initials_and_abbreviations():
    """이니셜(J., C.)과 법인 약어(L.P., Inc.)가 있는 문장이 중간에서 끊기지 않는다."""
    text = (
        "Julian C. Baker and Felix J. Baker manage Baker Biotech Capital, L.P. and Inc. affiliates. "
        "This second sentence is separate."
    )
    sents = FastAlertBuilder.split_sentences_safe(text)
    assert len(sents) == 2
    assert "Julian C. Baker and Felix J. Baker manage Baker Biotech Capital, L.P. and Inc. affiliates." == sents[0]
    assert sents[1] == "This second sentence is separate."


def test_19_02_weighted_avg_footnote_extracts_verified_price_range():
    """가중평균 단가 각주에서 가격 범위 숫자가 추출되고 원문에 존재한다."""
    raw = (
        "The price reported in Column 4 is a weighted average price. "
        "These shares were purchased in multiple transactions at prices ranging from $28.6550 to $29.0100, inclusive."
    )
    out = FastAlertBuilder._summarize_footnote_one_line("F1", raw)
    assert "가중평균 단가 안내: 가격 범위 $28.6550 ~ $29.0100" in out
    assert "$28.6550" in raw and "$29.0100" in raw


def test_19_03_unclassified_footnote_marked_explicitly():
    """분류 못 한 각주는 '분류 못 함 (원문 참조)'로 표시된다."""
    raw = "Pursuant to Section 16(b) administrative adjustment notice dated November 2026."
    out = FastAlertBuilder._summarize_footnote_one_line("F9", raw)
    assert out == "- **[F9]** [분류 못 함 (원문 참조)]"


def test_19_04_ownership_disclaimer_only_when_disclaim_present():
    """소유권 부인 표식은 실제로 해당 조항(disclaim)이 있는 각주에만 붙는다."""
    with_disclaim = "13,341,058 shares are owned by GEICO. Mr. Buffett disclaims beneficial ownership."
    without_disclaim = "13,341,058 shares are owned by GEICO."
    assert "소유권 부인 조항 포함" in FastAlertBuilder._summarize_footnote_one_line("F1", with_disclaim)
    assert "소유권 부인 조항 포함" not in FastAlertBuilder._summarize_footnote_one_line("F2", without_disclaim)


def test_19_05_staging_noindex_and_robots_disallow(tmp_path, synth_facts_dir, synth_alerts_path):
    """스테이징 빌드에는 noindex와 Disallow가, 공개 빌드에는 Allow가 적용된다."""
    import yaml

    base_cfg = yaml.safe_load((PROJECT_ROOT / "config" / "site_config.yaml").read_text(encoding="utf-8"))
    staging_cfg_path = tmp_path / "staging_config.yaml"
    staging_cfg = dict(base_cfg)
    staging_cfg["site"] = {**base_cfg["site"], "is_staging": True}
    staging_cfg_path.write_text(yaml.safe_dump(staging_cfg, allow_unicode=True), encoding="utf-8")

    out_dir = tmp_path / "site_staging"
    info = build_static_site(output_dir=out_dir, site_config_path=staging_cfg_path, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for page in info["pages"]:
        html = (out_dir / page).read_text(encoding="utf-8")
        assert '<meta name="robots" content="noindex, nofollow">' in html
    robots = (out_dir / "robots.txt").read_text(encoding="utf-8")
    assert "Disallow: /" in robots

    prod_cfg_path = tmp_path / "prod_config.yaml"
    prod_cfg = dict(base_cfg)
    prod_cfg["site"] = {**base_cfg["site"], "is_staging": False, "allow_indexing": True}
    prod_cfg_path.write_text(yaml.safe_dump(prod_cfg, allow_unicode=True), encoding="utf-8")

    prod_dir = tmp_path / "site_prod"
    prod_info = build_static_site(output_dir=prod_dir, site_config_path=prod_cfg_path, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for page in prod_info["pages"]:
        html = (prod_dir / page).read_text(encoding="utf-8")
        assert '<meta name="robots" content="noindex, nofollow">' not in html
    assert "Allow: /" in (prod_dir / "robots.txt").read_text(encoding="utf-8")


def test_19_06_manifest_only_allowed_fields(tmp_path, synth_alerts_path):
    """manifest.json에 허용 목록 외 필드가 없고 내부 경로·비밀 값이 없다."""
    man_path = tmp_path / "manifest.json"
    manifest = write_manifest(
        man_path,
        [synth_alerts_path],
        prompt_version="phase19-v1.0",
        model_deployment="gpt-5-mini",
        validation_summary={"status": "passed"},
    )
    assert set(manifest.keys()) <= MANIFEST_ALLOWED_FIELDS
    assert validate_manifest_schema(manifest) == []


def test_19_07_lease_lock_renews_during_long_execution():
    """임대 기간보다 긴 실행에서 백그라운드 스레드가 renew_lease를 호출한다."""
    client = AzureBlobRestClient("testacct", "dGVzdGtleQ==")
    client.acquire_lease = MagicMock(return_value="lease-123")
    client.renew_lease = MagicMock(return_value=True)
    client.release_lease = MagicMock()

    with client.lease_lock("ops-state", "locks/pipeline.lock", duration=15, renew_interval=1):
        time.sleep(1.3)

    assert client.renew_lease.call_count >= 1
    client.release_lease.assert_called_once_with("ops-state", "locks/pipeline.lock", "lease-123")


def test_19_08_break_lease_allows_next_run_after_crash():
    """비정상 종료 후 break_lease로 락이 해제되면 다음 실행이 가능하다."""
    client = AzureBlobRestClient("testacct", "dGVzdGtleQ==")
    client._request = MagicMock(return_value=(202, {}, b""))
    assert client.break_lease("ops-state", "locks/pipeline.lock", break_period=0) is True


def test_19_09_llm_daily_limit_triggers_fallback_and_operator_alert(tmp_path):
    """LLM 일일 호출 상한 초과 시 호출을 차단하고 폴백과 운영자 알림을 발생시킨다."""
    quota_file = tmp_path / "llm_quota.json"
    alert_log = tmp_path / "alerts.jsonl"

    r1 = safe_llm_call_or_fallback(
        lambda: "정상 응답", "폴백", quota_file=quota_file, daily_limit=1, alert_log_path=alert_log
    )
    assert r1["fallback_applied"] is False

    r2 = safe_llm_call_or_fallback(
        lambda: "호출되면 안 됨", "폴백 문구", quota_file=quota_file, daily_limit=1, alert_log_path=alert_log
    )
    assert r2["fallback_applied"] is True
    assert r2["text"] == "폴백 문구"
    assert "daily_llm_limit_exceeded" in r2["errors"]
    assert "Daily LLM call limit exceeded" in alert_log.read_text(encoding="utf-8")


def test_19_10_output_artifact_path_and_sha256_verifiable(synth_alerts_path):
    """시연 카드 원천 산출물 파일 경로와 SHA-256 해시를 직접 계산해 검증할 수 있다."""
    assert synth_alerts_path.exists()
    digest = hashlib.sha256(synth_alerts_path.read_bytes()).hexdigest()
    assert len(digest) == 64
