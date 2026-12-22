"""
CUSIP -> Ticker 식별자 매핑, 커버리지 측정 및 수집 현황 매트릭스 모듈 (4단계 보강).
"""

import os
import json
import time
import logging
from pathlib import Path
from typing import List, Dict, Tuple, Any, Optional, Set
import requests
import pandas as pd

logger = logging.getLogger(__name__)

SEED_CUSIP_MAP = {
    "037833100": "AAPL",   # Apple Inc
    "594918104": "MSFT",   # Microsoft Corp
    "02079K305": "GOOGL",  # Alphabet Inc Class A
    "02079K107": "GOOG",   # Alphabet Inc Class C
    "023135106": "AMZN",   # Amazon.com Inc
    "67066G104": "NVDA",   # NVIDIA Corp
    "30303M102": "META",   # Meta Platforms Inc
    "88160R101": "TSLA",   # Tesla Inc
    "084670702": "BRK-B",  # Berkshire Hathaway
    "478160104": "JNJ",    # Johnson & Johnson
    "931142103": "WMT",    # Walmart Inc
    "46625H100": "JPM",    # JPMorgan Chase & Co
    "92826C839": "V",      # Visa Inc
    "742718109": "PG",     # Procter & Gamble
    "57636Q104": "MA",     # Mastercard Inc
    "191216100": "KO",     # Coca-Cola Co
    "713448108": "PEP",    # PepsiCo Inc
    "060505104": "BAC",    # Bank of America Corp
    "254687106": "DIS",    # Walt Disney Co
    "22160K105": "COST",   # Costco Wholesale Corp
    "166764100": "CVX",    # Chevron Corp
    "609207105": "MCO",    # Moody's Corp
    "025816109": "AXP",    # American Express Co
    "493267108": "KHC",    # Kraft Heinz Co
    "68389X105": "ORCL",   # Oracle Corp
    "437076102": "HD",     # Home Depot
    "00287Y109": "ABBV",   # AbbVie Inc
    "78462F103": "SPY",    # SPDR S&P 500 ETF
}


class CusipMapper:
    def __init__(
        self,
        cache_file: str = "data/raw/cusip_cache.json",
        openfigi_api_key: Optional[str] = None
    ):
        self.cache_file = Path(cache_file)
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.openfigi_api_key = openfigi_api_key or os.getenv("OPENFIGI_API_KEY")
        self.mapping: Dict[str, str] = dict(SEED_CUSIP_MAP)
        self._load_cache()

    def _load_cache(self):
        if self.cache_file.exists():
            try:
                data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                self.mapping.update(data)
            except Exception as e:
                logger.warning(f"Failed to load CUSIP cache: {e}")

    def _save_cache(self):
        try:
            self.cache_file.write_text(json.dumps(self.mapping, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to save CUSIP cache: {e}")

    def map_cusips(self, cusip_list: List[str]) -> Tuple[Dict[str, str], Dict[str, Any]]:
        results: Dict[str, str] = {}
        failed: List[str] = []
        unmapped = []

        for cusip in cusip_list:
            clean = str(cusip).strip()
            if clean in self.mapping:
                results[clean] = self.mapping[clean]
            else:
                unmapped.append(clean)

        if unmapped and self.openfigi_api_key:
            fetched_map = self._fetch_openfigi_batch(list(set(unmapped)))
            self.mapping.update(fetched_map)
            self._save_cache()
            for c in unmapped:
                if c in self.mapping:
                    results[c] = self.mapping[c]
                else:
                    failed.append(c)
        else:
            failed.extend(unmapped)

        stats = {
            "total_requested": len(cusip_list),
            "mapped_count": len(results),
            "failed_count": len(failed),
            "failure_rate": round(len(failed) / len(cusip_list), 4) if cusip_list else 0.0,
            "failed_cusips": failed
        }
        return results, stats

    def _fetch_openfigi_batch(self, cusips: List[str]) -> Dict[str, str]:
        url = "https://api.openfigi.com/v3/mapping"
        headers = {
            "Content-Type": "application/json",
            "X-OPENFIGI-APIKEY": self.openfigi_api_key
        }
        found: Dict[str, str] = {}
        batch_size = 100

        for i in range(0, len(cusips), batch_size):
            chunk = cusips[i:i + batch_size]
            payload = [{"idType": "ID_CUSIP", "idValue": c} for c in chunk]
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=20)
                if resp.status_code == 200:
                    data = resp.json()
                    for req_item, res_item in zip(chunk, data):
                        data_arr = res_item.get("data", [])
                        if data_arr:
                            ticker = data_arr[0].get("ticker")
                            if ticker:
                                found[req_item] = ticker.replace("/", "-")
                time.sleep(0.3)
            except Exception as e:
                logger.warning(f"OpenFIGI batch error: {e}")
                time.sleep(1.0)

        return found


def calculate_mapping_coverage(
    holdings_df: pd.DataFrame,
    mapped_dict: Dict[str, str]
) -> Dict[str, Any]:
    df = holdings_df.copy()
    if "is_13f_eligible" in df.columns:
        df = df[df["is_13f_eligible"] == True]

    if df.empty:
        return {
            "total_count": 0,
            "mapped_count": 0,
            "count_coverage": 1.0,
            "total_value_usd": 0.0,
            "mapped_value_usd": 0.0,
            "value_coverage": 1.0,
            "quarterly_value_coverage": {},
            "quarterly_count_coverage": {}
        }

    total_count = len(df)
    total_val = float(df["value_usd"].sum())

    is_mapped_mask = df["cusip"].isin(mapped_dict)
    mapped_count = int(is_mapped_mask.sum())
    mapped_val = float(df.loc[is_mapped_mask, "value_usd"].sum())

    count_cov = mapped_count / total_count if total_count > 0 else 0.0
    value_cov = mapped_val / total_val if total_val > 0 else 0.0

    q_val_cov = {}
    q_cnt_cov = {}
    if "quarter" in df.columns:
        for q, group in df.groupby("quarter"):
            q_tot_val = float(group["value_usd"].sum())
            q_map_val = float(group.loc[group["cusip"].isin(mapped_dict), "value_usd"].sum())
            q_val_cov[str(q)] = round(q_map_val / q_tot_val, 4) if q_tot_val > 0 else 0.0

            q_tot_cnt = len(group)
            q_map_cnt = int(group["cusip"].isin(mapped_dict).sum())
            q_cnt_cov[str(q)] = round(q_map_cnt / q_tot_cnt, 4) if q_tot_cnt > 0 else 0.0

    return {
        "total_count": total_count,
        "mapped_count": mapped_count,
        "count_coverage": round(count_cov, 4),
        "total_value_usd": total_val,
        "mapped_value_usd": mapped_val,
        "value_coverage": round(value_cov, 4),
        "quarterly_value_coverage": q_val_cov,
        "quarterly_count_coverage": q_cnt_cov
    }


def verify_institution_filings_status(name: str, cik: str, submission_json: Dict[str, Any]) -> Dict[str, Any]:
    """
    기관의 SEC submissions 데이터를 기반으로 상태(정상/부분/없음)를 판정.
    - 2024~2026 파일럿 구간 10개 분기 모두 제출: 정상
    - 1~9분기: 부분
    - 0건: 없음 (미확인)
    """
    recent = submission_json.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    
    quarters_list = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1", "2026Q2"]
    filed_quarters = set()
    for f, d in zip(forms, dates):
        if "13F" in f:
            y = d[:4]
            m = int(d[5:7])
            q = f"{y}Q{(m-1)//3 + 1}"
            if q in quarters_list:
                filed_quarters.add(q)
    
    count = len(filed_quarters)
    if count == 10:
        status = "정상"
    elif count > 0:
        status = "부분"
    else:
        status = "없음 (미확인)"
        
    return {
        "institution": name,
        "cik": cik,
        "sec_name": submission_json.get("name", "N/A"),
        "total_13f_count": len([f for f in forms if "13F" in f]),
        "pilot_filings_count": count,
        "status": status
    }


def filter_non_equity_tickers(
    mapping_dict: Dict[str, str]
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    OpenFIGI 결과 중 외환/비주식 접미사(GBP, EUR, USD 등)가 붙은 티커를 필터링.
    - 정규 미국 주식 티커는 일반적으로 통화 코드가 붙지 않음
    - (통과 매핑 딕셔너리, 제외된 매핑 딕셔너리) 반환
    """
    filtered = {}
    rejected = {}
    invalid_suffixes = ("EUR", "GBP", "USD", "CAD", "JPY", "AUD", "CHF", "HKD")
    
    for cusip, ticker in mapping_dict.items():
        t_clean = str(ticker).strip().upper()
        is_bad = False
        if len(t_clean) > 4:
            for sfx in invalid_suffixes:
                if t_clean.endswith(sfx):
                    is_bad = True
                    break
        
        if is_bad:
            rejected[cusip] = ticker
        else:
            filtered[cusip] = ticker

    return filtered, rejected


def calculate_quarterly_universe_dynamics(
    df: pd.DataFrame,
    quarter_col: str = "quarter",
    ticker_col: str = "ticker"
) -> pd.DataFrame:
    """
    분기별 유니버스 변동(신규 편입 종목 수, 편출 종목 수, 유지 종목 수) 계산.
    """
    quarters = sorted(df[quarter_col].unique())
    records = []
    
    for i, q in enumerate(quarters):
        curr_tickers = set(df[df[quarter_col] == q][ticker_col].dropna().unique())
        if i == 0:
            records.append({
                "quarter": q,
                "total_universe": len(curr_tickers),
                "added": len(curr_tickers),
                "dropped": 0,
                "maintained": len(curr_tickers)
            })
        else:
            prev_tickers = set(df[df[quarter_col] == quarters[i-1]][ticker_col].dropna().unique())
            added = len(curr_tickers - prev_tickers)
            dropped = len(prev_tickers - curr_tickers)
            maintained = len(curr_tickers & prev_tickers)
            records.append({
                "quarter": q,
                "total_universe": len(curr_tickers),
                "added": added,
                "dropped": dropped,
                "maintained": maintained
            })
            
    return pd.DataFrame(records)


def calculate_sample_statistics(df: pd.DataFrame) -> Dict[str, Any]:
    if df.empty:
        return {
            "raw_records": 0,
            "unique_tickers": 0,
            "stock_quarter_pairs": 0,
            "matured_pairs": 0,
            "quarterly_pairs_table": {}
        }

    raw_records = len(df)
    unique_tickers = df["ticker"].nunique()

    pairs_df = df[["quarter", "ticker"]].drop_duplicates()
    stock_quarter_pairs = len(pairs_df)

    quarterly_counts = df.groupby("quarter")["ticker"].nunique().to_dict()

    if "has_matured_label" in df.columns:
        matured_df = df[df["has_matured_label"] == True][["quarter", "ticker"]].drop_duplicates()
        matured_pairs = len(matured_df)
    else:
        matured_pairs = stock_quarter_pairs

    return {
        "raw_records": raw_records,
        "unique_tickers": unique_tickers,
        "stock_quarter_pairs": stock_quarter_pairs,
        "matured_pairs": matured_pairs,
        "quarterly_pairs_table": quarterly_counts
    }


def build_institution_quarter_matrix(
    filings_log: List[Dict[str, Any]],
    institutions: List[str],
    quarters: List[str]
) -> pd.DataFrame:
    """
    기관(21) × 분기(10) 수집 현황 매트릭스 생성.
    각 칸: 성공 (N종목/M행) / 공시없음 / 404 / 시간초과_미시도 / 파싱실패 등
    """
    matrix = {inst: {q: "공시없음" for q in quarters} for inst in institutions}

    for log in filings_log:
        inst = log.get("institution")
        q = log.get("quarter")
        status = log.get("status", "성공")
        mapped_t = log.get("mapped_tickers", 0)
        mapped_i = log.get("mapped_items", 0)

        if inst in matrix and q in matrix[inst]:
            if status == "성공":
                matrix[inst][q] = f"성공 ({mapped_t}종목/{mapped_i}행)"
            else:
                matrix[inst][q] = status

    df = pd.DataFrame.from_dict(matrix, orient="index")
    return df[quarters]


def filter_by_analysis_window(
    df: pd.DataFrame,
    start_quarter: str,
    end_quarter: str,
    check_clean: bool = True
) -> pd.DataFrame:
    if check_clean:
        forbidden = ["return", "alpha", "cagr", "sharpe", "profit"]
        for col in df.columns:
            if any(f in col.lower() for f in forbidden):
                raise PermissionError(f"구간 선정 로직이 성과 지표({col})에 접근할 수 없습니다.")

    filtered = df[(df["quarter"] >= start_quarter) & (df["quarter"] <= end_quarter)].copy()
    return filtered


def filter_unmatured_labels(
    df: pd.DataFrame,
    as_of_date: Optional[pd.Timestamp] = None
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    as_of = pd.to_datetime(as_of_date) if as_of_date is not None else pd.Timestamp.now()
    if df.empty or "target_end_date" not in df.columns:
        return df, pd.DataFrame()

    matured_mask = pd.to_datetime(df["target_end_date"]) <= as_of
    matured_df = df[matured_mask].copy()
    excluded_df = df[~matured_mask].copy()

    return matured_df, excluded_df


def save_failed_cusips_report(
    holdings_df: pd.DataFrame,
    mapped_dict: Dict[str, str],
    output_path: Path
):
    df = holdings_df.copy()
    if "is_13f_eligible" in df.columns:
        df = df[df["is_13f_eligible"] == True]

    failed_df = df[~df["cusip"].isin(mapped_dict)].copy()
    cols = ["cusip", "name_of_issuer", "value_usd", "quarter"]
    avail_cols = [c for c in cols if c in failed_df.columns]
    failed_df = failed_df[avail_cols].sort_values(by="value_usd", ascending=False)

    def classify_type(name: str) -> str:
        u_name = str(name).upper()
        if "ETF" in u_name or "ISHARES" in u_name or "SPDR" in u_name or "VANGUARD" in u_name:
            return "ETF/INDEX"
        elif "NOTE" in u_name or "BOND" in u_name:
            return "BOND/DEBT"
        elif "COM" in u_name or "CORP" in u_name or "INC" in u_name:
            return "COMMON_STOCK"
        return "미분류"

    if "name_of_issuer" in failed_df.columns:
        failed_df["estimated_security_type"] = failed_df["name_of_issuer"].apply(classify_type)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    failed_df.to_csv(output_path, index=False, encoding="utf-8")
    logger.info(f"Saved {len(failed_df)} failed CUSIPs to {output_path}")
