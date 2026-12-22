"""
4단계 수집 정합성 및 평가 단위 정정 TDD 테스트 스위트.
- 1. 수집 현황: 기관 조기 탈출·시간 초과로 미시도된 칸이 매트릭스에 "미시도"로 표시됨
- 2. 수집 현황: 시간 제한 초과로 중단되면 리포트 최상단에 불완전 수집 경고가 삽입됨
- 3. 라벨 성숙: 라벨 종료일이 가격 마지막 날짜를 넘는 쌍은 성숙으로 집계되지 않음
- 4. 평가 단위: 기관 3곳이 같은 종목을 보유해도 평가 샘플은 1건 (종목-분기 쌍 단위 평가)
- 5. 평가 단위: 결과 표에 모델 이름과 쌍 수가 포함됨
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path
from unittest.mock import patch, MagicMock

from src.identifiers import (
    calculate_sample_statistics, filter_unmatured_labels,
    build_institution_quarter_matrix
)
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure
from src.models import (
    quarterly_evaluation_metrics,
    evaluate_model_on_stock_quarter_pairs
)


# 1. 수집 현황: 기관 조기 탈출·시간 초과로 미시도된 칸이 매트릭스에 "미시도"로 표시됨
def test_institution_quarter_matrix_shows_unattempted_and_status():
    filings_log = [
        {"institution": "INST_A", "quarter": "2024Q1", "status": "성공", "mapped_items": 120, "mapped_tickers": 80},
        {"institution": "INST_A", "quarter": "2024Q2", "status": "404", "mapped_items": 0, "mapped_tickers": 0},
        {"institution": "INST_B", "quarter": "2024Q1", "status": "시간초과_미시도", "mapped_items": 0, "mapped_tickers": 0},
    ]
    institutions = ["INST_A", "INST_B"]
    quarters = ["2024Q1", "2024Q2"]

    matrix_df = build_institution_quarter_matrix(filings_log, institutions, quarters)
    assert matrix_df.loc["INST_A", "2024Q1"] == "성공 (80종목/120행)"
    assert matrix_df.loc["INST_A", "2024Q2"] == "404"
    assert matrix_df.loc["INST_B", "2024Q1"] == "시간초과_미시도"
    assert matrix_df.loc["INST_B", "2024Q2"] == "공시없음"


# 2. 수집 현황: 시간 제한 초과로 중단되면 리포트 최상단에 불완전 수집 경고가 삽입됨
def test_incomplete_collection_warning_injected():
    gate = QualityGate(QualityGateConfig())
    metrics = {
        "overall_value_coverage": 0.92,
        "sample_count": 1000,
        "is_collection_incomplete": True,
        "incomplete_reason": "MAX_RUNTIME_EXCEEDED"
    }
    passed, warnings = gate.evaluate(metrics, allow_low_quality=True)
    assert passed is True
    assert any("불완전 수집 경고: 실행 시간 초과" in w for w in warnings)


# 3. 라벨 성숙: 라벨 종료일이 가격 마지막 날짜를 넘는 쌍은 성숙으로 집계되지 않음
def test_label_maturity_strictly_checks_latest_price_date():
    latest_price_date = pd.to_datetime("2026-11-11")
    df = pd.DataFrame({
        "ticker": ["AAPL", "MSFT"],
        "effective_entry_date": pd.to_datetime(["2026-05-15", "2026-08-15"]),
        # 2026-05-15 + 90일 = 2026-08-13 (<= 2026-11-11: 성숙)
        # 2026-08-15 + 90일 = 2026-11-13 (> 2026-11-11: 미성숙!)
        "target_end_date": pd.to_datetime(["2026-08-13", "2026-11-13"]),
    })
    matured_df, unmatured_df = filter_unmatured_labels(df, as_of_date=latest_price_date)
    assert len(matured_df) == 1
    assert matured_df.iloc[0]["ticker"] == "AAPL"
    assert len(unmatured_df) == 1
    assert unmatured_df.iloc[0]["ticker"] == "MSFT"


# 4. 평가 단위: 기관 3곳이 같은 종목을 보유해도 평가 샘플은 1건 (종목-분기 쌍 단위 평가)
def test_evaluation_on_stock_quarter_pairs_deduplicates_institutions():
    # 동일한 2024Q1 분기에 3개 기관이 모두 AAPL을 보유한 케이스
    df = pd.DataFrame({
        "institution": ["BERKSHIRE", "CITADEL", "TWO_SIGMA"],
        "quarter": ["2024Q1", "2024Q1", "2024Q1"],
        "ticker": ["AAPL", "AAPL", "AAPL"],
        "run_up": [0.05, 0.05, 0.05],
        "weight": [0.40, 0.02, 0.01],
        "target_is_outperform": [1, 1, 1],
        "prob": [0.65, 0.65, 0.65]
    })
    # 종목-분기 쌍 집계 후 평가
    eval_samples = evaluate_model_on_stock_quarter_pairs(df)
    # 3개 기관 행이 1개의 종목-분기 쌍으로 축소되어야 함
    assert len(eval_samples) == 1
    assert eval_samples.iloc[0]["ticker"] == "AAPL"


# 5. 평가 단위: 결과 표에 모델 이름과 쌍 수가 포함됨
def test_evaluation_table_includes_model_name_and_pair_count():
    y_true = pd.Series([1, 0, 1, 0, 1, 0, 1, 0, 1, 0])
    y_prob = np.array([0.7, 0.3, 0.6, 0.4, 0.8, 0.2, 0.7, 0.3, 0.6, 0.4])
    quarters = pd.Series(["2024Q1"] * 10)

    res_df = quarterly_evaluation_metrics(
        y_true=y_true,
        y_prob=y_prob,
        quarters=quarters,
        model_name="XGBoost Classifier"
    )
    assert "model_name" in res_df.columns
    assert "pair_count" in res_df.columns
    assert res_df.iloc[0]["model_name"] == "XGBoost Classifier"
    assert res_df.iloc[0]["pair_count"] == 10
