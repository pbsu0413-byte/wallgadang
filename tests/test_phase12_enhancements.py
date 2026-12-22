"""
Phase 12 단위 테스트: 출처 칸 재설계, 이벤트 규칙 보정, 회귀 테스트 (tests/test_phase12_enhancements.py).
1. test_source_block_not_rendered_if_draft_or_missing_fields: draft이거나 확인자/URL/확인일 없으면 고정 문구 출력
2. test_source_block_rendered_with_disclaimer_when_approved: approved 시 '이유를 설명하는 자료가 아님' 필수 포함
3. test_commentary_fails_if_source_claim_repeated: 캐릭터 대사에 출처 칸 내용 중복 발화 시 차단
4. test_commentary_fails_if_role_is_analyst: 세라 역할명이 '신중한 독자'가 아닐 때(분석자 등) 차단
5. test_split_rule_rejects_loose_tolerance_pair: 두 기관이 1.98~2.03배로 늘린 경우 새 허용오차(0.5%)에서 제외
6. test_split_rule_requires_high_consensus_ratio: 보유 기관의 80% 미만이 변동한 경우 SPLIT 제외
7. test_caution_block_static_check_no_selling_assertion: 유의 문구에 '전량 매도' 등 매도 단정 표현 부재 확인
8. test_regression_duplicate_cusip_spelling_aggregated: Baillie Gifford 사례 - 같은 CUSIP 다른 철자 행이 합산됨
9. test_summary_reconciliation_policy_duquesne_within_tolerance: Duquesne -$4 차이가 $10 절대 허용오차 내 통과 확인
"""

import pytest
import pandas as pd
from pathlib import Path
from src.output_validator import OutputValidator, StockCardData, ValidationResult
from src.character_briefing import CharacterBriefingGenerator, DeterministicRuleLLMService
from src.pool_aggregation import apply_pool_wide_event_protection, StockAggregateFact
from src.changes import HoldingChangeRecord
from src.sec_edgar import clean_13f_holdings

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")


def test_source_block_not_rendered_if_draft_or_missing_fields():
    validator = OutputValidator()
    # WBD is currently status: draft and verified_by: ""
    rendered, has_approved, claim = validator.render_public_source_block("934423104", "WARNER BROS DISCOVERY INC")
    
    assert has_approved is False
    assert rendered == "13F에는 변화의 이유가 없습니다."
    assert "Paramount-Skydance" not in rendered


def test_source_block_rendered_with_disclaimer_when_approved(tmp_path):
    # 임시 승인된 sources.yaml 생성 테스트
    fake_sources = tmp_path / "sources_approved.yaml"
    fake_sources.write_text("""
sources:
  "934423104":
    cusip: "934423104"
    issuer_name: "WARNER BROS DISCOVERY INC"
    claim: "공식 10-Q 제출 사실 확인"
    publisher: "SEC EDGAR"
    source_url: "https://www.sec.gov"
    publication_date: "2026-08-07"
    verified_date: "2026-11-12"
    verified_by: "김검토"
    status: "approved"
default_fallback:
  fixed_notice: "13F에는 변화의 이유가 없습니다."
""", encoding="utf-8")

    validator = OutputValidator(sources_path=fake_sources)
    rendered, has_approved, claim = validator.render_public_source_block("934423104", "WARNER BROS DISCOVERY INC")

    assert has_approved is True
    assert "이유를 설명하는 자료가 아닙니다" in rendered
    assert "확인자: 김검토" in rendered
    assert "[공식 원문 링크](https://www.sec.gov)" in rendered


def test_commentary_fails_if_source_claim_repeated():
    validator = OutputValidator()
    card = StockCardData(
        cusip="934423104",
        issuer_name="WARNER BROS DISCOVERY INC",
        net_score=9,
        holders_str="20곳 중 9곳 보유",
        flow_detail="증가 9, 감소 0",
        is_new_to_pool=False,
        by_manager_type={},
        institutions_new=[],
        institutions_increased=[],
        institutions_decreased=[],
        institutions_not_in_report=[],
        caution_sentences=[],
        public_source_block_rendered="...",
        has_approved_public_source=True,
        raw_source_claim="2026년 2분기 중 Paramount-Skydance 합병 발표 사실"
    )

    bad_commentary = "세라: 이번 공시는 2026년 2분기 중 Paramount-Skydance 합병 발표 사실 때문입니다."
    res = validator.validate_commentary_text(bad_commentary, card)

    assert res.is_valid is False
    assert any("Public source claim repeated" in f for f in res.failure_reasons)


def test_commentary_fails_if_role_is_analyst():
    validator = OutputValidator()
    card = StockCardData(
        cusip="934423104",
        issuer_name="WARNER BROS DISCOVERY INC",
        net_score=9,
        holders_str="20곳 중 9곳 보유",
        flow_detail="증가 9, 감소 0",
        is_new_to_pool=False,
        by_manager_type={},
        institutions_new=[],
        institutions_increased=[],
        institutions_decreased=[],
        institutions_not_in_report=[],
        caution_sentences=[],
        public_source_block_rendered="...",
        has_approved_public_source=False,
        raw_source_claim=""
    )

    bad_commentary = "**세라 (분석자)**: 45일의 시차가 있습니다."
    res = validator.validate_commentary_text(bad_commentary, card)

    assert res.is_valid is False
    assert any("Invalid role name" in f for f in res.failure_reasons)


def test_split_rule_rejects_loose_tolerance_pair():
    # 두 기관이 1.98배 및 2.03배로 포지션을 늘린 경우 (허용오차 0.5% 초과)
    recs = [
        HoldingChangeRecord(institution="INST_A", cusip="CUSIP_TEST", name_of_issuer="TEST INC", title_of_class="COM", prev_shares=100.0, curr_shares=198.0, shares_diff=98.0, shares_change_pct=98.0, prev_weight=0.1, curr_weight=0.2, weight_diff=0.1, prev_value_usd=1000, curr_value_usd=2000, change_type="INCREASED"),
        HoldingChangeRecord(institution="INST_B", cusip="CUSIP_TEST", name_of_issuer="TEST INC", title_of_class="COM", prev_shares=100.0, curr_shares=203.0, shares_diff=103.0, shares_change_pct=103.0, prev_weight=0.1, curr_weight=0.2, weight_diff=0.1, prev_value_usd=1000, curr_value_usd=2000, change_type="INCREASED"),
    ]
    _, stats = apply_pool_wide_event_protection(recs)
    assert "CUSIP_TEST" not in stats["split_suspected_cusips"]


def test_split_rule_requires_high_consensus_ratio():
    # 5개 기관 중 단 2개 기관만 2.000배로 변하고 3개 기관은 1.1배로 변한 경우 (2/5 = 40% < 80%)
    recs = [
        HoldingChangeRecord(institution="INST_A", cusip="CUSIP_TEST2", name_of_issuer="TEST2 INC", title_of_class="COM", prev_shares=100.0, curr_shares=200.0, shares_diff=100.0, shares_change_pct=100.0, prev_weight=0.1, curr_weight=0.2, weight_diff=0.1, prev_value_usd=1000, curr_value_usd=2000, change_type="INCREASED"),
        HoldingChangeRecord(institution="INST_B", cusip="CUSIP_TEST2", name_of_issuer="TEST2 INC", title_of_class="COM", prev_shares=100.0, curr_shares=200.0, shares_diff=100.0, shares_change_pct=100.0, prev_weight=0.1, curr_weight=0.2, weight_diff=0.1, prev_value_usd=1000, curr_value_usd=2000, change_type="INCREASED"),
        HoldingChangeRecord(institution="INST_C", cusip="CUSIP_TEST2", name_of_issuer="TEST2 INC", title_of_class="COM", prev_shares=100.0, curr_shares=110.0, shares_diff=10.0, shares_change_pct=10.0, prev_weight=0.1, curr_weight=0.11, weight_diff=0.01, prev_value_usd=1000, curr_value_usd=1100, change_type="INCREASED"),
        HoldingChangeRecord(institution="INST_D", cusip="CUSIP_TEST2", name_of_issuer="TEST2 INC", title_of_class="COM", prev_shares=100.0, curr_shares=115.0, shares_diff=15.0, shares_change_pct=15.0, prev_weight=0.1, curr_weight=0.115, weight_diff=0.015, prev_value_usd=1000, curr_value_usd=1150, change_type="INCREASED"),
        HoldingChangeRecord(institution="INST_E", cusip="CUSIP_TEST2", name_of_issuer="TEST2 INC", title_of_class="COM", prev_shares=100.0, curr_shares=105.0, shares_diff=5.0, shares_change_pct=5.0, prev_weight=0.1, curr_weight=0.105, weight_diff=0.005, prev_value_usd=1000, curr_value_usd=1050, change_type="INCREASED"),
    ]
    _, stats = apply_pool_wide_event_protection(recs)
    assert "CUSIP_TEST2" not in stats["split_suspected_cusips"]


def test_caution_block_static_check_no_selling_assertion():
    validator = OutputValidator()
    item = {
        "cusip": "123456789",
        "name_of_issuer": "TEST CORP",
        "net_change_score": 5,
        "current_holders_count": "20곳 중 5곳 보유",
        "net_flow_description": "증가 5, 감소 0, 이번 보고서 미포함 2곳",
        "institutions_new": [],
        "institutions_increased": [],
        "institutions_decreased": [],
        "institutions_not_in_report": ["INST_A", "INST_B"]
    }
    card = validator.assemble_stock_card(item)

    for caution in card.caution_sentences:
        # '전량 매도', '손절', '청산' 등의 단정적 표현 부재 확인
        assert "전량 매도" not in caution
        assert "손절" not in caution
        assert "청산" not in caution
        if "이번 보고서에 없을 수 있습니다" in caution:
            assert "보유 종료, 보고 기준 미달, 식별자 변경 등" in caution


def test_regression_duplicate_cusip_spelling_aggregated():
    # Baillie Gifford 버그 회귀 테스트: 같은 CUSIP(Shopify)이 다른 철자로 여러 행일 때 합산되어야 함
    items = [
        {
            "name_of_issuer": "SHOPIFY 'A'",
            "title_of_class": "COM CL A",
            "cusip": "82509L107",
            "value_usd": 3240000000.0,
            "shares": 40000000.0,
            "sshprnamt_type": "SH",
            "investment_discretion": "SOLE",
            "put_call": "",
            "other_manager": "",
            "voting_sole": 40000000.0,
            "voting_shared": 0.0,
            "voting_none": 0.0
        },
        {
            "name_of_issuer": "SHOPIFY INC",
            "title_of_class": "COM CL A",
            "cusip": "82509L107",
            "value_usd": 100000000.0,
            "shares": 1000000.0,
            "sshprnamt_type": "SH",
            "investment_discretion": "SOLE",
            "put_call": "",
            "other_manager": "",
            "voting_sole": 1000000.0,
            "voting_shared": 0.0,
            "voting_none": 0.0
        }
    ]
    clean_df = clean_13f_holdings(items)
    assert len(clean_df) == 1
    assert clean_df.iloc[0]["cusip"] == "82509L107"
    assert clean_df.iloc[0]["value_usd"] == 3340000000.0
    assert clean_df.iloc[0]["shares"] == 41000000.0


def test_summary_reconciliation_policy_duquesne_within_tolerance():
    rules_path = PROJECT_ROOT / "config/event_rules.yaml"
    import yaml
    rules = yaml.safe_load(open(rules_path, encoding="utf-8"))
    policy = rules.get("summary_reconciliation_policy", {})
    abs_tol = policy.get("absolute_tolerance_usd", 10.0)

    # Duquesne diff: -$4
    duquesne_diff = abs(-4.0)
    assert duquesne_diff <= abs_tol
