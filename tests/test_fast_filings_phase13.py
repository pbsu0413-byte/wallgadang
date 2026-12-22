"""
Phase 13 & 14: Track 1 Form 4 속보 파이프라인 검증 테스트 (tests/test_fast_filings_phase13.py).
- 코드: P/S만 공개시장 등 매수/매도 라벨이 붙고 A, M, F, G, D는 공식 코드 설명으로 표기
- 코드: 취득/처분 표시(A/D)만으로 매수/매도 라벨이 추정되지 않음
- 시차: 금요일 거래 -> 화요일 제출 2영업일 계산 및 '기한 내' 표시
- 시차: 미국 시장 휴장일(추수감사절, 독립기념일 등)을 낀 시차 계산 검증
- 중복: 동일 accession_number가 여러 CIK에 있어도 카드는 1회만 생성되고 보고자 병합
- 보유: 직접(D)/간접(I) 보유 행이 구분 출력되고 비합산 규칙 명시
- 각주: 각주 존재 시 요약+원문 링크 렌더링, 부재 시 '서류에 거래 사유 설명이 없음' 고정 출력
- Table II & 10b5-1: 파생증권 표 분리 출력 및 10b5-1 계획 체크 보존
- 문구/정적 텍스트: 카드 제목·설명·README·characters.yaml에 금지 패턴 및 2번째 문서 과장 문구 없음 검증
"""

from pathlib import Path
import yaml
import pytest

from src.fast_filings import (
    FastFilingsParser,
    FastAlertBuilder,
    FastFilingAlert,
    Form4Transaction,
    count_us_business_days,
    NO_FOOTNOTE_NOTICE,
    SCOPE_NOTICE,
    HOLDINGS_RULE_NOTICE
)
from src.run_fast_alerts import deduplicate_alerts_by_accession
from src.output_validator import OutputValidator

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")


SAMPLE_FORM4_P_WITH_FOOTNOTE = """<?xml version="1.0"?>
<ownershipDocument>
    <aff10b5One>true</aff10b5One>
    <issuer>
        <issuerCik>0001594498</issuerCik>
        <issuerName>SIRIUS XM HOLDINGS INC.</issuerName>
        <issuerTradingSymbol>SIRI</issuerTradingSymbol>
    </issuer>
    <reportingOwner>
        <reportingOwnerId><rptOwnerCik>0001067983</rptOwnerCik><rptOwnerName>BERKSHIRE HATHAWAY INC</rptOwnerName></reportingOwnerId>
    </reportingOwner>
    <reportingOwner>
        <reportingOwnerId><rptOwnerName>BUFFETT WARREN E</rptOwnerName></reportingOwnerId>
    </reportingOwner>
    <nonDerivativeTransaction>
        <securityTitle><value>Common Stock</value></securityTitle>
        <transactionDate><value>2026-10-30</value></transactionDate>
        <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
        <transactionAmounts>
            <transactionShares><value>924281</value></transactionShares>
            <transactionPricePerShare><value>999999.99</value></transactionPricePerShare>
            <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
        </transactionAmounts>
        <postTransactionAmounts>
            <sharesOwnedFollowingTransaction><value>125731398</value><footnoteId id="F1"/></sharesOwnedFollowingTransaction>
        </postTransactionAmounts>
        <ownershipNature>
            <directOrIndirectOwnership><value>I</value></directOrIndirectOwnership>
            <natureOfOwnership><value>By Subsidiary</value></natureOfOwnership>
        </ownershipNature>
    </nonDerivativeTransaction>
    <footnotes>
        <footnote id="F1">109,746,508 shares are owned by Government Employees Insurance Company.</footnote>
    </footnotes>
</ownershipDocument>
"""


def test_code_ps_only_market_trade_and_other_codes_literal():
    """코드 P/S만 공개시장 매수/매도 라벨, A/M/F/G/D는 공식 코드 설명 그대로 표기"""
    parser = FastFilingsParser()
    assert parser.get_code_label("P") == "공개시장 등 매수"
    assert parser.get_code_label("S") == "공개시장 등 매도"
    assert parser.get_code_label("A") == "부여·수여 등 취득"
    assert parser.get_code_label("D") == "발행사 등 처분"
    assert parser.get_code_label("M") == "파생증권 행사·전환"
    assert parser.get_code_label("F") == "행사가·세금 대납"
    assert parser.get_code_label("G") == "증여"


def test_action_ad_alone_does_not_infer_buy_or_sell():
    """취득/처분 표시(A/D)만으로 매수/매도 라벨이 추정되지 않는다 (예: G + D = 증여, A + A = 부여·수여)"""
    gift_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerName>TEST CORP</issuerName><issuerTradingSymbol>TST</issuerTradingSymbol></issuer>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-10-21</value></transactionDate>
            <transactionCoding><transactionCode>G</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>19</value></transactionShares>
                <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts>
                <sharesOwnedFollowingTransaction><value>100</value></sharesOwnedFollowingTransaction>
            </postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(gift_xml, "INST A", "0001067983", "2026-10-23", "FIXTURE-0001-26-000001")
    assert alert is not None
    assert alert.code_summaries["G"]["label"] == "증여"
    assert "매도" not in alert.code_summaries["G"]["label"]
    assert alert.code_summaries["G"]["action_types"] == ["D"]


def test_friday_to_tuesday_is_two_business_days_within_deadline():
    """금요일 거래(2026-10-30) -> 화요일 제출(2026-11-03)이 2영업일 '기한 내'로 계산된다"""
    biz = count_us_business_days("2026-10-30", "2026-11-03")
    assert biz == 2

    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    assert alert.business_lag_days == 2
    assert alert.deadline_status == "기한 내"
    assert alert.calendar_lag_days == 4
    assert alert.is_10b5_1 is True


def test_holiday_calendar_lag_calculation():
    """미국 주식시장 휴장일(추수감사절 2026-11-26 목요일)을 낀 시차가 캘린더대로 계산된다"""
    # 2026-11-25(수) 거래 -> 11-26(목, 추수감사절 휴장), 11-27(금, 1영업일), 11-28/29(주말), 11-30(월, 2영업일)
    biz = count_us_business_days("2026-11-25", "2026-11-30")
    assert biz == 2


def test_deduplication_by_accession_merges_reporting_owners():
    """같은 accession이 여러 CIK 아래에 있어도 카드는 한 번만 생성되고 보고자가 병합된다"""
    parser = FastFilingsParser()
    a1 = parser.parse_form4_xml(SAMPLE_FORM4_P_WITH_FOOTNOTE, "INST A", "0001067983", "2026-11-03", "0001193125-26-445930")
    a2 = parser.parse_form4_xml(SAMPLE_FORM4_P_WITH_FOOTNOTE, "INST B", "0009999999", "2026-11-03", "0001193125-26-445930")
    deduped = deduplicate_alerts_by_accession([a1, a2])
    assert len(deduped) == 1
    assert "INST B" in deduped[0].reporting_owners


def test_direct_and_indirect_holdings_displayed_separately():
    """직접(D)/간접(I) 보유 행이 구분되어 출력되고 임의 합산하지 않는다"""
    multi_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerName>DUAL CORP</issuerName><issuerTradingSymbol>DUAL</issuerTradingSymbol></issuer>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-11-04</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>1000</value></transactionShares>
                <transactionPricePerShare><value>50.00</value></transactionPricePerShare>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-11-04</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>2000</value></transactionShares>
                <transactionPricePerShare><value>51.00</value></transactionPricePerShare>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>9000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature>
                <directOrIndirectOwnership><value>I</value></directOrIndirectOwnership>
                <natureOfOwnership><value>By Trust</value></natureOfOwnership>
            </ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(multi_xml, "INST A", "0001067983", "2026-11-06", "0001-26-000002")
    card = FastAlertBuilder.build_card(alert)
    assert "직접 보유(D)" in card.fact_block
    assert "간접 보유(I: By Trust)" in card.fact_block
    assert HOLDINGS_RULE_NOTICE in card.fact_block
    assert "가중평균 단가" in card.fact_block


def test_footnote_rendered_when_present_and_fixed_notice_when_absent():
    """각주가 있는 거래는 각주 칸이 렌더링되고, 없으면 고정 문구가 나온다"""
    parser = FastFilingsParser()
    alert_with_fn = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    card_fn = FastAlertBuilder.build_card(alert_with_fn)
    assert "[F1]" in card_fn.footnote_block
    assert "Government Employees Insurance Company" in card_fn.footnote_block

    no_fn_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerName>PLAIN CORP</issuerName><issuerTradingSymbol>PLN</issuerTradingSymbol></issuer>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-11-04</value></transactionDate>
            <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>500</value></transactionShares>
                <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1500</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    alert_no_fn = parser.parse_form4_xml(no_fn_xml, "INST A", "0001067983", "2026-11-06", "0001-26-000003")
    card_no_fn = FastAlertBuilder.build_card(alert_no_fn)
    assert card_no_fn.footnote_block == NO_FOOTNOTE_NOTICE


def test_card_title_and_description_have_no_forbidden_or_clickbait_words():
    """카드 제목과 설명 문장에 금지 패턴과 감정·클릭 유도 표현이 없다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    card = FastAlertBuilder.build_card(alert)
    assert card.header_block == "BERKSHIRE HATHAWAY INC이 SIRIUS XM HOLDINGS INC.(SIRI)에 대해 Form 4를 제출함 (거래 코드: P)"
    for bad in ["던졌다", "털었다", "추가 취득", "일부 매도", "2~3일 내 최신 동향"]:
        assert bad not in card.header_block
        assert bad not in card.fact_block
        assert bad not in card.rule_block_hana
        assert bad not in card.caution_block_sera
        assert bad not in card.dialogue_lua_yuna

    validator = OutputValidator()
    commentary = f"{card.rule_block_hana}\n\n{card.caution_block_sera}\n\n{card.dialogue_lua_yuna}"
    res = validator.validate_fast_alert_text(commentary, alert)
    assert res.is_valid is True


def test_static_texts_free_of_forbidden_patterns_and_unverified_claims():
    """README, 캐릭터 설정, 속보 모듈 정적 텍스트에 금지 패턴 및 2번째 문서 과장 문구가 없다"""
    banned_doc2_phrases = [
        "구조적인 변화를 보고 있다는 힌트",
        "모아가고 있을 확률이 매우 높습니다",
        "확률이 매우 높다",
        "최상급 필터링 도구",
        "2~3년 포지션"
    ]
    files_to_check = [
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "config" / "characters.yaml",
        PROJECT_ROOT / "src" / "fast_filings.py",
        PROJECT_ROOT / "src" / "run_fast_alerts.py",
    ]
    with open(PROJECT_ROOT / "config" / "forbidden_patterns.yaml", "r", encoding="utf-8") as f:
        fp_cfg = yaml.safe_load(f)
    forbidden_list = []
    for k, vals in fp_cfg.items():
        if isinstance(vals, list):
            forbidden_list.extend(vals)

    for p in files_to_check:
        content = p.read_text(encoding="utf-8")
        for phrase in banned_doc2_phrases:
            assert phrase not in content, f"Found banned phrase '{phrase}' in {p.name}"

    # README와 characters.yaml 내 예시 문장에 투자 권유/예측 금지어 없는지 검사
    for p in [PROJECT_ROOT / "README.md", PROJECT_ROOT / "config" / "characters.yaml"]:
        content = p.read_text(encoding="utf-8")
        # characters.yaml의 forbidden_tasks 항목 자체 설명 제외하고 tone_examples만 체크
        if p.name == "characters.yaml":
            cfg = yaml.safe_load(content)
            for cname, cdata in cfg.get("characters", {}).items():
                for ex in cdata.get("tone_examples", []):
                    for fw in forbidden_list:
                        assert fw not in ex, f"Forbidden word '{fw}' in {cname} tone_example"
        else:
            for fw in ["사십시오", "팔아라", "강력매수", "목표가", "폭등", "폭락"]:
                assert fw not in content, f"Forbidden word '{fw}' in README.md"


# ======================== Phase 15 추가 테스트 ========================

ISSUER_ONLY_INSIDER_XML = """<?xml version="1.0"?>
<ownershipDocument>
    <documentType>4</documentType>
    <issuer>
        <issuerCik>0001067983</issuerCik>
        <issuerName>BERKSHIRE HATHAWAY INC</issuerName>
        <issuerTradingSymbol>BRK.A</issuerTradingSymbol>
    </issuer>
    <reportingOwner>
        <reportingOwnerId><rptOwnerCik>0001728451</rptOwnerCik><rptOwnerName>Jain Ajit</rptOwnerName></reportingOwnerId>
        <reportingOwnerRelationship>
            <isDirector>1</isDirector>
            <isOfficer>1</isOfficer>
            <officerTitle>Vice Chairman</officerTitle>
        </reportingOwnerRelationship>
    </reportingOwner>
    <nonDerivativeTransaction>
        <securityTitle><value>Class B Common Stock</value></securityTitle>
        <transactionDate><value>2026-10-21</value></transactionDate>
        <transactionCoding><transactionCode>G</transactionCode></transactionCoding>
        <transactionAmounts>
            <transactionShares><value>19</value></transactionShares>
            <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
        </transactionAmounts>
        <postTransactionAmounts><sharesOwnedFollowingTransaction><value>298</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
        <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction>
    <footnotes>
        <footnote id="F1">Charitable gifts totaling 19 shares of Class B Common stock.</footnote>
        <footnote id="F2">Each Class A share is convertible into 1,500 Class B shares.</footnote>
    </footnotes>
</ownershipDocument>
"""


def test_issuer_only_form4_not_attributed_as_institution_trade():
    """기관이 발행사로만 나오는 Form 4는 기관 거래로 서술되지 않고 보고자와 관계가 제목에 표시된다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        ISSUER_ONLY_INSIDER_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-10-23", "0001728451-26-000005"
    )
    assert alert.tracked_role_category == "(b) 발행사(임직원 거래)"
    card = FastAlertBuilder.build_card(alert)
    assert "BERKSHIRE HATHAWAY INC 관련 Form 4" in card.header_block
    assert "보고자: Jain Ajit" in card.header_block
    assert "이사, 임원(Vice Chairman)" in card.header_block
    assert "BERKSHIRE HATHAWAY INC이 BERKSHIRE HATHAWAY INC" not in card.header_block


def test_security_title_and_class_displayed_in_card():
    """securityTitle(Class B Common Stock)이 티커(BRK.A)와 별개로 카드에 명확히 표시된다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        ISSUER_ONLY_INSIDER_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-10-23", "0001728451-26-000005"
    )
    assert alert.security_titles == ["Class B Common Stock"]
    card = FastAlertBuilder.build_card(alert)
    assert "Class B Common Stock" in card.fact_block


def test_delayed_filing_excluded_from_breaking_and_amendment_labeled():
    """기한 초과 건은 [지연 제출]로 표기되고 제목에 '속보'가 없으며, Form 4/A는 정정 표시가 붙는다"""
    amendment_xml = ISSUER_ONLY_INSIDER_XML.replace("<documentType>4</documentType>", "<documentType>4/A</documentType>")
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        amendment_xml, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-10", "0001728451-26-000005",
        form_type_hint="4/A"
    )
    assert alert.is_delayed_filing is True
    assert alert.is_amendment is True
    card = FastAlertBuilder.build_card(alert)
    assert "[지연 제출]" in card.header_block
    assert "속보" not in card.header_block
    assert "Form 4/A (정정 제출)" in card.fact_block


def test_unlisted_no_ticker_labeled_correctly():
    """티커가 없는(NONE) 대상은 '상장 주식 아님(티커 없음)' 라벨이 붙는다"""
    unlisted_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerName>Private Fund LP</issuerName><issuerTradingSymbol>NONE</issuerTradingSymbol></issuer>
        <reportingOwner>
            <reportingOwnerId><rptOwnerCik>0001040273</rptOwnerCik><rptOwnerName>THIRD POINT LLC</rptOwnerName></reportingOwnerId>
            <reportingOwnerRelationship><isTenPercentOwner>1</isTenPercentOwner></reportingOwnerRelationship>
        </reportingOwner>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Shares</value></securityTitle>
            <transactionDate><value>2026-11-03</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>1000</value></transactionShares>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(unlisted_xml, "THIRD POINT LLC", "0001040273", "2026-11-05", "0000899140-26-001214")
    assert alert.is_unlisted_no_ticker is True
    card = FastAlertBuilder.build_card(alert)
    assert "상장 주식 아님(티커 없음)" in card.header_block
    assert "상장 주식 아님(티커 없음)" in card.fact_block


def test_all_footnotes_inserted_in_code_block_and_scope_separated_from_dialogue():
    """모든 각주가 코드로 삽입되며, 범위 문구가 대사에 이어 붙지 않고 고정 블록에만 나온다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        ISSUER_ONLY_INSIDER_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-10-23", "0001728451-26-000005"
    )
    card = FastAlertBuilder.build_card(alert)
    assert "[F1]" in card.footnote_block
    assert "[F2]" in card.footnote_block
    assert SCOPE_NOTICE in card.fixed_scope_and_code_block
    assert SCOPE_NOTICE not in card.caution_block_sera

    # 만약 대사에 범위 문구나 영어 코드명이 들어가면 validator가 차단해야 함
    validator = OutputValidator()
    bad_scope = "**세라 (신중한 독자)**: 임원·이사·10% 초과 보유자의 Form 4만 해당합니다."
    assert validator.validate_fast_alert_text(bad_scope, alert).is_valid is False

    bad_eng = "**하나 (규정 안내자)**: A=Award, D=Disposition 입니다."
    assert validator.validate_fast_alert_text(bad_eng, alert).is_valid is False


def test_gate_retries_and_fallbacks_on_forbidden_mock_fast_alert():
    """금지 표현이 섞인 mock LLM 출력이 검증 게이트에서 실패·재시도 후 폴백으로 처리된다"""
    from src.character_briefing import BaseLLMService, CharacterBriefingGenerator

    class FailingFastMockLLM(BaseLLMService):
        def __init__(self):
            self.calls = 0
        def generate_fast_alert_commentary(self, alert, attempt=1):
            self.calls += 1
            return "**하나 (규정 안내자)**: 이 종목은 목표가 100달러로 강력매수 추천합니다!"

    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    mock_llm = FailingFastMockLLM()
    gen = CharacterBriefingGenerator(validator=OutputValidator(), llm_service=mock_llm)
    rendered, res, meta = gen.generate_fast_alert_briefing(alert, max_retries=3)

    assert mock_llm.calls == 3
    assert meta["attempts"] == 3
    assert meta["fallback_applied"] is True
    assert res.fallback_applied is True
    assert "강력매수" not in rendered
    assert "목표가" not in rendered


# ======================== Phase 16 추가 테스트 ========================

def test_section_non_market_code_a_placed_in_non_market_not_breaking():
    """코드 A 거래는 상장 주식이라도 '속보'가 아닌 'non_market' 섹션에 배치된다"""
    from src.fast_filings import get_section_key
    code_a_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerCik>0000879169</issuerCik><issuerName>INCYTE CORP</issuerName><issuerTradingSymbol>INCY</issuerTradingSymbol></issuer>
        <reportingOwner>
            <reportingOwnerId><rptOwnerCik>0001263508</rptOwnerCik><rptOwnerName>BAKER BROS. ADVISORS LP</rptOwnerName></reportingOwnerId>
            <reportingOwnerRelationship><isDirector>1</isDirector></reportingOwnerRelationship>
        </reportingOwner>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-09-30</value></transactionDate>
            <transactionCoding><transactionCode>A</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>644</value></transactionShares>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(code_a_xml, "BAKER BROS. ADVISORS LP", "0001263508", "2026-10-02", "0001-26-000010")
    assert get_section_key(alert) == "non_market"


def test_role_b_issuer_insider_section_and_hidden_by_config():
    """역할 (b) 거래는 issuer_insider 별도 섹션에 들어가며 config 기본 설정이 비표시(False)이다"""
    from src.fast_filings import get_section_key, load_form4_display_config
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        ISSUER_ONLY_INSIDER_XML, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-10-23", "0001728451-26-000005"
    )
    assert get_section_key(alert) == "issuer_insider"
    dcfg = load_form4_display_config()
    assert dcfg["display"]["show_issuer_insider_trades"] is False


def test_mixed_delay_rows_split_into_timely_and_delayed_sections():
    """한 서류에서 기한 내 행과 기한 초과 행이 각각 올바른 섹션으로 분리된다"""
    from src.fast_filings import split_alert_by_row_delay, get_section_key
    mixed_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerCik>0000908937</issuerCik><issuerName>TEST CO</issuerName><issuerTradingSymbol>TST</issuerTradingSymbol></issuer>
        <reportingOwner>
            <reportingOwnerId><rptOwnerCik>0001067983</rptOwnerCik><rptOwnerName>BERKSHIRE HATHAWAY INC</rptOwnerName></reportingOwnerId>
            <reportingOwnerRelationship><isTenPercentOwner>1</isTenPercentOwner></reportingOwnerRelationship>
        </reportingOwner>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-11-04</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>100</value></transactionShares>
                <transactionPricePerShare><value>10.00</value></transactionPricePerShare>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>100</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-05-15</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>200</value></transactionShares>
                <transactionPricePerShare><value>9.00</value></transactionPricePerShare>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>300</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
    </ownershipDocument>
    """
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(mixed_xml, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-06", "0001-26-999999")
    parts = split_alert_by_row_delay(alert)
    assert len(parts) == 2
    secs = {get_section_key(p): p for p in parts}
    assert "listed_breaking" in secs
    assert "delayed" in secs
    assert secs["listed_breaking"].code_summaries["P"]["total_shares"] == 100.0
    assert secs["delayed"].code_summaries["P"]["total_shares"] == 200.0


def test_weighted_avg_price_within_footnote_range():
    """가중평균 단가가 각주의 거래 가격 범위([min, max]) 안에 있는지 검증한다"""
    import re
    parser = FastFilingsParser()
    range_xml = """<?xml version="1.0"?>
    <ownershipDocument>
        <issuer><issuerCik>0000908937</issuerCik><issuerName>SIRIUS XM</issuerName><issuerTradingSymbol>SIRI</issuerTradingSymbol></issuer>
        <nonDerivativeTransaction>
            <securityTitle><value>Common Stock</value></securityTitle>
            <transactionDate><value>2026-10-30</value></transactionDate>
            <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
            <transactionAmounts>
                <transactionShares><value>700</value></transactionShares>
                <transactionPricePerShare><value>28.89</value></transactionPricePerShare>
                <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <postTransactionAmounts><sharesOwnedFollowingTransaction><value>1000</value></sharesOwnedFollowingTransaction></postTransactionAmounts>
            <ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction>
        <footnotes>
            <footnote id="F1">Purchased in multiple transactions at prices ranging from $28.6550 to $29.0100.</footnote>
        </footnotes>
    </ownershipDocument>
    """
    alert = parser.parse_form4_xml(range_xml, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-03", "0001-26-000111")
    wavg = alert.code_summaries["P"]["weighted_avg_price"]
    prices = [float(x) for x in re.findall(r"\$(\d+\.\d+)", alert.footnotes["F1"])]
    assert min(prices) <= wavg <= max(prices)


def test_joint_owner_and_ownership_disclaimer_displayed():
    """공동 보고자와 소유권 부인 각주(disclaim beneficial ownership)가 있으면 카드에 표기된다"""
    disc_xml = SAMPLE_FORM4_P_WITH_FOOTNOTE.replace(
        '<footnote id="F1">',
        '<footnote id="F2">Mr. Buffett disclaims beneficial ownership of the reported securities.</footnote><footnote id="F1">'
    )
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(disc_xml, "BERKSHIRE HATHAWAY INC", "0001067983", "2026-11-03", "0001193125-26-445930")
    assert alert.has_ownership_disclaimer is True
    card = FastAlertBuilder.build_card(alert)
    assert "공동 보고자 포함" in card.fact_block
    assert "소유권 부인 각주 있음" in card.fact_block


def test_personal_attribution_phrase_blocked_by_validator():
    """법인 보유분에 대해 '버핏이 샀다' 같은 개인 귀속 표현이 금지 패턴으로 차단된다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    validator = OutputValidator()
    bad = "**유나 (메인 진행자)**: 버핏이 샀다! SIRI 주식을 매수했습니다."
    res = validator.validate_fast_alert_text(bad, alert)
    assert res.is_valid is False
    assert any("personal_attribution_patterns" in r for r in res.failure_reasons)


def test_unanswered_question_fails_validation():
    """루아의 질문에 바로 이어서 답이 오지 않으면 검증 실패한다"""
    parser = FastFilingsParser()
    alert = parser.parse_form4_xml(
        SAMPLE_FORM4_P_WITH_FOOTNOTE, "BERKSHIRE HATHAWAY INC", "0001067983",
        "2026-11-03", "0001193125-26-445930"
    )
    validator = OutputValidator()
    bad_qa = (
        "**하나 (규정 안내자)**: 법정 기한은 2영업일입니다.\n"
        "**세라 (신중한 독자)**: 거래 이유는 공시에 없습니다.\n"
        "**루아 (호기심 막내)**: 코드 P는 어떤 의미인가요?\n"
        "**유나 (메인 진행자)**: 오늘 날씨가 좋네요."
    )
    res = validator.validate_fast_alert_text(bad_qa, alert)
    assert res.is_valid is False
    assert any("Unanswered question" in r for r in res.failure_reasons)


def test_footnote_summary_fails_on_hallucinated_numbers():
    """각주 요약에 원문(영어)에 없는 숫자가 포함되면 검증 실패한다"""
    validator = OutputValidator()
    raw = "109,746,508 shares are owned by GEICO."
    good_sum = "GEICO가 109,746,508주를 보유함."
    bad_sum = "GEICO가 999,999,999주를 보유함."
    assert validator.validate_footnote_summary(raw, good_sum).is_valid is True
    assert validator.validate_footnote_summary(raw, bad_sum).is_valid is False
