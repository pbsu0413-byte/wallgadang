"""
Phase 24 Tests: 대사 출처 라벨 정정, 빈 crew-block 생략, 검증 실패 시 대사 제거+알림, 예약 실행 연결호출 0회, manifest 출처 기록
"""

import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.build_static_site import _render_form4_card, build_static_site
from src.fast_filings import FastAlertBuilder, FastFilingAlert, ReportingOwnerInfo
from src.ops_runner import write_manifest
from src.output_validator import OutputValidator
from src.run_fast_alerts import build_validated_alert_entry


def _sample_alert() -> FastFilingAlert:
    return FastFilingAlert(
        alert_type="Form4",
        accession_number="0001193125-26-999001",
        document_type="4",
        is_amendment=False,
        institution_name="BERKSHIRE HATHAWAY INC",
        institution_cik="0001067983",
        tracked_role_category="(a) 보고자",
        issuer_name="SIRIUS XM HOLDINGS INC.",
        issuer_cik="0001568651",
        issuer_ticker="SIRI",
        is_unlisted_no_ticker=False,
        security_titles=["Common Stock"],
        reporting_owners=["BERKSHIRE HATHAWAY INC"],
        owner_details=[ReportingOwnerInfo("0001067983", "BERKSHIRE HATHAWAY INC", ["10% 소유자"])],
        trade_date="2026-11-10",
        filing_date="2026-11-12",
        acceptance_datetime="2026-11-12 21:00:00 UTC",
        business_lag_days=2,
        calendar_lag_days=2,
        is_delayed_filing=False,
        transaction_codes=["P"],
        code_summaries={"P": {"label": "공개시장 등 매수", "total_shares": 1000, "count": 1, "weighted_avg_price": 25.0, "action_types": ["A"]}},
        source_url="https://www.sec.gov/Archives/edgar/data/1067983/000119312526999001",
        collected_at="2026-11-12 22:00:00 UTC",
        is_fixture=False,
    )


def test_24_01_code_template_card_has_no_ai_generated_badge():
    """코드 템플릿 카드의 배지에 'AI 생성'이 없고 code_template 라벨이 표시된다."""
    alert = _sample_alert()
    card = FastAlertBuilder.build_card(alert)
    html = _render_form4_card({
        "dialogue_origin": "code_template",
        "alert": asdict(alert),
        "card": asdict(card),
    })
    assert 'data-origin="code_template"' in html
    assert "[고정 문구 · 코드 생성 · 자동 검증]" in html
    assert "AI 생성" not in html


def test_24_02_llm_generated_origin_derived_from_entry():
    """LLM 대사 블록의 origin은 실제 생성 경로에서 도출된다."""
    alert = _sample_alert()
    card = FastAlertBuilder.build_card(alert)
    html = _render_form4_card({
        "dialogue_origin": "llm_generated",
        "llm_generated_at": "2026-11-16",
        "alert": asdict(alert),
        "card": asdict(card),
    })
    assert 'data-origin="llm_generated"' in html
    assert "[AI 생성 대사 · 자동 검증 통과 · 생성일 2026-11-16]" in html


def test_24_03_site_has_no_ai_authored_notice_when_no_llm_dialogue(tmp_path, monkeypatch, synth_facts_dir, synth_alerts_path):
    """LLM 대사가 없을 때 사이트 전체에 'AI가 작성' 문구가 없다."""
    monkeypatch.setenv("WALLGADANG_OFFLINE", "1")
    out_dir = tmp_path / "site"
    info = build_static_site(output_dir=out_dir, facts_dir=synth_facts_dir, fast_alerts_path=synth_alerts_path)
    for page in info["pages"]:
        html = (out_dir / page).read_text(encoding="utf-8")
        assert "AI가 작성" not in html
        assert "AI 생성 대사" not in html


def test_24_04_empty_crew_block_omitted_and_partial_lines_filtered():
    """모든 대사 필드가 비어 있으면 crew-block이 렌더되지 않고, 일부만 있으면 해당 줄만 출력된다."""
    alert = _sample_alert()
    card = FastAlertBuilder.build_card(alert)
    card_dict = asdict(card)
    card_dict["rule_block_hana"] = ""
    card_dict["caution_block_sera"] = ""
    card_dict["dialogue_lua_yuna"] = ""
    html_empty = _render_form4_card({"alert": asdict(alert), "card": card_dict})
    assert "crew-block" not in html_empty
    assert "crew-line" not in html_empty
    assert "fact-block" in html_empty

    card_dict["rule_block_hana"] = "규정 안내 한 줄"
    html_partial = _render_form4_card({"alert": asdict(alert), "card": card_dict})
    assert "crew-block" in html_partial
    assert "규정 안내 한 줄" in html_partial
    assert "assets/characters/sera.jpg" not in html_partial


def test_24_05_validation_failed_card_strips_dialogue_and_notifies(tmp_path):
    """validate 실패 카드는 대사 없이 사실 칸만 남고 운영자 알림이 기록된다."""
    alert = _sample_alert()
    validator = OutputValidator()
    log_path = tmp_path / "alerts.jsonl"

    bad_res = MagicMock()
    bad_res.is_valid = False
    bad_res.failure_reasons = ["forbidden_pattern:유망"]
    with patch.object(validator, "validate_fast_alert_text", return_value=bad_res):
        entry = build_validated_alert_entry(alert, validator, alert_log_path=log_path)

    assert entry["is_valid"] is False
    assert entry["card"]["rule_block_hana"] == ""
    assert entry["card"]["caution_block_sera"] == ""
    assert entry["card"]["dialogue_lua_yuna"] == ""
    assert log_path.exists()
    assert "0001193125-26-999001" in log_path.read_text(encoding="utf-8")


def test_24_06_scheduled_e2e_skips_connectivity_check(tmp_path, monkeypatch):
    """예약 실행(health_check=False)에서는 연결 확인 호출이 발생하지 않는다."""
    import src.run_e2e_azure as e2e

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "dummy-key-for-test")
    with patch.object(e2e, "assert_no_test_modules_loaded"), \
         patch.object(e2e, "load_secrets_from_keyvault_or_env", return_value={"used_keyvault": False, "keys_present": []}), \
         patch("src.run_fast_alerts.run_fast_alerts"), \
         patch.object(e2e, "run_ops_pipeline", return_value={"status": "published"}), \
         patch.object(e2e, "call_azure_openai_with_usage") as mock_llm:
        rep = e2e.run_e2e(force_llm=True, health_check=False)

    mock_llm.assert_not_called()
    assert "llm_connectivity_check" in rep["steps"]
    assert rep["steps"]["llm_connectivity_check"]["connectivity_calls"] == 0
    assert rep["steps"]["llm_connectivity_check"]["llm_dialogue_calls"] == 0


def test_24_07_manifest_records_dialogue_source_and_calls(tmp_path):
    """manifest에 dialogue_source와 llm_dialogue_calls가 기록되고 code_template 시 사용 안 함으로 표기된다."""
    inp = tmp_path / "a.json"
    inp.write_text("{}", encoding="utf-8")
    m_path = tmp_path / "manifest.json"
    m = write_manifest(
        m_path,
        [inp],
        prompt_version="phase17-v1.0",
        model_deployment="gpt-5-mini",
        validation_summary={"status": "passed"},
        dialogue_source="code_template",
        llm_dialogue_calls=0,
    )
    assert m["dialogue_source"] == "code_template"
    assert m["llm_dialogue_calls"] == 0
    assert m["prompt_version"] == "사용 안 함"
    assert m["model_deployment"] == "사용 안 함"
