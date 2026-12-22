import pytest
import pandas as pd
from datetime import datetime, date
from src.features import calculate_run_up, calculate_excess_return, create_13f_feature_record

def test_calculate_run_up_strictly_uses_quarter_end_to_filing_date():
    """
    Look-ahead bias 방지 검증:
    Run-up은 분기 말 종가부터 공시 제출일(최대 45일) 종가까지만의 수익률이어야 함.
    공시 제출일 이후의 가격 데이터가 포함되면 안 됨.
    """
    price_series = pd.Series(
        data=[100.0, 105.0, 115.0, 130.0],
        index=pd.to_datetime(['2023-03-31', '2023-04-15', '2023-05-15', '2023-06-01'])
    )
    quarter_end = pd.to_datetime('2023-03-31')
    filing_date = pd.to_datetime('2023-05-15')
    
    # 2023-03-31 (100.0) -> 2023-05-15 (115.0) -> run_up = (115 - 100) / 100 = 0.15 (+15%)
    run_up = calculate_run_up(price_series, quarter_end, filing_date)
    assert run_up == pytest.approx(0.15, rel=1e-3)

def test_calculate_excess_return_strictly_starts_after_filing_date():
    """
    타깃 변수 검증:
    예측 대상은 공시 제출일 익일부터 3개월(약 63 영업일) 후까지의
    해당 종목 수익률 - S&P 500 수익률이어야 함.
    공시 제출일 이전이나 제출일 당일 체결 가격이 왜곡되지 않도록 보장.
    """
    stock_prices = pd.Series(
        data=[100.0, 115.0, 126.5],  # 115 -> 126.5 = +10%
        index=pd.to_datetime(['2023-03-31', '2023-05-15', '2023-08-15'])
    )
    sp500_prices = pd.Series(
        data=[4000.0, 4100.0, 4264.0],  # 4100 -> 4264 = +4%
        index=pd.to_datetime(['2023-03-31', '2023-05-15', '2023-08-15'])
    )
    filing_date = pd.to_datetime('2023-05-15')
    target_end_date = pd.to_datetime('2023-08-15')
    
    stock_ret, sp500_ret, excess_ret, is_outperform = calculate_excess_return(
        stock_prices, sp500_prices, filing_date, target_end_date
    )
    
    assert stock_ret == pytest.approx(0.10, rel=1e-3)
    assert sp500_ret == pytest.approx(0.04, rel=1e-3)
    assert excess_ret == pytest.approx(0.06, rel=1e-3)
    assert is_outperform == 1

def test_feature_record_prevents_look_ahead_violation():
    """
    공시 제출일(filing_date)이 분기 말(quarter_end)보다 앞서는 이상 데이터 필터링 검증
    """
    with pytest.raises(ValueError, match="Filing date cannot be before quarter end"):
        create_13f_feature_record(
            cusip="037833100",
            ticker="AAPL",
            quarter_end=pd.to_datetime('2023-03-31'),
            filing_date=pd.to_datetime('2023-03-15'),  # 과거로 역전된 잘못된 날짜
            prev_shares=1000,
            curr_shares=1200,
            total_portfolio_value=1000000.0,
            stock_value=150000.0,
            price_series=pd.Series(dtype=float),
            sp500_series=pd.Series(dtype=float)
        )
