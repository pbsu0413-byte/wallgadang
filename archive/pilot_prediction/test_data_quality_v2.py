"""
2단계 데이터 품질 확보 및 표본 확대 TDD 테스트 스위트 (11개 항목 완전 구현).
- 1. 매핑: 보유 금액 기준 커버리지 vs 건수 기준 커버리지 차이 검증
- 2. 매핑: 13(f) 대상 목록 밖 증권 분모 제외 검증
- 3. 매핑: 실패 CUSIP 상세 정보(종목명, 금액, 분기) 파일 저장 검증
- 4. 품질 게이트: 전체 커버리지 90% 미달 시 예외 중단
- 5. 품질 게이트: 분기별 최소 커버리지 80% 미달 시 예외 중단
- 6. 품질 게이트: allow_low_quality 플래그 우회 시 경고 삽입 및 파일명 분리
- 7. 기관 선정: 사전 규칙 기반 (수익률 데이터 접근 불가 검증)
- 8. 수집: 중단 후 재실행 시 캐시 파일 재요청 안 함 (mock 검증)
- 9. 라벨: 배당 일관성 (총수익 vs 가격수익 불일치 시 예외 발생)
- 10. 라벨: 종목과 벤치마크 모두 총수익 기준 (배당 있는 합성 데이터 검증)
- 11. 라벨: 진입일이 제출 시각 이후 첫 거래일임 (1단계 규칙 회귀 방지)
"""

import pytest
import pandas as pd
import numpy as np
from pathlib import Path
from unittest.mock import patch, MagicMock

from src.identifiers import CusipMapper, calculate_mapping_coverage, save_failed_cusips_report
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure
from src.prices import PriceProvider, YahooPriceProvider, BenchmarkTypeMismatchError
from src.features import calculate_excess_return_consistent, get_effective_entry_date
from src.sec_downloader import SecEdgarDownloader


# 1. 매핑: 보유 금액 기준 커버리지 vs 건수 기준 커버리지
def test_value_weighted_coverage_differs_from_count_coverage():
    holdings = pd.DataFrame({
        "cusip": ["AAPL_CUSIP", "PENNY1", "PENNY2", "PENNY3", "PENNY4"],
        "name_of_issuer": ["APPLE INC", "P1", "P2", "P3", "P4"],
        "value_usd": [900.0, 25.0, 25.0, 25.0, 25.0],
        "quarter": ["2023Q1"] * 5,
        "is_13f_eligible": [True] * 5
    })
    mapped_dict = {"AAPL_CUSIP": "AAPL"}
    cov = calculate_mapping_coverage(holdings, mapped_dict)
    assert cov["count_coverage"] == pytest.approx(0.20, rel=1e-3)
    assert cov["value_coverage"] == pytest.approx(0.90, rel=1e-3)


# 2. 매핑: 13(f) 대상 목록 밖 증권은 분모에서 제외
def test_non_13f_eligible_securities_excluded_from_denominator():
    holdings = pd.DataFrame({
        "cusip": ["AAPL_CUSIP", "FOREIGN_BOND"],
        "name_of_issuer": ["APPLE INC", "NON-13F ASSET"],
        "value_usd": [900.0, 100.0],
        "quarter": ["2023Q1", "2023Q1"],
        "is_13f_eligible": [True, False]
    })
    mapped_dict = {"AAPL_CUSIP": "AAPL"}
    cov = calculate_mapping_coverage(holdings, mapped_dict)
    assert cov["value_coverage"] == pytest.approx(1.00, rel=1e-3)
    assert cov["count_coverage"] == pytest.approx(1.00, rel=1e-3)


# 3. 매핑: 실패 CUSIP이 종목명, 금액, 분기와 함께 파일로 저장
def test_failed_cusips_saved_with_details(tmp_path):
    holdings = pd.DataFrame({
        "cusip": ["FAIL1", "AAPL_CUSIP"],
        "name_of_issuer": ["FAILED CORP", "APPLE INC"],
        "value_usd": [50000.0, 900000.0],
        "quarter": ["2023Q1", "2023Q1"],
        "is_13f_eligible": [True, True]
    })
    mapped_dict = {"AAPL_CUSIP": "AAPL"}
    out_file = tmp_path / "failed_cusips.csv"
    save_failed_cusips_report(holdings, mapped_dict, out_file)
    assert out_file.exists()
    failed_df = pd.read_csv(out_file)
    assert len(failed_df) == 1
    assert failed_df.iloc[0]["cusip"] == "FAIL1"
    assert failed_df.iloc[0]["name_of_issuer"] == "FAILED CORP"
    assert failed_df.iloc[0]["value_usd"] == 50000.0
    assert failed_df.iloc[0]["quarter"] == "2023Q1"


# 4. 품질 게이트: 전체 커버리지 90% 미만이면 예외로 중단
def test_quality_gate_fails_when_overall_coverage_below_threshold():
    gate = QualityGate(QualityGateConfig(min_value_coverage=0.90))
    metrics = {
        "overall_value_coverage": 0.85,
        "min_quarterly_value_coverage": 0.82,
        "price_missing_rate": 0.02,
        "sample_count": 1500,
        "institution_count": 25
    }
    with pytest.raises(QualityGateFailure, match="보유 금액 기준 매핑 커버리지"):
        gate.evaluate(metrics, allow_low_quality=False)


# 5. 품질 게이트: 분기별 최소 커버리지 미달 시에도 중단
def test_quality_gate_fails_when_quarterly_coverage_below_threshold():
    gate = QualityGate(QualityGateConfig(min_quarterly_value_coverage=0.80))
    metrics = {
        "overall_value_coverage": 0.92,
        "min_quarterly_value_coverage": 0.75,
        "price_missing_rate": 0.02,
        "sample_count": 1500,
        "institution_count": 25
    }
    with pytest.raises(QualityGateFailure, match="분기별 최소 커버리지"):
        gate.evaluate(metrics, allow_low_quality=False)


# 6. 품질 게이트: 우회 플래그 사용 시 리포트 상단 경고 삽입
def test_quality_gate_bypass_injects_warning():
    gate = QualityGate(QualityGateConfig(min_value_coverage=0.90))
    metrics = {
        "overall_value_coverage": 0.75,
        "min_quarterly_value_coverage": 0.70,
        "price_missing_rate": 0.02,
        "sample_count": 500,
        "institution_count": 10
    }
    passed, warnings = gate.evaluate(metrics, allow_low_quality=True)
    assert passed is True
    assert len(warnings) > 0
    assert any("품질 기준 미달 우회(Bypass)" in w for w in warnings)


# 7. 기관 선정: 선정 로직이 수익률 데이터에 접근하지 않음 (성과 기반 선정 방지)
def test_institution_selection_rule_has_no_return_access():
    from src.institution_selector import select_institutions_by_rule
    meta_df = pd.DataFrame({
        "cik": ["1067983", "1350694"],
        "name": ["BERKSHIRE", "BRIDGEWATER"],
        "aum_2020": [200000000000, 100000000000],
        "consecutive_quarters": [40, 40]
    })
    selected = select_institutions_by_rule(meta_df, min_aum=50000000000, min_quarters=30)
    assert len(selected) == 2

    # 성과 지표(alpha, return) 포함 시 에러 발생
    meta_with_returns = meta_df.copy()
    meta_with_returns["cagr_returns"] = [0.15, 0.10]
    with pytest.raises(PermissionError, match="성과 기반 지표"):
        select_institutions_by_rule(meta_with_returns)


# 8. 수집: 중단 후 재실행해도 이미 받은 파일은 재요청하지 않음 (mock 검증)
def test_downloader_resumes_without_re_requesting_cached_files(tmp_path):
    downloader = SecEdgarDownloader(cache_dir=str(tmp_path))
    cik = "0001067983"
    acc = "0001193125-24-000001"
    cached_file = tmp_path / f"{cik}_{acc}_infotable.xml"
    cached_file.write_text("<cachedXml>EXISTING</cachedXml>", encoding="utf-8")

    with patch("requests.get") as mock_get:
        content = downloader.get_13f_infotable_xml(cik, acc)
        assert content == "<cachedXml>EXISTING</cachedXml>"
        mock_get.assert_not_called()


# 9. 라벨: 벤치마크만 가격수익일 때 경고 또는 예외가 발생함
def test_label_raises_when_benchmark_is_price_return():
    dates = pd.date_range("2023-01-01", "2023-06-01", freq="B")
    stock_prices = pd.Series(np.linspace(100, 110, len(dates)), index=dates)
    spy_prices = pd.Series(np.linspace(400, 420, len(dates)), index=dates)

    with pytest.raises(BenchmarkTypeMismatchError, match="총수익"):
        calculate_excess_return_consistent(
            stock_prices=stock_prices,
            benchmark_prices=spy_prices,
            benchmark_type="PRICE_RETURN",
            entry_date=pd.to_datetime("2023-01-05"),
            target_end_date=pd.to_datetime("2023-04-05")
        )


# 10. 라벨: 종목과 벤치마크가 모두 총수익 기준임 (배당 있는 합성 데이터로 검증)
def test_label_both_total_return_with_dividend_reinvestment():
    dates = pd.date_range("2023-01-01", "2023-06-01", freq="B")
    # 주가는 제자리이지만 배당으로 수정주가가 우상향하는 합성 데이터
    stock_adj = pd.Series(np.linspace(100, 105, len(dates)), index=dates)
    bm_adj = pd.Series(np.linspace(400, 412, len(dates)), index=dates)

    stock_ret, bm_ret, excess_ret, is_out = calculate_excess_return_consistent(
        stock_prices=stock_adj,
        benchmark_prices=bm_adj,
        benchmark_type="TOTAL_RETURN",
        entry_date=pd.to_datetime("2023-01-05"),
        target_end_date=pd.to_datetime("2023-04-05")
    )
    assert stock_ret > 0.0
    assert bm_ret > 0.0
    assert excess_ret == pytest.approx(stock_ret - bm_ret, rel=1e-3)


# 11. 라벨: 진입일이 제출 시각 이후 첫 거래일임 (1단계 규칙 회귀 방지)
def test_entry_date_strictly_next_trading_day_regression():
    # 1단계 규칙 회귀 방지: 금요일 16:30 장마감 후 제출 -> 다음 주 월요일 진입
    entry = get_effective_entry_date("2023-05-12T16:30:00-04:00")
    assert entry == pd.to_datetime("2023-05-15")
    assert entry.weekday() == 0  # Monday
