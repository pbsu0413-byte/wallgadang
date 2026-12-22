"""
13F 변화 사실(Fact) Pydantic 스키마 및 보안 이스케이프 모듈 (src/facts_schema.py).
- 사실 JSON 구조: 메타데이터, 출처 accession, 보고 기간 간격, 제출 지연일, 변화 항목 목록
- 필수 한계 문구(Disclaimers) 코드 자동 삽입 (투자 권유 금지, 45일 지연, 롱 포지션 한계)
- 외부 문자열(종목명 등) 프롬프트 인젝션 방지 이스케이프 처리
"""

import re
import html
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field


STANDARD_LIMITATION_DISCLAIMERS = [
    "본 자료는 SEC Form 13F 공시를 바탕으로 기계적으로 생성된 사실 요약이며, 특정 종목의 매수·매도를 추천하거나 권유하지 않습니다.",
    "13F 공시는 분기 종료일 기준 포지션이며, 공시 제출일까지 최대 45일의 시차가 존재하여 현재 시점의 실제 보유 현황과 다를 수 있습니다.",
    "미국 상장 보통주 롱(Long) 포지션 위주로 공시되며, 공매도(Short), 현금성 자산, 파생상품, 비미국 증권은 공시 대상에서 제외되어 전체 펀드 운용 전략을 대변하지 못합니다.",
    "본 브리핑에 기재된 비중 변화는 시장 주가 변동 효과를 포함하고 있으며, '이번 보고서에 없음(NOT_IN_LATEST_REPORT)' 항목은 실제 매도 외에도 기밀 처리, 보고 기준액 미달, CUSIP 변경에 기인할 수 있습니다."
]


def escape_external_string(text: str) -> str:
    """
    종목명 등 외부에서 입력된 문자열을 정제하여,
    이후 LLM 프롬프트에 주입될 때 지시문이나 시스템 프롬프트 조작으로 해석되지 않도록 방지.
    """
    if not text:
        return ""
    # HTML 엔티티 변환
    cleaned = html.escape(str(text).strip())
    # 특수 지시문 태그 및 프롬프트 인젝션 위험 문자 제거/치환
    cleaned = re.sub(r"[<>{}\[\]\\]", "", cleaned)
    # 개행 문자 제거
    cleaned = cleaned.replace("\n", " ").replace("\r", " ")
    return cleaned


class FactItem(BaseModel):
    cusip: str
    name_of_issuer: str
    change_type: str = Field(description="NEW / NOT_IN_LATEST_REPORT / INCREASED / DECREASED / MAINTAINED")
    prev_shares: float
    curr_shares: float
    shares_diff: float
    shares_change_pct: float
    prev_weight: float
    curr_weight: float
    weight_diff: float = Field(description="포트폴리오 비중 차이 (가격 영향 포함)")
    event_flag: Optional[str] = Field(default=None, description="SPLIT_SUSPECTED / CUSIP_CHANGE_SUSPECTED")
    source_accession: str


class ManagerQuarterFacts(BaseModel):
    institution: str
    prev_period_of_report: str
    curr_period_of_report: str
    prev_filing_date: str
    curr_filing_date: str
    filing_lag_days: int = Field(description="보고 기간 종료일로부터 실제 제출일까지의 경과 일수")
    is_amended_used: bool = False
    source_accessions: List[str]
    items: List[FactItem]
    overlapping_peers_highlights: Optional[Dict[str, List[str]]] = None
    limitations_and_disclaimers: List[str] = Field(default_factory=lambda: list(STANDARD_LIMITATION_DISCLAIMERS))


class MultiManagerQuarterFacts(BaseModel):
    period_of_report: str
    generated_at: str
    managers_count: int
    managers_facts: List[ManagerQuarterFacts]
    common_high_conviction_new: List[str] = Field(description="2개 이상 기관이 동시에 신규 편입한 종목 목록")
    common_high_conviction_decreased: List[str] = Field(description="2개 이상 기관이 동시에 주식 수를 축소한 종목 목록")
    corporate_events_flagged_count: int
    limitations_and_disclaimers: List[str] = Field(default_factory=lambda: list(STANDARD_LIMITATION_DISCLAIMERS))
