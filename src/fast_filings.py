"""
Phase 15: Track 1 Form 4 대량 보유 지분 변동 속보 파이프라인 (src/fast_filings.py).
- SEC EDGAR Form 4 / 4/A (임원·이사·지분 10% 초과 보유자의 2영업일 이내 공시) 수집 및 파싱
- 13D/13G 수집은 미구현(보류) 상태임
- 보고자(reportingOwner)와 발행사(issuer) 역할 엄격 분류:
  (a) 추적 기관이 보고자인 경우 / (b) 발행사인 경우(자사 임직원 거래) / (c) 기타
- 거래 코드(P/S vs A/D/M/F/G 등)와 취득/처분 표시(A/D) 엄격 분리 (한국어 코드 설명 통일)
- Table I(일반 보유)과 Table II(파생증권) 분리 파싱, 증권 명칭(securityTitle) 및 10b5-1 계획 보존
- 미국 주식시장 휴장일 캘린더 기반 영업일 시차 계산 및 지연 제출(기한 초과) / 비상장(티커 없음) 분리
- 접수번호(accession_number) 기준 중복 제거 및 행별 직접/간접 보유 수량 보존
- Form 4 서류 각주(footnote) 전체 요약 및 원문 링크 연결
"""

import inspect
import re
import sys
import json
import yaml
import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional, Set, Tuple
from dataclasses import dataclass, field

import requests

from src.sec_downloader import SecEdgarDownloader, SecFileNotFoundError, SecTransientFetchError

logger = logging.getLogger(__name__)


def classify_sec_error(exc: Exception) -> str:
    """SEC 수집 오류를 일시적 수집 실패('transient_failure')와 건너뜀 대상('skip_404', 'skip_parse_error')으로 분류한다.

    - transient_failure (종료 코드 2): 재시도 소진한 429, 5xx, 타임아웃, 연결 오류
    - skip_404 (종료 코드 0): 404 Not Found (서류 없음 / 오래된 서류 누락)
    - skip_parse_error (종료 코드 0): XML/JSON 파싱 불가 서류 (WARN 기록)
    """
    if isinstance(exc, SecFileNotFoundError):
        return "skip_404"
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        if status == 404:
            return "skip_404"
        if status == 429 or (status is not None and 500 <= status <= 599):
            return "transient_failure"
        return "skip_other"
    if isinstance(exc, (SecTransientFetchError, requests.exceptions.Timeout, requests.exceptions.ConnectionError, TimeoutError, ConnectionError)):
        return "transient_failure"
    if isinstance(exc, (ET.ParseError, json.JSONDecodeError, ValueError, KeyError, TypeError)):
        return "skip_parse_error"
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        if any(tok in msg for tok in ("429", "500", "502", "503", "504", "timed out", "timeout", "connection", "after 5 attempts")):
            return "transient_failure"
    return "skip_other"


class FixtureLeakError(RuntimeError):
    """실서비스 경로에서 테스트 모듈이나 픽스처 데이터가 감지되었을 때 발생하는 예외"""


def assert_no_test_modules_loaded() -> None:
    """실서비스 실행 시 tests/ 패키지가 로드되어 있으면 즉시 예외를 발생시킨다."""
    loaded = [m for m in sys.modules if m == "tests" or m.startswith("tests.")]
    if loaded:
        raise FixtureLeakError(f"Test modules loaded in production path: {loaded}")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
FORM4_CODES_PATH = PROJECT_ROOT / "config" / "form4_codes.yaml"
FORM4_DISPLAY_PATH = PROJECT_ROOT / "config" / "form4_display.yaml"

SCOPE_NOTICE = "임원·이사·10% 초과 보유자의 Form 4만 해당하며, 대부분의 13F 보유 종목 변화는 여기에 나타나지 않습니다."
NO_FOOTNOTE_NOTICE = "서류에 거래 사유 설명이 없음"
HOLDINGS_RULE_NOTICE = "거래 후 보유 수량은 소유 형태(직접/간접)별·행별로 기재되며 임의로 합산하지 않습니다."
UNLISTED_LABEL = "상장 주식 아님(티커 없음)"


def load_form4_codes() -> Dict[str, Any]:
    if FORM4_CODES_PATH.exists():
        with open(FORM4_CODES_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def load_form4_display_config() -> Dict[str, Any]:
    if FORM4_DISPLAY_PATH.exists():
        with open(FORM4_DISPLAY_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {"display": {"show_issuer_insider_trades": False, "breaking_market_codes": ["P", "S"]}, "dialogue_quality": {"max_fact_dialogue_overlap_ratio": 0.60, "require_qa_pairing": True}}


def _calc_easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_holiday(dt: date) -> date:
    if dt.weekday() == 5:
        return dt - timedelta(days=1)
    if dt.weekday() == 6:
        return dt + timedelta(days=1)
    return dt


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def get_us_market_holidays(year: int) -> Set[date]:
    holidays = {
        _observed_holiday(date(year, 1, 1)),
        _nth_weekday_of_month(year, 1, 0, 3),
        _nth_weekday_of_month(year, 2, 0, 3),
        _calc_easter_sunday(year) - timedelta(days=2),
        _last_weekday_of_month(year, 5, 0),
        _observed_holiday(date(year, 7, 4)),
        _nth_weekday_of_month(year, 9, 0, 1),
        _nth_weekday_of_month(year, 11, 3, 4),
        _observed_holiday(date(year, 12, 25)),
    }
    if year >= 2022:
        holidays.add(_observed_holiday(date(year, 6, 19)))
    return holidays


def count_us_business_days(start_date_str: str, end_date_str: str) -> int:
    """거래일 다음 날부터 공시일까지의 미국 주식시장 영업일 수 계산."""
    try:
        start_dt = datetime.strptime(start_date_str[:10], "%Y-%m-%d").date()
        end_dt = datetime.strptime(end_date_str[:10], "%Y-%m-%d").date()
    except Exception:
        return 0

    if end_dt <= start_dt:
        return 0

    holidays: Set[date] = set()
    for yr in range(start_dt.year, end_dt.year + 1):
        holidays.update(get_us_market_holidays(yr))

    biz_days = 0
    curr = start_dt + timedelta(days=1)
    while curr <= end_dt:
        if curr.weekday() < 5 and curr not in holidays:
            biz_days += 1
        curr += timedelta(days=1)
    return biz_days


def format_acceptance_datetime(acceptance_dt_str: str, fallback_date: str) -> str:
    if not acceptance_dt_str:
        return fallback_date
    try:
        clean = acceptance_dt_str.replace("Z", "").split(".")[0]
        dt_utc = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")
        dt_kst = dt_utc + timedelta(hours=9)
        return f"{dt_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC (한국 {dt_kst.strftime('%Y-%m-%d %H:%M')})"
    except Exception:
        return acceptance_dt_str


def _norm_cik(cik: str) -> str:
    s = re.sub(r"\D", "", str(cik or ""))
    return str(int(s)) if s else ""


@dataclass
class ReportingOwnerInfo:
    cik: str
    name: str
    relationships: List[str]  # 예: ['이사', '임원(Vice Chairman)', '10% 보유자']


@dataclass
class Form4Transaction:
    table_type: str               # "Table I (일반 보유)" 또는 "Table II (파생증권)"
    is_derivative: bool
    transaction_date: str         # YYYY-MM-DD
    transaction_code: str         # P, S, A, M, F, G, D 등
    transaction_code_label: str   # 한국어 공식 라벨
    action_type: str              # A (취득), D (처분) - 코드 라벨과 별도 필드
    security_title: str
    shares: float
    price_per_share: Optional[float]
    shares_after_transaction: Optional[float]
    direct_or_indirect: str       # D (직접 보유) / I (간접 보유)
    nature_of_ownership: str
    footnote_ids: List[str] = field(default_factory=list)
    underlying_title: str = ""
    underlying_shares: Optional[float] = None
    business_lag_days: int = 0
    is_delayed_row: bool = False


@dataclass
class FastFilingAlert:
    alert_type: str               # FORM_4 / FORM_4_A
    document_type: str            # "4" 또는 "4/A"
    is_amendment: bool
    institution_name: str         # 추적 기관명
    institution_cik: str
    tracked_role_category: str    # "(a) 보고자" | "(b) 발행사(임직원 거래)" | "(c) 기타"
    issuer_cik: str
    issuer_name: str
    issuer_ticker: str
    is_unlisted_no_ticker: bool   # 티커 없는 비상장/사모 대상 여부
    security_titles: List[str]    # 거래된 증권 명칭 목록 (예: ['Class B Common Stock'])
    reporting_owners: List[str]   # 보고자 이름 목록
    owner_details: List[ReportingOwnerInfo]  # 보고자별 CIK 및 관계
    has_ownership_disclaimer: bool = False   # 소유권 부인 각주 존재 여부
    subsidiary_holdings_note: str = ""       # 각주 내 자회사/연금/펀드 보유 사실 (해석 없이 코드 추출)
    filing_date: str = ""
    acceptance_datetime: str = ""
    trade_date: str = ""
    business_lag_days: int = 0
    deadline_status: str = "기한 내"
    is_delayed_filing: bool = False
    calendar_lag_days: int = 0
    is_10b5_1: Optional[bool] = None
    transaction_codes: List[str] = field(default_factory=list)
    code_summaries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    accession_number: str = ""
    source_url: str = ""
    source_accession: str = ""
    collected_at: str = ""
    is_fixture: bool = False
    table1_transactions: List[Form4Transaction] = field(default_factory=list)
    table2_transactions: List[Form4Transaction] = field(default_factory=list)
    footnotes: Dict[str, str] = field(default_factory=dict)


@dataclass
class FastAlertCardData:
    """Track 1 Form 4 카드 데이터 구조"""
    alert: FastFilingAlert
    header_block: str
    fact_block: str
    footnote_block: str
    fixed_scope_and_code_block: str  # 범위 문구 및 한국어 코드 라벨 고정 블록 (LLM 대사 분리)
    rule_block_hana: str
    caution_block_sera: str
    dialogue_lua_yuna: str


class FastFilingsParser:
    def __init__(self, cache_dir: str = "data/raw"):
        self.downloader = SecEdgarDownloader(cache_dir=cache_dir)
        self.cache_dir = Path(cache_dir)
        codes_cfg = load_form4_codes()
        self.code_map: Dict[str, Dict[str, Any]] = codes_cfg.get("transaction_codes", {})

    def get_code_label(self, code: str) -> str:
        c = code.strip().upper()
        if c in self.code_map:
            return self.code_map[c].get("label", f"기타 거래(코드 {c})")
        return f"미분류 코드({c})" if c else "코드 미기재"

    def _downloader_get(self, url: str, retry_404_delays: Optional[Tuple[float, ...]] = None) -> str:
        fn = self.downloader.get_with_retry
        try:
            params = inspect.signature(fn).parameters
            if "retry_404_delays" in params:
                return fn(url, retry_404_delays=retry_404_delays)
        except (TypeError, ValueError):
            pass
        return fn(url)

    def get_form4_xml_url(
        self,
        cik: str,
        accession_number: str,
        raise_on_error: bool = False,
        retry_404_delays: Optional[Tuple[float, ...]] = None,
    ) -> Optional[str]:
        acc_clean = accession_number.replace("-", "")
        cik_int = str(int(cik))
        index_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}/index.json"

        try:
            index_str = self._downloader_get(index_url, retry_404_delays=retry_404_delays)
            data = json.loads(index_str)
            items = data.get("directory", {}).get("item", [])
            for item in items:
                name = item.get("name", "")
                if (name.endswith(".xml") and
                        (name == "ownership.xml" or name == "form4.xml" or "doc4" in name or not name.startswith("R"))):
                    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}/{name}"
        except Exception as e:
            cat = classify_sec_error(e)
            logger.warning(f"Failed to find Form 4 XML in index for {cik} {accession_number} [{cat}]: {e}")
            if raise_on_error and cat == "transient_failure":
                raise
        return None

    def _parse_tx_element(self, tx: ET.Element, is_derivative: bool, fallback_date: str, filing_date: str = "") -> Form4Transaction:
        table_type = "Table II (파생증권)" if is_derivative else "Table I (일반 보유)"
        sec_title = tx.findtext(".//securityTitle/value", "Common Stock").strip()
        tx_date = tx.findtext(".//transactionDate/value", fallback_date).strip()
        tx_code = tx.findtext(".//transactionCoding/transactionCode", "").strip().upper()
        code_label = self.get_code_label(tx_code)
        action = tx.findtext(".//transactionAmounts/transactionAcquiredDisposedCode/value", "").strip().upper()

        try:
            sh_val = float(tx.findtext(".//transactionAmounts/transactionShares/value", "0"))
        except ValueError:
            sh_val = 0.0

        try:
            pr_text = tx.findtext(".//transactionAmounts/transactionPricePerShare/value", "")
            pr_val = float(pr_text) if pr_text else None
        except ValueError:
            pr_val = None

        try:
            rem_text = tx.findtext(".//postTransactionAmounts/sharesOwnedFollowingTransaction/value", "")
            rem_val = float(rem_text) if rem_text else None
        except ValueError:
            rem_val = None

        d_or_i = tx.findtext(".//ownershipNature/directOrIndirectOwnership/value", "").strip().upper()
        nature = tx.findtext(".//ownershipNature/natureOfOwnership/value", "").strip()

        fn_ids = []
        for fn_el in tx.findall(".//footnoteId"):
            fid = fn_el.attrib.get("id", "").strip()
            if fid and fid not in fn_ids:
                fn_ids.append(fid)

        underlying_title = ""
        underlying_shares = None
        if is_derivative:
            underlying_title = tx.findtext(".//underlyingSecurity/underlyingSecurityTitle/value", "").strip()
            try:
                us_text = tx.findtext(".//underlyingSecurity/underlyingSecurityShares/value", "")
                underlying_shares = float(us_text) if us_text else None
            except ValueError:
                underlying_shares = None

        fdate = filing_date or fallback_date
        row_biz_lag = count_us_business_days(tx_date, fdate)
        row_is_delayed = row_biz_lag > 2

        return Form4Transaction(
            table_type=table_type,
            is_derivative=is_derivative,
            transaction_date=tx_date,
            transaction_code=tx_code,
            transaction_code_label=code_label,
            action_type=action,
            security_title=sec_title,
            shares=sh_val,
            price_per_share=pr_val,
            shares_after_transaction=rem_val,
            direct_or_indirect=d_or_i,
            nature_of_ownership=nature,
            footnote_ids=fn_ids,
            underlying_title=underlying_title,
            underlying_shares=underlying_shares,
            business_lag_days=row_biz_lag,
            is_delayed_row=row_is_delayed
        )

    def parse_form4_xml(
        self,
        xml_content: str,
        institution_name: str,
        cik: str,
        filing_date: str,
        accession_number: str,
        acceptance_datetime: str = "",
        form_type_hint: str = "4",
        source_origin: str = "unknown"
    ) -> Optional[FastFilingAlert]:
        self.last_parse_skip_reason: Optional[str] = None
        try:
            root = ET.fromstring(xml_content)
        except Exception as e:
            logger.error(f"Failed to parse XML: {e}")
            self.last_parse_skip_reason = "parse_error"
            return None

        doc_type = root.findtext(".//documentType", form_type_hint).strip() or form_type_hint
        is_amendment = "/A" in doc_type.upper() or "/A" in form_type_hint.upper()

        issuer = root.find(".//issuer")
        if issuer is None:
            self.last_parse_skip_reason = "parse_error"
            return None
        issuer_cik = issuer.findtext("issuerCik", "").strip()
        issuer_name = issuer.findtext("issuerName", "").strip()
        issuer_ticker = issuer.findtext("issuerTradingSymbol", "").strip()
        is_unlisted = not issuer_ticker or issuer_ticker.upper() in ("NONE", "N/A", "NA", "")

        # 보고자 및 관계 파싱
        owner_details: List[ReportingOwnerInfo] = []
        reporting_owners: List[str] = []
        owner_ciks_norm: Set[str] = set()

        for owner in root.findall(".//reportingOwner"):
            ocik = owner.findtext(".//rptOwnerCik", "").strip()
            oname = owner.findtext(".//rptOwnerName", "").strip()
            rel = owner.find(".//reportingOwnerRelationship")
            rels: List[str] = []
            if rel is not None:
                if rel.findtext("isDirector", "").strip().lower() in ("1", "true"):
                    rels.append("이사")
                if rel.findtext("isOfficer", "").strip().lower() in ("1", "true"):
                    title = rel.findtext("officerTitle", "").strip()
                    rels.append(f"임원({title})" if title else "임원")
                if rel.findtext("isTenPercentOwner", "").strip().lower() in ("1", "true"):
                    rels.append("10% 보유자")
                if rel.findtext("isOther", "").strip().lower() in ("1", "true"):
                    ot = rel.findtext("otherText", "").strip()
                    rels.append("기타" if not ot or "footnote" in ot.lower() or "explanation" in ot.lower() else f"기타({ot})")
            if not rels:
                rels.append("관계 미기재")

            if oname:
                owner_details.append(ReportingOwnerInfo(cik=ocik, name=oname, relationships=rels))
                if oname not in reporting_owners:
                    reporting_owners.append(oname)
            if ocik:
                owner_ciks_norm.add(_norm_cik(ocik))

        if not reporting_owners:
            reporting_owners = [institution_name]
            owner_details = [ReportingOwnerInfo(cik=cik, name=institution_name, relationships=["관계 미기재"])]

        # 추적 기관 역할 분류: (a) 보고자 | (b) 발행사(임직원 거래) | (c) 기타
        tracked_norm = _norm_cik(cik)
        issuer_norm = _norm_cik(issuer_cik)
        if tracked_norm in owner_ciks_norm:
            tracked_role_category = "(a) 보고자"
        elif tracked_norm and tracked_norm == issuer_norm:
            tracked_role_category = "(b) 발행사(임직원 거래)"
        else:
            tracked_role_category = "(c) 기타"

        # 10b5-1 계획 체크 여부
        r10b5_raw = root.findtext(".//aff10b5One")
        if r10b5_raw is None:
            r10b5_raw = root.findtext(".//rule10b5One")
        is_10b5_1: Optional[bool] = None
        if r10b5_raw is not None:
            val_lower = r10b5_raw.strip().lower()
            if val_lower in ("1", "true", "y", "yes"):
                is_10b5_1 = True
            elif val_lower in ("0", "false", "n", "no"):
                is_10b5_1 = False

        # 서류 각주 파싱
        footnotes: Dict[str, str] = {}
        for fn in root.findall(".//footnote"):
            fid = fn.attrib.get("id", "").strip()
            ftext = "".join(fn.itertext()).strip()
            if fid and ftext:
                footnotes[fid] = re.sub(r"\s+", " ", ftext)

        table1_txs: List[Form4Transaction] = []
        table2_txs: List[Form4Transaction] = []

        for tx_el in root.findall(".//nonDerivativeTransaction"):
            table1_txs.append(self._parse_tx_element(tx_el, is_derivative=False, fallback_date=filing_date, filing_date=filing_date))
        for tx_el in root.findall(".//derivativeTransaction"):
            table2_txs.append(self._parse_tx_element(tx_el, is_derivative=True, fallback_date=filing_date, filing_date=filing_date))

        all_txs = table1_txs + table2_txs
        if not all_txs:
            self.last_parse_skip_reason = "no_transactions"
            return None

        nonzero_t1 = [t for t in table1_txs if t.shares != 0]
        nonzero_t2 = [t for t in table2_txs if t.shares != 0]
        if not nonzero_t1 and not nonzero_t2:
            self.last_parse_skip_reason = "zero_share"
            return None

        zero_row_count = sum(1 for t in all_txs if t.shares == 0)
        if zero_row_count > 0:
            logger.info(
                f"Form 4 {accession_number}: excluded {zero_row_count} zero-share transaction row(s); "
                f"building card from {len(nonzero_t1) + len(nonzero_t2)} non-zero row(s)."
            )

        security_titles: List[str] = []
        for t in all_txs:
            if t.security_title and t.security_title not in security_titles:
                security_titles.append(t.security_title)

        earliest_trade_date = min(t.transaction_date for t in all_txs if t.transaction_date)

        target_txs = nonzero_t1 if nonzero_t1 else nonzero_t2
        code_summaries: Dict[str, Dict[str, Any]] = {}
        for t in target_txs:
            c = t.transaction_code or "UNKNOWN"
            if c not in code_summaries:
                code_summaries[c] = {
                    "code": c,
                    "label": t.transaction_code_label,
                    "total_shares": 0.0,
                    "weighted_price_sum": 0.0,
                    "priced_shares": 0.0,
                    "count": 0,
                    "action_types": set()
                }
            code_summaries[c]["total_shares"] += t.shares
            code_summaries[c]["count"] += 1
            if t.action_type:
                code_summaries[c]["action_types"].add(t.action_type)
            if t.price_per_share is not None and t.price_per_share > 0:
                code_summaries[c]["weighted_price_sum"] += t.shares * t.price_per_share
                code_summaries[c]["priced_shares"] += t.shares

        tx_codes_ordered = []
        for c, info in code_summaries.items():
            tx_codes_ordered.append(c)
            ps = info.pop("priced_shares")
            wps = info.pop("weighted_price_sum")
            info["weighted_avg_price"] = round(wps / ps, 4) if ps > 0 else None
            info["action_types"] = sorted(list(info["action_types"]))

        if not tx_codes_ordered:
            self.last_parse_skip_reason = "zero_share"
            return None

        business_lag = count_us_business_days(earliest_trade_date, filing_date)
        is_delayed = business_lag > 2
        deadline_status = "기한 초과" if is_delayed else "기한 내"
        try:
            d_f = datetime.strptime(filing_date[:10], "%Y-%m-%d").date()
            d_t = datetime.strptime(earliest_trade_date[:10], "%Y-%m-%d").date()
            calendar_lag = max(0, (d_f - d_t).days)
        except Exception:
            calendar_lag = business_lag

        acc_clean = accession_number.replace("-", "")
        cik_int = str(int(cik))
        source_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_clean}"
        formatted_acc_dt = format_acceptance_datetime(acceptance_datetime, filing_date)

        # 소유권 부인 각주 및 자회사/연금기금/펀드 보유 사실 추출 (해석 없이 코드 추출)
        all_fn_text = " ".join(footnotes.values()).lower()
        has_disclaimer = "disclaim beneficial ownership" in all_fn_text or "disclaims beneficial ownership" in all_fn_text
        sub_notes = []
        if "government employees insurance" in all_fn_text or "geico" in all_fn_text:
            sub_notes.append("자회사(GEICO) 보유분 포함")
        if "pension" in all_fn_text or "retirement trust" in all_fn_text:
            sub_notes.append("자회사 연금기금 보유분 포함")
        if "subsidiary" in all_fn_text and not sub_notes:
            sub_notes.append("자회사 간접 보유분 포함")
        if "limited partnership" in all_fn_text or "the funds" in all_fn_text:
            sub_notes.append("관련 펀드/파트너십 간접 보유분 포함")
        subsidiary_note = ", ".join(sub_notes)

        return FastFilingAlert(
            alert_type="FORM_4_A" if is_amendment else "FORM_4",
            document_type=doc_type,
            is_amendment=is_amendment,
            institution_name=institution_name,
            institution_cik=cik,
            tracked_role_category=tracked_role_category,
            issuer_cik=issuer_cik,
            issuer_name=issuer_name,
            issuer_ticker=issuer_ticker,
            is_unlisted_no_ticker=is_unlisted,
            security_titles=security_titles,
            reporting_owners=reporting_owners,
            owner_details=owner_details,
            has_ownership_disclaimer=has_disclaimer,
            subsidiary_holdings_note=subsidiary_note,
            filing_date=filing_date,
            acceptance_datetime=formatted_acc_dt,
            trade_date=earliest_trade_date,
            business_lag_days=business_lag,
            deadline_status=deadline_status,
            is_delayed_filing=is_delayed,
            calendar_lag_days=calendar_lag,
            is_10b5_1=is_10b5_1,
            transaction_codes=tx_codes_ordered,
            code_summaries=code_summaries,
            accession_number=accession_number,
            source_url=source_url,
            source_accession=accession_number,
            collected_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            is_fixture=(
                source_origin == "fixture"
                or accession_number.startswith("FIXTURE-")
                or issuer_name.startswith("FIXTURE ")
            ),
            table1_transactions=table1_txs,
            table2_transactions=table2_txs,
            footnotes=footnotes
        )

    def fetch_recent_fast_alerts(
        self,
        institution_name: str,
        ciks: List[str],
        since_date: str = "2026-10-01",
        raise_on_error: bool = False,
        skipped_out: Optional[List[Dict[str, Any]]] = None,
        listed_accessions_out: Optional[Set[str]] = None,
        listed_404_retry_delays: Tuple[float, ...] = (3.0, 10.0),
    ) -> List[FastFilingAlert]:
        """특정 기관의 최근 Form 4/4A 공시 수집 (접수번호 기준 중복 제거)"""
        alerts_by_acc: Dict[str, FastFilingAlert] = {}
        for cik in ciks:
            try:
                sub = self.downloader.get_company_submissions(cik)
            except Exception as e:
                cat = classify_sec_error(e)
                logger.warning(f"Failed to fetch submissions for {cik} [{cat}]: {e}")
                if raise_on_error and cat == "transient_failure":
                    raise
                if skipped_out is not None:
                    skipped_out.append({
                        "institution": institution_name,
                        "cik": cik,
                        "accession": "",
                        "filing_date": "",
                        "reason": cat,
                        "detail": str(e),
                    })
                continue

            recent = sub.get("filings", {}).get("recent", {})
            forms = recent.get("form", [])
            dates = recent.get("filingDate", [])
            accessions = recent.get("accessionNumber", [])
            acc_dts = recent.get("acceptanceDateTime", [""] * len(forms))

            for f, d, acc, adt in zip(forms, dates, accessions, acc_dts):
                if d < since_date:
                    continue
                if f in ("4", "4/A"):
                    if listed_accessions_out is not None:
                        listed_accessions_out.add(acc)
                    if acc in alerts_by_acc:
                        continue
                    # 제출 목록(submissions)에 등재된 시작일 이후 공시 -> 404 시 제한 재시도(3초, 10초)
                    xml_url = self.get_form4_xml_url(
                        cik,
                        acc,
                        raise_on_error=raise_on_error,
                        retry_404_delays=listed_404_retry_delays,
                    )
                    if not xml_url:
                        if skipped_out is not None:
                            skipped_out.append({
                                "institution": institution_name,
                                "cik": cik,
                                "accession": acc,
                                "filing_date": d,
                                "reason": "not_found",
                                "detail": "Form 4 XML URL not found in index after 404 retries",
                            })
                        continue
                    try:
                        xml_content = self._downloader_get(xml_url, retry_404_delays=listed_404_retry_delays)
                    except Exception as e:
                        cat = classify_sec_error(e)
                        norm_reason = "not_found" if cat == "skip_404" else ("transient_error" if cat == "transient_failure" else "parse_error")
                        logger.warning(f"Failed to download Form 4 {acc} [{norm_reason}]: {e}")
                        if raise_on_error and cat == "transient_failure":
                            raise
                        if skipped_out is not None:
                            skipped_out.append({
                                "institution": institution_name,
                                "cik": cik,
                                "accession": acc,
                                "filing_date": d,
                                "reason": norm_reason,
                                "detail": str(e),
                            })
                        continue
                    try:
                        alert = self.parse_form4_xml(
                            xml_content, institution_name, cik, d, acc,
                            acceptance_datetime=adt, form_type_hint=f,
                            source_origin="edgar_download"
                        )
                        if alert:
                            alerts_by_acc[acc] = alert
                        else:
                            skip_reason = getattr(self, "last_parse_skip_reason", None) or "parse_error"
                            if skip_reason in ("zero_share", "no_transactions"):
                                logger.info(f"Excluded Form 4 {acc} [{skip_reason}] (valid XML, no card generated)")
                            else:
                                logger.warning(f"Skipping unparseable Form 4 {acc} [{skip_reason}]")
                            if skipped_out is not None:
                                skipped_out.append({
                                    "institution": institution_name,
                                    "cik": cik,
                                    "accession": acc,
                                    "filing_date": d,
                                    "reason": skip_reason,
                                    "detail": f"parse_form4_xml returned None ({skip_reason})",
                                })
                    except Exception as e:
                        logger.warning(f"Failed to parse Form 4 {acc} [parse_error]: {e}")
                        if skipped_out is not None:
                            skipped_out.append({
                                "institution": institution_name,
                                "cik": cik,
                                "accession": acc,
                                "filing_date": d,
                                "reason": "parse_error",
                                "detail": str(e),
                            })
        return list(alerts_by_acc.values())


def _rebuild_alert_for_rows(base: FastFilingAlert, t1_rows: List[Form4Transaction], t2_rows: List[Form4Transaction], is_delayed: bool) -> FastFilingAlert:
    from dataclasses import replace
    target = t1_rows if t1_rows else t2_rows
    code_summaries: Dict[str, Dict[str, Any]] = {}
    for t in target:
        if t.shares == 0:
            continue
        c = t.transaction_code or "UNKNOWN"
        if c not in code_summaries:
            code_summaries[c] = {
                "code": c,
                "label": t.transaction_code_label,
                "total_shares": 0.0,
                "weighted_price_sum": 0.0,
                "priced_shares": 0.0,
                "count": 0,
                "action_types": set()
            }
        code_summaries[c]["total_shares"] += t.shares
        code_summaries[c]["count"] += 1
        if t.action_type:
            code_summaries[c]["action_types"].add(t.action_type)
        if t.price_per_share is not None and t.price_per_share > 0:
            code_summaries[c]["weighted_price_sum"] += t.shares * t.price_per_share
            code_summaries[c]["priced_shares"] += t.shares

    tx_codes_ordered = []
    for c, info in code_summaries.items():
        tx_codes_ordered.append(c)
        ps = info.pop("priced_shares")
        wps = info.pop("weighted_price_sum")
        info["weighted_avg_price"] = round(wps / ps, 4) if ps > 0 else None
        info["action_types"] = sorted(list(info["action_types"]))

    all_rows = t1_rows + t2_rows
    earliest_dt = min(t.transaction_date for t in all_rows if t.transaction_date)
    biz_lag = max(t.business_lag_days for t in all_rows)
    try:
        d_f = datetime.strptime(base.filing_date[:10], "%Y-%m-%d").date()
        d_t = datetime.strptime(earliest_dt[:10], "%Y-%m-%d").date()
        cal_lag = max(0, (d_f - d_t).days)
    except Exception:
        cal_lag = biz_lag

    return replace(
        base,
        trade_date=earliest_dt,
        business_lag_days=biz_lag,
        deadline_status="기한 초과" if is_delayed else "기한 내",
        is_delayed_filing=is_delayed,
        calendar_lag_days=cal_lag,
        transaction_codes=tx_codes_ordered,
        code_summaries=code_summaries,
        table1_transactions=t1_rows,
        table2_transactions=t2_rows,
    )


def split_alert_by_row_delay(alert: FastFilingAlert) -> List[FastFilingAlert]:
    """거래 행 단위로 기한 내/기한 초과를 판정하여 혼합 제출 시 분리"""
    t1_timely = [t for t in alert.table1_transactions if not t.is_delayed_row and t.shares > 0]
    t2_timely = [t for t in alert.table2_transactions if not t.is_delayed_row and t.shares > 0]
    t1_delayed = [t for t in alert.table1_transactions if t.is_delayed_row and t.shares > 0]
    t2_delayed = [t for t in alert.table2_transactions if t.is_delayed_row and t.shares > 0]

    has_timely = bool(t1_timely or t2_timely)
    has_delayed = bool(t1_delayed or t2_delayed)

    if has_timely and has_delayed:
        return [
            _rebuild_alert_for_rows(alert, t1_timely, t2_timely, is_delayed=False),
            _rebuild_alert_for_rows(alert, t1_delayed, t2_delayed, is_delayed=True),
        ]
    return [alert]


def get_section_key(alert: FastFilingAlert) -> str:
    """
    Phase 16 5-섹션 분류 규칙:
    1. delayed: 기한 초과 행
    2. issuer_insider: 역할 (b) 발행사 임직원 개인 거래
    3. unlisted: 상장 주식 아님 (티커 없음)
    4. listed_breaking: 상장 주식 시장 거래 속보 (코드 P/S)
    5. non_market: 기타 지분 변동 (코드 A, G, M, F, D 등 비시장 거래)
    """
    if alert.is_delayed_filing:
        return "delayed"
    if alert.tracked_role_category == "(b) 발행사(임직원 거래)":
        return "issuer_insider"
    if alert.is_unlisted_no_ticker:
        return "unlisted"
    if any(c in ("P", "S") for c in alert.transaction_codes):
        return "listed_breaking"
    return "non_market"


class FastAlertBuilder:
    """Track 1 Form 4 카드 조립 및 무결성 빌더"""

    @staticmethod
    def split_sentences_safe(text: str) -> List[str]:
        """이니셜(J., C.)과 법인 약어(L.P., Inc., Corp., LLC.)의 마침표를 문장 끝으로 오인하지 않고 문장을 분리한다."""
        clean = re.sub(r"\s+", " ", text).strip()
        if not clean:
            return []
        protected = clean
        # 약어 및 단일 대문자 이니셜의 마침표를 임시 치환
        abbr_pattern = re.compile(r"\b(L\.P|Inc|Corp|Co|Ltd|LLC|U\.S|No|Mr|Ms|Dr|St|[A-Z])\.")
        protected = abbr_pattern.sub(lambda m: m.group(0).replace(".", "<DOT>"), protected)
        parts = re.split(r"(?<=[.!?])\s+", protected)
        return [p.replace("<DOT>", ".") for p in parts if p.strip()]

    @staticmethod
    def _summarize_footnote_one_line(fid: str, text: str) -> str:
        """150자 절단 폐기: 규칙 기반 한국어 라벨 + 원문 검증 추출(미분류 시 '분류 못 함 (원문 참조)')."""
        clean = re.sub(r"\s+", " ", text).strip()
        lower = clean.lower()
        labels: List[str] = []

        # 1. 가중평균 단가 / 단일 체결 단가
        prices = re.findall(r"\$[0-9,]+(?:\.[0-9]+)?", clean)
        verified_prices = [p for p in prices if p in clean]
        if ("weighted average" in lower or "prices ranging" in lower) and verified_prices:
            if len(verified_prices) >= 2:
                labels.append(f"가중평균 단가 안내: 가격 범위 {verified_prices[0]} ~ {verified_prices[1]}")
            else:
                labels.append(f"가중평균 단가 안내: {verified_prices[0]}")
        elif "single transaction at a price of" in lower and verified_prices:
            labels.append(f"단일 체결 단가 안내: {verified_prices[0]}")

        # 2. 증여 설명
        if "charitable gift" in lower or re.search(r"\bgifts?\b", lower):
            gift_shares = re.findall(r"([0-9,]+)\s+shares?", clean)
            if gift_shares and gift_shares[0] in clean:
                labels.append(f"증여 설명: {gift_shares[0]}주")
            else:
                labels.append("증여 설명")

        # 3. 각주에 명시된 다른 주체 명의 보유분 (중립 라벨 + 확인된 주체 유형만 표기 + 원문 전체 이름 추출)
        if any(k in lower for k in ("owned by", "held directly by", "held for the benefit of", "pension plan", "subsidiary")):
            entities_candidates = [
                "Government Employees Insurance Company",
                "BNSF Master Retirement Trust",
                "Berkshire Hathaway Inc. Consolidated Pension Plan",
                "Baker Biotech Capital, L.P.",
                "Baker Biotech Capital (GP), LLC",
                "Baker Brothers Life Sciences, L.P.",
                "Baker Brothers Life Sciences Capital, L.P.",
                "Baker Brothers Life Sciences Capital (GP), LLC",
                "Baker Bros. Advisors LP",
                "667, L.P.",
                "FBB Associates",
                "Third Point Private Capital LLC",
                "Third Point LLC",
            ]
            found_entities = [ent for ent in entities_candidates if ent in clean]
            share_matches = re.findall(r"([0-9,]+)\s+(?:of the total|shares?|Common)", clean)
            found_shares = [s for s in share_matches if s in clean][:2]

            entity_types: List[str] = []
            if "subsidiary" in lower:
                entity_types.append("자회사")
            if "pension plan" in lower or "retirement trust" in lower:
                entity_types.append("연금기금")
            if "limited partnership" in lower or "investment adviser" in lower or "fund" in lower:
                entity_types.append("펀드/자문사")
            if "directly held by" in lower and ("managing member" in lower or "sole partners" in lower):
                entity_types.append("개인")

            type_str = f" (확인된 유형: {', '.join(entity_types)})" if entity_types else ""
            detail_parts: List[str] = []
            if found_entities:
                detail_parts.append(", ".join(found_entities))
            if found_shares:
                detail_parts.append(", ".join(f"{s}주" for s in found_shares))
            if detail_parts:
                labels.append(f"각주에 명시된 다른 주체 명의 보유분{type_str}: {' · '.join(detail_parts)}")
            else:
                labels.append(f"각주에 명시된 다른 주체 명의 보유분{type_str}")

        # 4. 소유권 부인 조항 (실제 원문 전체에 'disclaim'이 있을 때만 부착)
        if "disclaim" in lower:
            labels.append("소유권 부인 조항 포함")

        # 5. 위 유형에 분류되지 않은 각주
        if not labels:
            labels.append("분류 못 함 (원문 참조)")

        return f"- **[{fid}]** [{' / '.join(labels)}]"

    @staticmethod
    def build_card(alert: FastFilingAlert) -> FastAlertCardData:
        ticker_str = f"({alert.issuer_ticker})" if not alert.is_unlisted_no_ticker else f"[{UNLISTED_LABEL}]"
        codes_str = ", ".join(alert.transaction_codes)
        doc_label = f"Form {alert.document_type} (정정 제출)" if alert.is_amendment else f"Form {alert.document_type}"
        delay_prefix = "[지연 제출] " if alert.is_delayed_filing else ""

        # 1. 보고자 귀속 기준 카드 제목 템플릿
        if alert.tracked_role_category == "(a) 보고자":
            header = f"{delay_prefix}{alert.institution_name}이 {alert.issuer_name}{ticker_str}에 대해 Form {alert.document_type}를 제출함 (거래 코드: {codes_str})"
        else:
            primary_owner = alert.owner_details[0] if alert.owner_details else ReportingOwnerInfo("", alert.reporting_owners[0], ["관계 미기재"])
            rel_str = ", ".join(primary_owner.relationships)
            header = f"{delay_prefix}{alert.institution_name} 관련 Form {alert.document_type} (보고자: {primary_owner.name} · {rel_str}, 거래 코드: {codes_str})"

        # 2. Fact Block
        owners_formatted = []
        for od in alert.owner_details:
            owners_formatted.append(f"{od.name} ({', '.join(od.relationships)})")
        owners_str = "; ".join(owners_formatted)
        joint_badge = " | **공동 보고자 포함**" if len(alert.reporting_owners) > 1 else ""
        disclaimer_badge = " | **소유권 부인 각주 있음**" if alert.has_ownership_disclaimer else ""
        sec_titles_str = ", ".join(alert.security_titles) if alert.security_titles else "미기재"
        plan_10b5_str = (
            "해당 (10b5-1 계획 체크)" if alert.is_10b5_1 is True
            else ("미체크 (해당 없음)" if alert.is_10b5_1 is False else "공시 서식 미기재")
        )

        fact_lines = [
            f"- **추적 기관 역할**: {alert.institution_name} (CIK: {alert.institution_cik}) -> **{alert.tracked_role_category}**",
            f"- **실제 보고자 및 관계**: {owners_str}{joint_badge}{disclaimer_badge}",
            f"- **대상 발행사**: {alert.issuer_name} {ticker_str}".strip(),
            f"- **대상 증권 명칭**: {sec_titles_str}",
            f"- **공시 서식**: {doc_label}",
            f"- **기준 거래일**: {alert.trade_date}",
            f"- **제출(접수) 시각**: {alert.acceptance_datetime} (공시일: {alert.filing_date})",
            f"- **시차 및 기한**: **영업일 기준 {alert.business_lag_days}일 ({alert.deadline_status})** / 보조(달력일 기준 {alert.calendar_lag_days}일)",
            f"- **10b5-1 거래계획**: {plan_10b5_str}",
        ]
        if alert.subsidiary_holdings_note:
            fact_lines.append(f"- **간접 보유 상세(각주 기재 사실)**: {alert.subsidiary_holdings_note}")
        fact_lines.append("- **코드별 거래 요약**:")

        for c, info in alert.code_summaries.items():
            price_txt = f"가중평균 단가 ${info['weighted_avg_price']:,.2f}" if info.get("weighted_avg_price") else "단가 미기재"
            actions_txt = "/".join(info.get("action_types", [])) or "-"
            fact_lines.append(
                f"  - 코드 `{c}` ({info['label']}, 서류 취득/처분 표시: {actions_txt}): **{info['total_shares']:,.0f}주** ({info['count']}건, {price_txt})"
            )

        if alert.table1_transactions:
            fact_lines.append(f"- **Table I (일반 보유) 행별 거래 및 거래 후 보유 수량** ({HOLDINGS_RULE_NOTICE}):")
            for idx, tx in enumerate(alert.table1_transactions, 1):
                if tx.shares == 0:
                    continue
                ownership_txt = "직접 보유(D)" if tx.direct_or_indirect == "D" else (
                    f"간접 보유(I: {tx.nature_of_ownership})" if tx.nature_of_ownership else "간접 보유(I)"
                )
                rem_txt = f"{tx.shares_after_transaction:,.0f}주" if tx.shares_after_transaction is not None else "미기재"
                pr_txt = f"${tx.price_per_share:,.2f}" if tx.price_per_share is not None else "미기재"
                fn_ref = f" [각주: {', '.join(tx.footnote_ids)}]" if tx.footnote_ids else ""
                fact_lines.append(
                    f"  - 행 {idx}: {tx.transaction_date} | {tx.security_title} | 코드 `{tx.transaction_code}` ({tx.transaction_code_label}, 표시 {tx.action_type}) | "
                    f"{tx.shares:,.0f}주 (단가 {pr_txt}) | 거래 후 보유: **{rem_txt}** ({ownership_txt}){fn_ref}"
                )

        if alert.table2_transactions:
            fact_lines.append("- **Table II (파생증권 표) 거래 내역**:")
            for idx, tx in enumerate(alert.table2_transactions, 1):
                ownership_txt = "직접 보유(D)" if tx.direct_or_indirect == "D" else (
                    f"간접 보유(I: {tx.nature_of_ownership})" if tx.nature_of_ownership else "간접 보유(I)"
                )
                rem_txt = f"{tx.shares_after_transaction:,.0f}주" if tx.shares_after_transaction is not None else "미기재"
                fact_lines.append(
                    f"  - 파생 행 {idx}: {tx.transaction_date} | {tx.security_title} | 코드 `{tx.transaction_code}` ({tx.transaction_code_label}) | "
                    f"{tx.shares:,.0f}주 | 거래 후 보유: {rem_txt} ({ownership_txt})"
                )

        fact_lines.append(f"- **공식 원문**: [SEC EDGAR 원문 링크]({alert.source_url})")
        acc_val = alert.source_accession or alert.accession_number or "미기록"
        col_val = alert.collected_at or "미기록"
        fact_lines.append(f"- **출처 및 수집 정보**: 접수번호 `{acc_val}` | 수집 시각: {col_val} | is_fixture: {alert.is_fixture}")
        fact_block = "\n".join(fact_lines)

        # 3. 서류 각주 칸 (코드 기반 원문 압축 + 공식 영문 원문 접기 영역)
        if alert.footnotes:
            fn_lines = ["- **각주 처리 방식**: 코드 기반 원문 압축 (LLM 미사용 · 추론/해석 없음)"]
            for fid, txt in alert.footnotes.items():
                fn_lines.append(FastAlertBuilder._summarize_footnote_one_line(fid, txt))
            raw_fn_block = "\n".join(f"[{fid}] {txt}" for fid, txt in alert.footnotes.items())
            fn_lines.append(
                f"<details>\n<summary>공식 영문 각주 원문 보기 ({len(alert.footnotes)}건)</summary>\n\n```text\n{raw_fn_block}\n```\n</details>"
            )
            fn_lines.append(f"- 공식 원문 전체 확인: [SEC EDGAR 원문 링크]({alert.source_url})")
            footnote_block = "\n".join(fn_lines)
        else:
            footnote_block = NO_FOOTNOTE_NOTICE

        # 4. 고정 범위 및 한국어 코드 라벨 설명 블록 (LLM 대사와 분리)
        code_explain_parts = [f"코드 `{c}`={info['label']}" for c, info in alert.code_summaries.items()]
        fixed_scope_and_code_block = (
            f"- **적용 범위**: {SCOPE_NOTICE}\n"
            f"- **코드 기준**: {', '.join(code_explain_parts)} "
            f"(참고: 코드 `P`/`S`만 공개시장 등 매수·매도이며, `A`/`D`/`G` 등은 서류의 취득/처분(A/D) 표시와 별개인 공식 거래 코드 설명입니다.)"
        )

        # 5. 역할 분리형 기본(규칙 기반/폴백용) 대사 (질문-답변 짝 유지)
        actor_label = alert.institution_name if alert.tracked_role_category == "(a) 보고자" else f"{alert.reporting_owners[0]}({alert.institution_name} 임원·이사)"
        primary_code = alert.transaction_codes[0] if alert.transaction_codes else ""
        primary_label = alert.code_summaries.get(primary_code, {}).get("label", "거래")

        rule_block_hana = (
            f"**하나 (규정 안내자)**: \"Form {alert.document_type}의 법정 기한은 2영업일이며, 이 제출은 {alert.business_lag_days}영업일 만에 접수되었습니다 ({alert.deadline_status}).\""
        )
        caution_block_sera = (
            f"**세라 (신중한 독자)**: \"이 서류는 거래 사실과 각주 외에 거래 이유나 향후 계획을 말해 주지 않으므로 추가 해석을 피해야 합니다.\""
        )
        dialogue = (
            f"**루아 (호기심 막내)**: \"이번 공시의 코드 `{primary_code}`는 일반 주식 매매와 어떻게 다르게 읽어야 하나요?\"\n\n"
            f"**유나 (메인 진행자)**: \"답변드리면, 공식 코드 설명 기준 `{primary_code}`는 '{primary_label}'을 뜻하며, 보고자 {actor_label}의 {alert.issuer_name}({sec_titles_str}) 공시 사실만 정리해 두고 넘어가겠습니다.\""
        )

        return FastAlertCardData(
            alert=alert,
            header_block=header,
            fact_block=fact_block,
            footnote_block=footnote_block,
            fixed_scope_and_code_block=fixed_scope_and_code_block,
            rule_block_hana=rule_block_hana,
            caution_block_sera=caution_block_sera,
            dialogue_lua_yuna=dialogue
        )

    @staticmethod
    def render_markdown(card_data: FastAlertCardData, custom_dialogue: Optional[str] = None) -> str:
        dialogue_section = custom_dialogue.strip() if custom_dialogue else (
            f"{card_data.rule_block_hana}\n\n{card_data.caution_block_sera}\n\n{card_data.dialogue_lua_yuna}"
        )
        lines = [
            f"### {card_data.header_block}",
            "",
            "#### 📊 공시 팩트 데이터 (Factual Block)",
            card_data.fact_block,
            "",
            "#### 📝 서류 각주 (제출자 공식 설명)",
            card_data.footnote_block,
            "",
            "#### 📌 제도 범위 및 코드 안내 (고정 블록)",
            card_data.fixed_scope_and_code_block,
            "",
            "#### 🎙️ 크루 브리핑",
            dialogue_section,
            "",
            "> [!NOTE]",
            "> 본 카드는 SEC EDGAR 원본 Form 4 XML 데이터만 전달하며 투자 권유나 주가 예측이 아닙니다."
        ]
        return "\n".join(lines)
