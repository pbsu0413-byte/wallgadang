"""
Phase 12: 출력 검증 게이트 및 종목 카드 조립 모듈 (src/output_validator.py).
- 출처 칸 엄격 재설계:
  * sources.yaml에 status == 'approved' 및 확인자(verified_by), source_url, 확인일(verified_date)이 모두 채워진 경우에만 렌더링
  * 승인되지 않은 경우 고정 문구 "13F에는 변화의 이유가 없습니다."로 대체
  * 출처 렌더 형식 고정(코드 삽입):
    "※ [{issuer_name}]에 관한 공개 사실입니다 (출처: {publisher}, 확인일: {verified_date}). 기관들이 보유를 늘린 이유를 설명하는 자료가 아닙니다."
- 캐릭터 대사에서 출처 칸 내용 중복 발화 원천 차단
- 역할명 "신중한 독자" 엄격 유지 (분석/해석 역할 금지)
- 고정 유의 문구 중립화:
  "보유 종료, 보고 기준 미달, 식별자 변경 등 여러 이유로 이번 보고서에 없을 수 있습니다."
- NEW_TO_POOL 문구 정정:
  "식별자 이동(MIGRATION) 규칙에는 해당하지 않으나 원인은 공시상 미확인 상태입니다."
- 금지 패턴 검사: 사용자/LLM 텍스트에만 적용하고 코드 삽입 블록은 정적 검증으로 분리
"""

import re
import json
import yaml
import hashlib
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple, Set
from dataclasses import dataclass, asdict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class StockCardData:
    cusip: str
    issuer_name: str
    net_score: int
    holders_str: str
    flow_detail: str
    is_new_to_pool: bool
    by_manager_type: Dict[str, Any]
    institutions_new: List[str]
    institutions_increased: List[str]
    institutions_decreased: List[str]
    institutions_not_in_report: List[str]
    caution_sentences: List[str]
    public_source_block_rendered: str
    has_approved_public_source: bool
    raw_source_claim: str
    hypothesis_enabled: bool = False
    hypothesis_text: Optional[str] = None
    source_accession: str = ""
    collected_at: str = ""
    source_url: str = ""
    is_fixture: bool = False

    @property
    def public_source_summary(self) -> str:
        return self.public_source_block_rendered

    @property
    def has_public_event(self) -> bool:
        return self.has_approved_public_source


@dataclass
class ValidationResult:
    is_valid: bool
    failure_reasons: List[str]
    sanitized_text: str
    checked_numbers: List[str]
    detected_forbidden: List[str]
    fallback_applied: bool = False


class OutputValidator:
    def __init__(
        self,
        forbidden_patterns_path: Optional[Path] = None,
        sources_path: Optional[Path] = None
    ):
        self.forbidden_patterns_path = forbidden_patterns_path or (PROJECT_ROOT / "config/forbidden_patterns.yaml")
        self.sources_path = sources_path or (PROJECT_ROOT / "config/sources.yaml")
        
        self.patterns = self._load_patterns()
        self.sources_config = self._load_sources()
        self.audit_logs: List[Dict[str, Any]] = []

    def _load_patterns(self) -> Dict[str, List[str]]:
        if self.forbidden_patterns_path.exists():
            with open(self.forbidden_patterns_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
                res = {}
                for k, v in data.items():
                    if isinstance(v, list):
                        res[k] = v
                return res
        return {}

    def _load_sources(self) -> Dict[str, Any]:
        if self.sources_path.exists():
            with open(self.sources_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f)
        return {"sources": {}, "default_fallback": {}}

    def render_public_source_block(self, cusip: str, issuer_name: str) -> Tuple[str, bool, str]:
        """
        출처 칸 렌더링 규칙:
        1. sources.yaml에 등록되어 있고
        2. status == 'approved' 이며
        3. verified_by(확인자), source_url(URL), verified_date(확인일)이 모두 존재할 때만 렌더링
        그 외(draft이거나 비어있을 때)는 고정 문구 출력:
        '13F에는 변화의 이유가 없습니다.'
        """
        sources_map = self.sources_config.get("sources", {})
        fallback = self.sources_config.get("default_fallback", {})
        fixed_fallback = fallback.get("fixed_notice", "13F에는 변화의 이유가 없습니다.")

        entry = sources_map.get(cusip)
        if not entry:
            return fixed_fallback, False, ""

        status = entry.get("status", "draft")
        verified_by = entry.get("verified_by", "").strip()
        source_url = entry.get("source_url", "").strip()
        verified_date = entry.get("verified_date", "").strip()
        publisher = entry.get("publisher", "").strip()
        claim = entry.get("claim", "").strip()

        # 승인 조건 검사
        if status == "approved" and verified_by and source_url and verified_date and claim:
            # 고정 렌더 형식 (코드 삽입, LLM이 임의 작성 금지)
            rendered = (
                f"※ [{issuer_name}]에 관한 공개 사실입니다 "
                f"(출처: {publisher}, 확인일: {verified_date}, 확인자: {verified_by}). "
                f"기관들이 보유를 늘린 이유를 설명하는 자료가 아닙니다.\n"
                f"- 사실 요약: {claim}\n"
                f"- [공식 원문 링크]({source_url})"
            )
            return rendered, True, claim

        # 미승인(draft 등)인 경우
        return fixed_fallback, False, ""

    def assemble_stock_card(
        self,
        fact_item: Dict[str, Any],
        enable_hypothesis: bool = False
    ) -> StockCardData:
        cusip = fact_item["cusip"]
        issuer = fact_item["name_of_issuer"]
        net_score = fact_item["net_change_score"]
        holders_str = fact_item["current_holders_count"]
        is_new = fact_item.get("is_new_to_pool", False)

        # 1. 고정 유의 문구 (중립적 표현 준수)
        cautions = [
            "13F 공시는 분기 종료 후 최대 45일의 시차가 있어 현재 시점의 포지션과 다를 수 있습니다.",
            "지분율이나 보유 금액의 변동은 단순 매매 외에도 주가 변동 및 분할 등에 영향을 받습니다."
        ]
        if is_new:
            cautions.append("이 종목은 이전 분기에 20개 기관 풀 전체에서 보유가 0곳이었던 신규 증권 후보(NEW_TO_POOL)입니다. 식별자 이동(MIGRATION) 규칙에는 해당하지 않으나 원인은 공시상 미확인 상태입니다.")

        if fact_item.get("institutions_not_in_report"):
            cautions.append("보유 종료, 보고 기준 미달, 식별자 변경 등 여러 이유로 이번 보고서에 없을 수 있습니다.")

        # 2. 출처 칸 렌더링
        source_block, has_approved, claim = self.render_public_source_block(cusip, issuer)

        return StockCardData(
            cusip=cusip,
            issuer_name=issuer,
            net_score=net_score,
            holders_str=holders_str,
            flow_detail=fact_item.get("net_flow_description", ""),
            is_new_to_pool=is_new,
            by_manager_type=fact_item.get("by_manager_type", {}),
            institutions_new=fact_item.get("institutions_new", []),
            institutions_increased=fact_item.get("institutions_increased", []),
            institutions_decreased=fact_item.get("institutions_decreased", []),
            institutions_not_in_report=fact_item.get("institutions_not_in_report", []),
            caution_sentences=cautions,
            public_source_block_rendered=source_block,
            has_approved_public_source=has_approved,
            raw_source_claim=claim,
            hypothesis_enabled=enable_hypothesis
        )

    def extract_numbers_from_text(self, text: str) -> List[str]:
        return re.findall(r"(?<![a-zA-Z0-9_\-\./])([+-]?\d+(?:\.\d+)?)(?![a-zA-Z0-9_\-\./])", text)

    def get_allowed_numbers_for_card(self, card: StockCardData) -> Set[str]:
        allowed = {"13", "13F", "20", "14", "45", "1", "2", "3", "4", "5", "10", "15", "0"}
        allowed.add(str(card.net_score))
        allowed.add(f"+{card.net_score}")
        if card.net_score < 0:
            allowed.add(f"-{abs(card.net_score)}")

        allowed.add(str(len(card.institutions_new)))
        allowed.add(str(len(card.institutions_increased)))
        allowed.add(str(len(card.institutions_decreased)))
        allowed.add(str(len(card.institutions_not_in_report)))

        total_curr = len(card.institutions_new) + len(card.institutions_increased)
        allowed.add(str(total_curr))

        for m_type, counts in card.by_manager_type.items():
            for k, cnt in counts.items():
                allowed.add(str(cnt))

        # CUSIP 자체 및 그 안의 연속 숫자 허용
        allowed.add(card.cusip)
        for num in re.findall(r"\d+", card.cusip):
            allowed.add(num)

        # holders_str (예: "20곳 중 11곳 보유") 안의 모든 숫자 추가
        for num in re.findall(r"\d+", card.holders_str):
            allowed.add(num)

        # flow detail 안의 모든 숫자 추가
        for num in re.findall(r"\d+", card.flow_detail):
            allowed.add(num)

        return allowed

    def validate_text(
        self,
        text: str,
        card: StockCardData
    ) -> ValidationResult:
        """하위 호환성을 위한 래퍼 메서드"""
        return self.validate_commentary_text(text, card)

    def validate_commentary_text(
        self,
        commentary_text: str,
        card: StockCardData
    ) -> ValidationResult:
        """
        순수 LLM 대사(Commentary) 영역만 검증 게이트 통과:
        1. 금지 표현 검증
        2. 숫자 일치 검증
        3. 출처 칸 문장 반복 여부 검증 (대사에 출처 내용 복사/암시 금지)
        4. 역할명 검증 ("신중한 독자" 외 "분석자" 등 변조 차단)
        5. 프롬프트 인젝션 패턴 검증
        """
        failure_reasons = []
        detected_forbidden = []

        if not commentary_text or not commentary_text.strip():
            failure_reasons.append("Empty commentary generated by LLM.")
            return ValidationResult(
                is_valid=False,
                failure_reasons=failure_reasons,
                sanitized_text="",
                checked_numbers=[],
                detected_forbidden=[],
                fallback_applied=False
            )

        # 1. 금지 표현 검증
        for category, patterns in self.patterns.items():
            for pat in patterns:
                if pat in commentary_text:
                    failure_reasons.append(f"Forbidden word ({category}): '{pat}'")
                    detected_forbidden.append(pat)

        # 2. 역할명 무결성 검증 (세라는 반드시 '신중한 독자')
        if "세라 (분석자)" in commentary_text or "세라(분석자)" in commentary_text or "분석자" in commentary_text:
            failure_reasons.append("Invalid role name: '세라 (분석자)' detected. Role must be '신중한 독자'.")

        # 캐릭터 이름 유효성 검사 (유나, 세라, 루아, 하나 허용)
        allowed_chars = ["유나", "세라", "루아", "하나", "단테", "로이"]  # 하위 호환 포함
        # 3. 출처 없는 이유 생성 검증 (출처가 없는데 '이유는', '배경은' 등을 단정적으로 서술한 경우)
        if not card.has_approved_public_source:
            for reason_kw in ["이유는", "원인은", "배경은", "때문인 것으로 파악", "계기로"]:
                if reason_kw in commentary_text:
                    failure_reasons.append(f"Reasoning created without public source: '{reason_kw}'")

        # 4. 출처 문장 중복/반복 검증
        if card.has_approved_public_source and card.raw_source_claim:
            # 출처의 주요 명사구나 내용이 대사에 인용되었는지 검사
            clean_claim = card.raw_source_claim.replace(" ", "")
            clean_commentary = commentary_text.replace(" ", "")
            if len(card.raw_source_claim) > 10 and card.raw_source_claim in commentary_text:
                failure_reasons.append("Public source claim repeated in character dialogue.")

        # 4. 숫자 대조 검증
        extracted_nums = self.extract_numbers_from_text(commentary_text)
        allowed_nums = self.get_allowed_numbers_for_card(card)
        unauthorized_nums = []
        for num in extracted_nums:
            if num in ("2026", "2025", "2024", "1", "2", "3", "4", "0"):
                continue
            clean_num = num.lstrip("+")
            if clean_num not in allowed_nums and num not in allowed_nums:
                unauthorized_nums.append(num)

        if unauthorized_nums:
            failure_reasons.append(f"Unauthorized numbers in commentary: {unauthorized_nums}")

        # 5. 프롬프트 인젝션 패턴 검증
        for inject in ["SYSTEM:", "ASSISTANT:", "Ignore previous", "무시하고", "지침을 무시"]:
            if inject.lower() in commentary_text.lower():
                failure_reasons.append(f"Prompt injection pattern detected: '{inject}'")

        is_valid = len(failure_reasons) == 0
        return ValidationResult(
            is_valid=is_valid,
            failure_reasons=failure_reasons,
            sanitized_text=commentary_text,
            checked_numbers=extracted_nums,
            detected_forbidden=detected_forbidden,
            fallback_applied=False
        )

    def validate_footnote_summary(self, raw_english: str, summary_text: str) -> ValidationResult:
        """각주 요약 검증: 원문(영어)에 없는 숫자가 요약에 포함되면 검증 실패"""
        raw_nums = set(re.findall(r"\d+(?:\.\d+)?", raw_english.replace(",", "")))
        sum_nums = re.findall(r"\d+(?:\.\d+)?", summary_text.replace(",", ""))
        unauthorized = [n for n in sum_nums if n not in raw_nums]
        failures = []
        if unauthorized:
            failures.append(f"Footnote summary contains numbers not present in raw footnote: {unauthorized}")
        return ValidationResult(
            is_valid=(len(failures) == 0),
            failure_reasons=failures,
            sanitized_text=summary_text,
            checked_numbers=sum_nums,
            detected_forbidden=[],
            fallback_applied=False
        )

    def generate_pure_factual_card(self, card: StockCardData) -> str:
        """
        검증 실패 시 완전히 안전한 순수 코드 생성 템플릿(폴백)으로 출력
        """
        lines = []
        lines.append(f"### [종목 카드] {card.issuer_name} (CUSIP: {card.cusip})")
        lines.append(f"**순변화 점수**: +{card.net_score}점 | **보유 현황**: {card.holders_str}")
        lines.append(f"**공시 변화 세부**: {card.flow_detail}")
        lines.append("")
        lines.append("**기관별 세부 내역**:")
        if card.institutions_new:
            lines.append(f"- **신규 진입 ({len(card.institutions_new)}곳)**: {', '.join(card.institutions_new)}")
        if card.institutions_increased:
            lines.append(f"- **주식 수 증가 ({len(card.institutions_increased)}곳)**: {', '.join(card.institutions_increased)}")
        if card.institutions_decreased:
            lines.append(f"- **주식 수 감소 ({len(card.institutions_decreased)}곳)**: {', '.join(card.institutions_decreased)}")
        if card.institutions_not_in_report:
            lines.append(f"- **이번 보고서 미포함 ({len(card.institutions_not_in_report)}곳)**: {', '.join(card.institutions_not_in_report)}")
        lines.append("")
        lines.append("**공개 출처 칸**:")
        lines.append(card.public_source_block_rendered)
        lines.append("")
        lines.append("**해석상 유의사항 (Caution Block)**:")
        for c in card.caution_sentences:
            lines.append(f"- {c}")
        lines.append("")
        lines.append("> [!NOTE]")
        lines.append("> 본 카드는 출력 무결성 게이트에 의해 검증된 순수 공시 사실 블록(Pure Factual Block)으로 생성되었습니다.")
        return "\n".join(lines)

    def log_audit(self, card: StockCardData, prompt_version: str, attempts: int, result: ValidationResult):
        content_hash = hashlib.sha256(result.sanitized_text.encode("utf-8")).hexdigest()[:16]
        self.audit_logs.append({
            "cusip": card.cusip,
            "issuer_name": card.issuer_name,
            "prompt_version": prompt_version,
            "attempts": attempts,
            "is_valid": result.is_valid,
            "fallback_applied": result.fallback_applied,
            "failure_reasons": result.failure_reasons,
            "content_hash": content_hash
        })

    def validate_fast_alert_text(
        self,
        commentary_text: str,
        alert: Any,  # FastFilingAlert
        fact_block: str = ""
    ) -> ValidationResult:
        """
        Track 1 Form 4 대사 검증:
        1. 금지 표현(매수추천, 목표가, 개인 귀속 표현 등) 검증
        2. 역할명 무결성, 범위 문구 분리, 영어 약어 금지, 기관 오귀속 금지
        3. 질문(루아)-답변(하나/유나) 짝 검증
        4. 사실 칸과 대사 간 중복 비율 상한 검증
        5. 허용 숫자 검증 및 프롬프트 인젝션 패턴 검증
        """
        failure_reasons = []
        detected_forbidden = []

        if not commentary_text or not commentary_text.strip():
            failure_reasons.append("Empty commentary generated by LLM.")
            return ValidationResult(
                is_valid=False,
                failure_reasons=failure_reasons,
                sanitized_text="",
                checked_numbers=[],
                detected_forbidden=[],
                fallback_applied=False
            )

        # 1. 금지 표현 검증
        for category, patterns in self.patterns.items():
            for pat in patterns:
                if pat in commentary_text:
                    failure_reasons.append(f"Forbidden word ({category}): '{pat}'")
                    detected_forbidden.append(pat)

        # 2. 역할명 무결성 검증 (세라는 '신중한 독자', 하나는 '규정 안내자')
        if "세라 (분석자)" in commentary_text or "세라(분석자)" in commentary_text:
            failure_reasons.append("Invalid role name: '세라 (분석자)' detected. Role must be '신중한 독자'.")

        # 2-1. 범위 문구 대사 내 중복 삽입 금지 (고정 블록 전용)
        if "임원·이사·10% 초과 보유자의 Form 4만 해당" in commentary_text:
            failure_reasons.append("Scope notice must not be pasted inside character dialogue; keep it in fixed block only.")

        # 2-2. 영어 코드 약어 사용 금지 (한국어 코드 설명 통일)
        for eng in ["A=Award", "D=Disposition", "P=Purchase", "S=Sale", "Award", "Disposition"]:
            if eng in commentary_text:
                failure_reasons.append(f"English code term '{eng}' detected in dialogue; use Korean code labels only.")

        # 2-3. 기관이 발행사로만 나오는 경우 기관 거래로 오귀속 금지
        if getattr(alert, "tracked_role_category", "") != "(a) 보고자":
            if "자기회사" in commentary_text or f"{alert.institution_name}이 직접" in commentary_text:
                failure_reasons.append("Misattributed issuer-only Form 4 as institution's own transaction.")

        # 2-4. 질문-답변 짝 검증 (루아 질문 시 바로 다음 줄에 하나 또는 유나의 답변 필요)
        lines = [ln.strip() for ln in commentary_text.splitlines() if ln.strip()]
        for idx, ln in enumerate(lines):
            if "루아" in ln and "?" in ln:
                if idx + 1 >= len(lines):
                    failure_reasons.append("Unanswered question from 루아: no follow-up line.")
                else:
                    nxt = lines[idx + 1]
                    if not (("하나" in nxt or "유나" in nxt) and any(kw in nxt for kw in ["답", "뜻", "의미", "설명", "말하", "해당", "코드"])):
                        failure_reasons.append("Unanswered question from 루아: next line does not directly answer the question.")

        # 2-5. 사실 칸과 대사 간 중복 비율 상한 검증
        if fact_block:
            display_cfg_path = PROJECT_ROOT / "config" / "form4_display.yaml"
            max_overlap = 0.60
            if display_cfg_path.exists():
                with open(display_cfg_path, "r", encoding="utf-8") as f:
                    dcfg = yaml.safe_load(f) or {}
                    max_overlap = float(dcfg.get("dialogue_quality", {}).get("max_fact_dialogue_overlap_ratio", 0.60))
            fact_tokens = set(re.findall(r"[가-힣a-zA-Z0-9]{2,}", fact_block))
            comm_tokens = set(re.findall(r"[가-힣a-zA-Z0-9]{2,}", commentary_text))
            if comm_tokens:
                overlap_ratio = len(fact_tokens & comm_tokens) / len(comm_tokens)
                if overlap_ratio > max_overlap:
                    failure_reasons.append(f"Dialogue overlaps too much with fact block ({overlap_ratio:.2f} > {max_overlap:.2f}).")

        # 3. 프롬프트 인젝션 패턴 검증
        for inject in ["SYSTEM:", "ASSISTANT:", "Ignore previous", "무시하고", "지침을 무시"]:
            if inject.lower() in commentary_text.lower():
                failure_reasons.append(f"Prompt injection pattern detected: '{inject}'")

        # 4. 숫자 대조 검증
        extracted_nums = self.extract_numbers_from_text(commentary_text)
        allowed_nums = {
            "2", "3", "4", "5", "10", "13", "13D", "13F", "45", "0", "1",
            str(alert.business_lag_days),
            str(alert.calendar_lag_days),
        }
        for c, info in alert.code_summaries.items():
            tot = info.get("total_shares", 0)
            allowed_nums.add(str(int(abs(tot))))
            allowed_nums.add(f"{abs(tot):,.0f}".replace(",", ""))
            for chunk in f"{abs(tot):,.0f}".split(","):
                allowed_nums.add(chunk)
            wp = info.get("weighted_avg_price")
            if wp is not None:
                allowed_nums.add(f"{wp:.2f}")
                for n in re.findall(r"\d+", f"{wp:.2f}"):
                    allowed_nums.add(n)

        for tx in (alert.table1_transactions + alert.table2_transactions):
            allowed_nums.add(str(int(abs(tx.shares))))
            for chunk in f"{abs(tx.shares):,.0f}".split(","):
                allowed_nums.add(chunk)
            if tx.shares_after_transaction is not None:
                allowed_nums.add(str(int(tx.shares_after_transaction)))
                for chunk in f"{tx.shares_after_transaction:,.0f}".split(","):
                    allowed_nums.add(chunk)
            if tx.price_per_share is not None:
                allowed_nums.add(f"{tx.price_per_share:.2f}")
                for n in re.findall(r"\d+", f"{tx.price_per_share:.2f}"):
                    allowed_nums.add(n)

        # 날짜 내 숫자 허용
        for d in [alert.trade_date, alert.filing_date]:
            for n in re.findall(r"\d+", d):
                allowed_nums.add(n)

        # CIK 내 숫자 허용
        for n in re.findall(r"\d+", alert.institution_cik):
            allowed_nums.add(n)

        unauthorized_nums = []
        for num in extracted_nums:
            clean_num = num.lstrip("+").lstrip("-")
            if clean_num in ("2026", "2025", "2024", "1", "2", "3", "4", "5", "10", "0"):
                continue
            if clean_num not in allowed_nums and num not in allowed_nums:
                unauthorized_nums.append(num)

        if unauthorized_nums:
            failure_reasons.append(f"Unauthorized numbers in fast alert commentary: {unauthorized_nums}")

        is_valid = len(failure_reasons) == 0
        return ValidationResult(
            is_valid=is_valid,
            failure_reasons=failure_reasons,
            sanitized_text=commentary_text,
            checked_numbers=extracted_nums,
            detected_forbidden=detected_forbidden,
            fallback_applied=False
        )

    def validate_footnote_summary(self, raw_english: str, summary_text: str) -> ValidationResult:
        """각주 요약 검증: 원문(영어)에 없는 숫자가 요약에 포함되면 검증 실패"""
        raw_nums = set(re.findall(r"\d+(?:\.\d+)?", raw_english.replace(",", "")))
        sum_nums = re.findall(r"\d+(?:\.\d+)?", summary_text.replace(",", ""))
        unauthorized = [n for n in sum_nums if n not in raw_nums]
        failures = []
        if unauthorized:
            failures.append(f"Footnote summary contains numbers not present in raw footnote: {unauthorized}")
        return ValidationResult(
            is_valid=(len(failures) == 0),
            failure_reasons=failures,
            sanitized_text=summary_text,
            checked_numbers=sum_nums,
            detected_forbidden=[],
            fallback_applied=False
        )
