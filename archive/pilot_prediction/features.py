"""
13F 기관투자자 보유 공시 기반 피처 엔지니어링 모듈 (보강 버전).
- 공시 제출 시각(acceptanceDateTime ET) 기반 진입 시점 계산
  * 장 마감 후(16:00 ET 이후) 및 주말 공시 -> 다음 거래일 종가부터 진입
  * 장중 공시도 보수적으로 다음 거래일 종가부터 진입
- 엄격한 Run-up 계산: 공시일 이후의 시계열 변조에 영향받지 않도록 원천 차단
- 3개월 초과수익률 타깃 계산
"""

from typing import Tuple, Dict, Any, Optional
import pandas as pd
import numpy as np


def build_stock_quarter_pair_features_strict(df: pd.DataFrame) -> pd.DataFrame:
    """
    동일 종목-분기 쌍에 대해 여러 기관이 서로 다른 날 제출한 경우:
    - 진입일(effective_entry_date): 피처에 사용된 공시 중 가장 늦은 effective_entry_date 채택
      (피처에 쓴 마지막 공시 제출일의 익일 시초가 이후 진입 원칙을 보장하여 미래 정보 누수 방지)
    - 보유 기관 수 (holder_count): 해당 종목을 보유한 기관 수
    - 평균 비중 (weight): 기관별 포트폴리오 비중의 평균
    - run_up: 최초/공통 run-up
    """
    grouped = df.groupby(["quarter", "ticker"], as_index=False).agg({
        "effective_entry_date": "max",
        "filing_date": "max",
        "run_up": "first",
        "weight": "mean",
        "institution": "count"
    }).rename(columns={"institution": "holder_count"})
    return grouped


def get_effective_entry_date(acceptance_datetime_str: str) -> pd.Timestamp:
    """
    SEC acceptanceDateTime (예: '2023-05-15T16:30:00-04:00')을 파싱하여
    실제 주문이 체결될 다음 거래일(Effective Entry Date)을 계산.
    
    정책:
    - 16:00 ET 이후 제출: 당일 장 마감 후이므로 다음 거래일 종가/시가 진입
    - 16:00 ET 이전 장중 제출: 보수적 원칙에 따라 다음 거래일 진입
    - 주말(토, 일) 제출: 다음 주 월요일 진입
    """
    dt = pd.to_datetime(acceptance_datetime_str)
    # 날짜 추출
    base_date = dt.normalize().tz_localize(None)

    # 기본적으로 다음 날로 이동 (+1 day)
    next_day = base_date + pd.Timedelta(days=1)

    # 주말 처리: 토요일(5) -> 월요일(+2일), 일요일(6) -> 월요일(+1일)
    if next_day.weekday() == 5:
        next_day += pd.Timedelta(days=2)
    elif next_day.weekday() == 6:
        next_day += pd.Timedelta(days=1)

    return next_day


def calculate_run_up_strict(
    price_series: pd.Series,
    quarter_end: pd.Timestamp,
    filing_date: pd.Timestamp
) -> float:
    """
    엄격한 Run-up 계산:
    filing_date 시점 이하의 시계열만 강제 슬라이싱하여,
    미래 가격이 어떻게 변조되더라도 결과가 절대 달라지지 않도록 보장.
    """
    quarter_end = pd.to_datetime(quarter_end)
    filing_date = pd.to_datetime(filing_date)

    if quarter_end > filing_date:
        raise ValueError("Quarter end date cannot be after filing date.")

    # filing_date 초과 데이터는 즉시 잘라냄 (미래 참조 원천 차단)
    historical_prices = price_series[price_series.index <= filing_date].dropna()
    if historical_prices.empty:
        raise ValueError("No historical price data on or before filing date.")

    # quarter_end 시점 또는 직후 가격
    q_prices = historical_prices[historical_prices.index >= quarter_end]
    if not q_prices.empty:
        start_price = q_prices.iloc[0]
    else:
        start_price = historical_prices.asof(quarter_end)

    end_price = historical_prices.asof(filing_date)

    if pd.isna(start_price) or pd.isna(end_price) or start_price <= 0:
        raise ValueError("Invalid price series for run-up calculation.")

    return float((end_price - start_price) / start_price)


def calculate_run_up(
    price_series: pd.Series,
    quarter_end: pd.Timestamp,
    filing_date: pd.Timestamp
) -> float:
    return calculate_run_up_strict(price_series, quarter_end, filing_date)


def calculate_excess_return(
    stock_prices: pd.Series,
    sp500_prices: pd.Series,
    filing_date: pd.Timestamp,
    target_end_date: pd.Timestamp
) -> Tuple[float, float, float, int]:
    """
    공시 제출일 익일(또는 제출 당일 종가)부터 target_end_date(약 3개월 후)까지의
    개별 종목 수익률, S&P 500 수익률, 초과수익률 및 초과수익 달성 여부(0 또는 1)를 계산.
    """
    if filing_date >= target_end_date:
        raise ValueError("Target end date must be strictly after filing date.")

    stock_start = stock_prices.asof(filing_date)
    sp500_start = sp500_prices.asof(filing_date)

    stock_end = stock_prices.asof(target_end_date)
    sp500_end = sp500_prices.asof(target_end_date)

    if pd.isna(stock_start) or pd.isna(stock_end) or stock_start <= 0:
        raise ValueError("Invalid stock price for excess return calculation.")
    if pd.isna(sp500_start) or pd.isna(sp500_end) or sp500_start <= 0:
        raise ValueError("Invalid S&P500 price for excess return calculation.")

    stock_ret = float((stock_end - stock_start) / stock_start)
    sp500_ret = float((sp500_end - sp500_start) / sp500_start)
    excess_ret = stock_ret - sp500_ret
    is_outperform = 1 if excess_ret > 0 else 0

    return stock_ret, sp500_ret, excess_ret, is_outperform


def calculate_excess_return_consistent(
    stock_prices: pd.Series,
    benchmark_prices: pd.Series,
    benchmark_type: str,
    entry_date: pd.Timestamp,
    target_end_date: pd.Timestamp
) -> Tuple[float, float, float, int]:
    """
    라벨의 배당 일관성 보장:
    개별 종목(수정주가 총수익)과 벤치마크(총수익 지수 또는 수정주가 ETF)의 일치 여부를 검증하고
    초과수익을 계산. benchmark_type이 TOTAL_RETURN이 아닐 경우 예외 발생.
    """
    if benchmark_type != "TOTAL_RETURN":
        from src.prices import BenchmarkTypeMismatchError
        raise BenchmarkTypeMismatchError(
            f"벤치마크 수익률 유형({benchmark_type})이 종목의 총수익(Total Return)과 불일치합니다. "
            "가격수익 지수(^GSPC 단독) 대신 SPY(auto_adjust) 등 총수익 벤치마크를 사용해야 합니다."
        )

    return calculate_excess_return(stock_prices, benchmark_prices, entry_date, target_end_date)


def create_13f_feature_record(
    cusip: str,
    ticker: str,
    quarter_end: pd.Timestamp,
    filing_date: pd.Timestamp,
    prev_shares: float,
    curr_shares: float,
    total_portfolio_value: float,
    stock_value: float,
    price_series: pd.Series,
    sp500_series: pd.Series,
    target_end_date: Optional[pd.Timestamp] = None
) -> Dict[str, Any]:
    """
    단일 13F 보유 종목에 대한 정량 피처 레코드 생성.
    """
    quarter_end = pd.to_datetime(quarter_end)
    filing_date = pd.to_datetime(filing_date)

    if filing_date < quarter_end:
        raise ValueError("Filing date cannot be before quarter end.")

    days_lag = (filing_date - quarter_end).days
    is_delayed_filing = 1 if days_lag > 45 else 0

    if prev_shares <= 0:
        share_change_pct = 1.0
        is_new_position = 1
    else:
        share_change_pct = float((curr_shares - prev_shares) / prev_shares)
        is_new_position = 0

    weight_in_portfolio = float(stock_value / total_portfolio_value) if total_portfolio_value > 0 else 0.0
    run_up = calculate_run_up_strict(price_series, quarter_end, filing_date) if not price_series.empty else np.nan

    record: Dict[str, Any] = {
        "cusip": cusip,
        "ticker": ticker,
        "quarter_end": quarter_end,
        "filing_date": filing_date,
        "days_lag": days_lag,
        "is_delayed_filing": is_delayed_filing,
        "prev_shares": prev_shares,
        "curr_shares": curr_shares,
        "share_change_pct": share_change_pct,
        "is_new_position": is_new_position,
        "weight_in_portfolio": weight_in_portfolio,
        "run_up": run_up,
    }

    if target_end_date is not None and not price_series.empty and not sp500_series.empty:
        stock_ret, sp500_ret, excess_ret, is_outperform = calculate_excess_return(
            price_series, sp500_series, filing_date, pd.to_datetime(target_end_date)
        )
        record["target_stock_return"] = stock_ret
        record["target_sp500_return"] = sp500_ret
        record["target_excess_return"] = excess_ret
        record["target_is_outperform"] = is_outperform

    return record
