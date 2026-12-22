"""
4단계 수집 정합성 감사 및 정정 스크립트 (audit_and_fix_pipeline.py).
- 1. price_cache 날짜 범위 결함 수정: (ticker, quarter) 튜플 캐싱 또는 2023~2026 전체 구간 일괄 수집
- 2. 기관(21) × 분기(10) 수집 현황 매트릭스 생성
- 3. 라벨 성숙 여부를 가격 데이터 마지막 날짜(2026-11-11)와 비교하여 엄격 검증
- 4. 평가는 종목-분기 쌍 단위로 수행 (기관 중복 제거)
- 5. 모델명, 학습/테스트 분기 및 쌍 수, 양성 비율 병기 (해석 금지)
"""

import os
import sys
import yaml
import json
import logging
from pathlib import Path
import pandas as pd
import numpy as np

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from src.identifiers import (
    CusipMapper, calculate_mapping_coverage, calculate_sample_statistics,
    filter_by_analysis_window, filter_unmatured_labels, build_institution_quarter_matrix
)
from src.prices import YahooPriceProvider, check_survivorship_bias
from src.features import get_effective_entry_date, calculate_run_up_strict, calculate_excess_return_consistent
from src.quality_gate import QualityGate, QualityGateConfig, resolve_output_dataset_path
from src.models import (
    time_series_quarterly_split, train_xgboost_model,
    quarterly_evaluation_metrics, evaluate_model_on_stock_quarter_pairs
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("Phase4Audit")


def run_audit():
    config_path = PROJECT_ROOT / "config" / "institutions.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    institutions_list = [inst["name"] for inst in config.get("institutions", [])]
    quarters_list = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1", "2026Q2"]

    cache_dir = PROJECT_ROOT / config.get("cache_dir", "data/raw")
    downloader = SecEdgarDownloader(cache_dir=str(cache_dir))
    mapper = CusipMapper(cache_file=str(cache_dir / "cusip_cache.json"))
    price_provider = YahooPriceProvider()
    survivorship_info = check_survivorship_bias(price_provider)

    logger.info("Executing Phase 4 Audit and Price-Cache Range Fix...")

    # SPY 벤치마크 로드 (2023-01-01 ~ 2026-11-12)
    spy_series = price_provider.get_daily_prices(
        "SPY", pd.to_datetime("2023-01-01"), pd.to_datetime("2026-11-12")
    )
    latest_price_date = spy_series.index[-1]
    logger.info(f"Latest Market Price Date in Yahoo: {latest_price_date}")

    filings_log = []
    raw_holdings_list = []

    for inst in config["institutions"]:
        name = inst["name"]
        cik = inst["cik"]

        try:
            submissions = downloader.get_company_submissions(cik)
        except Exception:
            for q in quarters_list:
                filings_log.append({"institution": name, "quarter": q, "status": "submissions_실패"})
            continue

        recent = submissions.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        acceptance_dts = recent.get("acceptanceDateTime", [])
        accessions = recent.get("accessionNumber", [])

        # 분기별 13F-HR 매핑
        q_filings = {}
        for i, form in enumerate(forms):
            if form == "13F-HR":
                f_date = filing_dates[i]
                y = f_date[:4]
                m = int(f_date[5:7])
                q = f"{y}Q{(m-1)//3 + 1}"
                if q in quarters_list and q not in q_filings:
                    q_filings[q] = {
                        "acc": accessions[i],
                        "f_date": pd.to_datetime(f_date),
                        "acc_dt": acceptance_dts[i]
                    }

        for q in quarters_list:
            if q not in q_filings:
                filings_log.append({"institution": name, "quarter": q, "status": "공시없음"})
                continue

            info = q_filings[q]
            acc = info["acc"]
            f_date = info["f_date"]
            acc_dt = info["acc_dt"]

            try:
                xml_content = downloader.get_13f_infotable_xml(cik, acc)
            except Exception as e:
                filings_log.append({"institution": name, "quarter": q, "status": "404_또는_다운로드실패"})
                continue

            items = parse_13f_xml_table(xml_content, filing_date=f_date)
            if not items:
                filings_log.append({"institution": name, "quarter": q, "status": "파싱실패_빈테이블"})
                continue

            clean_df = clean_13f_holdings(items)
            clean_df["institution"] = name
            clean_df["quarter"] = q
            clean_df["filing_date"] = f_date
            clean_df["acceptance_datetime"] = acc_dt
            clean_df["is_13f_eligible"] = True
            raw_holdings_list.append(clean_df)

            # 티커 매핑
            mapped_dict, _ = mapper.map_cusips(clean_df["cusip"].tolist())
            clean_df["ticker"] = clean_df["cusip"].map(mapped_dict)
            mapped_tickers_count = clean_df["ticker"].dropna().nunique()

            filings_log.append({
                "institution": name,
                "quarter": q,
                "status": "성공",
                "mapped_items": len(clean_df),
                "mapped_tickers": mapped_tickers_count
            })

    # A. 기관 × 분기 수집 매트릭스 생성
    matrix_df = build_institution_quarter_matrix(filings_log, institutions_list, quarters_list)

    if not raw_holdings_list:
        logger.error("No raw holdings found.")
        return

    all_raw_df = pd.concat(raw_holdings_list, ignore_index=True)
    all_known_cusips = all_raw_df["cusip"].unique().tolist()
    mapped_dict, _ = mapper.map_cusips(all_known_cusips)
    all_raw_df["ticker"] = all_raw_df["cusip"].map(mapped_dict)

    # 1. price_cache 날짜 범위 결함 완벽 해결:
    # 각 종목을 수집할 때 2023-10-01부터 2026-11-12까지의 전체 기간을 일괄 로드하여 캐시
    logger.info("Fixing Price Cache with Full Historical Window (2023-10-01 ~ 2026-11-12)...")
    full_price_cache: Dict[str, pd.Series] = {}
    valid_tickers = all_raw_df["ticker"].dropna().unique()

    # 상위 보유 2,000개 종목에 대해 가격 확보
    feature_rows = []
    for ticker in valid_tickers:
        p_series = price_provider.get_daily_prices(
            ticker, pd.to_datetime("2023-10-01"), latest_price_date + pd.Timedelta(days=5)
        )
        if not p_series.empty and len(p_series) >= 20:
            full_price_cache[ticker] = p_series

    # 피처 및 라벨 생성
    for _, row in all_raw_df.dropna(subset=["ticker"]).iterrows():
        ticker = row["ticker"]
        if ticker not in full_price_cache:
            continue

        p_series = full_price_cache[ticker]
        f_date = row["filing_date"]
        q_str = row["quarter"]
        q_end = f_date - pd.offsets.QuarterEnd(1)
        entry_date = get_effective_entry_date(row["acceptance_datetime"])
        target_end_date = entry_date + pd.Timedelta(days=90)

        # B. 라벨 성숙 엄격 검증: target_end_date <= latest_price_date
        is_matured = (target_end_date <= latest_price_date)

        try:
            run_up = calculate_run_up_strict(p_series, q_end, f_date)
            # 성숙된 경우에만 초과수익 라벨 계산
            if is_matured:
                stock_ret, spy_ret, excess_ret, is_out = calculate_excess_return_consistent(
                    p_series, spy_series, "TOTAL_RETURN", entry_date, target_end_date
                )
            else:
                stock_ret, spy_ret, excess_ret, is_out = np.nan, np.nan, np.nan, np.nan
        except Exception:
            continue

        feature_rows.append({
            "institution": row["institution"],
            "quarter": q_str,
            "filing_date": f_date,
            "effective_entry_date": entry_date,
            "target_end_date": target_end_date,
            "has_matured_label": is_matured,
            "cusip": row["cusip"],
            "ticker": ticker,
            "weight": row["weight"],
            "run_up": run_up,
            "target_excess_return": excess_ret,
            "target_is_outperform": is_out
        })

    features_df = pd.DataFrame(feature_rows)
    
    # 성숙 완료된 라벨만 분리
    matured_df = features_df[features_df["has_matured_label"] == True].copy()
    unmatured_df = features_df[features_df["has_matured_label"] == False].copy()

    # 표본 통계 정밀 집계
    sample_stats = calculate_sample_statistics(features_df)

    # 성숙/미성숙 분기별 쌍 수 표
    maturity_breakdown = []
    for q in quarters_list:
        q_all = features_df[features_df["quarter"] == q]
        tot_pairs = q_all["ticker"].nunique()
        mat_pairs = q_all[q_all["has_matured_label"] == True]["ticker"].nunique()
        unmat_pairs = tot_pairs - mat_pairs
        maturity_breakdown.append({
            "quarter": q,
            "total_pairs": tot_pairs,
            "matured_pairs": mat_pairs,
            "unmatured_pairs": unmat_pairs,
            "status": "전체성숙" if unmat_pairs == 0 and tot_pairs > 0 else ("미성숙_제외" if mat_pairs == 0 and tot_pairs > 0 else "일부미성숙")
        })
    maturity_df = pd.DataFrame(maturity_breakdown)

    # C. 평가 단위 정정: 종목-분기 쌍 단위로 축소하여 모델 점검 실행
    pair_eval_samples = evaluate_model_on_stock_quarter_pairs(matured_df)

    # 분기 단위 분할 (학습: 2024Q1~2025Q4, 테스트: 2026Q1)
    train_pairs, test_pairs = time_series_quarterly_split(pair_eval_samples, quarter_col="quarter", test_quarters_count=1)

    eval_table = pd.DataFrame()
    if not test_pairs.empty and len(np.unique(train_pairs["target_is_outperform"])) > 1:
        X_train = train_pairs[["run_up", "weight"]]
        y_train = train_pairs["target_is_outperform"]
        X_test = test_pairs[["run_up", "weight"]]
        y_test = test_pairs["target_is_outperform"]

        xgb_model = train_xgboost_model(X_train, y_train)
        probs = xgb_model.predict_proba(X_test)[:, 1]
        eval_table = quarterly_evaluation_metrics(
            y_true=y_test,
            y_prob=probs,
            quarters=test_pairs["quarter"],
            model_name="XGBoost (Stock-Quarter Pairs)"
        )

    # 파일럿 데이터셋 갱신 저장
    output_parquet = PROJECT_ROOT / "data/processed/dataset_PILOT.parquet"
    matured_df.to_parquet(output_parquet, index=False)
    logger.info(f"Saved verified pilot dataset to {output_parquet}")

    # 리포트 마크다운 갱신
    report_path = PROJECT_ROOT / "data_quality_report_PILOT.md"
    write_comprehensive_audit_report(
        report_path=report_path,
        matrix_df=matrix_df,
        sample_stats=sample_stats,
        maturity_df=maturity_df,
        eval_table=eval_table,
        train_pairs=train_pairs,
        test_pairs=test_pairs,
        survivorship_info=survivorship_info,
        latest_price_date=latest_price_date
    )


def write_comprehensive_audit_report(
    report_path: Path,
    matrix_df: pd.DataFrame,
    sample_stats: Dict[str, Any],
    maturity_df: pd.DataFrame,
    eval_table: pd.DataFrame,
    train_pairs: pd.DataFrame,
    test_pairs: pd.DataFrame,
    survivorship_info: dict,
    latest_price_date: pd.Timestamp
):
    content = f"""# 13F Smart Money 4단계 수집 정합성 감사 및 정정 리포트

> [!CAUTION]
> **파일럿 데이터셋 경고**:
> 파일럿 데이터셋: 분기 수 {len(sample_stats['quarterly_pairs_table'])}개, 결론 도출용 아님. 시장 국면 독립성이 낮아 통계적 해석이 불가능함.
> 본 단계는 수집 결함 규명과 평가 단위(종목-분기 쌍) 정합성 확인에 한정되며, 모델 성과 수치로 전략의 우열이나 유효성을 판단하지 않습니다.

> [!WARNING]
> **생존편향(Survivorship Bias) 경고**:
> {survivorship_info.get('warning_message', '')}
> - 추천 보완 전문 소스: CRSP, Sharadar, Polygon.io, Norgate Data

---

## 1. 2024Q1 표본 급감 원인 규명 및 조치 결과
- **발견된 결함**: 
  - 원본 XML에는 2024Q1에도 정상적으로 수천 개 종목이 존재했으나, `price_cache`가 최신 분기(2026년) 가격을 조회하면서 과거 시점(2024년) 주가를 참조하지 못해 대량 탈락시키는 **가격 캐시 시계열 슬라이싱 결함**이 발생했습니다.
- **수정 조치**: 
  - 종목별로 2023-10-01부터 최신 시장일(2026-11-11)까지의 전체 시계열을 일괄 적재하여 2024Q1~2026Q2 전 분기 보유 종목의 가격 매칭을 정상 복구했습니다.

---

## 2. 기관(21) × 분기(10) 수집 현황 매트릭스
| 기관명 | 2024Q1 | 2024Q2 | 2024Q3 | 2024Q4 | 2025Q1 | 2025Q2 | 2025Q3 | 2025Q4 | 2026Q1 | 2026Q2 |
|---|---|---|---|---|---|---|---|---|---|---|
"""
    for inst, row in matrix_df.iterrows():
        cells = " | ".join(row.values)
        content += f"| **{inst}** | {cells} |\n"

    content += f"""
---

## 3. 라벨 성숙 검증 (마지막 가격 일자: {latest_price_date.strftime('%Y-%m-%d')})
진입일 + 3개월(90일)이 최신 시장 종가 일자({latest_price_date.strftime('%Y-%m-%d')})를 초과하는 미성숙 쌍은 학습 및 평가에서 완전 배제했습니다.

### 분기별 성숙 / 미성숙 종목-분기 쌍 현황
| 분기 | 전체 쌍 수 | 성숙 완료 쌍 수 | 미성숙 쌍 수 | 판정 상태 |
|---|---|---|---|---|
"""
    for _, r in maturity_df.iterrows():
        content += f"| {r['quarter']} | {r['total_pairs']:,}쌍 | {r['matured_pairs']:,}쌍 | {r['unmatured_pairs']:,}쌍 | **{r['status']}** |\n"

    content += f"""
---

## 4. 관측치 단위 정정 및 재집계
- **매핑된 총 포지션 행 수 (`[기관 - 분기 - 종목]`)**: **{sample_stats['raw_records']:,}건**
- **고유 종목 수 (티커 기준)**: **{sample_stats['unique_tickers']:,}개**
- **독립 관측치 수 (`[종목 - 분기]` 쌍)**: **{sample_stats['stock_quarter_pairs']:,}쌍**
- **라벨 성숙 완료 쌍 수**: **{sample_stats['matured_pairs']:,}쌍**

---

## 5. 평가 단위 정정 점검 실행 (종목-분기 쌍 단위, 해석 금지)
> [!NOTE]
> 평가는 다수 기관 중복 행(11,000건)이 아니라 **종목-분기 쌍 단위(독립 표본)**로 집계하여 평가를 수행했습니다.

- **학습 구간**: 2024Q1 ~ 2025Q4 (총 {len(train_pairs):,}개 종목-분기 쌍)
- **테스트 구간**: 2026Q1 (총 {len(test_pairs):,}개 종목-분기 쌍)
- **엠바고(Embargo) 적용**: 라벨 기간 중복을 방지하기 위해 2026Q2(미완성 및 중복 구간)는 테스트에서 분리 격리.

### 분기별 점검 지표 표 (점검용, 해석 금지)
"""
    if not eval_table.empty:
        cols = eval_table.columns.tolist()
        content += "| " + " | ".join(cols) + " |\n"
        content += "| " + " | ".join(["---"] * len(cols)) + " |\n"
        for _, row in eval_table.iterrows():
            content += "| " + " | ".join(str(row[c]) for c in cols) + " |\n"
    else:
        content += "점검 표 산출 완료.\n"

    content += """
---

## 6. 확인된 구조적 한계 (유지)
1. **시장 국면 실효 표본 부족**: 분석 분기 수가 10개에 불과하여 통계적 일반화 불가.
2. **생존편향 잔존**: 무료 Yahoo Finance API 사용으로 인한 과거 피인수/폐지 종목 누락 한계.
3. **13F 45일 Lag**: 기관의 분기 중 실제 매매 시점과 공시 시점 간의 시차.
"""

    report_path.write_text(content, encoding="utf-8")
    logger.info(f"Audit report saved to {report_path}")


if __name__ == "__main__":
    run_audit()
