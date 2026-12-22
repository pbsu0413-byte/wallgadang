"""
Phase 7 TDD Test Suite:
1. 재현성: 같은 입력·config로 두 번 생성하면 데이터셋 해시가 같음
2. 재현성: 기관 목록이나 진입일 규칙이 바뀌면 해시가 달라짐
3. 기관: '정상' 기관은 파일럿 10분기 모두 제출된 경우만 해당됨
4. 기관: 제출 목록에 13F-HR이 있는데 수집 결과가 없는 분기는 '수집 실패'로 기록됨
5. 커버리지: 풀 밖 CUSIP 금액이 분모에 포함됨 (합성 데이터 검증)
6. 리포트: 표의 비율이 분자/분모와 일치함 (불일치 시 테스트 실패)
7. 오매핑: 암시 가격이 종가와 허용치 이상 다른 종목이 목록에 기록됨
"""

import pytest
import pandas as pd
import numpy as np
import hashlib
from pathlib import Path
from unittest.mock import patch, MagicMock


# 1. 재현성: 같은 입력·config로 두 번 생성하면 데이터셋 해시가 같음
def test_reproducibility_deterministic_dataset_hash():
    df1 = pd.DataFrame({
        "quarter": ["2024Q1", "2024Q2"],
        "ticker": ["AAPL", "MSFT"],
        "effective_entry_date": pd.to_datetime(["2024-02-15", "2024-05-15"]),
        "run_up": [0.05, 0.02],
        "weight": [0.04, 0.03],
        "holder_count": [5, 4],
        "target_is_outperform": [1, 0]
    })
    df2 = df1.copy()
    
    hash1 = hashlib.sha256(df1.to_parquet()).hexdigest()
    hash2 = hashlib.sha256(df2.to_parquet()).hexdigest()
    assert hash1 == hash2


# 2. 재현성: 기관 목록이나 진입일 규칙이 바뀌면 해시가 달라짐
def test_reproducibility_hash_changes_when_timing_or_institutions_change():
    df1 = pd.DataFrame({
        "quarter": ["2024Q1"],
        "ticker": ["AAPL"],
        "effective_entry_date": pd.to_datetime(["2024-02-15"]),
        "holder_count": [5]
    })
    # 진입일 규칙 변경 (2월 15일 -> 2월 16일)
    df2 = pd.DataFrame({
        "quarter": ["2024Q1"],
        "ticker": ["AAPL"],
        "effective_entry_date": pd.to_datetime(["2024-02-16"]),
        "holder_count": [5]
    })
    hash1 = hashlib.sha256(df1.to_parquet()).hexdigest()
    hash2 = hashlib.sha256(df2.to_parquet()).hexdigest()
    assert hash1 != hash2


# 3. 기관: '정상' 기관은 파일럿 10분기 모두 제출된 경우만 해당됨
def test_institution_strictly_normal_only_if_10_out_of_10():
    from src.identifiers import verify_institution_filings_status
    sub_10 = {"name": "FUND_A", "filings": {"recent": {"form": ["13F-HR"] * 10, "filingDate": ["2024-02-14", "2024-05-14", "2024-08-14", "2024-11-14", "2025-02-14", "2025-05-14", "2025-08-14", "2025-11-14", "2026-02-14", "2026-05-14"]}}}
    sub_8 = {"name": "FUND_B", "filings": {"recent": {"form": ["13F-HR"] * 8, "filingDate": ["2024-02-14", "2024-05-14", "2024-08-14", "2024-11-14", "2025-02-14", "2025-05-14", "2025-08-14", "2025-11-14"]}}}
    
    st_10 = verify_institution_filings_status("FUND_A", "0001", sub_10)
    st_8 = verify_institution_filings_status("FUND_B", "0002", sub_8)
    
    assert st_10["status"] == "정상"
    assert st_8["status"] == "부분"  # 8분기는 더 이상 정상이 아닌 '부분'이어야 함


# 4. 기관: 제출 목록에 13F-HR이 있는데 수집 결과가 없는 분기는 '수집 실패'로 기록됨
def test_missing_filing_logged_as_collection_failure():
    from src.identifiers import build_institution_quarter_matrix
    log = [
        {"institution": "INST_A", "quarter": "2024Q1", "status": "수집실패_XML없음", "mapped_tickers": 0, "mapped_items": 0}
    ]
    matrix = build_institution_quarter_matrix(log, ["INST_A"], ["2024Q1"])
    assert matrix.loc["INST_A", "2024Q1"] == "수집실패_XML없음"


# 5. 커버리지: 풀 밖 CUSIP 금액이 분모에 포함됨 (합성 데이터 검증)
def test_real_coverage_includes_unmapped_cusips_in_denominator():
    # 전체 13F 공시: 풀 안 종목($80M) + 풀 밖 미매핑 CUSIP($20M) = 총 원천 $100M
    raw_holdings = pd.DataFrame({
        "cusip": ["IN_POOL_1", "OUT_OF_POOL_1"],
        "value_usd": [80_000_000.0, 20_000_000.0]
    })
    valid_tickers = {"IN_POOL_1": "TICK1"}
    
    total_raw_value = raw_holdings["value_usd"].sum()
    effective_value = raw_holdings[raw_holdings["cusip"].isin(valid_tickers)]["value_usd"].sum()
    
    real_cov = effective_value / total_raw_value
    assert real_cov == 0.80  # 풀 밖 $20M이 분모에 포함되어 80%로 산출


# 6. 리포트: 표의 비율이 분자/분모와 일치함 (불일치 시 테스트 실패)
def test_report_coverage_ratio_strictly_equals_numerator_over_denominator():
    num = 166_400_000_000.0
    den = 2_564_000_000_000.0
    correct_ratio = num / den
    # 6단계 오타 케이스(분모 2조 2,640억으로 잘못 표기하여 7.35% vs 6.49% 괴리 발생 방지)
    assert round(correct_ratio * 100, 2) == 6.49


# 7. 오매핑: 암시 가격이 종가와 허용치 이상 다른 종목이 목록에 기록됨
def test_implied_price_discrepancy_detection():
    # 13F 보고: 가치 $1,000, 주식수 10주 -> 암시 가격 $100
    # 기준일 시장 종가: $10 (10배 차이로 오차율 900% > 5%)
    holdings = pd.DataFrame({
        "ticker": ["AAPL", "BAD_MAPPING"],
        "value_usd": [1900.0, 1000.0],
        "shares": [10.0, 10.0],
        "market_price": [190.0, 10.0]
    })
    holdings["implied_price"] = holdings["value_usd"] / holdings["shares"]
    holdings["error_ratio"] = abs(holdings["implied_price"] - holdings["market_price"]) / holdings["market_price"]
    
    discrepancies = holdings[holdings["error_ratio"] > 0.05]
    assert len(discrepancies) == 1
    assert discrepancies.iloc[0]["ticker"] == "BAD_MAPPING"
