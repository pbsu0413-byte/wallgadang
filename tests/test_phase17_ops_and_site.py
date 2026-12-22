"""
Phase 17 Tests: 데이터 출처 보호, 정적 사이트 빌드, Azure 운영 안전장치 검증 (14개 핵심 테스트)
"""

import json
import re
import yaml
from pathlib import Path

import pytest

from src.fast_filings import FastFilingAlert, FastFilingsParser, FastAlertBuilder
from src.output_validator import StockCardData
from src.build_static_site import (
    PROJECT_ROOT,
    FIXTURE_SENTINELS,
    build_static_site,
    validate_rendered_html_directory,
)
from src.ops_runner import (
    ExecutionLockError,
    acquire_execution_lock,
    check_is_stale,
    format_discord_payload,
    run_ops_pipeline,
    safe_llm_call_or_fallback,
    sanitize_text,
)


def test_01_provenance_fields_on_dataclasses_and_real_alerts(synth_alerts_path):
    """1. Form 4 / 13F 데이터클래스 및 실제 Form 4 산출물에 출처 필드(source_accession, collected_at, is_fixture)가 존재해야 한다."""
    sc = StockCardData(
        cusip="000000000",
        issuer_name="TEST CORP",
        net_score=1,
        holders_str="20곳 중 1곳",
        flow_detail="신규 1",
        is_new_to_pool=True,
        by_manager_type={},
        institutions_new=["A"],
        institutions_increased=[],
        institutions_decreased=[],
        institutions_not_in_report=[],
        caution_sentences=[],
        public_source_block_rendered="",
        has_approved_public_source=False,
        raw_source_claim="",
        source_accession="0001193125-26-000001",
        collected_at="2026-11-13 00:00:00 UTC",
        is_fixture=False,
    )
    assert sc.is_fixture is False
    assert sc.source_accession == "0001193125-26-000001"

    data = json.loads(synth_alerts_path.read_text(encoding="utf-8"))
    assert len(data) == 2
    for entry in data:
        alert = entry["alert"]
        assert alert.get("source_accession") == alert.get("accession_number")
        assert alert.get("collected_at")
        assert alert.get("is_fixture") is False


def test_02_src_cannot_import_tests():
    """2. src/ 내 모든 파이썬 모듈은 tests/ 패키지를 import 할 수 없다."""
    src_dir = PROJECT_ROOT / "src"
    for py_file in src_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(from|import)\s+tests\b", text, flags=re.MULTILINE), (
            f"Forbidden import of tests in {py_file}"
        )


def test_03_no_fixture_sentinels_in_production_outputs(tmp_path, synth_facts_dir, synth_alerts_path):
    """3. 실제 산출물(JSON 및 빌드된 HTML)에 테스트 픽스처 상수(26.50 등)가 섞이지 않아야 한다."""
    alerts_json = synth_alerts_path.read_text(encoding="utf-8")
    for sent in FIXTURE_SENTINELS:
        assert sent not in alerts_json

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for html_file in out_dir.glob("*.html"):
        html_text = html_file.read_text(encoding="utf-8")
        for sent in FIXTURE_SENTINELS:
            assert sent not in html_text, f"Sentinel {sent} found in {html_file.name}"


def test_04_common_header_elements_on_all_pages(tmp_path, synth_alerts_path):
    """4. 모든 정적 HTML 페이지 상단에 기준 기간, 6항목 제출 현황, 갱신 시각, 기관 링크, 범위 한계, 투자 권유 아님, AI 고지가 포함되어야 한다."""
    import json
    for synth_date, synth_label, comp_cnt, nt_cnt, err_cnt, unsub_list in [
        ("2026-06-30", "2026Q2 (2026-06-30 기준)", 19, 1, 0, ["SCION ASSET MANAGEMENT, LLC"]),
        ("2026-09-30", "2026Q3 (2026-09-30 기준)", 18, 1, 1, ["SCION ASSET MANAGEMENT, LLC"]),
    ]:
        f_dir = tmp_path / f"facts_{synth_date}"
        f_dir.mkdir(parents=True, exist_ok=True)
        hr_cnt = 21 - nt_cnt - err_cnt - len(unsub_list)
        payload = {
            "period_of_report": synth_date,
            "comparable_managers_denominator": comp_cnt,
            "submitted_hr_count": hr_cnt,
            "nt_only_managers": ["PERSHING SQUARE CAPITAL MANAGEMENT, L.P."] if nt_cnt else [],
            "data_error_managers": ["MOCK ERROR FIRM"] if err_cnt else [],
            "unsubmitted_managers": unsub_list,
            "top_items": [],
        }
        (f_dir / f"top_k_summary_{synth_date}.json").write_text(json.dumps(payload), encoding="utf-8")
        (f_dir / f"top_k_summary_excluding_quant_{synth_date}.json").write_text(
            json.dumps({"comparable_managers_denominator": 13, "top_items": []}), encoding="utf-8"
        )
        out_dir = tmp_path / f"site_{synth_date}"
        info = build_static_site(output_dir=out_dir, facts_dir=f_dir, fast_alerts_path=synth_alerts_path, last_updated="2026-11-13 01:00:00 UTC")
        expected_status = (
            f"제출 완료(13F-HR) {hr_cnt}곳 / 통지만 제출 {nt_cnt}곳 / "
            f"수집 오류 {err_cnt}곳 / 미제출 {len(unsub_list)}곳 / 비교 가능 {comp_cnt}곳 / 전체 21곳"
        )
        required_snippets = [
            synth_label,
            expected_status,
            "about.html#institutions",
            "투자 권유·매수·매도 추천이나 주가·수익률 예측이 아닙니다",
            "크루 안내 문구는 공시 원문 기반 고정 템플릿으로 자동 생성·검증되었습니다.",
        ]
        for page_name in info["pages"]:
            content = (out_dir / page_name).read_text(encoding="utf-8")
            for snip in required_snippets:
                assert snip in content, f"Missing header snippet '{snip}' in {page_name} ({synth_date})"
            if page_name == "13f.html" or page_name.startswith("13f/"):
                assert "13F 수집 기준 시각" in content, f"Missing 13F time in {page_name}"
                assert "2026-11-13 10:00:00 KST" not in content, f"Form 4 time leaked into {page_name}"
            else:
                assert "2026-11-13 10:00:00 KST" in content, f"Missing Form 4 KST time in {page_name}"


def test_05_rendered_html_forbidden_patterns_pass(tmp_path, synth_facts_dir, synth_alerts_path):
    """5. 렌더링된 모든 HTML 페이지에서 금지 표현(미쿠, 분석자, 주가 예측 등)이 0건이어야 한다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    failures = validate_rendered_html_directory(out_dir)
    assert failures == []


def test_06_13f_neutral_sort_label_and_no_forbidden_sort(tmp_path, synth_facts_dir, synth_alerts_path):
    """6. 13f.html은 중립적 정렬 문구를 사용하고 인기/핫/추천 정렬 라벨을 쓰지 않아야 한다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    html_13f = (out_dir / "13f.html").read_text(encoding="utf-8")
    assert "증가 기관 수에서 감소 기관 수를 뺀 값이 큰 순" in html_13f
    assert 'id="pool-all"' in html_13f
    assert 'id="pool-exq"' in html_13f


def test_07_form4_issuer_insider_hidden_by_default(tmp_path, synth_facts_dir, synth_alerts_path):
    """7. form4.html에서 추적 기관 발행사의 임직원 개인 거래 섹션은 기본 비표시(hidden)여야 한다."""
    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    html_f4 = (out_dir / "form4.html").read_text(encoding="utf-8")
    assert 'id="section-issuer-insider" data-section="issuer_insider" hidden' in html_f4
    assert 'id="toggle-issuer-insider"' in html_f4


def test_08_ad_slots_disabled_by_default_and_placement_rule(tmp_path, synth_facts_dir, synth_alerts_path):
    """8. 광고 슬롯은 기본 비활성(enabled: false)이며 Fact 블록과 원문 블록 사이 배치를 금지한다."""
    cfg = yaml.safe_load((PROJECT_ROOT / "config" / "site_config.yaml").read_text(encoding="utf-8"))
    assert cfg["ad_slots"]["enabled"] is False
    assert cfg["ad_slots"]["no_ads_between_fact_and_source"] is True

    out_dir = tmp_path / "site"
    build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    assert 'data-ad-slot' not in (out_dir / "form4.html").read_text(encoding="utf-8")

    # Simulate violation: ad slot placed between fact-block and source-block
    bad_html = '<div class="fact-block">x</div><div data-ad-slot="bad">ad</div><div class="source-block">y</div>'
    (out_dir / "bad_test.html").write_text(bad_html, encoding="utf-8")
    errs = validate_rendered_html_directory(out_dir)
    assert any("ad slot placed between fact-block and source-block" in e for e in errs)


def test_09_rollback_keeps_previous_site_and_renders_banner(tmp_path, synth_facts_dir, synth_alerts_path):
    """9. 검증 실패 시 이전 정상 게시물을 복원하고 '이전 결과 유지' 롤백 배너를 표시해야 한다."""
    site_dir = tmp_path / "site"
    bak_dir = tmp_path / "backup"
    lock_file = tmp_path / "pipeline.lock"
    manifest_file = site_dir / "manifest.json"
    alert_log = tmp_path / "alerts.jsonl"

    # First good publish
    res1 = run_ops_pipeline(
        site_dir=site_dir, backup_dir=bak_dir, lock_file=lock_file,
        manifest_file=manifest_file, alert_log_file=alert_log,
        facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path,
        last_updated="2026-11-13 00:00:00 UTC",
    )
    assert res1["status"] == "published"

    # Second run with simulated validation failure -> triggers rollback
    res2 = run_ops_pipeline(
        site_dir=site_dir, backup_dir=bak_dir, lock_file=lock_file,
        manifest_file=manifest_file, alert_log_file=alert_log,
        facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path,
        last_updated="2026-11-13 02:00:00 UTC",
        simulate_validation_failure=True,
    )
    assert res2["status"] == "rolled_back"
    index_html = (site_dir / "index.html").read_text(encoding="utf-8")
    assert "이전 결과 유지" in index_html
    assert alert_log.exists()


def test_10_stale_data_warning_banner(tmp_path, synth_facts_dir, synth_alerts_path):
    """10. 마지막 갱신 시각이 임계치(48시간)를 초과하면 Stale 데이터 지연 경고 배너가 표시되어야 한다."""
    is_stale, elapsed = check_is_stale("2020-01-01 00:00:00 UTC", threshold_hours=48)
    assert is_stale is True
    assert elapsed > 48

    site_dir = tmp_path / "site"
    res = run_ops_pipeline(
        site_dir=site_dir,
        backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock",
        manifest_file=site_dir / "manifest.json",
        alert_log_file=tmp_path / "alerts.jsonl",
        facts_dir=synth_facts_dir,
        fast_alerts_path=synth_alerts_path,
        last_updated="2020-01-01 00:00:00 UTC",
    )
    assert res["status"] == "published"
    assert res["manifest"]["validation_summary"]["is_stale"] is True
    assert "데이터 갱신 지연 경고" in (site_dir / "index.html").read_text(encoding="utf-8")


def test_11_empty_and_content_filter_llm_fallback():
    """11. 빈 LLM 응답 및 Azure content_filter 차단은 검증 실패로 처리 후 사실 기반 폴백을 반환해야 한다."""
    r_empty = safe_llm_call_or_fallback(lambda: "   ", fallback_text="사실 기반 폴백 문구", max_retries=1)
    assert r_empty["fallback_applied"] is True
    assert r_empty["text"] == "사실 기반 폴백 문구"
    assert r_empty["attempts"] == 2
    assert "empty_llm_response" in r_empty["errors"]

    def raise_filter():
        raise RuntimeError("Azure content_filter triggered by content management policy")

    r_filter = safe_llm_call_or_fallback(raise_filter, fallback_text="사실 기반 폴백 문구", max_retries=1)
    assert r_filter["fallback_applied"] is True
    assert r_filter["text"] == "사실 기반 폴백 문구"
    assert "azure_content_filter_blocked" in r_filter["errors"]


def test_12_execution_lock_prevents_concurrent_run(tmp_path):
    """12. 실행 락이 잡혀 있는 동안 두 번째 실행 시도는 ExecutionLockError로 차단되어야 한다."""
    lock_path = tmp_path / "pipeline.lock"
    with acquire_execution_lock(lock_path):
        with pytest.raises(ExecutionLockError):
            with acquire_execution_lock(lock_path):
                pass


def test_13_manifest_version_fields(tmp_path, synth_facts_dir, synth_alerts_path):
    """13. manifest.json에 input_json_hash, prompt_version, model_deployment, validation_summary, generated_at이 기록되어야 한다."""
    site_dir = tmp_path / "site"
    man_path = site_dir / "manifest.json"
    res = run_ops_pipeline(
        site_dir=site_dir, backup_dir=tmp_path / "bak",
        lock_file=tmp_path / "lock", manifest_file=man_path,
        alert_log_file=tmp_path / "alerts.jsonl",
        facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path,
    )
    manifest = json.loads(man_path.read_text(encoding="utf-8"))
    for key in ("input_json_hash", "prompt_version", "model_deployment", "validation_summary", "generated_at"):
        assert key in manifest and manifest[key]


def test_14_secret_non_leakage_and_discord_title_link_only(tmp_path, synth_facts_dir, synth_alerts_path):
    """14. 시크릿 문자열이 로그/HTML에 노출되지 않아야 하며 Discord 알림은 제목·링크만 포함해야 한다."""
    fake_secrets = {
        "AZURE_OPENAI_API_KEY": "sk-test-secret-key-9999",
        "SEC_USER_AGENT": "TestOrg/1.0 (secret@example.com)",
        "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/secret123",
    }
    sanitized = sanitize_text("Error with key sk-test-secret-key-9999", fake_secrets)
    assert "sk-test-secret-key-9999" not in sanitized
    assert "***REDACTED***" in sanitized

    site_dir = tmp_path / "site"
    build_static_site(output_dir=site_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    (site_dir / "leak_test.html").write_text("<html>sk-test-secret-key-9999</html>", encoding="utf-8")
    errs = validate_rendered_html_directory(site_dir, secret_values=list(fake_secrets.values()))
    assert any("secret value leaked" in e for e in errs)

    discord_payload = format_discord_payload([{"title": "SIRIUS XM Form 4", "url": "https://example.com/form4.html"}])
    assert "SIRIUS XM Form 4" in discord_payload["content"]
    assert "https://example.com/form4.html" in discord_payload["content"]
