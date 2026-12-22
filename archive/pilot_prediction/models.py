"""
초과수익 예측 모델 모듈:
단순 기준 모델(Baseline) → Logistic Regression → XGBoost.
3단계:
- 분기(Quarter) 단위의 Purged & Embargoed Time-series 분할 (동일 분기 종목 누출 원천 차단)
- 분기별 점검 평가 지표 표 산출 (극단적 양성 비율 분기 "산출 불가" 처리)
- 수치 해석 금지(점검 전용) 원칙 적용
"""

from typing import Tuple, Dict, Any, List
import pandas as pd
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.dummy import DummyClassifier
from sklearn.metrics import roc_auc_score, precision_score, recall_score, f1_score, accuracy_score
import xgboost as xgb


def time_series_quarterly_embargo_split(
    df: pd.DataFrame,
    quarter_col: str = "quarter",
    test_quarters: List[str] = None,
    embargo_quarters: List[str] = None
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    분기 단위로 Train, Embargo, Test를 엄격 분할:
    - n_train + n_embargo + n_test == n_total 보존
    - embargo_quarters에 속한 행은 별도 반환 (학습/테스트 어디에도 포함되지 않음)
    """
    if test_quarters is None:
        test_quarters = ["2026Q2"]
    if embargo_quarters is None:
        embargo_quarters = ["2026Q1"]

    train_df = df[~df[quarter_col].isin(test_quarters + embargo_quarters)].copy()
    embargo_df = df[df[quarter_col].isin(embargo_quarters)].copy()
    test_df = df[df[quarter_col].isin(test_quarters)].copy()

    return train_df, embargo_df, test_df


def time_series_purged_embargo_split_strict(
    df: pd.DataFrame,
    quarter_col: str = "quarter",
    test_quarters: List[str] = None,
    embargo_quarters: List[str] = None
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    time_series_quarterly_embargo_split의 엄격 시간 점검 래퍼.
    """
    return time_series_quarterly_embargo_split(
        df, quarter_col=quarter_col, test_quarters=test_quarters, embargo_quarters=embargo_quarters
    )


def time_series_quarterly_split(
    df: pd.DataFrame,
    quarter_col: str = "quarter",
    test_quarters_count: int = 2
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """
    동일 분기 내 종목들이 학습과 테스트에 나뉘지 않도록 '분기(날짜)' 단위로 분할.
    """
    unique_quarters = sorted(df[quarter_col].unique())
    if len(unique_quarters) <= test_quarters_count:
        split_idx = max(1, len(unique_quarters) - 1)
    else:
        split_idx = len(unique_quarters) - test_quarters_count

    train_quarters = unique_quarters[:split_idx]
    test_quarters = unique_quarters[split_idx:]

    train_df = df[df[quarter_col].isin(train_quarters)].copy()
    test_df = df[df[quarter_col].isin(test_quarters)].copy()

    return train_df, test_df


def time_series_train_test_split(
    df: pd.DataFrame,
    date_col: str = 'filing_date',
    test_ratio: float = 0.2
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    sorted_df = df.sort_values(by=date_col).reset_index(drop=True)
    split_idx = int(len(sorted_df) * (1 - test_ratio))
    train_df = sorted_df.iloc[:split_idx].copy()
    test_df = sorted_df.iloc[split_idx:].copy()
    return train_df, test_df


def time_series_purged_embargo_split(
    df: pd.DataFrame,
    date_col: str = "filing_date",
    label_end_col: str = "label_end_date",
    test_ratio: float = 0.2,
    embargo_days: int = 10
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    sorted_df = df.sort_values(by=date_col).reset_index(drop=True)
    split_idx = int(len(sorted_df) * (1 - test_ratio))

    test_df = sorted_df.iloc[split_idx:].copy()
    test_start_date = test_df[date_col].min()

    cutoff_date = test_start_date - pd.Timedelta(days=embargo_days)
    train_df = sorted_df.iloc[:split_idx].copy()
    train_df = train_df[train_df[label_end_col] < cutoff_date].copy()

    return train_df, test_df


def train_baseline_model(X_train: pd.DataFrame, y_train: pd.Series) -> DummyClassifier:
    model = DummyClassifier(strategy="prior")
    model.fit(X_train, y_train)
    return model


def train_logistic_regression(X_train: pd.DataFrame, y_train: pd.Series) -> LogisticRegression:
    model = LogisticRegression(max_iter=1000, random_state=42)
    model.fit(X_train, y_train)
    return model


def train_xgboost_model(X_train: pd.DataFrame, y_train: pd.Series) -> xgb.XGBClassifier:
    model = xgb.XGBClassifier(
        n_estimators=100,
        max_depth=4,
        learning_rate=0.05,
        random_state=42,
        eval_metric='logloss'
    )
    model.fit(X_train, y_train)
    return model


def evaluate_classification(
    y_true: pd.Series,
    y_prob: np.ndarray,
    threshold: float = 0.5
) -> Dict[str, float]:
    y_pred = (y_prob >= threshold).astype(int)
    
    if len(np.unique(y_true)) > 1:
        roc_auc = float(roc_auc_score(y_true, y_prob))
    else:
        roc_auc = 0.5

    return {
        "roc_auc": round(roc_auc, 4),
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 4),
        "f1": round(float(f1_score(y_true, y_pred, zero_division=0)), 4),
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4)
    }


def evaluate_model_on_stock_quarter_pairs(df: pd.DataFrame) -> pd.DataFrame:
    """
    기관 중복 행을 제거하고 [종목-분기] 쌍 단위로 축소하여 평가 샘플 생성.
    동일 종목을 여러 기관이 보유해도 1건으로 집계 (가중 평균 비중 산출).
    """
    grouped = df.groupby(["quarter", "ticker"], as_index=False).agg({
        "run_up": "first",
        "weight": "mean",
        "target_is_outperform": "first"
    })
    return grouped


def quarterly_evaluation_metrics(
    y_true: pd.Series,
    y_prob: np.ndarray,
    quarters: pd.Series,
    model_name: str = "Model"
) -> pd.DataFrame:
    """
    분기별 점검 지표 표 생성:
    - 모델 이름, 분기, 종목-분기 쌍 수(pair_count), 양성 비율(%), ROC-AUC
    - 양성 비율이 5% 미만이거나 95% 초과 등 극단적일 때 '산출 불가' 처리
    """
    eval_df = pd.DataFrame({
        "quarter": quarters.values,
        "y_true": y_true.values,
        "y_prob": y_prob
    })

    rows = []
    for q, grp in eval_df.groupby("quarter"):
        n_samples = len(grp)
        pos_count = int(grp["y_true"].sum())
        pos_ratio = pos_count / n_samples if n_samples > 0 else 0.0

        if pos_ratio < 0.05 or pos_ratio > 0.95 or len(np.unique(grp["y_true"])) <= 1:
            auc_str = "산출 불가"
        else:
            try:
                auc_val = roc_auc_score(grp["y_true"], grp["y_prob"])
                auc_str = round(float(auc_val), 4)
            except Exception:
                auc_str = "산출 불가"

        rows.append({
            "model_name": model_name,
            "quarter": q,
            "pair_count": n_samples,
            "positive_ratio": round(pos_ratio * 100, 2),
            "roc_auc": auc_str
        })

    return pd.DataFrame(rows)
