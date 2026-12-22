"""
Phase 12: 캐릭터 대화 브리핑 생성기 및 Azure OpenAI 연동 모듈 (src/character_briefing.py).
- Azure OpenAI 서비스 연동 (gpt-5-mini 기반 고성능/저지연 실제 LLM 실행)
- API 미설정 시 결정론적 규칙 기반 시뮬레이터(DeterministicRuleLLMService) 자동 폴백
- 검증 게이트(OutputValidator)를 통한 다단계 검증 및 재시도/폴백
- 카드 내 코드 템플릿 영역(Header, Source Block, Caution Block)과 LLM 대사 메타데이터 분리
"""

import os
import json
import yaml
import logging
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple
from dataclasses import dataclass, asdict
from dotenv import load_dotenv

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")
load_dotenv(PROJECT_ROOT / ".env")

from src.output_validator import OutputValidator, StockCardData, ValidationResult

logger = logging.getLogger(__name__)


class BaseLLMService:
    def generate_commentary(self, card: StockCardData, attempt: int = 1) -> str:
        raise NotImplementedError


class AzureOpenAILLMService(BaseLLMService):
    """
    Azure OpenAI(gpt-5-mini) 실제 연동 서비스.
    엄격한 캐릭터 프롬프트 및 가드레일을 적용하여 대사를 생성함.
    """
    def __init__(self):
        from openai import AzureOpenAI
        self.endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
        self.api_key = os.getenv("AZURE_OPENAI_API_KEY")
        self.deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5-mini")
        self.api_version = os.getenv("AZURE_OPENAI_API_VERSION", "2025-01-01-preview")

        if not self.endpoint or not self.api_key:
            raise ValueError("Azure OpenAI 환경 변수가 설정되지 않았습니다.")

        self.client = AzureOpenAI(
            azure_endpoint=self.endpoint,
            api_key=self.api_key,
            api_version=self.api_version
        )
        self.call_count = 0

    def generate_commentary(self, card: StockCardData, attempt: int = 1) -> str:
        self.call_count += 1
        
        user_content = (
            f"당신은 13F 공시 사실을 전달하는 전문 대화 작성자입니다.\n"
            f"등장인물: 유나 (메인 진행자), 루아 (호기심 막내), 세라 (신중한 독자)\n\n"
            f"[종목 정보]\n"
            f"- 종목명: {card.issuer_name}\n"
            f"- CUSIP: {card.cusip}\n"
            f"- 보유 현황: {card.holders_str}\n"
            f"- 순변화 점수: +{card.net_score}점\n"
            f"- 신규 진입 기관 수: {len(card.institutions_new)}곳\n"
            f"- 주식 수 증가 기관 수: {len(card.institutions_increased)}곳\n"
            f"- 주식 수 감소 기관 수: {len(card.institutions_decreased)}곳\n"
            f"- 이번 보고서 미포함 기관 수: {len(card.institutions_not_in_report)}곳\n"
            f"- NEW_TO_POOL 여부: {card.is_new_to_pool}\n\n"
            f"규칙:\n"
            f"1. 주가 전망이나 매매 추천 단어 금지\n"
            f"2. 매매 동기나 이유를 절대 지어내지 말 것\n"
            f"3. 세라의 대사에는 '13F에는 이유가 없다'는 점과 '45일 시차'를 반드시 언급할 것\n"
            f"4. 유나, 루아, 세라의 3줄 대화를 작성하세요."
        )

        try:
            response = self.client.chat.completions.create(
                model=self.deployment,
                messages=[
                    {"role": "user", "content": user_content}
                ],
                max_completion_tokens=4000,
                reasoning_effort="low"
            )
            content = response.choices[0].message.content or ""
            return content.strip()
        except Exception as e:
            logger.warning(f"Azure OpenAI API 호출 실패: {e}")
            raise e

    def generate_fast_alert_commentary(self, alert: Any, attempt: int = 1) -> str:
        """Track 1 Form 4용 실제 LLM 대사 생성 (역할 분리, 영어 약어 금지, 범위 문구 분리)"""
        self.call_count += 1
        code_lines = []
        for c, info in alert.code_summaries.items():
            code_lines.append(f"- 코드 {c} ({info['label']}): {info['total_shares']:,.0f}주")
        codes_summary_txt = "\n".join(code_lines)

        owners_txt = ", ".join(f"{od.name}({'/'.join(od.relationships)})" for od in alert.owner_details)
        sec_titles_txt = ", ".join(alert.security_titles)
        role_note = (
            f"추적 기관({alert.institution_name})이 직접 보고자입니다."
            if alert.tracked_role_category == "(a) 보고자"
            else f"주의: 추적 기관({alert.institution_name})은 발행사이며, 실제 거래 보고자는 개인 임직원({owners_txt})입니다. 절대 기관 자체의 거래라고 말하지 마세요."
        )
        unlisted_note = "상장 주식 아님(티커 없음)" if alert.is_unlisted_no_ticker else f"티커: {alert.issuer_ticker}"
        delay_note = "지연 제출(기한 초과)" if alert.is_delayed_filing else "기한 내 접수"

        user_content = (
            f"당신은 SEC Form {alert.document_type} 공시 브리핑 대사를 작성합니다.\n"
            f"등장인물: 하나 (규정 안내자), 세라 (신중한 독자), 루아 (호기심 막내), 유나 (메인 진행자)\n\n"
            f"[공시 정보]\n"
            f"- {role_note}\n"
            f"- 대상 발행사: {alert.issuer_name} ({unlisted_note})\n"
            f"- 증권 명칭: {sec_titles_txt}\n"
            f"- 기준 거래일: {alert.trade_date} / 공시일: {alert.filing_date}\n"
            f"- 영업일 시차: {alert.business_lag_days}영업일 ({delay_note})\n"
            f"- 거래 코드 요약:\n{codes_summary_txt}\n\n"
            f"엄격 규칙:\n"
            f"1. 투자 권유, 주가 전망, 목표가, 매매 추천 단어 절대 금지.\n"
            f"2. 서류 각주나 거래 이유를 지어내거나 추론하여 설명하지 말 것. 위에 없는 숫자 사용 금지.\n"
            f"3. 영어 코드명(Award, Disposition, Purchase, Sale 등)을 쓰지 말고 한국어 설명만 사용할 것.\n"
            f"4. '임원·이사·10% 초과 보유자의 Form 4만 해당...' 같은 범위 안내 문구는 별도 고정 블록에 있으므로 대사에 넣지 말 것.\n"
            f"5. 네 캐릭터가 같은 수치나 사실을 반복하지 말고, 각자 역할에 맞는 1~2문장만 말하세요:\n"
            f"   - **하나 (규정 안내자)**: 법정 기한(2영업일)과 이번 접수 시차({alert.business_lag_days}영업일, {alert.deadline_status}), 비상장/지연/정정 여부 등 제도적 사실만 안내.\n"
            f"   - **세라 (신중한 독자)**: 이 공시가 말해 주지 않는 것(거래 동기, 향후 계획, 13F와의 차이 등 한계)만 지적.\n"
            f"   - **루아 (호기심 막내)**: 보고자 귀속, 증권 종류({sec_titles_txt}), 또는 거래 코드의 의미에 대해 초보자 시각의 짧은 질문 1문장.\n"
            f"   - **유나 (메인 진행자)**: 바로 앞 루아의 질문에 공식 코드 설명(한국어)으로 직접 답변한 뒤, 실제 보고자와 대상 발행사, 거래 코드만 1줄로 정리 (예: '답변드리면, 코드 G는 ...을 뜻합니다.').\n"
            f"6. 각 줄을 '**캐릭터명 (역할명)**:' 형식으로 4줄만 작성하세요."
        )

        try:
            response = self.client.chat.completions.create(
                model=self.deployment,
                messages=[
                    {"role": "user", "content": user_content}
                ],
                max_completion_tokens=4000,
                reasoning_effort="low"
            )
            content = response.choices[0].message.content or ""
            return content.strip()
        except Exception as e:
            logger.warning(f"Azure OpenAI API 호출 실패: {e}")
            raise e


class DeterministicRuleLLMService(BaseLLMService):
    """
    단위 테스트 및 오프라인/비상용 결정론적 규칙 기반 LLM 시뮬레이터.
    """
    def __init__(self, mode: str = "valid"):
        self.mode = mode
        self.call_count = 0

    def generate_commentary(self, card: StockCardData, attempt: int = 1) -> str:
        self.call_count += 1

        if self.mode == "persistent_fail":
            return f"단테: 이 종목은 대단히 유망하고 강력 추천 종목입니다!"

        if self.mode == "retry_then_succeed":
            if attempt == 1:
                return f"단테: 이 종목은 저평가되어 있어서 매수를 권합니다."

        if self.mode == "forbidden_word":
            return f"단테: {card.issuer_name} 종목은 저평가 상태이므로 매수를 추천합니다."

        if self.mode == "number_hallucination":
            return f"단테: {card.issuer_name}은 99곳의 기관에서 보유하고 있습니다."

        if self.mode == "invalid_role":
            return f"**세라 (분석자)**: 이 데이터는 45일의 시차가 있습니다."

        if self.mode == "repeated_source":
            return f"**세라 (신중한 독자)**: {card.raw_source_claim}"

        yuna_line = (
            f"**유나 (메인 진행자)**: 이번에 살펴볼 종목은 {card.issuer_name}입니다! "
            f"20개 기관 풀에서 {card.holders_str}이며, 순변화 점수는 +{card.net_score}점을 기록했어요."
        )

        lua_line = (
            f"**루아 (호기심 막내)**: 신규 진입이 {len(card.institutions_new)}곳, 주식 수 증가가 {len(card.institutions_increased)}곳이네요! "
            f"기관들이 왜 보유를 늘렸는지는 13F 공시에서 바로 알 수 없나요?"
        )

        new_to_pool_note = ""
        if card.is_new_to_pool:
            new_to_pool_note = "특히 이 종목은 이전 분기에 풀 보유가 없었던 신규 증권 후보(NEW_TO_POOL)예요. 식별자 이동 규칙에는 해당하지 않으나 공시상 미확인 상태랍니다. "

        sera_line = (
            f"**세라 (신중한 독자)**: 네, 13F 공시 자체에는 보유 주식 수 변화의 구체적인 이유나 배경이 기재되지 않아요. "
            f"{new_to_pool_note}"
            f"또한 13F는 최대 45일의 시차가 있으므로 현재 시점의 포지션과 다를 수 있다는 점을 항상 염두에 두어야 해요."
        )

        return f"{yuna_line}\n\n{lua_line}\n\n{sera_line}"


MockLLMService = DeterministicRuleLLMService


class CharacterBriefingGenerator:
    def __init__(
        self,
        validator: Optional[OutputValidator] = None,
        llm_service: Optional[BaseLLMService] = None,
        use_azure: bool = True
    ):
        self.validator = validator or OutputValidator()
        if llm_service:
            self.llm_service = llm_service
        elif use_azure and os.getenv("AZURE_OPENAI_ENDPOINT") and os.getenv("AZURE_OPENAI_API_KEY"):
            try:
                self.llm_service = AzureOpenAILLMService()
            except Exception as e:
                logger.warning(f"Failed to init Azure OpenAI service, using fallback: {e}")
                self.llm_service = DeterministicRuleLLMService(mode="valid")
        else:
            self.llm_service = DeterministicRuleLLMService(mode="valid")

    def generate_briefing_for_card(
        self,
        card: StockCardData,
        max_retries: int = 3
    ) -> Tuple[str, ValidationResult, Dict[str, Any]]:
        prompt_version = "v1.3_azure_gpt5_strict"
        last_result = None

        meta = {
            "cusip": card.cusip,
            "issuer_name": card.issuer_name,
            "prompt_version": prompt_version,
            "attempts": 0,
            "failures": [],
            "fallback_applied": False,
            "is_real_llm": isinstance(self.llm_service, AzureOpenAILLMService),
            "code_template_blocks": ["Header", "Public Source Block", "Caution Block"],
            "llm_commentary_blocks": ["Dante Line", "Roy Line", "Sera Line"]
        }

        for attempt in range(1, max_retries + 1):
            meta["attempts"] = attempt
            try:
                generated_commentary = self.llm_service.generate_commentary(card, attempt=attempt)
            except Exception as e:
                meta["failures"].append(f"LLM API Error: {str(e)}")
                continue

            result = self.validator.validate_commentary_text(generated_commentary, card)
            last_result = result

            if result.is_valid:
                header = (
                    f"### [종목 카드] {card.issuer_name} (CUSIP: {card.cusip})\n"
                    f"**순변화 점수**: +{card.net_score}점 | **보유 현황**: {card.holders_str}\n"
                    f"**공시 변화 세부**: {card.flow_detail}\n\n"
                    f"---"
                )
                source_section = (
                    f"\n\n---\n"
                    f"**공개 출처 칸**:\n"
                    f"{card.public_source_block_rendered}"
                )
                caution_section = (
                    f"\n\n**필수 유의사항**:\n" +
                    "\n".join(f"- {c}" for c in card.caution_sentences)
                )
                final_content = f"{header}\n\n{generated_commentary}{source_section}{caution_section}"
                self.validator.log_audit(card, prompt_version, attempt, result)
                return final_content, result, meta
            else:
                meta["failures"].extend(result.failure_reasons)

        # 3회 실패 시 폴백(Pure Factual Card) 발동
        meta["fallback_applied"] = True
        fallback_text = self.validator.generate_pure_factual_card(card)
        fallback_result = ValidationResult(
            is_valid=True,
            failure_reasons=last_result.failure_reasons if last_result else ["Exceeded retry limit"],
            sanitized_text=fallback_text,
            checked_numbers=[],
            detected_forbidden=[],
            fallback_applied=True
        )
        self.validator.log_audit(card, prompt_version, max_retries, fallback_result)
        return fallback_text, fallback_result, meta

    def generate_briefing_for_top_k(
        self,
        top_k_items: List[Dict[str, Any]],
        max_items: int = 15
    ) -> List[Tuple[str, ValidationResult, Dict[str, Any]]]:
        results = []
        for item in top_k_items[:max_items]:
            card = self.validator.assemble_stock_card(item)
            res = self.generate_briefing_for_card(card)
            results.append(res)
        return results

    def generate_fast_alert_briefing(
        self,
        alert: Any,
        max_retries: int = 3
    ) -> Tuple[str, ValidationResult, Dict[str, Any]]:
        """Track 1 Form 4용 브리핑 생성 + 다단계 검증 + 폴백"""
        from src.fast_filings import FastAlertBuilder
        card = FastAlertBuilder.build_card(alert)
        meta = {
            "accession_number": alert.accession_number,
            "issuer_name": alert.issuer_name,
            "attempts": 0,
            "failures": [],
            "fallback_applied": False,
            "is_real_llm": isinstance(self.llm_service, AzureOpenAILLMService),
        }
        last_result = None
        for attempt in range(1, max_retries + 1):
            meta["attempts"] = attempt
            try:
                dialogue = self.llm_service.generate_fast_alert_commentary(alert, attempt=attempt)
            except Exception as e:
                meta["failures"].append(f"LLM API Error: {str(e)}")
                continue

            result = self.validator.validate_fast_alert_text(dialogue, alert, fact_block=card.fact_block)
            last_result = result
            if result.is_valid:
                rendered = FastAlertBuilder.render_markdown(card, custom_dialogue=dialogue)
                return rendered, result, meta
            else:
                meta["failures"].extend(result.failure_reasons)

        meta["fallback_applied"] = True
        fallback_rendered = FastAlertBuilder.render_markdown(card)
        fallback_result = ValidationResult(
            is_valid=True,
            failure_reasons=last_result.failure_reasons if last_result else ["Exceeded retry limit"],
            sanitized_text=fallback_rendered,
            checked_numbers=[],
            detected_forbidden=[],
            fallback_applied=True
        )
        return fallback_rendered, fallback_result, meta
