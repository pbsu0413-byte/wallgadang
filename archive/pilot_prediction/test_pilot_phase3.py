"""
3단계 파일럿 구간 확정 및 표본 통계 정정 TDD 테스트 스위트.
- 1. 표본 집계: 같은 분기·같은 종목을 여러 기관이 보유해도 종목-분기 쌍은 1건으로 계산됨
- 2. 표본 집계: 고유 종목 수와 종목-분기 쌍 수가 서로 다른 값으로 출력됨 (합성 데이터 검증)
- 3. 커버리지: 건수 기준과 금액 기준이 다르게 계산됨
- 4. 구간 설정: analysis_start/end 밖의 분기는 데이터셋에 포함되지 않음
- 5. 구간 설정: 구간 선정 로직이 수익률·모델 성과 데이터에 접근하지 않음
- 6. 라벨 미완성: 진입일 이후 3개월이 완성되지 않은 분기는 학습·평가에서 제외됨
- 7. 품질 게이트: 최소 분기 수(20분기) 미달 시 기본 실행은 예외로 중단됨
- 8. 품질 게이트: 우회 실행 시 출력 파일명에 PILOT이 붙고 정식 경로에는 쓰이지 않음
- 9. 품질 게이트: 우회 실행 리포트 최상단에 파일럿 경고 문구가 삽입됨
- 10. 분할: 같은 분기의 샘플이 학습과 테스트에 동시에 존재하지 않음 (분기 단위 분할)
- 11. 평가: 분기별 지표 표가 출력되고, 양성 비율이 극단적인 분기는 "산출 불가"로 표시됨
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path

from src.identifiers import calculate_sample_statistics, filter_by_analysis_window, filter_unmatured_labels
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure
from src.models import quarterly_evaluation_metrics, time_series_quarterly_split


# 1. 표본 집계: 같은 분기·같은 종목을 여러 기관이 보유해도 종목-분기 쌍은 1건으로 계산
def test_stock_quarter_pairs_deduplicate_multiple_institutions():
    # 2개 기관이 2024Q1에 모두 AAPL을 보유하고 있는 경우
    raw_df = pd.DataFrame({
        "institution": ["INST_A", "INST_B", "INST_A"],
        "quarter": ["2024Q1", "2024Q1", "2024Q2"],
        "ticker": ["AAPL", "AAPL", "AAPL"],
        "effective_entry_date": pd.to_datetime(["2024-02-15", "2024-02-15", "2024-05-15"]),
        "target_end_date": pd.to_datetime(["2024-05-15", "2024-05-15", "2024-08-15"]),
        "has_matured_label": [True, True, True]
    })
    stats = calculate_sample_statistics(raw_df)
    assert stats["raw_records"] == 3
    assert stats["unique_tickers"] == 1
    # 2024Q1 AAPL 1건 + 2024Q2 AAPL 1건 = 총 2건
    assert stats["stock_quarter_pairs"] == 2


# 2. 표본 집계: 고유 종목 수와 종목-분기 쌍 수가 서로 다른 값으로 출력됨
def test_unique_tickers_differs_from_stock_quarter_pairs():
    raw_df = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q2", "2024Q3", "2024Q1"],
        "ticker": ["AAPL", "AAPL", "AAPL", "MSFT"],
        "effective_entry_date": pd.to_datetime(["2024-02-15", "2024-05-15", "2024-08-15", "2024-02-15"]),
        "target_end_date": pd.to_datetime(["2024-05-15", "2024-08-15", "2024-11-15", "2024-05-15"]),
        "has_matured_label": [True, True, True, True]
    })
    stats = calculate_sample_statistics(raw_df)
    assert stats["unique_tickers"] == 2  # AAPL, MSFT
    assert stats["stock_quarter_pairs"] == 4  # 4쌍
    assert stats["unique_tickers"] != stats["stock_quarter_pairs"]


# 3. 커버리지: 건수 기준과 금액 기준이 다르게 계산됨
def test_count_and_value_coverage_distinct_in_v3():
    from src.identifiers import calculate_mapping_coverage
    holdings = pd.DataFrame({
        "cusip": ["A", "B", "C"],
        "name_of_issuer": ["A", "B", "C"],
        "value_usd": [800.0, 100.0, 100.0],
        "quarter": ["2024Q1"] * 3,
        "is_13f_eligible": [True] * 3
    })
    mapped = {"A": "AAPL"}
    cov = calculate_mapping_coverage(holdings, mapped)
    assert cov["count_coverage"] == pytest.approx(1/3, rel=1e-3)
    assert cov["value_coverage"] == pytest.approx(0.80, rel=1e-3)


# 4. 구간 설정: analysis_start/end 밖의 분기는 데이터셋에 포함되지 않음
def test_filter_by_analysis_window():
    df = pd.DataFrame({
        "quarter": ["2023Q4", "2024Q1", "2024Q2", "2025Q1"],
        "ticker": ["A", "B", "C", "D"]
    })
    filtered = filter_by_analysis_window(df, start_quarter="2024Q1", end_quarter="2024Q2")
    assert set(filtered["quarter"]) == {"2024Q1", "2024Q2"}
    assert "2023Q4" not in filtered["quarter"].values
    assert "2025Q1" not in filtered["quarter"].values


# 5. 구간 설정: 구간 선정 로직이 수익률·모델 성과 데이터에 접근하지 않음
def test_window_selection_rule_has_no_return_access():
    df = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q2"],
        "quarterly_value_coverage": [0.92, 0.91],
        "cagr_returns": [0.05, 0.08]
    })
    with pytest.raises(PermissionError, match="성과"):
        filter_by_analysis_window(df, start_quarter="2024Q1", end_quarter="2024Q2", check_clean=True)


# 6. 라벨 미완성: 진입일 이후 3개월이 완성되지 않은 분기는 학습·평가에서 제외
def test_filter_unmatured_labels():
    # 기준 시점이 2026-11-12라면, 2026-10-01 진입 종목은 2027-01-01에 3개월이 완성되므로 미완성
    current_time = pd.to_datetime("2026-11-12")
    df = pd.DataFrame({
        "ticker": ["AAPL", "MSFT"],
        "effective_entry_date": pd.to_datetime(["2026-05-15", "2026-09-15"]),
        "target_end_date": pd.to_datetime(["2026-08-15", "2026-12-15"]),
    })
    matured_df, excluded_df = filter_unmatured_labels(df, as_of_date=current_time)
    assert len(matured_df) == 1
    assert matured_df.iloc[0]["ticker"] == "AAPL"
    assert len(excluded_df) == 1
    assert excluded_df.iloc[0]["ticker"] == "MSFT"


# 7. 품질 게이트: 최소 분기 수(기본 20분기) 미달 시 기본 실행은 예외로 중단됨
def test_quality_gate_fails_on_min_quarters():
    gate = QualityGate(QualityGateConfig(min_quarters_count=20))
    metrics = {
        "overall_value_coverage": 0.95,
        "min_quarterly_value_coverage": 0.85,
        "price_missing_rate": 0.02,
        "sample_count": 2000,
        "institution_count": 21,
        "quarters_count": 10  # 10 < 20 미달
    }
    with pytest.raises(QualityGateFailure, match="최소 분기 수"):
        gate.evaluate(metrics, allow_low_quality=False)


# 8. 품질 게이트: 우회 실행 시 출력 파일명에 PILOT이 붙고 정식 경로에는 쓰이지 않음
def test_quality_gate_pilot_filename_resolution():
    from src.quality_gate import resolve_output_dataset_path
    formal_path = Path("data/processed/dataset.parquet")
    
    # 우회 플래그 False -> 정식 경로
    p_formal = resolve_output_dataset_path(formal_path, allow_low_quality=False)
    assert p_formal.name == "dataset.parquet"
    
    # 우회 플래그 True -> PILOT 경로
    p_pilot = resolve_output_dataset_path(formal_path, allow_low_quality=True)
    assert p_pilot.name == "dataset_PILOT.parquet"


# 9. 품질 게이트: 우회 실행 리포트 최상단에 파일럿 경고 문구가 삽입됨
def test_quality_gate_pilot_warning_text():
    gate = QualityGate(QualityGateConfig(min_quarters_count=20))
    metrics = {
        "overall_value_coverage": 0.92,
        "min_quarterly_value_coverage": 0.85,
        "price_missing_rate": 0.02,
        "sample_count": 1500,
        "institution_count": 21,
        "quarters_count": 8
    }
    passed, warnings = gate.evaluate(metrics, allow_low_quality=True)
    assert passed is True
    assert any("파일럿 데이터셋: 분기 수" in w and "결론 도출용 아님" in w for w in warnings)


# 10. 분할: 같은 분기의 샘플이 학습과 테스트에 동시에 존재하지 않음 (분기 단위 분할)
def test_time_series_quarterly_split_no_leakage():
    df = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q1", "2024Q2", "2024Q2", "2024Q3", "2024Q4"],
        "ticker": ["A", "B", "A", "C", "B", "C"],
        "target_end_date": pd.to_datetime(["2024-05-15", "2024-05-15", "2024-08-15", "2024-08-15", "2024-11-15", "2025-02-15"]),
        "effective_entry_date": pd.to_datetime(["2024-02-15", "2024-02-15", "2024-05-15", "2024-05-15", "2024-08-15", "2024-11-15"]),
    })
    train_df, test_df = time_series_quarterly_split(df, test_quarters_count=1)
    train_q = set(train_df["quarter"])
    test_q = set(test_df["quarter"])
    # 분기 교집합이 없어야 함
    assert len(train_q.intersection(test_q)) == 0
    assert "2024Q4" in test_q
    assert "2024Q4" not in train_q


# 11. 평가: 분기별 지표 표가 출력되고, 양성 비율이 극단적인 분기는 "산출 불가"로 표시됨
def test_quarterly_evaluation_extreme_ratio():
    # 양성 비율 0% (모두 0)인 극단적 분기
    y_true = pd.Series([0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    y_prob = np.array([0.1] * 10)
    quarters = pd.Series(["2024Q1"] * 10)

    res_df = quarterly_evaluation_metrics(y_true, y_prob, quarters)
    assert len(res_df) == 1
    assert res_df.iloc[0]["roc_auc"] == "산출 불가"
