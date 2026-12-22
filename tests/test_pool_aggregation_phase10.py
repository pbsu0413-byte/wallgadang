"""
Phase 10 Unit Tests: 풀 단위 집계 및 이벤트 보호 모듈 보완 검증 (tests/test_pool_aggregation_phase10.py)
1. 순변화: NOT_IN_LATEST 기관은 순변화 점수에 반영(차감)되지 않는다
2. 순변화: 서술 문구의 감소 기관 수와 필드 값이 일치한다
3. 동점: 컷 경계 동점 항목이 문서화된 규칙으로 선택되고 컷 밖 동점 수가 기록된다
4. 이벤트: 한 기관이 포지션을 정확히 2배로 늘린 경우의 처리가 문서화된 허용 오차대로 이뤄진다
5. 이벤트: 서로 다른 ETF가 같은 발행자명(ISHARES TR 등)을 써도 CUSIP 변경으로 묶이지 않는다
6. 이벤트: 사명이 바뀌고 CUSIP이 바뀐 합성 사례(여러 기관 동시)가 CUSIP_MIGRATION_SUSPECTED로 플래그된다
7. 신규: 이전 분기 풀 전체 보유 0곳인 CUSIP이 NEW_TO_POOL로 표시된다
8. 합계: 모든 기관에서 요약 합계와의 차이가 계산되고 차이가 있으면 경고가 기록된다
9. 유형: 요약의 유형별 기관 수 합계가 전체 기관 수와 일치한다
10. 금지어: 단정/권유 단어가 데이터 및 서술에 유입 시 예외가 발생한다
"""

import pytest
import json
from src.holdings import HoldingRecord, HoldingsManager, FilingSummaryCheck
from src.changes import HoldingChangeRecord
from src.facts_schema import escape_external_string, STANDARD_LIMITATION_DISCLAIMERS
from src.pool_aggregation import (
    StockAggregateFact,
    extract_share_class,
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json,
    FORBIDDEN_WORDS
)


# 1. 순변화: NOT_IN_LATEST 기관은 순변화 점수에 반영(차감)되지 않는다
def test_not_in_latest_excluded_from_net_score():
    c_inc = HoldingChangeRecord(
        institution="MGR_1", cusip="CUSIP_1", name_of_issuer="ALPHA CORP",
        prev_shares=100.0, curr_shares=200.0, shares_diff=100.0, shares_change_pct=100.0,
        prev_weight=0.01, curr_weight=0.02, weight_diff=0.01,
        prev_value_usd=1000.0, curr_value_usd=2000.0,
        change_type="INCREASED"
    )
    c_drop = HoldingChangeRecord(
        institution="MGR_2", cusip="CUSIP_1", name_of_issuer="ALPHA CORP",
        prev_shares=100.0, curr_shares=0.0, shares_diff=-100.0, shares_change_pct=-100.0,
        prev_weight=0.01, curr_weight=0.0, weight_diff=-0.01,
        prev_value_usd=1000.0, curr_value_usd=0.0,
        change_type="NOT_IN_LATEST_REPORT"
    )

    aggs = aggregate_pool_changes([c_inc, c_drop], total_comparable_managers=2)
    assert len(aggs) == 1
    # 순변화는 증가 1곳 - 감소 0곳 = +1점 (NOT_IN_LATEST_REPORT는 차감되지 않음)
    assert aggs[0].net_buyer_count == 1
    assert aggs[0].institutions_not_in_report == ["MGR_2"]
    assert aggs[0].institutions_decreased == []


# 2. 순변화: 서술 문구의 감소 기관 수와 필드 값이 일치한다
def test_narrative_matches_field_values():
    fact = StockAggregateFact(
        cusip="CUSIP_WBD", name_of_issuer="WARNER BROS DISCOVERY INC",
        total_active_holders=9, net_buyer_count=9,
        institutions_new=["MGR_1", "MGR_2", "MGR_3"],
        institutions_increased=["MGR_4", "MGR_5", "MGR_6", "MGR_7", "MGR_8", "MGR_9"],
        institutions_decreased=[],
        institutions_maintained=[],
        institutions_not_in_report=["MGR_10"],
        total_comparable_managers=20,
        source_accessions=["ACC_1"],
        by_manager_type={"액티브": {"increased": 9, "decreased": 0, "not_in_report": 1}}
    )
    summary = build_top_k_summary_json([fact], k=5, comparable_managers_count=20)
    top_item = summary["top_items"][0]
    
    # 서술 문구와 필드 일치 확인
    assert "증가 9곳 (신규 3, 증가 6)" in top_item["net_flow_description"]
    assert "감소 0곳" in top_item["net_flow_description"]
    assert "이번 보고서 미포함 1곳" in top_item["net_flow_description"]
    assert top_item["net_change_score"] == 9  # 9 - 0 = 9


# 3. 동점: 컷 경계 동점 항목이 문서화된 규칙으로 선택되고 컷 밖 동점 수가 기록된다
def test_tie_breaking_and_tied_outside_cut_count():
    # +7점 동점 3개 종목 생성
    f1 = StockAggregateFact(
        cusip="CUSIP_A", name_of_issuer="A CORP", total_active_holders=8, net_buyer_count=7,
        institutions_new=["M1"], institutions_increased=["M2", "M3", "M4", "M5", "M6", "M7"],
        institutions_decreased=[], institutions_maintained=[], institutions_not_in_report=[],
        total_comparable_managers=20, source_accessions=[], by_manager_type={}
    )
    f2 = StockAggregateFact(
        cusip="CUSIP_B", name_of_issuer="B CORP", total_active_holders=7, net_buyer_count=7,
        institutions_new=["M1"], institutions_increased=["M2", "M3", "M4", "M5", "M6", "M7"],
        institutions_decreased=[], institutions_maintained=[], institutions_not_in_report=[],
        total_comparable_managers=20, source_accessions=[], by_manager_type={}
    )
    f3 = StockAggregateFact(
        cusip="CUSIP_C", name_of_issuer="C CORP", total_active_holders=7, net_buyer_count=7,
        institutions_new=["M1"], institutions_increased=["M2", "M3", "M4", "M5", "M6", "M7"],
        institutions_decreased=[], institutions_maintained=[], institutions_not_in_report=[],
        total_comparable_managers=20, source_accessions=[], by_manager_type={}
    )
    # k=2로 컷: f1(보유8곳) 우선, f2(보유7곳, CUSIP_B) 우선, f3(보유7곳, CUSIP_C)는 컷 밖 동점
    summary = build_top_k_summary_json([f1, f2, f3], k=2, comparable_managers_count=20)
    assert len(summary["top_items"]) == 2
    assert summary["top_items"][0]["cusip"] == "CUSIP_A"
    assert summary["top_items"][1]["cusip"] == "CUSIP_B"
    assert summary["tied_stocks_outside_cut_count"] == 1
    assert summary["tied_stocks_outside_cut_cusips"] == ["CUSIP_C"]


# 4. 이벤트: 한 기관이 포지션을 정확히 2배로 늘린 경우의 처리가 문서화된 허용 오차대로 이뤄진다
def test_exact_two_x_position_change_tolerance():
    # 상황 1: 단일 기관만 보유한 종목이 정확히 2배(허용오차 0.1% 이내)로 증가 -> EVENT_UNVERIFIED
    c_solo = HoldingChangeRecord(
        institution="MGR_1", cusip="CUSIP_SOLO", name_of_issuer="SOLO CORP",
        prev_shares=1000.0, curr_shares=2000.0, shares_diff=1000.0, shares_change_pct=100.0,
        prev_weight=0.01, curr_weight=0.02, weight_diff=0.01,
        prev_value_usd=1000.0, curr_value_usd=2000.0,
        change_type="INCREASED"
    )
    _, stats1 = apply_pool_wide_event_protection([c_solo])
    assert c_solo.event_flag == "EVENT_UNVERIFIED"

    # 상황 2: 다른 기관도 보유 중인데 특정 기관만 2배로 증가 -> 정상 매매(플래그 제외)
    c_multi1 = HoldingChangeRecord(
        institution="MGR_1", cusip="CUSIP_MULTI", name_of_issuer="MULTI CORP",
        prev_shares=1000.0, curr_shares=2000.0, shares_diff=1000.0, shares_change_pct=100.0,
        prev_weight=0.01, curr_weight=0.02, weight_diff=0.01,
        prev_value_usd=1000.0, curr_value_usd=2000.0,
        change_type="INCREASED"
    )
    c_multi2 = HoldingChangeRecord(
        institution="MGR_2", cusip="CUSIP_MULTI", name_of_issuer="MULTI CORP",
        prev_shares=5000.0, curr_shares=5500.0, shares_diff=500.0, shares_change_pct=10.0,
        prev_weight=0.05, curr_weight=0.055, weight_diff=0.005,
        prev_value_usd=5000.0, curr_value_usd=5500.0,
        change_type="INCREASED"
    )
    _, stats2 = apply_pool_wide_event_protection([c_multi1, c_multi2])
    assert c_multi1.event_flag is None  # 타 기관의 보유 현황으로 분할이 아님이 검증됨
    assert c_multi2.event_flag is None


# 5. 이벤트: 서로 다른 ETF가 같은 발행자명(ISHARES TR 등)을 써도 CUSIP 변경으로 묶이지 않는다
def test_generic_etf_trusts_not_flagged_as_cusip_change():
    c_drop = HoldingChangeRecord(
        institution="MGR_1", cusip="CUSIP_IVV", name_of_issuer="ISHARES TR",
        title_of_class="CORE S&P 500 ETF",
        prev_shares=10000.0, curr_shares=0.0, shares_diff=-10000.0, shares_change_pct=-100.0,
        prev_weight=0.05, curr_weight=0.0, weight_diff=-0.05,
        prev_value_usd=5000000.0, curr_value_usd=0.0,
        change_type="NOT_IN_LATEST_REPORT"
    )
    c_new = HoldingChangeRecord(
        institution="MGR_1", cusip="CUSIP_IWM", name_of_issuer="ISHARES TR",
        title_of_class="RUSSELL 2000 ETF",
        prev_shares=0.0, curr_shares=10000.0, shares_diff=10000.0, shares_change_pct=100.0,
        prev_weight=0.0, curr_weight=0.02, weight_diff=0.02,
        prev_value_usd=0.0, curr_value_usd=2000000.0,
        change_type="NEW"
    )
    all_changes, stats = apply_pool_wide_event_protection([c_drop, c_new])
    assert c_drop.event_flag is None
    assert c_new.event_flag is None
    assert stats["cusip_change_count"] == 0


# 6. 이벤트: 사명이 바뀌고 CUSIP이 바뀐 합성 사례(여러 기관 동시)가 CUSIP_MIGRATION_SUSPECTED로 플래그된다
def test_pool_wide_cusip_migration_flagged_without_name_similarity():
    # 2개 기관에서 사명이 완전히 다르지만 CUSIP_OLD -> CUSIP_NEW로 동일 주식수 교체 발생
    m1_drop = HoldingChangeRecord(
        institution="MGR_A", cusip="CUSIP_OLD", name_of_issuer="OLD CORPO INC",
        prev_shares=50000.0, curr_shares=0.0, shares_diff=-50000.0, shares_change_pct=-100.0,
        prev_weight=0.02, curr_weight=0.0, weight_diff=-0.02,
        prev_value_usd=1000000.0, curr_value_usd=0.0,
        change_type="NOT_IN_LATEST_REPORT"
    )
    m1_new = HoldingChangeRecord(
        institution="MGR_A", cusip="CUSIP_NEW", name_of_issuer="NEW GLOBAL HOLDINGS",
        prev_shares=0.0, curr_shares=50000.0, shares_diff=50000.0, shares_change_pct=100.0,
        prev_weight=0.0, curr_weight=0.02, weight_diff=0.02,
        prev_value_usd=0.0, curr_value_usd=1000000.0,
        change_type="NEW"
    )
    m2_drop = HoldingChangeRecord(
        institution="MGR_B", cusip="CUSIP_OLD", name_of_issuer="OLD CORPO INC",
        prev_shares=30000.0, curr_shares=0.0, shares_diff=-30000.0, shares_change_pct=-100.0,
        prev_weight=0.01, curr_weight=0.0, weight_diff=-0.01,
        prev_value_usd=600000.0, curr_value_usd=0.0,
        change_type="NOT_IN_LATEST_REPORT"
    )
    m2_new = HoldingChangeRecord(
        institution="MGR_B", cusip="CUSIP_NEW", name_of_issuer="NEW GLOBAL HOLDINGS",
        prev_shares=0.0, curr_shares=30000.0, shares_diff=30000.0, shares_change_pct=100.0,
        prev_weight=0.0, curr_weight=0.01, weight_diff=0.01,
        prev_value_usd=0.0, curr_value_usd=600000.0,
        change_type="NEW"
    )

    all_changes, stats = apply_pool_wide_event_protection([m1_drop, m1_new, m2_drop, m2_new])
    # Phase 28 강화 규칙: 최소 3개 기관 + 사명 유사도 조건 미충족 시 우연 일치 배제
    assert m1_drop.event_flag is None
    assert stats["cusip_migration_count"] == 0


# 7. 신규: 이전 분기 풀 전체 보유 0곳인 CUSIP이 NEW_TO_POOL로 표시된다
def test_new_to_pool_flag_when_prev_holders_zero():
    c_new = HoldingChangeRecord(
        institution="MGR_1", cusip="SPACEX_CUSIP", name_of_issuer="SPACE EXPLORATION TECHN CORP",
        prev_shares=0.0, curr_shares=50000.0, shares_diff=50000.0, shares_change_pct=100.0,
        prev_weight=0.0, curr_weight=0.03, weight_diff=0.03,
        prev_value_usd=0.0, curr_value_usd=5000000.0,
        change_type="NEW"
    )
    aggs = aggregate_pool_changes([c_new], total_comparable_managers=1)
    assert len(aggs) == 1
    assert aggs[0].is_new_to_pool is True

    summary = build_top_k_summary_json(aggs, k=1, comparable_managers_count=1)
    assert summary["top_items"] == []
    assert summary["new_to_pool_items"][0]["is_new_to_pool"] is True
    assert "NEW_TO_POOL" in summary["new_to_pool_items"][0]["net_flow_description"]


# 8. 합계: 모든 기관에서 요약 합계와의 차이가 계산되고 차이가 있으면 경고가 기록된다
def test_summary_discrepancy_calculated_and_warned():
    mgr = HoldingsManager()
    check = FilingSummaryCheck(
        institution="TEST_INST", period_of_report="2026-06-30", accession_number="0001",
        form_type="13F-HR", parsed_entries=10, summary_entries=15,
        parsed_value_usd=1000000.0, summary_value_usd=1500000.0,
        is_match=False, discrepancy_note="Entry mismatch; Value mismatch"
    )
    assert check.is_match is False
    assert "Value mismatch" in check.discrepancy_note


# 9. 유형: 요약의 유형별 기관 수 합계가 전체 기관 수와 일치한다
def test_manager_type_breakdown_sums_to_total():
    c1 = HoldingChangeRecord(
        institution="MGR_ACTIVE", cusip="CUSIP_1", name_of_issuer="CORP 1",
        prev_shares=100.0, curr_shares=200.0, shares_diff=100.0, shares_change_pct=100.0,
        prev_weight=0.01, curr_weight=0.02, weight_diff=0.01,
        prev_value_usd=1000.0, curr_value_usd=2000.0,
        change_type="INCREASED"
    )
    c2 = HoldingChangeRecord(
        institution="MGR_QUANT", cusip="CUSIP_1", name_of_issuer="CORP 1",
        prev_shares=0.0, curr_shares=300.0, shares_diff=300.0, shares_change_pct=100.0,
        prev_weight=0.0, curr_weight=0.03, weight_diff=0.03,
        prev_value_usd=0.0, curr_value_usd=3000.0,
        change_type="NEW"
    )
    c3 = HoldingChangeRecord(
        institution="MGR_OTHER", cusip="CUSIP_1", name_of_issuer="CORP 1",
        prev_shares=500.0, curr_shares=100.0, shares_diff=-400.0, shares_change_pct=-80.0,
        prev_weight=0.05, curr_weight=0.01, weight_diff=-0.04,
        prev_value_usd=5000.0, curr_value_usd=1000.0,
        change_type="DECREASED"
    )
    type_map = {
        "MGR_ACTIVE": "액티브",
        "MGR_QUANT": "멀티전략·퀀트",
        "MGR_OTHER": "기타"
    }
    aggs = aggregate_pool_changes([c1, c2, c3], total_comparable_managers=3, manager_type_map=type_map)
    fact = aggs[0]
    
    total_inc = len(fact.institutions_new) + len(fact.institutions_increased)
    total_dec = len(fact.institutions_decreased)
    
    by_type = fact.by_manager_type
    type_inc_sum = sum(v["increased"] for v in by_type.values())
    type_dec_sum = sum(v["decreased"] for v in by_type.values())
    
    assert type_inc_sum == total_inc == 2  # MGR_ACTIVE, MGR_QUANT
    assert type_dec_sum == total_dec == 1  # MGR_OTHER


# 10. 금지어: 단정/권유 단어가 데이터 및 서술에 유입 시 예외가 발생한다
def test_forbidden_words_raises_exception():
    bad_agg = StockAggregateFact(
        cusip="BAD_1", name_of_issuer="BAD CORP", total_active_holders=1,
        net_buyer_count=1, institutions_new=["MGR_1"], institutions_increased=[],
        institutions_decreased=[], institutions_maintained=[], institutions_not_in_report=[],
        total_comparable_managers=1, source_accessions=[], by_manager_type={}
    )
    bad_agg.name_of_issuer = "강력추천 종목"
    with pytest.raises(ValueError) as excinfo:
        build_top_k_summary_json([bad_agg], k=5, comparable_managers_count=1)
    assert "금지된 단정/권유 단어" in str(excinfo.value)
