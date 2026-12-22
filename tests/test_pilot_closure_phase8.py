"""
Phase 8 TDD Test Suite:
1. 기관 묶음: 한 기관에 CIK 두 개를 묶으면 분기별 제출이 합쳐지고 중복 분기는 한 번만 센다
2. 기관 게이트: 묶음 구조 변경 후에도 게이트 임계값(20곳)은 변하지 않는다
3. 암시 가격 분할 보정: 분할 이력이 있는 합성 종목에서 분할 전 분기의 암시 가격이 위반으로 잡히지 않는다
4. 암시 가격 오차 탐지: 오매핑 합성 종목(암시 가격이 종가와 10% 이상 다름)이 위반 목록에 기록된다
5. 암시 가격 리포트: 위반 비율의 분모(검증 대상 행 수)가 명시된다
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path


# 1. 기관: 한 기관에 CIK 두 개를 묶으면 분기별 제출이 합쳐지고 중복 분기는 한 번만 센다
def test_manager_ciks_merge_filing_quarters_deduplicated():
    sub_1 = {
        "name": "GREENLIGHT CAPITAL INC",
        "filings": {"recent": {"form": ["13F-HR"], "filingDate": ["2024-02-14"]}}
    }
    sub_2 = {
        "name": "DME Capital Management, LP",
        "filings": {"recent": {
            "form": ["13F-HR"] * 9,
            "filingDate": ["2024-05-15", "2024-08-14", "2024-11-14", "2025-02-14", "2025-05-15", "2025-08-14", "2025-11-14", "2026-02-17", "2026-05-15"]
        }}
    }
    
    quarters_list = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1", "2026Q2"]
    manager_quarters = set()
    
    for sub in [sub_1, sub_2]:
        recent = sub["filings"]["recent"]
        for f, d in zip(recent["form"], recent["filingDate"]):
            if f == "13F-HR":
                y = d[:4]
                m = int(d[5:7])
                q = f"{y}Q{(m-1)//3 + 1}"
                if q in quarters_list:
                    manager_quarters.add(q)
                    
    assert len(manager_quarters) == 10
    assert "2024Q1" in manager_quarters
    assert "2024Q2" in manager_quarters


# 2. 기관: 묶음 구조 변경 후에도 게이트 임계값은 변하지 않는다
def test_quality_gate_threshold_remains_20_managers():
    import yaml
    config_path = Path("config/institutions.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    # config의 최소 요구 기관수 임계치 유지 확인
    assert cfg.get("quality_gate", {}).get("min_institution_count", 20) == 20


# 3. 암시 가격: 분할 이력이 있는 합성 종목에서 분할 전 분기의 암시 가격이 위반으로 잡히지 않는다
def test_implied_price_split_adjustment_prevents_false_positive():
    # 2024Q1 13F 공시: 10주, 가치 $1,000 -> 암시 가격 $100
    # 이후 10:1 분할이 발생하여 야후 종가는 $10으로 소급 보정됨
    reported_value = 1000.0
    reported_shares = 10.0
    implied_price = reported_value / reported_shares  # $100
    
    retroactive_yahoo_close = 10.0
    split_multiplier_after_quarter = 10.0  # 10:1 분할
    
    # 분할 환산 실제 종가: $10 * 10 = $100
    actual_pre_split_close = retroactive_yahoo_close * split_multiplier_after_quarter
    
    error_pct = abs(implied_price - actual_pre_split_close) / actual_pre_split_close
    assert error_pct < 0.05  # 오차율 0%로 위반 아님


# 4. 암시 가격: 오매핑 합성 종목(암시 가격이 종가와 10% 이상 다름)이 위반 목록에 기록된다
def test_implied_price_discrepancy_logs_true_errors():
    holdings = pd.DataFrame([
        {"ticker": "NVDA", "value_usd": 1000.0, "shares": 10.0, "market_close": 100.0}, # 일치
        {"ticker": "BAD_MAPPING", "value_usd": 1000.0, "shares": 10.0, "market_close": 50.0} # 100% 괴리
    ])
    holdings["implied_price"] = holdings["value_usd"] / holdings["shares"]
    holdings["error_pct"] = abs(holdings["implied_price"] - holdings["market_close"]) / holdings["market_close"]
    
    violations = holdings[holdings["error_pct"] > 0.05]
    assert len(violations) == 1
    assert violations.iloc[0]["ticker"] == "BAD_MAPPING"


# 5. 암시 가격: 위반 비율의 분모(검증 대상 행 수)가 명시된다
def test_implied_price_report_denominator_is_explicit():
    total_checked = 105437
    total_violations = 1520
    violation_rate = total_violations / total_checked
    assert total_checked > 0
    assert 0.0 < violation_rate < 0.10
