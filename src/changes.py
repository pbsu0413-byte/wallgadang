"""
연속 두 보고 기간(Period of Report) 간 13F 보유 변화 계산 모듈 (src/changes.py).
- 결정론적 순수 파이썬 로직 (LLM/외부 의존성 배제)
- 변화 분류: NEW, NOT_IN_LATEST_REPORT, INCREASED, DECREASED, MAINTAINED
- 거래 서술은 주식 수(shares) 기준으로만 계산 (가격 효과 제외)
- 포트폴리오 비중 변화는 "가격 영향 포함" 별도 필드로 분리
- 기업 이벤트 보호:
  1. SPLIT_SUSPECTED: 단순 정수비(2, 3, 4, 5, 10, 1/2 등) 변화가 2개 이상 기관에서 동시 감지 시 플래그 및 증감 서술 제외
  2. CUSIP_CHANGE_SUSPECTED: 동일 기관 내 'NOT_IN_LATEST_REPORT' 1건과 'NEW' 1건의 종목명 유사 시 플래그 및 신규/사라짐 서술 제외
"""

from dataclasses import dataclass, asdict
from typing import List, Dict, Any, Optional, Set, Tuple
from difflib import SequenceMatcher
import pandas as pd
from src.holdings import HoldingRecord


COMMON_SPLIT_RATIOS = [
    2.0, 3.0, 4.0, 5.0, 7.0, 10.0, 20.0,
    0.5, 0.333333, 0.25, 0.2, 0.1
]


@dataclass
class HoldingChangeRecord:
    institution: str
    cusip: str
    name_of_issuer: str
    change_type: str  # NEW / NOT_IN_LATEST_REPORT / INCREASED / DECREASED / MAINTAINED
    prev_shares: float
    curr_shares: float
    shares_diff: float
    shares_change_pct: float  # 주식 수 기준 증감률 (%)
    prev_weight: float
    curr_weight: float
    weight_diff: float  # 포트폴리오 비중 차이 (가격 영향 포함)
    prev_value_usd: float
    curr_value_usd: float
    title_of_class: str = "COM"
    event_flag: Optional[str] = None  # SPLIT_SUSPECTED / EVENT_UNVERIFIED / CUSIP_CHANGE_SUSPECTED / CUSIP_MIGRATION_SUSPECTED
    source_accession: str = ""


def is_near_integer_ratio(ratio: float, tolerance: float = 0.03) -> bool:
    """단순 정수비(분할/병합 비율)에 근접한지 검사"""
    for r in COMMON_SPLIT_RATIOS:
        if abs(ratio - r) / r <= tolerance:
            return True
    return False


def calculate_holdings_changes(
    prev_holdings: List[HoldingRecord],
    curr_holdings: List[HoldingRecord],
    threshold_pct: float = 10.0
) -> List[HoldingChangeRecord]:
    """
    단일 기관의 연속 두 보고 기간 간 변화 계산 (결정론적 코드).
    """
    prev_map = {f"{h.cusip}_{h.put_call}": h for h in prev_holdings}
    curr_map = {f"{h.cusip}_{h.put_call}": h for h in curr_holdings}

    prev_tot_val = sum(h.value_usd for h in prev_holdings) if prev_holdings else 1.0
    curr_tot_val = sum(h.value_usd for h in curr_holdings) if curr_holdings else 1.0

    all_keys = set(prev_map.keys()) | set(curr_map.keys())
    records: List[HoldingChangeRecord] = []

    for key in all_keys:
        p_item = prev_map.get(key)
        c_item = curr_map.get(key)

        if p_item is None and c_item is not None:
            # NEW
            w_curr = c_item.value_usd / curr_tot_val
            records.append(HoldingChangeRecord(
                institution=c_item.institution,
                cusip=c_item.cusip,
                name_of_issuer=c_item.name_of_issuer,
                change_type="NEW",
                prev_shares=0.0,
                curr_shares=c_item.shares,
                shares_diff=c_item.shares,
                shares_change_pct=100.0,
                prev_weight=0.0,
                curr_weight=w_curr,
                weight_diff=w_curr,
                prev_value_usd=0.0,
                curr_value_usd=c_item.value_usd,
                title_of_class=c_item.title_of_class,
                source_accession=c_item.accession_number
            ))
        elif p_item is not None and c_item is None:
            # NOT_IN_LATEST_REPORT (청산/매도 단정 표현 배제)
            w_prev = p_item.value_usd / prev_tot_val
            records.append(HoldingChangeRecord(
                institution=p_item.institution,
                cusip=p_item.cusip,
                name_of_issuer=p_item.name_of_issuer,
                change_type="NOT_IN_LATEST_REPORT",
                prev_shares=p_item.shares,
                curr_shares=0.0,
                shares_diff=-p_item.shares,
                shares_change_pct=-100.0,
                prev_weight=w_prev,
                curr_weight=0.0,
                weight_diff=-w_prev,
                prev_value_usd=p_item.value_usd,
                curr_value_usd=0.0,
                title_of_class=p_item.title_of_class,
                source_accession=p_item.accession_number
            ))
        else:
            # 양 분기 모두 존재: 주식 수(shares) 기준으로만 거래 분류
            w_prev = p_item.value_usd / prev_tot_val
            w_curr = c_item.value_usd / curr_tot_val
            diff_sh = c_item.shares - p_item.shares
            pct_sh = (diff_sh / p_item.shares * 100.0) if p_item.shares > 0 else 0.0

            if pct_sh > threshold_pct:
                c_type = "INCREASED"
            elif pct_sh < -threshold_pct:
                c_type = "DECREASED"
            else:
                c_type = "MAINTAINED"

            records.append(HoldingChangeRecord(
                institution=c_item.institution,
                cusip=c_item.cusip,
                name_of_issuer=c_item.name_of_issuer,
                change_type=c_type,
                prev_shares=p_item.shares,
                curr_shares=c_item.shares,
                shares_diff=diff_sh,
                shares_change_pct=round(pct_sh, 2),
                prev_weight=w_prev,
                curr_weight=w_curr,
                weight_diff=w_curr - w_prev,
                prev_value_usd=p_item.value_usd,
                curr_value_usd=c_item.value_usd,
                title_of_class=c_item.title_of_class,
                source_accession=c_item.accession_number
            ))

    # 기업 이벤트 2: CUSIP 변경 의심 검사 (동일 기관 내 NOT_IN_LATEST_REPORT와 NEW 간 종목명 유사도)
    new_records = [r for r in records if r.change_type == "NEW"]
    dropped_records = [r for r in records if r.change_type == "NOT_IN_LATEST_REPORT"]

    for d_rec in dropped_records:
        for n_rec in new_records:
            similarity = SequenceMatcher(
                None,
                d_rec.name_of_issuer.upper(),
                n_rec.name_of_issuer.upper()
            ).ratio()
            if similarity >= 0.85:
                d_rec.event_flag = "CUSIP_CHANGE_SUSPECTED"
                n_rec.event_flag = "CUSIP_CHANGE_SUSPECTED"

    return records


def apply_multi_institution_split_protection(
    all_manager_changes: List[HoldingChangeRecord]
) -> List[HoldingChangeRecord]:
    """
    기업 이벤트 1: 분할 의심 보호
    - 둘 이상의 서로 다른 기관에서 같은 CUSIP의 주식 수 변화율이 단순 정수비에 가깝게 일치하면
      SPLIT_SUSPECTED 플래그를 부여하고 증감 서술 대상에서 배제.
    """
    # cusip별 (institution, ratio) 수집
    cusip_ratios: Dict[str, List[Tuple[str, float]]] = {}
    for rec in all_manager_changes:
        if rec.prev_shares > 0 and rec.curr_shares > 0 and rec.change_type in ("INCREASED", "DECREASED"):
            ratio = rec.curr_shares / rec.prev_shares
            if is_near_integer_ratio(ratio):
                if rec.cusip not in cusip_ratios:
                    cusip_ratios[rec.cusip] = []
                cusip_ratios[rec.cusip].append((rec.institution, ratio))

    # 2개 이상 기관에서 동일 CUSIP이 분할 정수비인 경우 식별
    suspected_cusips = set()
    for cusip, inst_ratios in cusip_ratios.items():
        if len(inst_ratios) >= 2:
            # 비율들 간의 일치도 검사
            base_r = inst_ratios[0][1]
            if all(abs(r - base_r) / base_r <= 0.05 for _, r in inst_ratios):
                suspected_cusips.add(cusip)

    for rec in all_manager_changes:
        if rec.cusip in suspected_cusips and rec.prev_shares > 0 and rec.curr_shares > 0:
            rec.event_flag = "SPLIT_SUSPECTED"

    return all_manager_changes
