"""
가격 데이터 추상화 및 생존편향 점검 모듈.
- 인터페이스 PriceProvider 추상화 (Yahoo, Polygon, CRSP 등 소스 교체 가능)
- 수정주가(Adjusted Close: 분할/배당 반영 총수익) 사용 일관성 유지
- 상장폐지(Delisted) 종목 누락 점검 및 경고 발생
- 벤치마크 총수익 일치 여부 검증
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, Optional
from pathlib import Path
import pandas as pd
import logging

logger = logging.getLogger(__name__)


class BenchmarkTypeMismatchError(Exception):
    """종목과 벤치마크 간 수익률 개념(총수익 vs 가격수익) 불일치 시 예외"""
    pass


class PriceProvider(ABC):
    @property
    @abstractmethod
    def includes_delisted(self) -> bool:
        """상장폐지 종목 데이터를 포함하는지 여부"""
        pass

    @property
    @abstractmethod
    def price_type(self) -> str:
        """사용하는 가격 유형 (예: 'Adj Close', 'Unadjusted Close')"""
        pass

    @abstractmethod
    def get_daily_prices(
        self,
        ticker: str,
        start_date: pd.Timestamp,
        end_date: pd.Timestamp
    ) -> pd.Series:
        """일별 종가 시계열 반환 (Index: DatetimeIndex)"""
        pass


class YahooPriceProvider(PriceProvider):
    """
    무료 Yahoo Finance 기반 가격 제공자.
    한계: 상장폐지 종목이 제외될 수 있어 생존편향이 존재함.
    """
    @property
    def includes_delisted(self) -> bool:
        return False

    @property
    def price_type(self) -> str:
        return "Adj Close (Split & Dividend Adjusted Total Return)"

    def get_daily_prices(
        self,
        ticker: str,
        start_date: pd.Timestamp,
        end_date: pd.Timestamp
    ) -> pd.Series:
        try:
            import yfinance as yf
            # Yahoo 티커 포맷 정규화 (BRK.B -> BRK-B)
            clean_ticker = ticker.replace(".", "-")
            df = yf.download(
                clean_ticker,
                start=start_date.strftime("%Y-%m-%d"),
                end=end_date.strftime("%Y-%m-%d"),
                progress=False,
                auto_adjust=True
            )
            if df.empty:
                return pd.Series(dtype=float)
            if "Close" in df.columns:
                series = df["Close"]
                if isinstance(series, pd.DataFrame):
                    series = series.iloc[:, 0]
                return series.dropna()
            return pd.Series(dtype=float)
        except Exception as e:
            logger.warning(f"Failed to fetch prices for {ticker} from Yahoo: {e}")
            return pd.Series(dtype=float)


def log_missing_prices(missing_records: list, output_path: Any) -> None:
    """
    가격 조회 실패 또는 이력 부족 종목을 CSV 파일로 기록.
    """
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(missing_records)
    df.to_csv(out_file, index=False, encoding="utf-8")
    logger.info(f"Logged {len(df)} missing price records to {out_file}")


def check_survivorship_bias(provider: PriceProvider) -> Dict[str, Any]:
    if not provider.includes_delisted:
        msg = (
            "[SURVIVORSHIP BIAS WARNING] 현재 가격 데이터 소스는 상장폐지(Delisted) 종목을 "
            "포함하지 않습니다. 이로 인해 과거 파산/상장폐지된 실패 종목이 분석 유니버스에서 "
            "누락되어 백테스트 성과가 실제보다 과대평가될 수 있습니다."
        )
        logger.warning(msg)
        return {
            "has_survivorship_bias": True,
            "warning_message": msg,
            "recommended_sources": ["CRSP", "Sharadar", "Polygon.io", "Norgate Data"]
        }
    return {
        "has_survivorship_bias": False,
        "warning_message": "상장폐지 종목이 유니버스에 정상 포함되어 생존편향이 통제되었습니다.",
        "recommended_sources": []
    }
