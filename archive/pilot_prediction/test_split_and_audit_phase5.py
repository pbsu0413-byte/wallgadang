"""
Phase 5 TDD Test Suite:
1. N_train + N_embargo + N_test = N_total 분할 보존 항등식 검증
2. Embargo 구간에 샘플이 존재함을 검증 (N_embargo > 0)
3. 엄격한 시간 제약: max(label_end_train) + 10일 <= min(entry_test)
4. 분기별 유니버스 변동(신규 편입/편출 종목 수) 산출 검증
5. 가격 누락 종목 로깅 (price_missing.csv 생성) 검증
6. 가격 누락률 5% 초과 시 품질 게이트 실패 검증
7. OpenFIGI 통화 접미사/비주식 티커 필터링 검증
8. 기관 현황 테이블 행 수 == institutions.yaml 기관 수 (21) 일치 검증
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path
from unittest.mock import patch, MagicMock

from src.models import (
    time_series_purged_embargo_split_strict,
    time_series_quarterly_embargo_split,
    evaluate_model_on_stock_quarter_pairs
)
from src.identifiers import (
    calculate_quarterly_universe_dynamics,
    filter_non_equity_tickers,
    build_institution_quarter_matrix
)
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure


# 1. 분할 보존 항등식: N_train + N_embargo + N_test == N_total
def test_quarterly_embargo_split_partition_equation():
    # 2024Q1 ~ 2026Q2 총 10개 분기
    quarters = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1", "2026Q2"]
    rows = []
    for q in quarters:
        for i in range(100):
            rows.append({
                "quarter": q,
                "ticker": f"TICKER_{i}",
                "effective_entry_date": pd.to_datetime("2024-02-15") if "2024" in q else pd.to_datetime("2026-02-15"),
                "target_end_date": pd.to_datetime("2024-05-15") if "2024" in q else pd.to_datetime("2026-05-15"),
                "target_is_outperform": 1
            })
    df = pd.DataFrame(rows)
    
    train_df, embargo_df, test_df = time_series_quarterly_embargo_split(
        df,
        quarter_col="quarter",
        test_quarters=["2026Q2"],
        embargo_quarters=["2026Q1"]
    )
    
    n_train = len(train_df)
    n_embargo = len(embargo_df)
    n_test = len(test_df)
    n_total = len(df)

    assert n_train + n_embargo + n_test == n_total
    assert n_train == 800
    assert n_embargo == 100
    assert n_test == 100


# 2. 엠바고 구간 실제 분리 검증 (N_embargo > 0)
def test_embargo_pairs_exist_and_isolated():
    df = pd.DataFrame({
        "quarter": ["2025Q4", "2026Q1", "2026Q2"],
        "ticker": ["AAPL", "AAPL", "AAPL"],
        "effective_entry_date": pd.to_datetime(["2025-11-15", "2026-02-15", "2026-05-15"]),
        "target_end_date": pd.to_datetime(["2026-02-13", "2026-05-16", "2026-08-14"]),
        "target_is_outperform": [1, 0, 1]
    })
    train_df, embargo_df, test_df = time_series_quarterly_embargo_split(
        df,
        quarter_col="quarter",
        test_quarters=["2026Q2"],
        embargo_quarters=["2026Q1"]
    )
    assert len(embargo_df) > 0
    assert "2026Q1" in embargo_df["quarter"].values
    assert "2026Q1" not in train_df["quarter"].values
    assert "2026Q1" not in test_df["quarter"].values


# 3. 엄격한 시간 제약: max(label_end_train) + 10일 <= min(entry_test)
def test_strict_temporal_embargo_constraint():
    # 학습 세트의 최대 라벨 종료일과 테스트 세트의 최초 진입일 사이 10일 이상 간격 확인
    df = pd.DataFrame({
        "quarter": ["2025Q4", "2026Q1", "2026Q2"],
        "ticker": ["AAPL", "AAPL", "AAPL"],
        "effective_entry_date": pd.to_datetime(["2025-11-17", "2026-02-18", "2026-05-18"]),
        "target_end_date": pd.to_datetime(["2026-02-15", "2026-05-19", "2026-08-16"]),
        "target_is_outperform": [1, 0, 1]
    })
    train_df, embargo_df, test_df = time_series_quarterly_embargo_split(
        df,
        quarter_col="quarter",
        test_quarters=["2026Q2"],
        embargo_quarters=["2026Q1"]
    )
    max_train_label_end = train_df["target_end_date"].max()
    min_test_entry = test_df["effective_entry_date"].min()
    
    # 2026-02-15 + 10일 <= 2026-05-18 (약 82일 차이로 충분히 격리됨)
    margin = min_test_entry - max_train_label_end
    assert margin.days >= 10


# 4. 분기별 유니버스 변동(신규 편입/편출 종목 수) 산출 검증
def test_calculate_quarterly_universe_dynamics():
    df = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q1", "2024Q2", "2024Q2", "2024Q2"],
        "ticker": ["AAPL", "MSFT", "AAPL", "MSFT", "NVDA"]
    })
    dynamics_df = calculate_quarterly_universe_dynamics(df)
    assert len(dynamics_df) == 2
    q1 = dynamics_df.loc[dynamics_df["quarter"] == "2024Q1"].iloc[0]
    q2 = dynamics_df.loc[dynamics_df["quarter"] == "2024Q2"].iloc[0]
    
    assert q1["total_universe"] == 2
    assert q1["added"] == 2
    assert q1["dropped"] == 0
    
    assert q2["total_universe"] == 3
    assert q2["added"] == 1  # NVDA added
    assert q2["dropped"] == 0


# 5. 가격 누락 종목 로깅 검증
def test_price_missing_logging(tmp_path):
    from src.prices import log_missing_prices
    missing_records = [
        {"ticker": "UNKNOWN1", "quarter": "2024Q1", "reason": "YFINANCE_EMPTY"},
        {"ticker": "UNKNOWN2", "quarter": "2024Q2", "reason": "INSUFFICIENT_HISTORY"}
    ]
    out_csv = tmp_path / "price_missing.csv"
    log_missing_prices(missing_records, out_csv)
    
    assert out_csv.exists()
    logged_df = pd.read_csv(out_csv)
    assert len(logged_df) == 2
    assert "UNKNOWN1" in logged_df["ticker"].values


# 6. 가격 누락률 5% 초과 시 품질 게이트 실패 검증
def test_quality_gate_fails_when_price_missing_rate_exceeds_threshold():
    gate = QualityGate(QualityGateConfig(
        max_price_missing_rate=0.05,
        min_value_coverage=0.90,
        min_quarterly_value_coverage=0.80,
        min_sample_count=1000,
        min_institution_count=20,
        min_quarters_count=10
    ))
    metrics_pass = {
        "overall_value_coverage": 0.95,
        "min_quarterly_value_coverage": 0.85,
        "sample_count": 1500,
        "institution_count": 20,
        "quarters_count": 10,
        "price_missing_rate": 0.02
    }
    passed, _ = gate.evaluate(metrics_pass)
    assert passed is True
    
    metrics_fail = {
        "overall_value_coverage": 0.95,
        "min_quarterly_value_coverage": 0.85,
        "sample_count": 1500,
        "institution_count": 20,
        "quarters_count": 10,
        "price_missing_rate": 0.08  # 8% > 5%
    }
    with pytest.raises(QualityGateFailure) as exc_info:
        gate.evaluate(metrics_fail, allow_low_quality=False)
    assert "가격 데이터 누락률 초과" in str(exc_info.value)


# 7. OpenFIGI 통화 접미사/비주식 티커 필터링 검증
def test_filter_non_equity_tickers():
    raw_map = {
        "037833100": "AAPL",
        "049468101": "TEAM1EUR",
        "00912X302": "ALGBP",
        "03753U106": "APLSUSD",
        "594918104": "MSFT"
    }
    filtered_map, rejected_map = filter_non_equity_tickers(raw_map)
    
    assert "AAPL" in filtered_map.values()
    assert "MSFT" in filtered_map.values()
    assert "TEAM1EUR" not in filtered_map.values()
    assert "ALGBP" not in filtered_map.values()
    assert "APLSUSD" not in filtered_map.values()
    assert len(rejected_map) == 3


# 8. 기관 현황 테이블 행 수 == institutions.yaml 기관 수 (21) 일치 검증
def test_institution_matrix_row_count_matches_config():
    import yaml
    config_path = Path("config/institutions.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    config_institutions = [i["name"] for i in config["institutions"]]
    
    # 21개 기관 확인
    assert len(config_institutions) == 21
    
    filings_log = []
    for inst in config_institutions:
        filings_log.append({
            "institution": inst,
            "quarter": "2024Q1",
            "status": "성공" if "BERKSHIRE" in inst else "공시없음",
            "mapped_items": 100 if "BERKSHIRE" in inst else 0,
            "mapped_tickers": 50 if "BERKSHIRE" in inst else 0
        })
    matrix_df = build_institution_quarter_matrix(filings_log, config_institutions, ["2024Q1"])
    assert len(matrix_df) == 21
    assert set(matrix_df.index) == set(config_institutions)
