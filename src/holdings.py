"""
13F 보유 스냅샷 및 파서 요약 합계 검증 모듈 (src/holdings.py).
- 원본 primary_doc.xml의 요약 정보(tableEntryTotal, tableValueTotal, amendmentType) 검증
- infotable.xml 파싱 및 2023년 단위 보정 적용
- 정정본(13F-HR/A) 처리: 전체 대체(RESTATEMENT) vs 신규 보유 추가(NEW HOLDINGS)
- 운용사(Manager) -> CIKs 묶음 구조 지원
"""

import os
import re
import json
import logging
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import xml.etree.ElementTree as ET
import pandas as pd

from src.sec_downloader import SecEdgarDownloader
from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings

logger = logging.getLogger(__name__)


@dataclass
class HoldingRecord:
    institution: str
    period_of_report: str  # YYYY-MM-DD
    cusip: str
    name_of_issuer: str
    title_of_class: str
    shares: float
    value_usd: float
    put_call: str
    acceptance_datetime: str
    filing_date: str
    accession_number: str
    form_type: str  # 13F-HR / 13F-HR/A
    is_amendment: bool = False
    amendment_type: Optional[str] = None  # RESTATEMENT / NEW HOLDINGS


@dataclass
class FilingSummaryCheck:
    institution: str
    period_of_report: str
    accession_number: str
    form_type: str
    parsed_entries: int
    summary_entries: Optional[int]
    parsed_value_usd: float
    summary_value_usd: Optional[float]
    is_match: bool
    discrepancy_note: str
    raw_parsed_entries: Optional[int] = None
    is_data_error: bool = False
    error_reason: str = ""


def parse_13f_nt_other_manager(primary_xml: str) -> Optional[Dict[str, str]]:
    """13F-NT primary_doc.xml에서 다른 제출자(otherManager)의 CIK와 법인명을 추출한다."""
    if not primary_xml:
        return None
    try:
        root = ET.fromstring(primary_xml)
        for elem in root.iter():
            tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
            if tag == "otherManager":
                cik_val, name_val = "", ""
                for child in elem.iter():
                    ctag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
                    ctext = (child.text or "").strip()
                    if ctag == "cik" and ctext:
                        cik_val = ctext.zfill(10)
                    elif ctag == "name" and ctext:
                        name_val = ctext
                if cik_val or name_val:
                    return {"cik": cik_val, "name": name_val}
    except Exception:
        return None
    return None


def detect_unit_anomalies(
    snapshots_by_inst: Dict[str, List[HoldingRecord]],
    low_threshold: float = 0.002,
    high_threshold: float = 500.0,
    min_shared: int = 3,
) -> Dict[str, Dict[str, Any]]:
    """가격 데이터 없이 동일 CUSIP의 기관 간 암시 단가(평가금액/주식수) 중앙값으로 1,000배 단위 오류(UNIT_SUSPECTED)를 탐지한다."""
    import statistics

    inst_prices: Dict[str, Dict[str, float]] = {}
    cusip_prices: Dict[str, List[float]] = {}
    for inst, records in snapshots_by_inst.items():
        for h in records:
            if not h.put_call and h.shares > 0 and h.value_usd > 0:
                px = h.value_usd / h.shares
                inst_prices.setdefault(inst, {})[h.cusip] = px
                cusip_prices.setdefault(h.cusip, []).append(px)

    cusip_med = {c: statistics.median(ps) for c, ps in cusip_prices.items() if len(ps) >= 2}
    results: Dict[str, Dict[str, Any]] = {}
    for inst, cmap in inst_prices.items():
        ratios = [px / cusip_med[c] for c, px in cmap.items() if c in cusip_med and cusip_med[c] > 0]
        if len(ratios) < min_shared:
            results[inst] = {"status": "OK", "shared_cusips": len(ratios), "median_ratio": 1.0, "suggested_multiplier": 1.0}
            continue
        med_ratio = statistics.median(ratios)
        if med_ratio <= low_threshold:
            results[inst] = {"status": "UNIT_SUSPECTED", "shared_cusips": len(ratios), "median_ratio": med_ratio, "suggested_multiplier": 1000.0}
        elif med_ratio >= high_threshold:
            results[inst] = {"status": "UNIT_SUSPECTED", "shared_cusips": len(ratios), "median_ratio": med_ratio, "suggested_multiplier": 0.001}
        else:
            results[inst] = {"status": "OK", "shared_cusips": len(ratios), "median_ratio": med_ratio, "suggested_multiplier": 1.0}
    return results


class HoldingsManager:
    def __init__(self, cache_dir: str = "data/raw"):
        self.downloader = SecEdgarDownloader(cache_dir=cache_dir)
        self.cache_dir = Path(cache_dir)

    def parse_primary_doc_summary(self, primary_xml: str) -> Dict[str, Any]:
        """
        primary_doc.xml에서 amendmentType, tableEntryTotal, tableValueTotal 추출.
        """
        summary = {
            "amendment_type": "RESTATEMENT",  # 기본값
            "table_entry_total": None,
            "table_value_total": None
        }
        try:
            root = ET.fromstring(primary_xml)
            for elem in root.iter():
                tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
                val_text = elem.text.strip() if elem.text else ""
                if tag == "amendmentType" and val_text:
                    summary["amendment_type"] = val_text.upper()
                elif tag == "tableEntryTotal" and val_text:
                    try:
                        summary["table_entry_total"] = int(val_text)
                    except ValueError:
                        pass
                elif tag == "tableValueTotal" and val_text:
                    try:
                        summary["table_value_total"] = float(val_text)
                    except ValueError:
                        pass
        except Exception as e:
            logger.warning(f"Failed to parse primary doc summary: {e}")
        return summary

    def build_snapshot_for_manager_period(
        self,
        manager_name: str,
        ciks: List[str],
        period_of_report: str,
        filing_items: List[Dict[str, Any]],
        value_abs_tolerance_usd: float = 1000.0,
        value_rel_tolerance_pct: float = 0.01,
        value_multiplier: float = 1.0,
        report_unit_abs_tolerance: Optional[float] = None,
    ) -> Tuple[List[HoldingRecord], List[FilingSummaryCheck]]:
        """
        특정 운용사의 특정 보고 기간(period_of_report)에 대해:
        1. 13F-HR 및 13F-HR/A를 수집
        2. primary_doc.xml과 infotable.xml의 합계 대조 검증
        3. 정정본 정책 적용:
           - RESTATEMENT (전체 대체): 이전 본 교체
           - NEW HOLDINGS (추가형): 이전 본에 병합
        """
        # 시간순 정렬 (최초 제출 -> 후속 정정본)
        sorted_filings = sorted(filing_items, key=lambda x: x["filing_date"])
        
        current_holdings: Dict[str, HoldingRecord] = {}  # key: cusip + put_call
        summary_checks: List[FilingSummaryCheck] = []

        for filing in sorted_filings:
            cik = filing["cik"]
            acc = filing["accession_number"]
            f_date = filing["filing_date"]
            acc_dt = filing.get("acceptance_datetime", f_date)
            form = filing["form_type"]
            is_amend = "13F-HR/A" in form

            # infotable.xml 파싱
            try:
                xml_content = self.downloader.get_13f_infotable_xml(cik, acc)
            except Exception as e:
                logger.error(f"Failed to get infotable for {cik} {acc}: {e}")
                continue

            parsed_items = parse_13f_xml_table(xml_content, filing_date=pd.to_datetime(f_date), include_options=True)
            clean_df = clean_13f_holdings(parsed_items)

            # primary_doc.xml 요약 파싱
            primary_xml = self.downloader.get_13f_primary_xml(cik, acc)
            primary_summary = self.parse_primary_doc_summary(primary_xml)
            amend_type = primary_summary["amendment_type"] if is_amend else None

            raw_parsed_entries = len(parsed_items)
            parsed_entries = len(clean_df)
            parsed_val = float(clean_df["value_usd"].sum()) if not clean_df.empty else 0.0

            sum_entries = primary_summary["table_entry_total"]
            sum_val = primary_summary["table_value_total"]

            # 2023년 이전 제출본의 summary_value_usd는 천 달러 단위일 수 있음
            if sum_val is not None and pd.to_datetime(f_date) < pd.to_datetime("2023-01-03"):
                sum_val_usd = sum_val * 1000.0
            else:
                sum_val_usd = sum_val

            # 보정 배수(value_multiplier)를 적용한 실제 달러(USD) 단위로 합계 대조 및 허용 오차 비교
            parsed_val_usd = parsed_val * value_multiplier
            sum_val_usd_scaled = (sum_val_usd * value_multiplier) if sum_val_usd is not None else None

            is_match = True
            is_data_error = False
            error_reasons = []
            notes = []

            if raw_parsed_entries == 0 and (sum_entries or 0) > 0:
                is_match = False
                is_data_error = True
                error_reasons.append("ZERO_PARSED_WITH_NONZERO_SUMMARY")
                notes.append(f"Zero parsed rows while summary={sum_entries}")

            eff_abs_tol = (report_unit_abs_tolerance * value_multiplier) if report_unit_abs_tolerance is not None else value_abs_tolerance_usd
            tol_usd = max(eff_abs_tol, abs(sum_val_usd_scaled or 0.0) * value_rel_tolerance_pct / 100.0)
            if sum_val_usd_scaled is not None and abs(parsed_val_usd - sum_val_usd_scaled) > tol_usd:
                is_match = False
                is_data_error = True
                error_reasons.append("VALUE_MISMATCH")
                notes.append(f"Value mismatch: parsed ${parsed_val_usd:,.0f} vs summary ${sum_val_usd_scaled:,.0f}")

            if sum_entries is not None and raw_parsed_entries != sum_entries:
                is_match = False
                is_data_error = True
                error_reasons.append("UNEXPLAINED_ENTRY_MISMATCH")
                notes.append(f"Raw entry mismatch: raw {raw_parsed_entries} vs summary {sum_entries} (merged {parsed_entries})")
            elif sum_entries is not None and parsed_entries != sum_entries and not is_data_error:
                notes.append(f"CUSIP_MERGE_EXPLAINED: raw {raw_parsed_entries} -> merged {parsed_entries} (summary {sum_entries})")

            summary_checks.append(FilingSummaryCheck(
                institution=manager_name,
                period_of_report=period_of_report,
                accession_number=acc,
                form_type=form,
                parsed_entries=parsed_entries,
                summary_entries=sum_entries,
                parsed_value_usd=parsed_val_usd,
                summary_value_usd=sum_val_usd_scaled,
                is_match=is_match,
                discrepancy_note="; ".join(notes) if notes else "MATCH",
                raw_parsed_entries=raw_parsed_entries,
                is_data_error=is_data_error,
                error_reason=";".join(error_reasons),
            ))

            # 정정본 정책 적용
            if is_amend and amend_type == "RESTATEMENT":
                # 전체 대체: 기존 보유 목록 초기화
                current_holdings.clear()

            # 레코드 생성 및 병합 (동일 CUSIP 사명 표기 변형 시 덮어쓰기 방지 및 합산)
            for _, row in clean_df.iterrows():
                scaled_val = float(row["value_usd"]) * value_multiplier
                key = f"{row['cusip']}_{row.get('put_call', '')}"
                if key in current_holdings:
                    current_holdings[key].shares += float(row["shares"])
                    current_holdings[key].value_usd += scaled_val
                else:
                    current_holdings[key] = HoldingRecord(
                        institution=manager_name,
                        period_of_report=period_of_report,
                        cusip=row["cusip"],
                        name_of_issuer=row["name_of_issuer"],
                        title_of_class=row.get("title_of_class", "COM"),
                        shares=float(row["shares"]),
                        value_usd=scaled_val,
                        put_call=row.get("put_call", ""),
                        acceptance_datetime=acc_dt,
                        filing_date=f_date,
                        accession_number=acc,
                        form_type=form,
                        is_amendment=is_amend,
                        amendment_type=amend_type
                    )

        return list(current_holdings.values()), summary_checks
