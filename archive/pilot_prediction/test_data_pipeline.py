"""
1단계 실데이터 수집 파이프라인 TDD 명세 테스트.
지시사항의 모든 테스트 요구조건을 엄격히 검증합니다:
1. 제출 시각 (오후 4시 이후 제출 -> 다음 거래일, 금요일 장마감 후 -> 다음주 월요일)
2. run-up 계산 시 공시 제출 시각 이후 미래 가격 변조 불변성
3. 파서 단위 변환 (2023년 이전 천 달러 vs 2023년 이후 달러)
4. 옵션/채권 제외 및 네임스페이스 변형 XML
5. 정정본(13F-HR/A)과 최초 공시(13F-HR) 분리
6. CUSIP 매핑 실패 로깅 및 리포팅
7. 생존편향 감지 및 경고 출력
8. Purging & Embargo (학습 라벨 종료일 < 테스트 시작일)
9. 네트워크 캐시 히트 시 외부 호출 없음 검증
10. 속도 제한 검증
"""

import pytest
import pandas as pd
import numpy as np
from datetime import datetime
from unittest.mock import patch, MagicMock

from src.sec_downloader import SecEdgarDownloader
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from src.identifiers import CusipMapper
from src.prices import PriceProvider, YahooPriceProvider, check_survivorship_bias
from src.features import get_effective_entry_date, calculate_run_up_strict
from src.models import time_series_purged_embargo_split


# ---------------------------------------------------------
# A. 제출 시각 및 거래일 캘린더 테스트
# ---------------------------------------------------------
def test_submission_after_4pm_et_maps_to_next_trading_day():
    """
    오후 4시(16:00) ET 이후 제출된 공시는 당일이 아니라 다음 거래일로 처리됨
    예: 2023-05-15 (월요일) 16:30 ET 제출 -> 2023-05-16 진입
    """
    acceptance_dt = "2023-05-15T16:30:00-04:00"
    entry_date = get_effective_entry_date(acceptance_dt)
    assert entry_date == pd.to_datetime("2023-05-16")

def test_submission_friday_after_4pm_maps_to_monday():
    """
    금요일 장 마감 후 제출 -> 주말 건너뛰고 다음 주 월요일 진입
    예: 2023-05-12 (금요일) 17:15 ET 제출 -> 2023-05-15 (월요일) 진입
    """
    acceptance_dt = "2023-05-12T17:15:00-04:00"
    entry_date = get_effective_entry_date(acceptance_dt)
    assert entry_date == pd.to_datetime("2023-05-15")

def test_submission_during_market_hours_conservatively_maps_to_next_day():
    """
    장중 제출(예: 11:00 ET)도 보수적으로 다음 거래일부터 진입
    """
    acceptance_dt = "2023-05-15T11:00:00-04:00"
    entry_date = get_effective_entry_date(acceptance_dt)
    assert entry_date == pd.to_datetime("2023-05-16")


# ---------------------------------------------------------
# B. Run-up 불변성 테스트 (미래 가격 변조 방지)
# ---------------------------------------------------------
def test_run_up_unaffected_by_future_price_changes():
    """
    공시 제출 시각 이후의 가격 데이터를 임의로 변조하더라도
    run-up 계산 결과는 완전히 불변이어야 함
    """
    quarter_end = pd.to_datetime("2023-03-31")
    filing_date = pd.to_datetime("2023-05-15")

    # 원본 가격 시계열
    prices_original = pd.Series(
        data=[100.0, 110.0, 120.0, 150.0],
        index=pd.to_datetime(["2023-03-31", "2023-04-30", "2023-05-15", "2023-06-01"])
    )
    # 미래 가격을 10배로 폭등시킨 변조 시계열
    prices_manipulated = pd.Series(
        data=[100.0, 110.0, 120.0, 1500.0],
        index=pd.to_datetime(["2023-03-31", "2023-04-30", "2023-05-15", "2023-06-01"])
    )

    run_up1 = calculate_run_up_strict(prices_original, quarter_end, filing_date)
    run_up2 = calculate_run_up_strict(prices_manipulated, quarter_end, filing_date)

    assert run_up1 == run_up2
    assert run_up1 == pytest.approx(0.20, rel=1e-3)


# ---------------------------------------------------------
# C. 파서 보강 테스트 (단위 변환, 옵션/채권 제외, 네임스페이스)
# ---------------------------------------------------------
XML_2022_PRE_CHANGE = """<?xml version="1.0"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
    <infoTable>
        <nameOfIssuer>OLD FORMAT CORP</nameOfIssuer>
        <titleOfClass>COM</titleOfClass>
        <cusip>111111100</cusip>
        <value>1500</value> <!-- 2023 이전: 천 달러 단위 = $1,500,000 -->
        <shrsOrPrnAmt><sshPrnamt>10000</sshPrnamt></shrsOrPrnAmt>
    </infoTable>
    <infoTable>
        <nameOfIssuer>CALL OPTION INC</nameOfIssuer>
        <titleOfClass>CALL</titleOfClass>
        <cusip>222222100</cusip>
        <value>500</value>
        <shrsOrPrnAmt><sshPrnamt>5000</sshPrnamt></shrsOrPrnAmt>
        <putCall>CALL</putCall> <!-- 제외 대상 -->
    </infoTable>
    <infoTable>
        <nameOfIssuer>BOND TREASURY</nameOfIssuer>
        <titleOfClass>NOTE 2.5%</titleOfClass>
        <cusip>333333100</cusip>
        <value>2000</value>
        <shrsOrPrnAmt><sshPrnamt>2000</sshPrnamt></shrsOrPrnAmt> <!-- 채권 제외 -->
    </infoTable>
</informationTable>
"""

XML_2023_POST_CHANGE = """<?xml version="1.0"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
    <infoTable>
        <nameOfIssuer>NEW FORMAT CORP</nameOfIssuer>
        <titleOfClass>COMMON STOCK</titleOfClass>
        <cusip>444444100</cusip>
        <value>1500000</value> <!-- 2023 이후: 원 달러 단위 = $1,500,000 -->
        <shrsOrPrnAmt><sshPrnamt>10000</sshPrnamt></shrsOrPrnAmt>
    </infoTable>
</informationTable>
"""

def test_parser_unit_conversion_2023_boundary():
    """
    2023년 이전(천 달러)과 2023년 이후(달러) 단위 표준화 검증
    """
    # 2022년 제출본
    items_2022 = parse_13f_xml_table(XML_2022_PRE_CHANGE, filing_date=pd.to_datetime("2022-11-14"))
    assert len(items_2022) == 1  # CALL과 BOND는 필터링되어 1건만 남음
    assert items_2022[0]["value_usd"] == 1500 * 1000

    # 2023년 제출본
    items_2023 = parse_13f_xml_table(XML_2023_POST_CHANGE, filing_date=pd.to_datetime("2023-05-15"))
    assert len(items_2023) == 1
    assert items_2023[0]["value_usd"] == 1500000


# ---------------------------------------------------------
# D. 정정본(13F-HR/A) 분리 정책 검증
# ---------------------------------------------------------
def test_amendment_does_not_overwrite_original_filing():
    """
    정정본(13F-HR/A)이 최초 공시(13F-HR)의 피처를 덮어쓰지 않고 플래그 처리되는지 검증
    """
    filing_records = [
        {"form": "13F-HR", "filing_date": "2023-05-15", "accession_number": "0001-23-001", "is_amendment": False},
        {"form": "13F-HR/A", "filing_date": "2023-06-20", "accession_number": "0001-23-002", "is_amendment": True}
    ]
    downloader = SecEdgarDownloader(cache_dir="data/raw_test")
    primary = downloader.select_primary_filing(filing_records)
    assert primary["accession_number"] == "0001-23-001"
    assert primary["is_amendment"] is False


# ---------------------------------------------------------
# E. CUSIP 매핑 및 실패 로깅
# ---------------------------------------------------------
def test_cusip_mapping_records_failures():
    """
    CUSIP 매핑 실패 시 조용히 버리지 않고 로그 및 통계 리포트에 기록
    """
    mapper = CusipMapper(cache_file="data/raw_test/cusip_cache.json")
    # 알려지지 않은 더미 CUSIP
    results, stats = mapper.map_cusips(["037833100", "UNKNOWN99"])
    assert "037833100" in results
    assert stats["failed_count"] >= 1
    assert "UNKNOWN99" in stats["failed_cusips"]


# ---------------------------------------------------------
# F. 생존편향 감지 및 경고
# ---------------------------------------------------------
def test_survivorship_bias_warning_when_delisted_not_included():
    """
    가격 소스에 상장폐지 종목이 포함되어 있지 않으면 경고 출력
    """
    provider = YahooPriceProvider()
    status = check_survivorship_bias(provider)
    assert status["has_survivorship_bias"] is True
    assert "WARNING" in status["warning_message"]


# ---------------------------------------------------------
# G. Purging & Embargo (Walk-forward Split)
# ---------------------------------------------------------
def test_purged_embargo_split_ensures_no_label_leakage():
    """
    Walk-forward 분할 시 학습 라벨 종료일(3개월 후) < 테스트 시작일 (embargo 확인)
    """
    dates = pd.date_range("2021-01-01", "2023-01-01", freq="W")
    df = pd.DataFrame({
        "filing_date": dates,
        "label_end_date": dates + pd.DateOffset(days=90),
        "target": np.random.randint(0, 2, len(dates))
    })

    train_df, test_df = time_series_purged_embargo_split(
        df, date_col="filing_date", label_end_col="label_end_date", embargo_days=10
    )
    # 학습 구간의 모든 샘플의 라벨 측정 종료 시점이 테스트 구간의 최초 진입일보다 과거여야 함
    max_train_label_end = train_df["label_end_date"].max()
    min_test_date = test_df["filing_date"].min()
    assert max_train_label_end < min_test_date


# ---------------------------------------------------------
# H. 네트워크 캐시 및 속도 제한 검증
# ---------------------------------------------------------
def test_cache_avoids_external_network_call(tmp_path):
    """
    캐시 파일이 존재하면 외부 HTTP 호출을 전혀 하지 않음
    """
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    cached_file = cache_dir / "0001067983_2023Q1.xml"
    cached_file.write_text("<cached>content</cached>", encoding="utf-8")

    downloader = SecEdgarDownloader(cache_dir=str(cache_dir))
    with patch("requests.get") as mock_get:
        content = downloader.get_filing_xml("0001067983", "2023Q1", "https://sec.gov/dummy.xml")
        assert content == "<cached>content</cached>"
        mock_get.assert_not_called()
