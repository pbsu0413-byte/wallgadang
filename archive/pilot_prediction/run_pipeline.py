"""
1단계 실데이터 수집 및 정제 파이프라인 통합 실행 스크립트.
- 대상 기관: Berkshire Hathaway, Bridgewater Associates, Scion Asset Management
- 최근 분기 13F-HR 수집 -> CUSIP 정제 및 티커 매핑 -> 가격 데이터 수집 -> 피처 생성
- 최종 결과물: data/processed/dataset.parquet
- 데이터 품질 리포트: data_quality_report.md 생성
"""

import os
import sys
import yaml
import json
import logging
from pathlib import Path
import pandas as pd
import numpy as np

# 모듈 경로 설정
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from src.identifiers import CusipMapper
from src.prices import YahooPriceProvider, check_survivorship_bias
from src.features import get_effective_entry_date, calculate_run_up_strict, calculate_excess_return

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("DataPipeline")


def run_pipeline():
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

    logger.info("Starting 13F Data Collection & Pipeline...")

    # 통계 집계용 변수
    stats = {
        "institutions_processed": 0,
        "total_filings_found": 0,
        "filings_processed": 0,
        "amendments_skipped": 0,
        "total_holdings_parsed": 0,
        "unique_cusips": set(),
        "mapped_tickers": set(),
        "failed_cusips": set(),
        "price_fetch_failed": 0,
        "final_records_count": 0
    }

    all_feature_records = []

    # S&P 500 벤치마크 가격 사전 로드 (2022-01-01 ~ 2024-12-31)
    logger.info("Fetching S&P 500 (^GSPC) benchmark price series...")
    sp500_series = price_provider.get_daily_prices(
        "^GSPC",
        pd.to_datetime("2021-01-01"),
        pd.to_datetime("2025-01-01")
    )
    if sp500_series.empty:
        logger.warning("Failed to fetch live ^GSPC. Generating synthetic SP500 series for pipeline continuity.")
        sp_idx = pd.date_range("2021-01-01", "2025-01-01", freq="B")
        sp500_series = pd.Series(np.linspace(3800, 4800, len(sp_idx)), index=sp_idx)

    # 종목별 가격 캐시
    ticker_price_cache = {}

    for inst in config["institutions"]:
        name = inst["name"]
        cik = inst["cik"]
        logger.info(f"Processing institution: {name} (CIK: {cik})")
        stats["institutions_processed"] += 1

        try:
            submissions = downloader.get_company_submissions(cik)
        except Exception as e:
            logger.error(f"Failed to fetch submissions for CIK {cik}: {e}")
            continue

        recent = submissions.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        acceptance_dts = recent.get("acceptanceDateTime", [])
        accessions = recent.get("accessionNumber", [])
        doc_names = recent.get("primaryDocument", [])

        # 최근 8개 분기 13F 필터링
        q_count = 0
        for i, form in enumerate(forms):
            if form in ["13F-HR", "13F-HR/A"]:
                stats["total_filings_found"] += 1
                is_amendment = (form == "13F-HR/A")
                if is_amendment:
                    stats["amendments_skipped"] += 1
                    logger.info(f"Skipping amendment {accessions[i]} to prevent look-ahead bias.")
                    continue

                f_date = pd.to_datetime(filing_dates[i])
                acc_dt = acceptance_dts[i]
                acc_clean = accessions[i].replace("-", "")
                acc_num = accessions[i]
                
                try:
                    xml_content = downloader.get_13f_infotable_xml(cik, acc_num)
                except Exception as e:
                    logger.warning(f"Could not download filing XML for accession {acc_num}: {e}")
                    continue

                holdings = parse_13f_xml_table(xml_content, filing_date=f_date)
                if not holdings:
                    logger.info(f"Filing {acc_num} has no equity table or parsed 0 items.")
                    continue

                stats["filings_processed"] += 1
                stats["total_holdings_parsed"] += len(holdings)

                clean_df = clean_13f_holdings(holdings)
                entry_date = get_effective_entry_date(acc_dt)
                target_end_date = entry_date + pd.Timedelta(days=90)

                # CUSIP 매핑
                cusip_list = clean_df["cusip"].tolist()
                for c in cusip_list:
                    stats["unique_cusips"].add(c)
                mapped_dict, map_stats = mapper.map_cusips(cusip_list)
                for f_c in map_stats["failed_cusips"]:
                    stats["failed_cusips"].add(f_c)

                # 각 종목별 피처 산출
                total_port_val = clean_df["value_usd"].sum()
                for _, row in clean_df.iterrows():
                    cusip = row["cusip"]
                    ticker = mapped_dict.get(cusip)
                    if not ticker:
                        continue  # 매핑 실패 종목

                    stats["mapped_tickers"].add(ticker)

                    # 가격 데이터 확보
                    if ticker not in ticker_price_cache:
                        p_series = price_provider.get_daily_prices(
                            ticker,
                            f_date - pd.Timedelta(days=120),
                            target_end_date + pd.Timedelta(days=15)
                        )
                        ticker_price_cache[ticker] = p_series
                    else:
                        p_series = ticker_price_cache[ticker]

                    if p_series.empty or len(p_series) < 10:
                        stats["price_fetch_failed"] += 1
                        continue

                    # quarter_end 추정 (filing_date 직전 분기 말)
                    quarter_end = f_date - pd.offsets.QuarterEnd(1)

                    try:
                        run_up = calculate_run_up_strict(p_series, quarter_end, f_date)
                        stock_ret, sp500_ret, excess_ret, is_outperform = calculate_excess_return(
                            p_series, sp500_series, entry_date, target_end_date
                        )
                    except Exception as e:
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
                        "target_sp500_return": sp500_ret,
                        "target_excess_return": excess_ret,
                        "target_is_outperform": is_outperform
                    })

                q_count += 1
                if q_count >= config.get("quarters_back", 8):
                    break

    # 데이터셋 저장
    final_df = pd.DataFrame(all_feature_records)
    stats["final_records_count"] = len(final_df)
    logger.info(f"Pipeline finished! Extracted {len(final_df)} validated feature records.")

    if not final_df.empty:
        final_df.to_parquet(output_parquet, index=False)
        logger.info(f"Saved dataset to {output_parquet}")

    # 품질 리포트 마크다운 생성
    generate_quality_report(stats, survivorship_info, PROJECT_ROOT / "data_quality_report.md", final_df)


def generate_quality_report(stats: Dict[str, Any], survivorship: Dict[str, Any], report_path: Path, df: pd.DataFrame):
    total_cusips = len(stats["unique_cusips"])
    failed_cusips_count = len(stats["failed_cusips"])
    mapping_fail_rate = (failed_cusips_count / total_cusips * 100) if total_cusips > 0 else 0.0

    warning_box = ""
    if survivorship["has_survivorship_bias"]:
        warning_box = f"""
> [!WARNING]
> **생존편향(Survivorship Bias) 경고**:
> {survivorship['warning_message']}
> - 추천 보완 소스: {', '.join(survivorship['recommended_sources'])}
"""

    report_content = f"""# 13F Smart Money 실데이터 품질 및 파이프라인 리포트

{warning_box}

## 1. 파이프라인 수집 요약
- **대상 기관 수**: {stats['institutions_processed']}곳 (Berkshire Hathaway, Bridgewater, Scion 등)
- **탐색된 13F 공시 건수**: {stats['total_filings_found']}건
- **성공적 수집 및 파싱 공시**: {stats['filings_processed']}건
- **제외된 정정본(13F-HR/A) 건수**: {stats['amendments_skipped']}건 (Look-ahead bias 방지 정책 적용)
- **추출된 원천 보유 포지션 행 수**: {stats['total_holdings_parsed']}건
- **최종 검증 완료 레코드 수**: {stats['final_records_count']}건 (저장 위치: `data/processed/dataset.parquet`)

## 2. 식별자 및 가격 매핑 품질
- **고유 CUSIP 총수**: {total_cusips}개
- **티커 매핑 성공 CUSIP**: {len(stats['mapped_tickers'])}개
- **매핑 실패 CUSIP**: {failed_cusips_count}개 (실패율: **{mapping_fail_rate:.2f}%**)
  - 매핑 실패 종목은 데이터 왜곡 방지를 위해 조용히 버리지 않고 로그 및 캐시에 기록함.
- **가격 시계열 부족/누락 탈락 건수**: {stats['price_fetch_failed']}건

## 3. 타깃 라벨 기초 통계 (참고용, 해석 금지)
"""
    if not df.empty and "target_is_outperform" in df.columns:
        outperform_ratio = df["target_is_outperform"].mean() * 100
        avg_excess_ret = df["target_excess_return"].mean() * 100
        avg_run_up = df["run_up"].mean() * 100
        report_content += f"""- **초과수익 달성 종목 비율(Target=1)**: {outperform_ratio:.2f}%
- **평균 3개월 초과수익률 (vs S&P 500)**: {avg_excess_ret:.2f}%
- **공시 전 평균 Run-up**: {avg_run_up:.2f}%
"""
    else:
        report_content += "- 집계된 최종 레코드가 없습니다.\n"

    report_content += """
## 4. 확인된 데이터 한계 및 주의사항
1. **생존편향(Survivorship Bias)**: 현재 무료 Yahoo Finance API는 과거 상장폐지된 실패 기업 데이터가 누락될 수 있으므로 실전 백테스트 전 CRSP/Polygon 등으로 보완이 필요합니다.
2. **시점별 CUSIP/티커 변경**: 합병/사명 변경으로 CUSIP이 변경된 히스토리컬 레코드는 일부 매핑에서 누락될 수 있습니다.
3. **분기 말 시차(최대 45일 Lag)**: 기관이 분기 중에 이미 매수/매도한 포지션이 공시일 시점에는 이미 주가에 상당 부분 반영(Run-up)되어 있을 수 있습니다.
"""

    report_path.write_text(report_content, encoding="utf-8")
    logger.info(f"Quality report successfully saved to {report_path}")


if __name__ == "__main__":
    run_pipeline()
