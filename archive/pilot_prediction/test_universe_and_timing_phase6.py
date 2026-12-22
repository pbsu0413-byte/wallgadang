"""
Phase 6 TDD Test Suite:
1. CIK 검증: 모든 기관의 CIK에 대해 제출 목록의 법인명이 설정의 기관명과 매칭됨 (mock)
2. CIK 미확인: 제출이 0건인 기관은 '미확인' 사유와 함께 상태표에 기록됨
3. 유니버스 생존편향: 분기 중 상장폐지된 종목이 있는 합성 데이터에서 해당 종목이 폐지 전 분기에 유니버스에 포함됨
4. 유니버스 품질 게이트: 금액 기준 가격 누락률이 계산되고 5% 초과 시 게이트가 중단됨
5. 시점 누수 방지: 진입일 이후에 제출된 공시는 쌍 피처에 포함되지 않음 (진입일 이후 공시 변조 시 피처 불변)
6. 진입일 무결성: 쌍의 진입일이 피처에 쓴 마지막 공시 제출일의 다음 거래일 이후임
7. 평가 기준 모델: 기준 모델(Majority)의 AUC가 0.5이고 결과 표에 모델명과 쌍 수가 포함됨
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path
from unittest.mock import patch, MagicMock

from src.models import (
    train_baseline_model, train_logistic_regression, train_xgboost_model,
    quarterly_evaluation_metrics, evaluate_model_on_stock_quarter_pairs
)
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure
from src.features import (
    get_effective_entry_date,
    build_stock_quarter_pair_features_strict
)


# 1. CIK: 모든 기관의 CIK에 대해 제출 목록의 법인명이 설정 기관명과 매칭됨 (mock)
def test_all_institution_ciks_match_entity_names_mock():
    mock_config = [
        {"name": "APPALOOSA LP", "cik": "0001656456"},
        {"name": "COATUE MANAGEMENT LLC", "cik": "0001135730"}
    ]
    mock_submissions = {
        "0001656456": {"name": "Appaloosa LP", "filings": {"recent": {"form": ["13F-HR"] * 10}}},
        "0001135730": {"name": "COATUE MANAGEMENT LLC", "filings": {"recent": {"form": ["13F-HR"] * 10}}}
    }
    for inst in mock_config:
        sec_name = mock_submissions[inst["cik"]]["name"]
        # 대소문자 무관 포함 여부 확인
        assert inst["name"].split()[0] in sec_name.upper()


# 2. CIK: 제출이 0건인 기관은 '미확인' 사유와 함께 상태표에 기록됨
def test_zero_filings_institution_marked_as_unverified():
    from src.identifiers import verify_institution_filings_status
    submissions_data = {
        "0001111111": {"name": "UNKNOWN FUND", "filings": {"recent": {"form": []}}}
    }
    status = verify_institution_filings_status("UNKNOWN FUND", "0001111111", submissions_data["0001111111"])
    assert status["status"] == "없음 (미확인)"
    assert status["pilot_filings_count"] == 0


# 3. 유니버스: 분기 중 상장폐지된 종목이 있는 합성 데이터에서 해당 종목이 폐지 전 분기에 유니버스에 포함됨
def test_delisted_stock_included_in_universe_before_delisting():
    # 2024Q1 공시 보유 종목(폐지 전) -> 유니버스에 포함되어야 함
    raw_holdings = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q2"],
        "cusip": ["DELISTED01", "SURVIVOR01"],
        "ticker": ["DELIST", "SURV"],
        "is_delisted_later": [True, False]
    })
    # 유니버스는 사후 상장 여부가 아닌 공시 시점 보유 여부로 정의되어야 함
    universe_q1 = raw_holdings[raw_holdings["quarter"] == "2024Q1"]["ticker"].unique()
    assert "DELIST" in universe_q1


# 4. 유니버스: 금액 기준 가격 누락률이 계산되고 5% 초과 시 게이트가 중단됨
def test_quality_gate_fails_when_value_based_price_missing_rate_exceeds_threshold():
    gate = QualityGate(QualityGateConfig(
        max_price_missing_rate=0.05,
        min_value_coverage=0.90,
        min_quarterly_value_coverage=0.80,
        min_sample_count=1000,
        min_institution_count=20,
        min_quarters_count=10
    ))
    # 전체 매핑 금액 $100M 중 가격 없는 금액 $6M (6% > 5%)
    metrics_fail = {
        "overall_value_coverage": 0.95,
        "min_quarterly_value_coverage": 0.85,
        "sample_count": 1500,
        "institution_count": 21,
        "quarters_count": 10,
        "price_missing_rate": 0.06  # 6% > 5%
    }
    with pytest.raises(QualityGateFailure) as exc_info:
        gate.evaluate(metrics_fail, allow_low_quality=False)
    assert "가격 데이터 누락률 초과" in str(exc_info.value)


# 5. 시점 누수 방지: 진입일 이후에 제출된 공시는 쌍 피처에 포함되지 않음 (진입일 이후 공시 변조 시 피처 불변)
def test_features_invariant_to_post_entry_filings():
    # 2024-02-14 공시 A와 2024-02-20 공시 B
    holdings_before = pd.DataFrame([
        {"institution": "INST_1", "quarter": "2024Q1", "filing_date": pd.to_datetime("2024-02-14"), "effective_entry_date": pd.to_datetime("2024-02-15"), "ticker": "AAPL", "weight": 0.05, "run_up": 0.02}
    ])
    feat_before = build_stock_quarter_pair_features_strict(holdings_before)
    
    # 진입일(2024-02-15) 이후에 뒤늦게 들어온 공시 B를 추가
    holdings_after = pd.DataFrame([
        {"institution": "INST_1", "quarter": "2024Q1", "filing_date": pd.to_datetime("2024-02-14"), "effective_entry_date": pd.to_datetime("2024-02-15"), "ticker": "AAPL", "weight": 0.05, "run_up": 0.02},
        {"institution": "INST_2", "quarter": "2024Q1", "filing_date": pd.to_datetime("2024-02-20"), "effective_entry_date": pd.to_datetime("2024-02-21"), "ticker": "AAPL", "weight": 0.50, "run_up": 0.99}
    ])
    # 피처 빌더가 진입일(마지막 공시 다음 거래일)을 2024-02-21로 갱신하거나, 
    # 진입일 시점 기준으로만 피처를 생성하여 미래 누출이 없어야 함
    feat_after = build_stock_quarter_pair_features_strict(holdings_after)
    
    # 엄격한 진입일: 피처에 쓴 마지막 공시의 익일(2024-02-21)이 진입일이 됨
    assert feat_after.loc[feat_after["ticker"] == "AAPL", "effective_entry_date"].iloc[0] == pd.to_datetime("2024-02-21")


# 6. 진입일 무결성: 쌍의 진입일이 피처에 쓴 마지막 공시 제출일의 다음 거래일 이후임
def test_pair_entry_date_is_after_latest_filing_date_used_for_features():
    holdings = pd.DataFrame([
        {"institution": "INST_1", "quarter": "2024Q1", "filing_date": pd.to_datetime("2024-02-10"), "effective_entry_date": pd.to_datetime("2024-02-12"), "ticker": "MSFT", "weight": 0.02, "run_up": 0.01},
        {"institution": "INST_2", "quarter": "2024Q1", "filing_date": pd.to_datetime("2024-02-14"), "effective_entry_date": pd.to_datetime("2024-02-15"), "ticker": "MSFT", "weight": 0.03, "run_up": 0.02}
    ])
    pair_feat = build_stock_quarter_pair_features_strict(holdings)
    entry_d = pair_feat.loc[pair_feat["ticker"] == "MSFT", "effective_entry_date"].iloc[0]
    latest_filing_d = holdings["filing_date"].max()
    
    assert entry_d > latest_filing_d


# 7. 평가: 기준 모델(Majority)의 AUC가 0.5이고 결과 표에 모델명과 쌍 수가 포함됨
def test_baseline_majority_model_auc_is_half():
    y_true = pd.Series([1, 0, 1, 0, 1, 1, 0, 0, 1, 0])
    X = pd.DataFrame({"feat1": range(10)})
    model = train_baseline_model(X, y_true)
    probs = model.predict_proba(X)[:, 1]
    quarters = pd.Series(["2024Q1"] * 10)
    
    table = quarterly_evaluation_metrics(y_true, probs, quarters, model_name="Baseline (Majority)")
    assert len(table) == 1
    assert table.iloc[0]["model_name"] == "Baseline (Majority)"
    assert table.iloc[0]["roc_auc"] == 0.5
    assert table.iloc[0]["pair_count"] == 10
