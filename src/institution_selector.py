"""
기관 선정 사전 규칙 모듈.
성과 편향(Look-ahead / Selection Bias) 방지를 위해
수익률 데이터에 절대 접근하지 않고, 사전 공시된 과거 AUM 규모 및 연속 제출 이력만으로 대상을 선정합니다.
"""

from typing import List, Dict, Any
import pandas as pd


def select_institutions_by_rule(
    institutions_meta_df: pd.DataFrame,
    min_aum: float = 10000000000.0,  # 10B USD
    min_quarters: int = 30
) -> pd.DataFrame:
    """
    사전 규칙 기반 기관 선정:
    - aum_2020: 기준 시점(과거) 자산 규모
    - consecutive_quarters: 연속 13F 제출 분기 수
    - 수익률(returns) 정보는 입력 스키마에 포함되지 않음
    """
    forbidden_keywords = ["return", "alpha", "cagr", "sharpe", "profit"]
    for col in institutions_meta_df.columns:
        if any(kw in col.lower() for kw in forbidden_keywords):
            raise PermissionError(f"기관 선정에 성과 기반 지표({col})를 사용할 수 없습니다.")

    filtered = institutions_meta_df[
        (institutions_meta_df["aum_2020"] >= min_aum) &
        (institutions_meta_df["consecutive_quarters"] >= min_quarters)
    ].copy()

    return filtered
