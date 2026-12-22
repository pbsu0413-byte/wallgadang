"""
SEC 다운로더 단위 테스트 (sec_downloader.py 검증):
- 초당 10건 미만 속도 제한
- 404 발생 시 재시도 없이 SecFileNotFoundError 즉시 발생
- 429 및 5xx 발생 시 지수 백오프 재시도
- 로컬 캐싱 확인
"""

import time
import pytest
from unittest.mock import patch, MagicMock
from pathlib import Path
import requests

from src.sec_downloader import SecEdgarDownloader, SecFileNotFoundError


def test_sec_downloader_rate_limiting():
    downloader = SecEdgarDownloader(rate_limit_per_sec=5)
    start_time = time.time()
    for _ in range(3):
        downloader._wait_for_rate_limit()
    elapsed = time.time() - start_time
    assert elapsed >= 0.35


def test_sec_downloader_404_raises_immediately_no_retry():
    downloader = SecEdgarDownloader()
    mock_resp = MagicMock()
    mock_resp.status_code = 404

    with patch("requests.get", return_value=mock_resp) as mock_get:
        with pytest.raises(SecFileNotFoundError):
            downloader.get_with_retry("https://www.sec.gov/Archives/edgar/data/1/missing.xml")
        assert mock_get.call_count == 1


def test_sec_downloader_500_exponential_backoff_retries():
    downloader = SecEdgarDownloader()
    mock_resp_fail = MagicMock()
    mock_resp_fail.status_code = 500

    mock_resp_ok = MagicMock()
    mock_resp_ok.status_code = 200
    mock_resp_ok.text = "<xml>ok</xml>"

    with patch("requests.get", side_effect=[mock_resp_fail, mock_resp_ok]) as mock_get:
        with patch("time.sleep") as mock_sleep:
            res = downloader.get_with_retry("https://www.sec.gov/Archives/edgar/data/1/doc.xml", max_retries=3)
            assert res == "<xml>ok</xml>"
            assert mock_get.call_count == 2
            assert mock_sleep.call_count >= 1


def test_sec_downloader_caches_submission_locally(tmp_path):
    downloader = SecEdgarDownloader(cache_dir=str(tmp_path))
    cik = "0001067983"
    cache_file = tmp_path / f"submissions_{cik}.json"
    cache_file.write_text('{"name": "BERKSHIRE HATHAWAY INC"}', encoding="utf-8")

    data = downloader.get_company_submissions(cik)
    assert data["name"] == "BERKSHIRE HATHAWAY INC"
