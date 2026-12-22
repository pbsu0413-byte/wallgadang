"""
정량 분석 결과 기반 해설/브리핑 JSON 스키마 및 캐릭터 프롬프트 포매터.
LLM이 매매에 직접 개입하지 못하도록 격리하고,
오직 정량 엔진의 출력값만을 근거로 대변인(Persona) 역할을 수행하도록 강제합니다.
"""

from typing import List, Dict, Any, Literal
from pydantic import BaseModel, Field


class FeatureImpact(BaseModel):
    feature: str
    impact: Literal["positive", "negative", "neutral"]


class ModelPredictionSummary(BaseModel):
    model_type: str = "XGBoost"
    outperform_probability: float = Field(ge=0.0, le=1.0)
    top_features: List[FeatureImpact] = []


class RiskDecisionSummary(BaseModel):
    action: Literal["BUY", "SELL", "HOLD", "REJECT"]
    allocated_shares: int = Field(ge=0)
    max_position_cap_pct: float
    stop_loss_pct: float


class QuantitativeBriefingPayload(BaseModel):
    report_id: str
    ticker: str
    quarter_end: str
    filing_date: str
    days_lag: int
    run_up_pct: float
    weight_in_portfolio_pct: float
    model_prediction: ModelPredictionSummary
    risk_decision: RiskDecisionSummary


def format_briefing_prompt(payload: QuantitativeBriefingPayload, persona: str = "miku") -> str:
    """
    LLM에 전달할 캐릭터 프롬프트 생성:
    - 엄격한 팩트 준수 (JSON 수치 외 날조 금지)
    - 투자 권유 면책 조항 필수 포함
    """
    payload_json = payload.model_dump_json(indent=2)
    
    persona_instruction = (
        "당신은 친절하고 똑똑한 AI 비서(미쿠 페르소나)입니다. 발랄하고 상냥한 어조('~해요', '~했답니다!')로 보고서를 요약하세요."
        if persona == "miku"
        else "당신은 냉철한 퀀트 분석관입니다. 객관적이고 간결한 보고서 어조로 작성하세요."
    )

    prompt = f"""
# 역할 및 원칙
{persona_instruction}

# 엄격한 제약 사항 (중요)
1. 아래 제공된 JSON 데이터에 기재된 숫자와 결정만을 사실 근거로 사용하세요.
2. 주어진 수치 외의 사실을 절대 지어내지(환각) 마세요.
3. 매매 결정은 리스크 엔진이 이미 완료한 상태이며, 당신은 이를 사용자에게 알기 쉽게 브리핑하는 역할입니다.
4. 브리핑 마지막 줄에는 반드시 "(주의: 본 내용은 투자 권유가 아니며 모의 분석 결과입니다.)"라는 면책 문구를 명시하세요.

# 입력 정량 데이터 (JSON):
{payload_json}
"""
    return prompt.strip()
