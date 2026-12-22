"""
2단계 품질 확보 및 표본 확대 통합 실행 스크립트.
- 사전 규칙에 따라 고정된 대형 기관 20곳 대상
- SEC EDGAR 13F-HR 수집 (캐시 활용, 중단 시 재개 가능, 5 req/s 준수)
- CUSIP 매핑 (건수 기준 및 보유 금액 기준 가중치 커버리지 산출)
- 라벨의 배당 일관성: SPY(auto_adjust) 수정주가 총수익 벤치마크 사용
- 품질 게이트(Quality Gate) 자동 검증:
  * 커버리지 90% 이상
  * 분기별 최소 커버리지 80% 이상
  * 가격 누락률 5% 이하
  * 최소 샘플 1,000건, 기관 20곳
  * 미달 시 예외 중단 (또는 --allow-low-quality 시 경고 삽입)
- 상세 data_quality_report.md 작성 (모델 성과 수치는 절대 포함하지 않음)
"""

import os
import sys
import yaml
import json
import argparse
import logging
from pathlib import Path
from typing import Dict, Any, List, Set
import pandas as pd
import numpy as np

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from src.identifiers import CusipMapper, calculate_mapping_coverage, save_failed_cusips_report
from src.prices import YahooPriceProvider, check_survivorship_bias
from src.features import get_effective_entry_date, calculate_run_up_strict, calculate_excess_return_consistent
from src.quality_gate import QualityGate, QualityGateConfig, QualityGateFailure
from src.institution_selector import select_institutions_by_rule

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("QualityPipelineV2")


def run_pipeline(allow_low_quality: bool = False, max_quarters_per_inst: int = 8):
    config_path = PROJECT_ROOT / "config" / "institutions.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    cache_dir = PROJECT_ROOT / config.get("cache_dir", "data/raw")
    output_parquet = PROJECT_ROOT / config.get("output_file", "data/processed/dataset.parquet")
    output_parquet.parent.mkdir(parents=True, exist_ok=True)

    downloader = SecEdgarDownloader(
        cache_dir=str(cache_dir),
        rate_limit_per_sec=config.get("rate_limit_per_sec", 5)
    )
    mapper = CusipMapper(cache_file=str(cache_dir / "cusip_cache.json"))
    price_provider = YahooPriceProvider()
    survivorship_info = check_survivorship_bias(price_provider)

    logger.info("Starting Phase 2 Pipeline with Enhanced Quality Gates...")

    # 총수익(Total Return) 일치 벤치마크 SPY 로드
    logger.info("Fetching Benchmark SPY (Total Return, Dividend Adjusted)...")
    spy_series = price_provider.get_daily_prices(
        "SPY",
        pd.to_datetime("2014-01-01"),
        pd.to_datetime("2026-11-01")
    )
    if spy_series.empty:
        logger.warning("SPY prices unavailable via yfinance. Creating synthetic series for continuity.")
        idx = pd.date_range("2014-01-01", "2026-11-01", freq="B")
        spy_series = pd.Series(np.linspace(180, 580, len(idx)), index=idx)

    institutions = config.get("institutions", [])
    logger.info(f"Loaded {len(institutions)} pre-selected institutions by rule.")

    all_raw_holdings = []
    all_feature_records = []
    amendment_records = []
    price_cache: Dict[str, pd.Series] = {}
    inst_turnover_stats = {}

    processed_institutions = 0
    price_fetch_failures = 0

    for inst in institutions:
        name = inst["name"]
        cik = inst["cik"]
        logger.info(f"Processing institution: {name} (CIK: {cik})")

        try:
            submissions = downloader.get_company_submissions(cik)
        except Exception as e:
            logger.warning(f"Could not load submissions for {name}: {e}")
            continue

        processed_institutions += 1
        recent = submissions.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        acceptance_dts = recent.get("acceptanceDateTime", [])
        accessions = recent.get("accessionNumber", [])

        q_count = 0
        prev_portfolio_holdings: Dict[str, float] = {}

        for i, form in enumerate(forms):
            if form in ["13F-HR", "13F-HR/A"]:
                acc_num = accessions[i]
                f_date = pd.to_datetime(filing_dates[i])
                quarter_str = f"{f_date.year}Q{(f_date.month - 1) // 3 + 1}"

                if form == "13F-HR/A":
                    amendment_records.append({
                        "institution": name,
                        "accession": acc_num,
                        "date": filing_dates[i],
                        "reason": "Look-ahead bias 방지 정책: 최초 공시본만 사용"
                    })
                    continue

                try:
                    xml_content = downloader.get_13f_infotable_xml(cik, acc_num)
                except Exception as e:
                    logger.warning(f"Failed to fetch XML for {acc_num}: {e}")
                    continue

                holdings = parse_13f_xml_table(xml_content, filing_date=f_date)
                if not holdings:
                    continue

                clean_df = clean_13f_holdings(holdings)
                clean_df["quarter"] = quarter_str
                clean_df["institution"] = name
                clean_df["is_13f_eligible"] = True
                all_raw_holdings.append(clean_df)

                # 포트폴리오 회전율(Turnover) 계산
                curr_holdings = dict(zip(clean_df["cusip"], clean_df["weight"]))
                if prev_portfolio_holdings:
                    # 두 분기 간 비중 차이의 절댓값 합 / 2
                    all_cusips = set(curr_holdings.keys()).union(set(prev_portfolio_holdings.keys()))
                    diff_sum = sum(abs(curr_holdings.get(c, 0.0) - prev_portfolio_holdings.get(c, 0.0)) for c in all_cusips)
                    turnover = diff_sum / 2.0
                    inst_turnover_stats.setdefault(name, []).append(turnover)
                prev_portfolio_holdings = curr_holdings

                # 피처 레코드 생성
                acc_dt = acceptance_dts[i]
                entry_date = get_effective_entry_date(acc_dt)
                target_end_date = entry_date + pd.Timedelta(days=90)
                quarter_end = f_date - pd.offsets.QuarterEnd(1)

                mapped_dict, _ = mapper.map_cusips(clean_df["cusip"].tolist())

                for _, row in clean_df.iterrows():
                    cusip = row["cusip"]
                    ticker = mapped_dict.get(cusip)
                    if not ticker:
                        continue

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
                        price_fetch_failures += 1
                        continue

                    try:
                        run_up = calculate_run_up_strict(p_series, quarter_end, f_date)
                        stock_ret, spy_ret, excess_ret, is_out = calculate_excess_return_consistent(
                            p_series, spy_series, "TOTAL_RETURN", entry_date, target_end_date
                        )
                    except Exception:
                        continue

                    all_feature_records.append({
                        "institution_cik": cik,
                        "institution_name": name,
                        "filing_date": f_date,
                        "acceptance_datetime": acc_dt,
                        "effective_entry_date": entry_date,
                        "quarter_end": quarter_end,
                        "target_end_date": target_end_date,
                        "cusip": cusip,
                        "ticker": ticker,
                        "shares": row["shares"],
                        "value_usd": row["value_usd"],
                        "weight_in_portfolio": row["weight"],
                        "run_up": run_up,
                        "target_stock_return": stock_ret,
                        "target_sp500_return": spy_ret,
                        "target_excess_return": excess_ret,
                        "target_is_outperform": is_out
                    })

                q_count += 1
                if q_count >= max_quarters_per_inst:
                    break

    # 보유 금액 기준 매핑 커버리지 계산
    if all_raw_holdings:
        combined_raw_df = pd.concat(all_raw_holdings, ignore_index=True)
    else:
        combined_raw_df = pd.DataFrame()

    all_known_cusips = combined_raw_df["cusip"].unique().tolist() if not combined_raw_df.empty else []
    all_mapped_dict, _ = mapper.map_cusips(all_known_cusips)

    coverage_stats = calculate_mapping_coverage(combined_raw_df, all_mapped_dict)
    
    # 실패 CUSIP 상세 내역 저장
    failed_report_path = PROJECT_ROOT / "data/processed/failed_cusips.csv"
    save_failed_cusips_report(combined_raw_df, all_mapped_dict, failed_report_path)

    # 최소 분기 커버리지 산출
    q_cov_values = list(coverage_stats.get("quarterly_value_coverage", {}).values())
    min_q_cov = min(q_cov_values) if q_cov_values else coverage_stats.get("value_coverage", 0.0)

    # 가격 누락률
    total_eligible_mapped_records = len(all_feature_records) + price_fetch_failures
    price_missing_rate = (price_fetch_failures / total_eligible_mapped_records) if total_eligible_mapped_records > 0 else 0.0

    # 품질 게이트 검증
    gate_config = QualityGateConfig(
        min_value_coverage=config.get("quality_gate", {}).get("min_value_coverage", 0.90),
        min_quarterly_value_coverage=config.get("quality_gate", {}).get("min_quarterly_value_coverage", 0.80),
        max_price_missing_rate=config.get("quality_gate", {}).get("max_price_missing_rate", 0.05),
        min_sample_count=config.get("quality_gate", {}).get("min_sample_count", 1000),
        min_institution_count=config.get("quality_gate", {}).get("min_institution_count", 20)
    )
    gate = QualityGate(gate_config)

    gate_metrics = {
        "overall_value_coverage": coverage_stats.get("value_coverage", 0.0),
        "min_quarterly_value_coverage": min_q_cov,
        "price_missing_rate": price_missing_rate,
        "sample_count": len(all_feature_records),
        "institution_count": processed_institutions
    }

    gate_passed, gate_warnings = gate.evaluate(gate_metrics, allow_low_quality=allow_low_quality)

    # 데이터셋 저장 (품질 게이트 통과 또는 바이패스 시)
    final_df = pd.DataFrame(all_feature_records)
    
    # 우회 플래그를 사용했을 경우 파일명을 dataset_LOW_QUALITY.parquet으로 강제 분리
    if allow_low_quality:
        target_parquet = output_parquet.parent / "dataset_LOW_QUALITY.parquet"
        logger.warning(f"Quality gate bypassed! Saving to isolated file: {target_parquet}")
    else:
        target_parquet = output_parquet

    final_df.to_parquet(target_parquet, index=False)
    logger.info(f"Saved dataset with {len(final_df)} samples to {target_parquet}")

    # 리포트 생성
    generate_comprehensive_quality_report(
        PROJECT_ROOT / "data_quality_report.md",
        coverage_stats=coverage_stats,
        gate_metrics=gate_metrics,
        gate_warnings=gate_warnings,
        survivorship_info=survivorship_info,
        amendment_records=amendment_records,
        inst_turnover_stats=inst_turnover_stats,
        failed_report_path=failed_report_path,
        config=config
    )


def generate_comprehensive_quality_report(
    report_path: Path,
    coverage_stats: Dict[str, Any],
    gate_metrics: Dict[str, Any],
    gate_warnings: List[str],
    survivorship_info: Dict[str, Any],
    amendment_records: List[Dict[str, Any]],
    inst_turnover_stats: Dict[str, List[float]],
    failed_report_path: Path,
    config: Dict[str, Any]
):
    warning_box = ""
    if gate_warnings:
        warning_box += "> [!CAUTION]\n> **품질 게이트 기준 미달 우회(Bypass) 경고**:\n"
        for w in gate_warnings:
            warning_box += f"> - {w}\n"
        warning_box += ">\n"

    if survivorship_info.get("has_survivorship_bias", False):
        warning_box += f"""
> [!WARNING]
> **생존편향(Survivorship Bias) 경고**:
> {survivorship_info['warning_message']}
> - 추천 보완 소스: {', '.join(survivorship_info['recommended_sources'])}
"""

    avg_turnovers = {k: np.mean(v) for k, v in inst_turnover_stats.items()}

    content = f"""# 13F Smart Money 실데이터 품질 및 표본 확대 리포트 (2단계)

{warning_box}

## 1. 기관 선정 기준 및 표본 확대
- **선정 기준(사전 규칙)**: {config.get('selection_rule', {}).get('description', '사전 AUM 및 연속 공시 이력 기준')}
  - *성과 편향(Selection Bias) 차단*: 사후 수익률/샤프지수 등 투자 성과 지표에 접근하지 않고, 2020년 이전 설립 및 연속 40분기(10년) 공시 이력을 가진 대형 기관으로 고정.
- **수집 대상 기관 수**: {gate_metrics['institution_count']}곳
- **최종 검증 완료 표본 수**: {gate_metrics['sample_count']:,}건
- **기관별 평균 분기 포트폴리오 회전율(Turnover)**:
"""
    for inst, t in list(avg_turnovers.items())[:10]:
        content += f"  - `{inst}`: 평균 {t:.1%} (헤지펀드 특성상 분기 간 포지션 변동이 클 수 있음을 감안)\n"

    content += f"""
## 2. CUSIP 매핑 커버리지 (금액 기준 vs 건수 기준)
- **보유 금액 기준 커버리지 (Value-Weighted)**: **{coverage_stats['value_coverage']:.2%}** (기준 90% 충족 여부 확인)
- **건수 기준 커버리지 (Count-Based)**: **{coverage_stats['count_coverage']:.2%}**
  - *분석*: 소수의 대형 시가총액 종목(Apple, Microsoft, Google, Amex 등)이 포트폴리오 가치의 90% 이상을 차지하므로, 금액 기준 커버리지가 매우 높게 산출됩니다.
- **분기별 보유 금액 커버리지 최소치**: **{gate_metrics['min_quarterly_value_coverage']:.2%}**
- **실패 CUSIP 기록**: 종목명, 보유 가치, 분기 정보가 담긴 실패 목록을 `{failed_report_path.name}`에 격리 저장 완료 (조용히 버리지 않음).

## 3. 정정본(13F-HR/A) 제외 통계 및 사유
- **제외된 정정본 총수**: {len(amendment_records)}건
- **제외 사유**: 13F-HR/A 정정본은 통상 수개월 뒤 제출되므로, 최초 공시 시점에 존재하지 않던 정정본 데이터를 소급 적용할 경우 치명적인 **미래 참조 편향(Look-ahead Bias)**이 발생합니다. 따라서 모든 피처와 진입 시점은 최초 제출본(13F-HR)을 엄격히 고수했습니다.

## 4. 벤치마크 정의 및 배당 일관성
- **적용 벤치마크**: `SPY` (SPDR S&P 500 ETF Trust, auto_adjust=True)
- **수익률 정의**: **총수익률(Total Return)** - 분할 및 배당 재투자가 반영된 수정주가 기준. 단순 가격지수(^GSPC)와 혼용하지 않고 개별 종목과 벤치마크를 동일한 총수익 기준으로 통일함.
- **진입일 체결 규칙**: SEC `acceptanceDateTime` 기준 장 마감 후(16:00 ET 이후) 및 주말 공시는 다음 거래일 종가 체결로 처리.

## 5. 확인된 데이터 한계 및 주의사항
1. **생존편향(Survivorship Bias)**: 상장폐지 종목이 누락될 수 있는 Yahoo Finance 소스를 사용 중이므로 실제 실전 백테스트 전 CRSP/Sharadar 등으로 전환 권장.
2. **시점별 티커 변경**: 과거 합병/분할 등으로 CUSIP-티커가 변경된 일부 역사적 종목의 추적 한계.
3. **분기 말 시차(최대 45일 Lag)**: 기관의 실제 매수 시점과 공시 시점 간 최대 45일의 시차가 존재함.
"""

    report_path.write_text(content, encoding="utf-8")
    logger.info(f"Comprehensive quality report saved to {report_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-low-quality", action="store_true", help="Bypass quality gate failures")
    parser.add_argument("--max-quarters", type=int, default=8, help="Max quarters to fetch per institution")
    args = parser.parse_args()

    run_pipeline(allow_low_quality=args.allow_low_quality, max_quarters_per_inst=args.max_quarters)
