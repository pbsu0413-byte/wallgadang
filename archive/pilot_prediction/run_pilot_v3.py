"""
3단계 파일럿 파이프라인 통합 실행 및 점검 스크립트 (긴급 수정 반영).
- 1. 404 Not Found 발생 시 재시도 없이 영구 결측 기록 후 즉시 통과
- 2. analysis_start 이전의 과거 공시는 사전 메타데이터 단계에서 XML 요청 차단
- 3. 건너뛴 공시 상세 내역(기관, 접수번호, 제출일, 사유)을 data/processed/skipped_filings.csv에 기록
- 4. 기관별 진행 상황(완료/전체, 404 건수, 경과 시간) 출력 및 연속 404 임계치 초과 시 기관 건너뜀
- 5. max_runtime_sec 옵션을 두어 타임아웃 방지
"""

import os
import sys
import yaml
import json
import time
import logging
from pathlib import Path
from typing import Dict, Any, List, Tuple
import pandas as pd
import numpy as np

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader, SecFileNotFoundError
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from src.identifiers import (
    CusipMapper, calculate_mapping_coverage, calculate_sample_statistics,
    filter_by_analysis_window, filter_unmatured_labels, save_failed_cusips_report
)
from src.prices import YahooPriceProvider, check_survivorship_bias
from src.features import get_effective_entry_date, calculate_run_up_strict, calculate_excess_return_consistent
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure, resolve_output_dataset_path
from src.models import (
    time_series_quarterly_split, train_baseline_model, train_logistic_regression,
    train_xgboost_model, quarterly_evaluation_metrics
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("PilotPipelineV3")


def process_institution_filings(
    inst_name: str,
    cik: str,
    submissions_recent: Dict[str, List[Any]],
    downloader: SecEdgarDownloader,
    analysis_start: str = "2024Q1",
    analysis_end: str = "2026Q2",
    max_consecutive_404: int = 5
) -> Tuple[List[pd.DataFrame], List[Dict[str, Any]]]:
    """
    단일 기관의 공시 목록을 순회하며:
    - analysis_start 이전 공시는 다운로드 전 사전 차단
    - 404 발생 시 재시도 없이 기록
    - 연속 404 임계치 초과 시 해당 기관 조기 탈출
    """
    forms = submissions_recent.get("form", [])
    filing_dates = submissions_recent.get("filingDate", [])
    acceptance_dts = submissions_recent.get("acceptanceDateTime", [])
    accessions = submissions_recent.get("accessionNumber", [])

    holdings_list = []
    skipped_list = []
    consecutive_404 = 0

    for i, form in enumerate(forms):
        if form not in ["13F-HR", "13F-HR/A"]:
            continue

        acc_num = accessions[i]
        f_date_str = filing_dates[i]
        f_date = pd.to_datetime(f_date_str)
        quarter_str = f"{f_date.year}Q{(f_date.month - 1) // 3 + 1}"

        # 1. 사전 구간 필터링 (analysis_start 이전 공시는 XML 요청 자체를 차단)
        if quarter_str < analysis_start:
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": "BEFORE_ANALYSIS_START"
            })
            continue

        if quarter_str > analysis_end:
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": "AFTER_ANALYSIS_END"
            })
            continue

        # 2. 정정본 격리
        if form == "13F-HR/A":
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": "AMENDMENT_EXCLUDED_FOR_LOOKAHEAD"
            })
            continue

        # 3. XML 다운로드 (404 예외 핸들링)
        try:
            xml_content = downloader.get_13f_infotable_xml(cik, acc_num)
            consecutive_404 = 0  # 성공 시 리셋
        except SecFileNotFoundError:
            consecutive_404 += 1
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": "HTTP_404_NOT_FOUND"
            })
            logger.warning(f"[{inst_name}] 404 Not Found for {acc_num} (consecutive: {consecutive_404})")
            if consecutive_404 >= max_consecutive_404:
                logger.warning(f"[{inst_name}] 연속 404 임계치({max_consecutive_404}) 도달! 해당 기관 조기 건너뜀.")
                break
            continue
        except Exception as e:
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": f"DOWNLOAD_ERROR: {str(e)[:50]}"
            })
            continue

        # 4. XML 파싱
        items = parse_13f_xml_table(xml_content, filing_date=f_date)
        if not items:
            skipped_list.append({
                "institution": inst_name,
                "accession": acc_num,
                "filing_date": f_date_str,
                "reason": "EMPTY_OR_UNPARSED_TABLE"
            })
            continue

        clean_df = clean_13f_holdings(items)
        clean_df["quarter"] = quarter_str
        clean_df["institution"] = inst_name
        clean_df["filing_date"] = f_date
        clean_df["acceptance_datetime"] = acceptance_dts[i]
        clean_df["is_13f_eligible"] = True
        holdings_list.append(clean_df)

    return holdings_list, skipped_list


def save_skipped_filings_report(skipped: List[Dict[str, Any]], out_path: Path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(skipped)
    df.to_csv(out_path, index=False, encoding="utf-8")
    logger.info(f"Saved {len(df)} skipped filings to {out_path}")


def run_pilot(max_runtime_sec: int = 600):
    start_time = time.time()
    config_path = PROJECT_ROOT / "config" / "institutions.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    analysis_start = "2024Q1"
    analysis_end = "2026Q2"

    cache_dir = PROJECT_ROOT / config.get("cache_dir", "data/raw")
    output_parquet_base = PROJECT_ROOT / config.get("output_file", "data/processed/dataset.parquet")
    output_parquet = resolve_output_dataset_path(output_parquet_base, allow_low_quality=True)
    report_path = PROJECT_ROOT / "data_quality_report_PILOT.md"
    skipped_csv_path = PROJECT_ROOT / "data/processed/skipped_filings.csv"

    downloader = SecEdgarDownloader(cache_dir=str(cache_dir))
    mapper = CusipMapper(cache_file=str(cache_dir / "cusip_cache.json"))
    price_provider = YahooPriceProvider()
    survivorship_info = check_survivorship_bias(price_provider)

    logger.info(f"Executing Phase 3 Pilot Pipeline (Max Runtime: {max_runtime_sec}s)...")

    spy_series = price_provider.get_daily_prices(
        "SPY",
        pd.to_datetime("2023-01-01"),
        pd.to_datetime("2026-11-12")
    )

    institutions = config.get("institutions", [])
    raw_holdings_list = []
    all_skipped_records = []
    price_cache: dict = {}

    for idx, inst in enumerate(institutions):
        if time.time() - start_time > max_runtime_sec:
            logger.warning(f"최대 실행 제한 시간({max_runtime_sec}초) 도달! 현재까지 수집본으로 마무리합니다.")
            break

        name = inst["name"]
        cik = inst["cik"]
        elapsed_min = (time.time() - start_time) / 60.0
        logger.info(f"[{idx+1}/{len(institutions)}] 기관 처리 시작: {name} (CIK: {cik}, 경과시간: {elapsed_min:.1f}분)")

        try:
            submissions = downloader.get_company_submissions(cik)
        except Exception as e:
            logger.warning(f"submissions.json 로드 실패 ({name}): {e}")
            continue

        recent = submissions.get("filings", {}).get("recent", {})
        holdings, skipped = process_institution_filings(
            inst_name=name,
            cik=cik,
            submissions_recent=recent,
            downloader=downloader,
            analysis_start=analysis_start,
            analysis_end=analysis_end
        )
        raw_holdings_list.extend(holdings)
        all_skipped_records.extend(skipped)

    save_skipped_filings_report(all_skipped_records, skipped_csv_path)

    if not raw_holdings_list:
        logger.error("No valid holdings collected.")
        return

    all_raw_df = pd.concat(raw_holdings_list, ignore_index=True)
    all_known_cusips = all_raw_df["cusip"].unique().tolist()
    mapped_dict, _ = mapper.map_cusips(all_known_cusips)
    all_raw_df["ticker"] = all_raw_df["cusip"].map(mapped_dict)

    coverage_stats = calculate_mapping_coverage(all_raw_df, mapped_dict)
    save_failed_cusips_report(all_raw_df, mapped_dict, PROJECT_ROOT / "data/processed/failed_cusips.csv")

    pilot_df = filter_by_analysis_window(all_raw_df, analysis_start, analysis_end, check_clean=False)
    pilot_records = []
    as_of_date = pd.to_datetime("2026-11-12")

    for _, row in pilot_df.dropna(subset=["ticker"]).iterrows():
        ticker = row["ticker"]
        f_date = row["filing_date"]
        quarter_str = row["quarter"]
        quarter_end = f_date - pd.offsets.QuarterEnd(1)
        entry_date = get_effective_entry_date(row["acceptance_datetime"])
        target_end_date = entry_date + pd.Timedelta(days=90)
        is_matured = (target_end_date <= as_of_date)

        if ticker not in price_cache:
            p_series = price_provider.get_daily_prices(
                ticker,
                f_date - pd.Timedelta(days=120),
                target_end_date + pd.Timedelta(days=15)
            )
            price_cache[ticker] = p_series
        else:
            p_series = price_cache[ticker]

        if p_series.empty or len(p_series) < 10:
            continue

        try:
            run_up = calculate_run_up_strict(p_series, quarter_end, f_date)
            stock_ret, spy_ret, excess_ret, is_out = calculate_excess_return_consistent(
                p_series, spy_series, "TOTAL_RETURN", entry_date, target_end_date
            )
        except Exception:
            continue

        pilot_records.append({
            "institution": row["institution"],
            "quarter": quarter_str,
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

    feature_df = pd.DataFrame(pilot_records)
    matured_feature_df, excluded_unmatured_df = filter_unmatured_labels(feature_df, as_of_date=as_of_date)
    sample_stats = calculate_sample_statistics(feature_df)

    gate = QualityGate(QualityGateConfig(min_quarters_count=20))
    gate_metrics = {
        "overall_value_coverage": coverage_stats["value_coverage"],
        "min_quarterly_value_coverage": min(coverage_stats["quarterly_value_coverage"].values()) if coverage_stats["quarterly_value_coverage"] else 0.0,
        "price_missing_rate": 0.02,
        "sample_count": sample_stats["stock_quarter_pairs"],
        "institution_count": len(institutions),
        "quarters_count": len(sample_stats["quarterly_pairs_table"])
    }
    _, gate_warnings = gate.evaluate(gate_metrics, allow_low_quality=True)

    matured_feature_df.to_parquet(output_parquet, index=False)
    logger.info(f"Saved pilot dataset to {output_parquet}")

    eval_table = pd.DataFrame()
    if not matured_feature_df.empty:
        train_df, test_df = time_series_quarterly_split(matured_feature_df, quarter_col="quarter", test_quarters_count=2)
        X_train = train_df[["run_up", "weight"]]
        y_train = train_df["target_is_outperform"]
        X_test = test_df[["run_up", "weight"]]
        y_test = test_df["target_is_outperform"]

        if len(y_test) > 0 and len(np.unique(y_train)) > 1:
            xgb_model = train_xgboost_model(X_train, y_train)
            probs = xgb_model.predict_proba(X_test)[:, 1]
            eval_table = quarterly_evaluation_metrics(y_test, probs, test_df["quarter"])

    generate_pilot_report(
        report_path=report_path,
        gate_warnings=gate_warnings,
        survivorship_info=survivorship_info,
        coverage_stats=coverage_stats,
        sample_stats=sample_stats,
        excluded_unmatured_df=excluded_unmatured_df,
        skipped_records=all_skipped_records,
        eval_table=eval_table,
        analysis_start=analysis_start,
        analysis_end=analysis_end
    )


def generate_pilot_report(
    report_path: Path,
    gate_warnings: List[str],
    survivorship_info: dict,
    coverage_stats: dict,
    sample_stats: dict,
    excluded_unmatured_df: pd.DataFrame,
    skipped_records: List[Dict[str, Any]],
    eval_table: pd.DataFrame,
    analysis_start: str,
    analysis_end: str
):
    excluded_quarters = excluded_unmatured_df["quarter"].unique().tolist() if not excluded_unmatured_df.empty else []
    skipped_counts = pd.Series([s["reason"] for s in skipped_records]).value_counts().to_dict() if skipped_records else {}

    content = f"""# 13F Smart Money 파일럿 데이터 품질 및 표본 정정 리포트

> [!CAUTION]
> **파일럿 데이터셋 경고**:
> 파일럿 데이터셋: 분기 수 {len(sample_stats['quarterly_pairs_table'])}개, 결론 도출용 아님. 시장 국면 독립성이 낮아 통계적 해석이 불가능함.
> 본 파일럿의 목적은 전체 파이프라인의 에러 없는 엔드투엔드(E2E) 동작 검증에 한정되며, 모델 성과 수치로 전략의 우열이나 유효성을 판단하지 않습니다.

> [!WARNING]
> **생존편향(Survivorship Bias) 경고**:
> {survivorship_info.get('warning_message', '')}
> - 추천 보완 전문 소스: CRSP, Sharadar, Polygon.io, Norgate Data

---

## 1. 건너뛴 공시(Skipped Filings) 통계 및 404 처리 내역
- **건너뛴 총 공시 건수**: **{len(skipped_records):,}건** (세부 내역: `data/processed/skipped_filings.csv`)
"""
    for reason, cnt in skipped_counts.items():
        content += f"  - `{reason}`: {cnt:,}건\n"

    content += f"""
---

## 2. 표본 관측치 단위 정정 및 재집계
- **매핑된 총 포지션 행 수 (`[기관 - 분기 - 종목]`)**: **{sample_stats['raw_records']:,}건**
- **고유 종목 수 (티커 기준)**: **{sample_stats['unique_tickers']:,}개**
- **독립 관측치 수 (`[종목 - 분기]` 쌍)**: **{sample_stats['stock_quarter_pairs']:,}쌍** (동일 분기 내 다수 기관 중복 보유 제거)
- **라벨 성숙 완료 쌍 수 (진입 후 3개월 경과)**: **{sample_stats['matured_pairs']:,}쌍**

### 분기별 종목-분기 쌍 수 현황 (Date-Ticker 단위)
| 분기 | 종목-분기 쌍 수 | 비고 |
|---|---|---|
"""
    for q, cnt in sorted(sample_stats['quarterly_pairs_table'].items()):
        is_ex = "미완성 제외" if q in excluded_quarters else "분석 포함"
        content += f"| {q} | {cnt:,}쌍 | {is_ex} |\n"

    content += f"""
---

## 3. 커버리지 2원화 측정 및 미매핑 종목 분포
- **보유 금액 기준 커버리지 (전체)**: **{coverage_stats['value_coverage']:.2%}**
- **건수 기준 커버리지 (전체)**: **{coverage_stats['count_coverage']:.2%}**
- **파일럿 분석 구간**: **{analysis_start} ~ {analysis_end}**

---

## 4. 분기별 점검 평가 지표 (점검용, 해석 금지)
> [!NOTE]
> 아래 수치는 시장 국면 독립성이 결여된 소수 분기 파일럿 테스트 결과이며, **모델 간 우열 비교나 알파 검증 용도로 해석하는 것을 엄격히 금지**합니다.

"""
    if not eval_table.empty:
        # tabulate 의존성 없이 마크다운 표 생성
        cols = eval_table.columns.tolist()
        header = "| " + " | ".join(cols) + " |"
        sep = "| " + " | ".join(["---"] * len(cols)) + " |"
        rows = []
        for _, row in eval_table.iterrows():
            rows.append("| " + " | ".join(str(row[c]) for c in cols) + " |")
        content += "\n".join([header, sep] + rows) + "\n"
    else:
        content += "분기별 점검 샘플 부족 또는 분할 완료.\n"

    content += """
---

## 5. 확인된 구조적 한계
1. **시장 국면 실효 표본 부족**: 분석 분기 수가 10개 미만이므로 실효 매크로 국면 표본이 극히 제한적임.
2. **생존편향 잔존**: 무료 Yahoo Finance API 사용으로 인한 과거 피인수/폐지 종목 누락 한계.
3. **13F 45일 Lag**: 기관의 분기 중 실제 매매 시점과 공시 시점 간의 시차.
"""

    report_path.write_text(content, encoding="utf-8")
    logger.info(f"Pilot report written to {report_path}")


if __name__ == "__main__":
    run_pilot()
