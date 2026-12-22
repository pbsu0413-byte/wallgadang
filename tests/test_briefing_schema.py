import json
import pytest
from src.briefing_schema import QuantitativeBriefingPayload, format_briefing_prompt

def test_briefing_schema_validation():
    """
    모델과 리스크 엔진이 출력하는 JSON 페이로드가 스키마를 엄격히 만족하는지 검증
    """
    raw_payload = {
        "report_id": "13F-2023Q1-001",
        "ticker": "AAPL",
        "quarter_end": "2023-03-31",
        "filing_date": "2023-05-15",
        "days_lag": 45,
        "run_up_pct": 15.0,
        "weight_in_portfolio_pct": 8.5,
        "model_prediction": {
            "model_type": "XGBoost",
            "outperform_probability": 0.68,
            "top_features": [
                {"feature": "weight_in_portfolio", "impact": "positive"},
                {"feature": "run_up", "impact": "negative"}
            ]
        },
        "risk_decision": {
            "action": "BUY",
            "allocated_shares": 50,
            "max_position_cap_pct": 10.0,
            "stop_loss_pct": 8.0
        }
    }
    
    payload = QuantitativeBriefingPayload(**raw_payload)
    assert payload.ticker == "AAPL"
    assert payload.model_prediction.outperform_probability == 0.68
    assert payload.risk_decision.action == "BUY"

def test_format_briefing_prompt_contains_hallucination_guardrails():
    """
    프롬프트 생성 시 환각 방지 지침(Fact-only, 투자 권유 아님 표기)이 포함되는지 검증
    """
    payload = QuantitativeBriefingPayload(
        report_id="13F-TEST",
        ticker="MSFT",
        quarter_end="2023-03-31",
        filing_date="2023-05-15",
        days_lag=45,
        run_up_pct=8.0,
        weight_in_portfolio_pct=5.0,
        model_prediction={
            "model_type": "XGBoost",
            "outperform_probability": 0.55,
            "top_features": []
        },
        risk_decision={
            "action": "HOLD",
            "allocated_shares": 0,
            "max_position_cap_pct": 10.0,
            "stop_loss_pct": 8.0
        }
    )
    
    prompt = format_briefing_prompt(payload, persona="miku")
    assert "주어진 수치 외의 사실을 절대 지어내지(환각) 마세요" in prompt
    assert "투자 권유가 아니며 모의 분석 결과" in prompt
    assert "MSFT" in prompt
