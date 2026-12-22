import pytest
import pandas as pd
import numpy as np
from src.models import (
    time_series_train_test_split,
    train_baseline_model,
    train_logistic_regression,
    train_xgboost_model,
    evaluate_classification
)

@pytest.fixture
def synthetic_13f_dataset():
    """
    시간축 정렬된 합성 13F 피처 데이터셋 생성
    - 2021Q1부터 2023Q4까지의 분기 공시 데이터
    """
    np.random.seed(42)
    n = 200
    dates = pd.date_range(start='2021-01-01', periods=n, freq='4D')
    
    # 공시 전 Run-up이 너무 높으면 오히려 피로감으로 초과수익 확률이 낮아지는 경향 반영
    run_up = np.random.normal(0.05, 0.10, n)
    share_change = np.random.normal(0.10, 0.20, n)
    weight = np.random.uniform(0.01, 0.15, n)
    days_lag = np.random.randint(15, 45, n)
    
    # 초과수익 여부 (확률적 라벨 생성)
    logit = 0.5 * share_change - 0.8 * run_up + 1.2 * weight + np.random.normal(0, 0.2, n)
    prob = 1 / (1 + np.exp(-logit))
    y = (prob > 0.5).astype(int)
    
    df = pd.DataFrame({
        'filing_date': dates,
        'run_up': run_up,
        'share_change_pct': share_change,
        'weight_in_portfolio': weight,
        'days_lag': days_lag,
        'target_is_outperform': y
    })
    return df

def test_time_series_train_test_split_prevents_shuffling(synthetic_13f_dataset):
    """
    K-Fold의 미래 유출(Data Leakage)을 방지하고 시간 순서대로만 분할되는지 검증
    """
    train_df, test_df = time_series_train_test_split(
        synthetic_13f_dataset, date_col='filing_date', test_ratio=0.2
    )
    # train의 마지막 날짜가 test의 첫 날짜보다 항상 이전이어야 함
    assert train_df['filing_date'].max() < test_df['filing_date'].min()
    assert len(train_df) + len(test_df) == len(synthetic_13f_dataset)

def test_model_hierarchy_comparison(synthetic_13f_dataset):
    """
    실험 계층 검증:
    1. Baseline (항상 다수 클래스 또는 단순 비중 예측)
    2. Logistic Regression
    3. XGBoost
    각 모델이 학습 및 예측 확률(Predict_proba)을 올바르게 출력하는지 검증
    """
    train_df, test_df = time_series_train_test_split(synthetic_13f_dataset, 'filing_date', 0.2)
    feature_cols = ['run_up', 'share_change_pct', 'weight_in_portfolio', 'days_lag']
    
    X_train, y_train = train_df[feature_cols], train_df['target_is_outperform']
    X_test, y_test = test_df[feature_cols], test_df['target_is_outperform']
    
    # 1. Baseline
    base_model = train_baseline_model(X_train, y_train)
    base_probs = base_model.predict_proba(X_test)
    assert len(base_probs) == len(X_test)
    
    # 2. Logistic Regression
    lr_model = train_logistic_regression(X_train, y_train)
    lr_probs = lr_model.predict_proba(X_test)[:, 1]
    lr_metrics = evaluate_classification(y_test, lr_probs)
    assert "roc_auc" in lr_metrics
    assert "precision" in lr_metrics
    assert "recall" in lr_metrics
    
    # 3. XGBoost
    xgb_model = train_xgboost_model(X_train, y_train)
    xgb_probs = xgb_model.predict_proba(X_test)[:, 1]
    xgb_metrics = evaluate_classification(y_test, xgb_probs)
    assert "roc_auc" in xgb_metrics
    assert 0.0 <= xgb_metrics["roc_auc"] <= 1.0
