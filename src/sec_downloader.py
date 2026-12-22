"""
SEC EDGAR 13F-HR 수집 및 로컬 파일 캐싱 모듈 (긴급 수정 반영).
- User-Agent 헤더 필수 준수
- Rate Limit 준수 (5 req/sec 이하)
- 404 Not Found는 재시도 없이 즉시 SecFileNotFoundError 발생 (영구 결측 처리)
- 429/5xx 및 ConnectionError/Timeout만 지수 백오프 재시도
- 13F-HR 최초 제출본과 13F-HR/A 정정본 분리
"""

import os
import time
import json
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import requests

logger = logging.getLogger(__name__)

SAFE_404_HEADER_KEYS = ("Date", "Server", "Age", "Cache-Control", "X-Cache", "CF-Cache-Status", "Via")


def _extract_safe_404_headers(response: Any) -> Dict[str, Any]:
    """404 응답에서 비밀 값이 없는 진단용 헤더(status, Date, Server, Cache 관련)만 추출한다."""
    raw_hdrs = getattr(response, "headers", None) or {}
    lower_map = {str(k).lower(): str(v) for k, v in raw_hdrs.items()}
    safe: Dict[str, Any] = {"status": getattr(response, "status_code", 404)}
    for key in SAFE_404_HEADER_KEYS:
        val = lower_map.get(key.lower())
        if val is not None:
            safe[key] = val
    return safe

CACHE_VERSION = "v2"
PARSER_VERSION = "v2"


class SecFileNotFoundError(FileNotFoundError):
    """SEC 서버가 404 Not Found를 반환할 때 발생하는 영구 결측 예외 (재시도 금지)"""
    pass


class SecTransientFetchError(RuntimeError):
    """429, 5xx, 타임아웃, 연결 오류 등 일시 오류로 재시도를 모두 소진했을 때 발생하는 예외"""
    pass


class SecEdgarDownloader:
    def __init__(
        self,
        cache_dir: str = "data/raw",
        rate_limit_per_sec: float = 5.0,
        user_agent: Optional[str] = None,
        cache_version: Optional[str] = None,
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = 1.0 / rate_limit_per_sec
        self.last_request_time = 0.0
        self.cache_version = cache_version or f"{CACHE_VERSION}_{PARSER_VERSION}"
        self.cache_invalidations: List[str] = []

        self.user_agent = user_agent or os.getenv("SEC_USER_AGENT")
        if not self.user_agent:
            self.user_agent = "SmartMoneyResearch/1.0 (research@example.com)"

    def _wait_for_rate_limit(self):
        elapsed = time.time() - self.last_request_time
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self.last_request_time = time.time()

    def get_with_retry(
        self,
        url: str,
        max_retries: int = 5,
        retry_404_delays: Optional[Tuple[float, ...]] = None,
    ) -> str:
        headers = {"User-Agent": self.user_agent}
        delay = 1.0
        last_err = "unknown"
        attempt_404 = 0
        total_budget = max_retries + (len(retry_404_delays) if retry_404_delays else 0)

        for _ in range(total_budget):
            self._wait_for_rate_limit()
            try:
                response = requests.get(url, headers=headers, timeout=15)
                if response.status_code == 200:
                    return response.text
                elif response.status_code == 404:
                    safe_hdrs = _extract_safe_404_headers(response)
                    if retry_404_delays and attempt_404 < len(retry_404_delays):
                        wait_404 = float(retry_404_delays[attempt_404])
                        attempt_404 += 1
                        logger.warning(
                            f"HTTP 404 Not Found for {url} (headers={safe_hdrs}). "
                            f"Listed filing retry {attempt_404}/{len(retry_404_delays)} in {wait_404}s..."
                        )
                        time.sleep(wait_404)
                        continue
                    logger.warning(f"HTTP 404 Not Found for {url} (headers={safe_hdrs}). No further retry.")
                    raise SecFileNotFoundError(f"HTTP 404: {url}")
                elif response.status_code in [429, 500, 502, 503, 504]:
                    last_err = f"HTTP {response.status_code}"
                    logger.warning(f"HTTP {response.status_code} received from {url}. Retrying in {delay}s...")
                    time.sleep(delay)
                    delay *= 2
                else:
                    response.raise_for_status()
            except SecFileNotFoundError:
                raise
            except requests.RequestException as e:
                last_err = f"{type(e).__name__}: {e}"
                logger.warning(f"Request error: {e}. Retrying in {delay}s...")
                time.sleep(delay)
                delay *= 2

        raise SecTransientFetchError(
            f"Failed to fetch {url} after {max_retries} attempts (last_error={last_err})."
        )

    def get_filing_xml(self, cik: str, period_id: str, url: str) -> str:
        cache_file = self.cache_dir / f"{cik}_{period_id}.xml"
        if cache_file.exists():
            return cache_file.read_text(encoding="utf-8")

        content = self.get_with_retry(url)
        cache_file.write_text(content, encoding="utf-8")
        return content

    def _find_infotable_xml_from_index_html(self, html_text: str) -> Optional[str]:
        """제출 인덱스 HTML에서 서류 유형(INFORMATION TABLE) 기준으로 정보표 XML 파일명을 찾는다."""
        import re
        for row_m in re.finditer(r"<tr[^>]*>(.*?)</tr>", html_text, flags=re.IGNORECASE | re.DOTALL):
            row_html = row_m.group(1)
            if "information table" not in row_html.lower():
                continue
            for href_m in re.finditer(r'href=["\']([^"\']+)["\']', row_html, flags=re.IGNORECASE):
                href = href_m.group(1)
                if "xslform13f" in href.lower():
                    continue
                fname = href.rsplit("/", 1)[-1]
                if fname.lower().endswith(".xml") and fname.lower() != "primary_doc.xml":
                    return fname
        return None

    def _is_valid_xml_payload(self, content: str, expected_root: Optional[str] = None) -> bool:
        if not content or not content.strip():
            return False
        head = content.lstrip()[:200].lower()
        if head.startswith("<!doctype html") or head.startswith("<html"):
            return False
        if "<" not in content or ">" not in content:
            return False
        if expected_root:
            import xml.etree.ElementTree as ET
            try:
                root = ET.fromstring(content)
                tag = root.tag.split("}")[-1] if "}" in root.tag else root.tag
                if tag.lower() != expected_root.lower():
                    return False
            except Exception:
                return False
        return True

    def _read_valid_xml_cache(self, cache_file: Path, expected_root: Optional[str] = None) -> Optional[str]:
        if not cache_file.exists():
            return None
        try:
            if cache_file.stat().st_size == 0:
                cache_file.unlink(missing_ok=True)
                return None
            content = cache_file.read_text(encoding="utf-8")
            if not self._is_valid_xml_payload(content, expected_root=expected_root):
                logger.warning(f"Invalid XML cache invalidated (expected_root={expected_root}): {cache_file.name}")
                self.cache_invalidations.append(f"{cache_file.name}: invalid root/payload (expected {expected_root})")
                cache_file.unlink(missing_ok=True)
                return None
            return content
        except Exception:
            cache_file.unlink(missing_ok=True)
            return None

    def get_13f_infotable_xml(self, cik: str, accession_number: str) -> str:
        acc_clean = accession_number.replace("-", "")
        cache_file = self.cache_dir / f"{cik}_{accession_number}_infotable_{self.cache_version}.xml"
        cached = self._read_valid_xml_cache(cache_file, expected_root="informationTable")
        if cached is not None:
            return cached

        target_xml_name = None
        index_html_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/{accession_number}-index.html"
        try:
            index_html_str = self.get_with_retry(index_html_url)
            target_xml_name = self._find_infotable_xml_from_index_html(index_html_str)
        except Exception:
            target_xml_name = None

        if not target_xml_name:
            index_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/index.json"
            index_json_str = self.get_with_retry(index_url)
            items = json.loads(index_json_str).get("directory", {}).get("item", [])
            for item in items:
                name = item.get("name", "")
                if name.lower().endswith(".xml") and name.lower() != "primary_doc.xml":
                    target_xml_name = name
                    break

        if not target_xml_name:
            # primary_doc.xml은 정보표 캐시에 저장하지 않음
            return ""

        xml_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/{target_xml_name}"
        xml_content = self.get_with_retry(xml_url)
        if self._is_valid_xml_payload(xml_content, expected_root="informationTable"):
            cache_file.write_text(xml_content, encoding="utf-8")
        return xml_content

    def get_13f_primary_xml(self, cik: str, accession_number: str) -> str:
        """
        13F 제출의 primary_doc.xml (요약 및 헤더 정보) 조회 및 캐싱.
        """
        acc_clean = accession_number.replace("-", "")
        cache_file = self.cache_dir / f"{cik}_{accession_number}_primary_doc_{self.cache_version}.xml"
        cached = self._read_valid_xml_cache(cache_file, expected_root="edgarSubmission")
        if cached is not None:
            return cached

        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/primary_doc.xml"
        try:
            content = self.get_with_retry(url)
            if self._is_valid_xml_payload(content, expected_root="edgarSubmission"):
                cache_file.write_text(content, encoding="utf-8")
            return content
        except Exception as e:
            logger.warning(f"Could not fetch primary_doc.xml for {cik} {accession_number}: {e}")
            return ""

    def get_company_submissions(self, cik: str) -> Dict[str, Any]:
        cik_padded = str(cik).zfill(10)
        cache_file = self.cache_dir / f"submissions_{cik_padded}.json"
        if cache_file.exists():
            return json.loads(cache_file.read_text(encoding="utf-8"))

        url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
        text = self.get_with_retry(url)
        cache_file.write_text(text, encoding="utf-8")
        return json.loads(text)

    def select_primary_filing(self, filings: List[Dict[str, Any]]) -> Dict[str, Any]:
        for f in filings:
            if not f.get("is_amendment", False) and f.get("form") == "13F-HR":
                return f
        return filings[0] if filings else {}
