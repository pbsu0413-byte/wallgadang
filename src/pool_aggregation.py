"""
Phase 12: 풀 단위 집계 및 기업 이벤트 보호 강화 (src/pool_aggregation.py).
- SPLIT_SUSPECTED 보정: config/event_rules.yaml 기반 허용 오차 0.5% 이하 및 두 분기 모두 보유한 기관 80% 이상 일치 조건
- CUSIP_CHANGE_SUSPECTED: 동일 기관 내 1대1 매칭 (ETF 트러스트 배제)
- CUSIP_MIGRATION_SUSPECTED: 풀 단위 1대1 그리디 매칭
- NOT_IN_LATEST_REPORT: 순변화 점수 차감 제외 및 별도 분리
- 결정론적 정렬: net_score desc -> holders desc -> cusip asc
"""

import re
import yaml
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Tuple, Set
from difflib import SequenceMatcher
from pathlib import Path
import pandas as pd

from src.changes import HoldingChangeRecord, is_near_integer_ratio

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")

GENERIC_TRUST_NAMES = [
    "ISHARES TR", "ISHARES INC", "SPDR", "VANGUARD INDEX FDS", "PROSHARES TR",
    "INVESCO EXCHANGE TRADED FD", "GLOBAL X FDS", "FIDELITY", "SCHWAB STRATEGIC TR",
    "FIRST TRUST", "DIREXION SHARES ETF TRUST", "VANECK ETF TRUST"
]

FORBIDDEN_WORDS = [
    "매수", "매도", "추천", "사라", "팔라", "담아라", "진입하라",
    "비중확대", "비중축소", "유망", "저평가", "고평가", "기대",
    "상승여력", "목표가", "폭등", "폭락", "청산", "손절", "익절"
]


@dataclass
class StockAggregateFact:
    cusip: str
    name_of_issuer: str
    total_active_holders: int
    net_buyer_count: int  # (신규 + 증가) - 감소  (NOT_IN_LATEST_REPORT 제외)
    institutions_new: List[str]
    institutions_increased: List[str]
    institutions_decreased: List[str]
    institutions_maintained: List[str]
    institutions_not_in_report: List[str]
    total_comparable_managers: int  # 분모: 두 분기 모두 제출한 기관 수
    source_accessions: List[str]
    by_manager_type: Dict[str, Dict[str, int]]  # 유형별 증가, 감소, 미포함 건수
    event_flag: Optional[str] = None
    is_new_to_pool: bool = False  # 이전 분기 풀 전체 보유 0곳인 신규 증권 후보
    is_new_to_view: bool = False  # 현재 보기 기준 이전 분기 0곳이나 전체 풀에서는 보유 이력 있음
    other_view_prev_holders_count: int = 0
    prev_pool_shares: float = 0.0
    title_of_class: str = ""


_CORP_SUFFIX_RE = re.compile(
    r"\b(INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|LLC|LP|NEW|DEL|SHS|COM|ORD|ADS|ADR|SPONSORED|HOLDINGS|HLDGS|GROUP)\b",
    flags=re.IGNORECASE,
)


_GENERIC_WORDS_CACHE: Optional[Set[str]] = None


def _load_generic_industry_words() -> Set[str]:
    global _GENERIC_WORDS_CACHE
    if _GENERIC_WORDS_CACHE is not None:
        return _GENERIC_WORDS_CACHE
    defaults = {
        "PHARMACEUTICAL", "PHARMACEUTICALS", "HOLDINGS", "HLDGS", "GROUP", "GRP",
        "TECHNOLOGIES", "TECH", "ENERGY", "INTL", "INTERNATIONAL", "FINL", "FINANCIAL",
        "SYSTEMS", "SYS", "SOLUTIONS", "SERVICES", "SVCS", "THERAPEUTICS", "BIOSCIENCES",
        "GLOBAL", "CAPITAL", "CAP", "PARTNERS", "MANAGEMENT", "ADVISORS", "INVESTMENTS",
        "TR", "TRUST", "BANCORP", "BANK", "PROCESSING", "DISTR", "INDS", "INDUSTRIES",
    }
    cfg_path = PROJECT_ROOT / "config/site_config.yaml"
    if cfg_path.exists():
        with open(cfg_path, "r", encoding="utf-8") as f:
            words = (yaml.safe_load(f) or {}).get("validation", {}).get("generic_industry_words")
            if isinstance(words, list) and words:
                defaults = {str(w).upper().strip() for w in words if str(w).strip()}
    _GENERIC_WORDS_CACHE = defaults
    return defaults


def normalize_issuer_name(name: str) -> str:
    """법인·주식 접미어를 제거하고 공백을 정규화해 짧은 종목명 유사도 비교 오류를 줄인다."""
    cleaned = re.sub(r"[.,&/()-]", " ", name.upper())
    cleaned = _CORP_SUFFIX_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or name.upper().strip()


def normalize_core_issuer_name(name: str) -> str:
    """법인 접미어 및 업종 일반어(PHARMACEUTICAL, HOLDINGS 등)를 제거한 핵심 발행사명을 반환한다."""
    base = normalize_issuer_name(name)
    generic = _load_generic_industry_words()
    tokens = [t for t in base.split() if t not in generic]
    return " ".join(tokens) if tokens else base


def core_words_match(name1: str, name2: str) -> bool:
    """두 발행사의 첫 핵심 단어가 동일하거나 한쪽이 다른 쪽의 접두사(길이 >= 3)인지 검사한다."""
    c1 = normalize_core_issuer_name(name1).split()
    c2 = normalize_core_issuer_name(name2).split()
    if not c1 or not c2:
        return False
    w1, w2 = c1[0], c2[0]
    if w1 == w2:
        return True
    if min(len(w1), len(w2)) >= 3 and (w1.startswith(w2) or w2.startswith(w1)):
        return True
    return False


_ROMAN_SERIES_RE = re.compile(r"\b(XIII|XII|XI|IX|VIII|VII|VI|IV|III|II|I|V|X)\b")


def _extract_roman_series(name: str) -> Optional[str]:
    """SPAC·시리즈 종목명의 로마숫자(I, II, XI, XIII 등)를 추출한다."""
    tokens = re.sub(r"[.,&/()-]", " ", name.upper()).split()
    romans = [t for t in tokens if _ROMAN_SERIES_RE.fullmatch(t)]
    return romans[-1] if romans else None


def issuer_name_similarity(name1: str, name2: str) -> float:
    """핵심 단어 일치 및 로마숫자·시리즈 일치 조건을 만족할 때만 업종 일반어 제거 후 유사도를 반환한다."""
    r1 = _extract_roman_series(name1)
    r2 = _extract_roman_series(name2)
    if r1 and r2 and r1 != r2:
        return 0.0
    c1 = extract_share_class(name1)
    c2 = extract_share_class(name2)
    if c1 and c2 and c1 != c2:
        return 0.0
    if not core_words_match(name1, name2):
        return 0.0
    return SequenceMatcher(None, normalize_core_issuer_name(name1), normalize_core_issuer_name(name2)).ratio()


def _is_simple_split_ratio(r: float, tol: float = 0.02) -> bool:
    """비율이 1이 아닌 단순 정수비·분수비(분할/역분할)인지 판정한다."""
    if abs(r - 1.0) <= tol:
        return False
    simple_targets = [2.0, 3.0, 4.0, 5.0, 10.0, 20.0, 0.5, 1.0 / 3.0, 0.25, 0.2, 0.1, 0.05]
    return any(abs(r - t) / t <= tol for t in simple_targets)


def _load_migration_config() -> Dict[str, Any]:
    cfg_path = PROJECT_ROOT / "config/site_config.yaml"
    defaults = {
        "ratio_rel_tolerance": 0.05,
        "min_institutions": 3,
        "min_name_similarity": 0.80,
        "set_min_prev_holders": 3,
        "set_min_overlap_ratio": 0.80,
        "set_min_name_similarity": 0.80,
        "set_allow_adr_common": False,
    }
    if cfg_path.exists():
        with open(cfg_path, "r", encoding="utf-8") as f:
            val = (yaml.safe_load(f) or {}).get("validation", {})
        return {
            "ratio_rel_tolerance": float(val.get("migration_ratio_rel_tolerance", defaults["ratio_rel_tolerance"])),
            "min_institutions": int(val.get("migration_min_institutions", defaults["min_institutions"])),
            "min_name_similarity": float(val.get("migration_min_name_similarity", defaults["min_name_similarity"])),
            "set_min_prev_holders": int(val.get("set_replacement_min_prev_holders", defaults["set_min_prev_holders"])),
            "set_min_overlap_ratio": float(val.get("set_replacement_min_overlap_ratio", defaults["set_min_overlap_ratio"])),
            "set_min_name_similarity": float(val.get("set_replacement_min_name_similarity", defaults["set_min_name_similarity"])),
            "set_allow_adr_common": bool(val.get("set_replacement_allow_adr_common", defaults["set_allow_adr_common"])),
        }
    return defaults


def classify_security_category(title_of_class: str, issuer_name: str = "") -> str:
    """titleOfClass와 발행사명을 6개 증권 범주(보통주, 예탁증서, 우선주, 펀드·ETF 시리즈, 유닛·워런트·권리, 기타)로 정규화한다."""
    t = re.sub(r"\s+", " ", (title_of_class or "").upper()).strip()
    nm = (issuer_name or "").upper()
    if any(gt in nm for gt in list(GENERIC_TRUST_NAMES) + ["DFA", "DIMENSIONAL", "ETF", "FUND", "TRUST"]) or any(
        k in t for k in ("ETF", "FUND", "SERIES", "SER ", "S&P", "FT VEST", "DEFIANCE", "U.S. MIC", "U.S. SML")
    ):
        return "펀드·ETF 시리즈"
    if any(k in t for k in ("ADR", "ADS", "AMERICAN DEPOSIT", "SPON ADR", "SPONSORED ADS", "DEPOSIT")):
        return "예탁증서"
    if any(k in t for k in ("PFD", "PREF", "PREFERRED")):
        return "우선주"
    if any(k in t for k in ("UNIT", "WT", "WARRANT", "RIGHT", "RT")):
        return "유닛·워런트·권리"
    if any(k in t for k in ("COM", "COMMON", "SHS", "ORD", "CL A", "CL B", "CLASS A", "CLASS B", "BEN INT")):
        return "보통주"
    return "기타"


def _is_distinct_security_class(t1: str, t2: str, nm1: str = "", nm2: str = "") -> bool:
    """두 증권의 범주(또는 펀드·ETF 시리즈의 titleOfClass)가 다른지 판정한다."""
    cat1 = classify_security_category(t1, nm1)
    cat2 = classify_security_category(t2, nm2)
    if cat1 != cat2:
        return True
    if cat1 == "펀드·ETF 시리즈":
        return re.sub(r"\s+", " ", (t1 or "").upper()).strip() != re.sub(r"\s+", " ", (t2 or "").upper()).strip()
    return False


def extract_share_class(name: str) -> str:
    name_upper = name.upper()
    match = re.search(r"\bCL\s+([A-Z])\b", name_upper)
    if match:
        return match.group(1)
    match_class = re.search(r"\bCLASS\s+([A-Z])\b", name_upper)
    if match_class:
        return match_class.group(1)
    return ""


def load_event_rules() -> Dict[str, Any]:
    rules_path = PROJECT_ROOT / "config/event_rules.yaml"
    if rules_path.exists():
        with open(rules_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    return {
        "split_suspected_rule": {"ratio_tolerance": 0.005, "min_holding_institutions_ratio": 0.80, "min_institutions_count": 2},
        "event_unverified_rule": {"ratio_tolerance": 0.001, "exact_holder_count": 1}
    }


def apply_pool_wide_event_protection(
    all_manager_changes: List[HoldingChangeRecord],
    allow_adr_common: Optional[bool] = None,
) -> Tuple[List[HoldingChangeRecord], Dict[str, Any]]:
    """
    풀 단위 기업 이벤트 보호 (Phase 12 강화 규정):
    1. SPLIT_SUSPECTED:
       - ratio_tolerance: config 기반 0.5% (0.005) 이하
       - min_holding_institutions_ratio: 두 분기 모두 보유한 기관의 80% 이상이 동일 정수비로 변동
       - min_institutions_count: 최소 2개 기관 이상
    2. EVENT_UNVERIFIED: 풀 전체에서 단 1개 기관만 보유 중이면서 정수비 변동 (허용오차 0.1%)
    3. CUSIP_CHANGE_SUSPECTED: 동일 기관 내 사명 유사(≥85%), 클래스 일치, 주식수 ±2% 이내 1대1 매칭 (ETF 트러스트 배제)
    4. CUSIP_MIGRATION_SUSPECTED: 2개 이상 기관에서 동일한 (삭제 CUSIP, 신규 CUSIP) 주식수 매칭 시 1:1 그리디 매칭
    """
    rules = load_event_rules()
    split_cfg = rules.get("split_suspected_rule", {})
    split_tol = split_cfg.get("ratio_tolerance", 0.005)
    split_min_ratio = split_cfg.get("min_holding_institutions_ratio", 0.80)
    split_min_cnt = split_cfg.get("min_institutions_count", 2)

    unverified_cfg = rules.get("event_unverified_rule", {})
    unverified_tol = unverified_cfg.get("ratio_tolerance", 0.001)

    cusip_all_holders: Dict[str, Set[str]] = {}
    cusip_both_quarter_holders: Dict[str, List[Tuple[str, float]]] = {}
    cusip_integer_ratios: Dict[str, List[Tuple[str, float]]] = {}

    for rec in all_manager_changes:
        if rec.curr_shares > 0:
            cusip_all_holders.setdefault(rec.cusip, set()).add(rec.institution)

        if rec.prev_shares > 0 and rec.curr_shares > 0:
            ratio = rec.curr_shares / rec.prev_shares
            cusip_both_quarter_holders.setdefault(rec.cusip, []).append((rec.institution, ratio))
            if is_near_integer_ratio(ratio, tolerance=split_tol):
                cusip_integer_ratios.setdefault(rec.cusip, []).append((rec.institution, ratio))

    split_suspected_cusips: Set[str] = set()
    event_unverified_cusips: Set[str] = set()

    for cusip, int_ratios in cusip_integer_ratios.items():
        both_holders = cusip_both_quarter_holders.get(cusip, [])
        both_count = len(both_holders)
        int_count = len(int_ratios)

        if int_count >= split_min_cnt and both_count > 0:
            # 1) 동일 정수비인지 확인 (첫 번째 비율 기준 split_tol 이내)
            base_r = int_ratios[0][1]
            all_same_int = all(abs(r - base_r) / base_r <= split_tol for _, r in int_ratios)
            # 2) 두 분기 모두 보유한 기관의 split_min_ratio(80%) 이상인지 확인
            holder_coverage = int_count / both_count
            if all_same_int and holder_coverage >= split_min_ratio:
                split_suspected_cusips.add(cusip)
        elif int_count == 1:
            total_holders = len(cusip_all_holders.get(cusip, set()))
            inst, r = int_ratios[0]
            if total_holders == 1 and is_near_integer_ratio(r, tolerance=unverified_tol):
                event_unverified_cusips.add(cusip)

    by_inst: Dict[str, List[HoldingChangeRecord]] = {}
    for rec in all_manager_changes:
        by_inst.setdefault(rec.institution, []).append(rec)

    # 2. CUSIP_MIGRATION_SUSPECTED & SPLIT_WITH_CUSIP_CHANGE (최소 기관 수 + 사명 유사도 + 증권 종류 일치 + 비율 일정성 보조 조건)
    import statistics

    mig_cfg = _load_migration_config()
    mig_ratio_tol = mig_cfg["ratio_rel_tolerance"]
    mig_min_insts = mig_cfg["min_institutions"]
    mig_min_sim = mig_cfg["min_name_similarity"]

    candidate_pairs: Dict[Tuple[str, str], List[Tuple[str, float]]] = {}
    for inst, recs in by_inst.items():
        drop_recs = [r for r in recs if r.change_type == "NOT_IN_LATEST_REPORT"]
        new_recs = [r for r in recs if r.change_type == "NEW"]
        for d in drop_recs:
            d_norm = normalize_issuer_name(d.name_of_issuer)
            is_generic_trust = any(gt in d.name_of_issuer.upper() for gt in list(GENERIC_TRUST_NAMES) + ["DFA", "DIMENSIONAL", "FUND", "ETF"])
            for n in new_recs:
                if _is_distinct_security_class(d.title_of_class, n.title_of_class):
                    continue
                if is_generic_trust and d.title_of_class != n.title_of_class:
                    continue
                sim = issuer_name_similarity(d.name_of_issuer, n.name_of_issuer)
                if sim < mig_min_sim:
                    continue
                if d.prev_shares > 0 and n.curr_shares > 0:
                    ratio = n.curr_shares / d.prev_shares
                    candidate_pairs.setdefault((d.cusip, n.cusip), []).append((inst, ratio))

    multi_inst_pairs = []
    for pair, inst_ratios in candidate_pairs.items():
        if len(inst_ratios) < mig_min_insts:
            continue
        ratios = [r for _, r in inst_ratios]
        med_r = statistics.median(ratios)
        if med_r <= 0:
            continue
        # 보조 조건: 기관별 (신 주식 수 / 구 주식 수) 비율이 중앙값 대비 허용 오차 이내로 일정
        if all(abs(r - med_r) / med_r <= mig_ratio_tol for r in ratios):
            multi_inst_pairs.append((pair, inst_ratios, med_r))

    multi_inst_pairs.sort(key=lambda x: len(x[1]), reverse=True)

    cusip_migration_cusips: Set[str] = set()
    split_cusip_change_cusips: Set[str] = set()
    used_drops: Set[str] = set()
    used_news: Set[str] = set()
    valid_migration_pairs: List[Tuple[str, str]] = []
    valid_split_cusip_pairs: List[Tuple[str, str, float]] = []

    for (old_c, new_c), inst_ratios, med_r in multi_inst_pairs:
        already_used = cusip_migration_cusips | split_cusip_change_cusips
        if old_c == new_c or old_c in used_drops or new_c in used_news or old_c in already_used or new_c in already_used:
            continue
        if old_c in split_suspected_cusips or new_c in split_suspected_cusips or old_c in event_unverified_cusips or new_c in event_unverified_cusips:
            continue
        used_drops.add(old_c)
        used_news.add(new_c)
        if _is_simple_split_ratio(med_r):
            valid_split_cusip_pairs.append((old_c, new_c, med_r))
            split_cusip_change_cusips.add(old_c)
            split_cusip_change_cusips.add(new_c)
        else:
            valid_migration_pairs.append((old_c, new_c))
            cusip_migration_cusips.add(old_c)
            cusip_migration_cusips.add(new_c)

    # 3. CUSIP_CHANGE_SUSPECTED (기관 내 접미어 정규화 유사 사명 1:1 매칭, 풀 단위 고유 CUSIP 1:1 보장 및 ETF 시리즈 배제)
    cusip_change_pairs: List[Tuple[str, str, str, str]] = []
    cusip_change_cusips: Set[str] = set()
    protected_already = split_suspected_cusips | event_unverified_cusips | cusip_migration_cusips | split_cusip_change_cusips

    for inst, recs in by_inst.items():
        drop_recs = [r for r in recs if r.change_type == "NOT_IN_LATEST_REPORT"]
        new_recs = [r for r in recs if r.change_type == "NEW"]

        for d in drop_recs:
            if d.cusip in protected_already or d.cusip in cusip_change_cusips:
                continue
            d_cat = classify_security_category(d.title_of_class, d.name_of_issuer)
            if d_cat == "펀드·ETF 시리즈":
                continue
            best_match = None
            best_sim = 0.0
            d_norm = normalize_issuer_name(d.name_of_issuer)

            for n in new_recs:
                if n.cusip in protected_already or n.cusip in cusip_change_cusips or n.cusip == d.cusip:
                    continue
                n_cat = classify_security_category(n.title_of_class, n.name_of_issuer)
                if n_cat == "펀드·ETF 시리즈":
                    continue
                if _is_distinct_security_class(d.title_of_class, n.title_of_class, d.name_of_issuer, n.name_of_issuer):
                    continue

                sim = issuer_name_similarity(d.name_of_issuer, n.name_of_issuer)
                if sim >= 0.85:
                    d_cl = extract_share_class(d.name_of_issuer)
                    n_cl = extract_share_class(n.name_of_issuer)
                    if d_cl and n_cl and d_cl != n_cl:
                        continue
                    sh_diff_pct = abs(d.prev_shares - n.curr_shares) / max(d.prev_shares, 1.0)
                    if sh_diff_pct <= 0.02 and sim > best_sim:
                        best_sim = sim
                        best_match = n

            if best_match:
                cusip_change_pairs.append((inst, d.cusip, best_match.cusip, f"{d.name_of_issuer} -> {best_match.name_of_issuer}"))
                cusip_change_cusips.add(d.cusip)
                cusip_change_cusips.add(best_match.cusip)

    # 4. 기관 집합 기반 교체 규칙 (CUSIP_SET_REPLACED):
    # 구 CUSIP 이전 분기 보유 기관 >= 3, 그중 >= 80%가 이번 분기 구 CUSIP 0주 + 신 CUSIP 신규, 이름 유사도 >= 0.80, 같은 범주(펀드·ETF 제외)
    set_min_prev = mig_cfg["set_min_prev_holders"]
    set_min_ratio = mig_cfg["set_min_overlap_ratio"]
    set_min_sim = mig_cfg["set_min_name_similarity"]
    use_adr_common = mig_cfg["set_allow_adr_common"] if allow_adr_common is None else allow_adr_common

    prev_holders_by_cusip: Dict[str, Set[str]] = {}
    dropped_insts_by_cusip: Dict[str, Set[str]] = {}
    new_insts_by_cusip: Dict[str, Set[str]] = {}
    rep_rec_by_cusip: Dict[str, HoldingChangeRecord] = {}
    for rec in all_manager_changes:
        rep_rec_by_cusip.setdefault(rec.cusip, rec)
        if rec.change_type in ("NOT_IN_LATEST_REPORT", "INCREASED", "DECREASED", "MAINTAINED"):
            prev_holders_by_cusip.setdefault(rec.cusip, set()).add(rec.institution)
        if rec.change_type == "NOT_IN_LATEST_REPORT":
            dropped_insts_by_cusip.setdefault(rec.cusip, set()).add(rec.institution)
        elif rec.change_type == "NEW":
            new_insts_by_cusip.setdefault(rec.cusip, set()).add(rec.institution)

    set_replaced_pairs: List[Tuple[str, str, int, int, float]] = []
    set_replaced_adr_pairs: List[Tuple[str, str, int, int, float, str, str]] = []
    set_replaced_cusips: Set[str] = set()
    set_replaced_adr_cusips: Set[str] = set()
    # CUSIP_CHANGE_SUSPECTED(정밀도 13.9%)는 감사 전용으로 격하해 보호·제외에 반영하지 않음
    all_protected = set(protected_already)

    for old_c, prev_set in prev_holders_by_cusip.items():
        if old_c in all_protected or len(prev_set) < set_min_prev:
            continue
        drop_set = dropped_insts_by_cusip.get(old_c, set())
        if len(drop_set) / len(prev_set) < set_min_ratio:
            continue
        old_rec = rep_rec_by_cusip[old_c]
        old_cat = classify_security_category(old_rec.title_of_class, old_rec.name_of_issuer)
        if old_cat == "펀드·ETF 시리즈":
            continue

        best_new_c = None
        best_overlap = 0
        best_sim = 0.0
        best_new_cat = old_cat
        for new_c, new_set in new_insts_by_cusip.items():
            if new_c == old_c or new_c in all_protected or new_c in set_replaced_cusips:
                continue
            overlap = drop_set & new_set
            if len(overlap) < set_min_prev or (len(overlap) / len(prev_set)) < set_min_ratio:
                continue
            new_rec = rep_rec_by_cusip[new_c]
            new_cat = classify_security_category(new_rec.title_of_class, new_rec.name_of_issuer)
            if new_cat != old_cat:
                if not (use_adr_common and {old_cat, new_cat} == {"보통주", "예탁증서"}):
                    continue
            sim = issuer_name_similarity(old_rec.name_of_issuer, new_rec.name_of_issuer)
            if sim >= set_min_sim and (len(overlap) > best_overlap or (len(overlap) == best_overlap and sim > best_sim)):
                best_new_c = new_c
                best_overlap = len(overlap)
                best_sim = sim
                best_new_cat = new_cat

        if best_new_c:
            set_replaced_pairs.append((old_c, best_new_c, len(prev_set), best_overlap, round(best_sim, 3)))
            if best_new_cat != old_cat:
                set_replaced_adr_pairs.append((old_c, best_new_c, len(prev_set), best_overlap, round(best_sim, 3), old_cat, best_new_cat))
                set_replaced_adr_cusips.add(old_c)
                set_replaced_adr_cusips.add(best_new_c)
            else:
                set_replaced_cusips.add(old_c)
                set_replaced_cusips.add(best_new_c)
            all_protected.add(old_c)
            all_protected.add(best_new_c)

    # 이벤트 플래그 태깅 (상호 배타적 우선순위; CUSIP_CHANGE_SUSPECTED는 감사 전용으로 격하)
    protected_changes: List[HoldingChangeRecord] = []
    for rec in all_manager_changes:
        flag = None
        reason = None

        if rec.cusip in split_suspected_cusips:
            flag = "SPLIT_SUSPECTED"
            reason = "Pool-wide stock split suspected (exact integer ratio with high consensus)"
        elif rec.cusip in event_unverified_cusips:
            flag = "EVENT_UNVERIFIED"
            reason = "Single institution exact integer change without peer verification"
        elif rec.cusip in split_cusip_change_cusips:
            flag = "SPLIT_WITH_CUSIP_CHANGE"
            reason = "Pool-wide constant non-unit split ratio with CUSIP change candidate"
        elif rec.cusip in cusip_migration_cusips:
            flag = "CUSIP_MIGRATION_SUSPECTED"
            reason = "Pool-wide 1:1 CUSIP migration pattern with constant share ratio across institutions"
        elif rec.cusip in set_replaced_adr_cusips:
            flag = "SECURITY_CLASS_CHANGE_SUSPECTED"
            reason = "증권 종류 변경 의심 (예탁증서→보통주 전환 가능, 원인 미단정)"
        elif rec.cusip in set_replaced_cusips:
            flag = "CUSIP_SET_REPLACED"
            reason = "Pool-wide institution-set replacement (>=80% prior holders exited old CUSIP and entered new CUSIP)"

        rec.event_flag = flag
        rec.reason = reason
        protected_changes.append(rec)

    stats = {
        "split_suspected_count": len(split_suspected_cusips),
        "event_unverified_count": len(event_unverified_cusips),
        "split_with_cusip_change_count": len(split_cusip_change_cusips),
        "split_with_cusip_change_pairs_count": len(valid_split_cusip_pairs),
        "cusip_change_count": len(cusip_change_cusips),
        "cusip_change_pairs_count": len(cusip_change_pairs),
        "cusip_migration_count": len(cusip_migration_cusips),
        "cusip_migration_pairs_count": len(valid_migration_pairs),
        "set_replaced_count": len(set_replaced_cusips),
        "set_replaced_pairs_count": len(set_replaced_pairs),
        "split_suspected_cusips": list(split_suspected_cusips),
        "event_unverified_cusips": list(event_unverified_cusips),
        "cusip_change_pairs": cusip_change_pairs,
        "cusip_migration_pairs": valid_migration_pairs,
        "split_with_cusip_change_pairs": valid_split_cusip_pairs,
        "set_replaced_pairs": set_replaced_pairs,
        "set_replaced_adr_pairs": set_replaced_adr_pairs,
    }

    return protected_changes, stats


def aggregate_pool_changes(
    all_manager_changes: List[HoldingChangeRecord],
    total_comparable_managers: int,
    manager_types: Optional[Dict[str, str]] = None,
    manager_type_map: Optional[Dict[str, str]] = None,
    full_pool_prev_holders: Optional[Dict[str, int]] = None,
    prev_snapshot_holdings: Optional[Dict[str, List[Any]]] = None,
    full_pool_prev_shares: Optional[Dict[str, float]] = None,
) -> List[StockAggregateFact]:
    manager_types = manager_types or manager_type_map or {}
    cusip_groups: Dict[str, List[HoldingChangeRecord]] = {}
    for rec in all_manager_changes:
        cusip_groups.setdefault(rec.cusip, []).append(rec)

    direct_prev_shares_map: Dict[str, float] = {}
    direct_prev_holders_map: Dict[str, Set[str]] = {}
    if prev_snapshot_holdings is not None:
        for inst_nm, hs in prev_snapshot_holdings.items():
            for h in hs:
                if not getattr(h, "put_call", "") and float(getattr(h, "shares", 0.0)) > 0:
                    direct_prev_shares_map[h.cusip] = direct_prev_shares_map.get(h.cusip, 0.0) + float(h.shares)
                    direct_prev_holders_map.setdefault(h.cusip, set()).add(inst_nm)

    stock_facts: List[StockAggregateFact] = []

    for cusip, recs in cusip_groups.items():
        name = recs[0].name_of_issuer
        for r in recs:
            if len(r.name_of_issuer) > len(name):
                name = r.name_of_issuer

        new_insts = sorted(list(set(r.institution for r in recs if r.change_type == "NEW")))
        inc_insts = sorted(list(set(r.institution for r in recs if r.change_type == "INCREASED")))
        dec_insts = sorted(list(set(r.institution for r in recs if r.change_type == "DECREASED")))
        mnt_insts = sorted(list(set(r.institution for r in recs if r.change_type == "MAINTAINED")))
        not_in_rep_insts = sorted(list(set(r.institution for r in recs if r.change_type == "NOT_IN_LATEST_REPORT")))

        net_score = (len(new_insts) + len(inc_insts)) - len(dec_insts)
        total_active = len(new_insts) + len(inc_insts) + len(mnt_insts)

        by_m_type: Dict[str, Dict[str, int]] = {
            "액티브": {"increased": 0, "decreased": 0, "not_in_report": 0},
            "멀티전략·퀀트": {"increased": 0, "decreased": 0, "not_in_report": 0},
            "기타": {"increased": 0, "decreased": 0, "not_in_report": 0}
        }
        for r in recs:
            m_t = manager_types.get(r.institution, "기타")
            if m_t not in by_m_type:
                by_m_type[m_t] = {"increased": 0, "decreased": 0, "not_in_report": 0}
            if r.change_type in ("NEW", "INCREASED"):
                by_m_type[m_t]["increased"] += 1
            elif r.change_type == "DECREASED":
                by_m_type[m_t]["decreased"] += 1
            elif r.change_type == "NOT_IN_LATEST_REPORT":
                by_m_type[m_t]["not_in_report"] += 1

        source_accs = sorted(list(set(r.source_accession for r in recs if getattr(r, "source_accession", None))))

        event_flag = None
        for r in recs:
            if r.event_flag:
                event_flag = r.event_flag
                break

        if prev_snapshot_holdings is not None:
            view_prev_holders = len(direct_prev_holders_map.get(cusip, set()))
            view_prev_shares = direct_prev_shares_map.get(cusip, 0.0)
        else:
            view_prev_holders = len([r for r in recs if r.prev_shares > 0])
            view_prev_shares = sum(float(r.prev_shares) for r in recs if r.prev_shares > 0)

        full_prev_h = full_pool_prev_holders.get(cusip, view_prev_holders) if full_pool_prev_holders is not None else view_prev_holders
        full_prev_s = full_pool_prev_shares.get(cusip, view_prev_shares) if full_pool_prev_shares is not None else view_prev_shares

        is_new_to_pool = (full_prev_h == 0 and full_prev_s == 0.0 and view_prev_holders == 0 and view_prev_shares == 0.0 and len(new_insts) > 0)
        is_new_to_view = (view_prev_holders == 0 and view_prev_shares == 0.0 and len(new_insts) > 0 and (full_prev_h > 0 or full_prev_s > 0.0))

        fact = StockAggregateFact(
            cusip=cusip,
            name_of_issuer=name,
            total_active_holders=total_active,
            net_buyer_count=net_score,
            institutions_new=new_insts,
            institutions_increased=inc_insts,
            institutions_decreased=dec_insts,
            institutions_maintained=mnt_insts,
            institutions_not_in_report=not_in_rep_insts,
            total_comparable_managers=total_comparable_managers,
            source_accessions=source_accs,
            by_manager_type=by_m_type,
            event_flag=event_flag,
            is_new_to_pool=is_new_to_pool,
            is_new_to_view=is_new_to_view,
            other_view_prev_holders_count=full_prev_h if is_new_to_view else 0,
            prev_pool_shares=full_prev_s,
            title_of_class=getattr(recs[0], "title_of_class", "") if recs else "",
        )
        stock_facts.append(fact)

    return stock_facts


def build_top_k_summary_json(
    stock_facts: Any,
    total_comparable_managers: Optional[int] = None,
    unsubmitted_managers: Optional[List[str]] = None,
    top_k: int = 15,
    title_suffix: str = "",
    k: Optional[int] = None,
    comparable_managers_count: Optional[int] = None,
    protection_stats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    top_k = k or top_k
    total_comparable_managers = comparable_managers_count or total_comparable_managers or 20
    unsubmitted_managers = unsubmitted_managers or []

    # stock_facts가 list이든 dict이든 처리
    if isinstance(stock_facts, dict):
        facts_list = list(stock_facts.values())
    else:
        facts_list = list(stock_facts)

    # 금지어 검사 및 NEW_TO_POOL 불변식 검사 (이전 분기 풀 전체 주식 수 합 == 0)
    for f in facts_list:
        for bad in FORBIDDEN_WORDS:
            if bad in f.name_of_issuer:
                raise ValueError(f"금지된 단정/권유 단어 포함: {bad}")
        if f.is_new_to_pool and getattr(f, "prev_pool_shares", 0.0) > 0:
            raise ValueError(f"NEW_TO_POOL 불변식 위반: {f.cusip} ({f.name_of_issuer}) prev_pool_shares={f.prev_pool_shares}")

    candidates = [f for f in facts_list if not f.event_flag]
    flagged_stocks = [f for f in facts_list if f.event_flag]

    existing_candidates = [f for f in candidates if not f.is_new_to_pool and not getattr(f, "is_new_to_view", False)]
    new_to_pool_candidates = [f for f in candidates if f.is_new_to_pool]
    new_to_view_candidates = [f for f in candidates if getattr(f, "is_new_to_view", False)]

    existing_candidates.sort(key=lambda x: (-x.net_buyer_count, -x.total_active_holders, x.cusip))
    new_to_pool_candidates.sort(key=lambda x: (-x.total_active_holders, -x.net_buyer_count, x.cusip))
    new_to_view_candidates.sort(key=lambda x: (-x.total_active_holders, -x.net_buyer_count, x.cusip))

    top_items = existing_candidates[:top_k]
    ntp_top_items = new_to_pool_candidates[:top_k]
    ntv_top_items = new_to_view_candidates[:top_k]

    def _count_ties_outside(sorted_list: List[Any], selected: List[Any], key_fn) -> Tuple[int, List[str]]:
        if len(selected) < top_k or len(sorted_list) <= top_k:
            return 0, []
        kth_key = key_fn(selected[-1])
        tied = [c.cusip for c in sorted_list[top_k:] if key_fn(c) == kth_key]
        return len(tied), tied

    tied_outside_cut_count, tied_outside_cut_cusips = _count_ties_outside(
        existing_candidates, top_items, lambda x: (x.net_buyer_count, x.total_active_holders)
    )
    ntp_tied_count, ntp_tied_cusips = _count_ties_outside(
        new_to_pool_candidates, ntp_top_items, lambda x: (x.total_active_holders, x.net_buyer_count)
    )
    ntv_tied_count, ntv_tied_cusips = _count_ties_outside(
        new_to_view_candidates, ntv_top_items, lambda x: (x.total_active_holders, x.net_buyer_count)
    )

    def _assign_tie_ranks(items: List[Dict[str, Any]], all_sorted: List[Any], score_key: str, fact_attr: str) -> List[Dict[str, Any]]:
        shown_counts: Dict[Any, int] = {}
        for it in items:
            shown_counts[it[score_key]] = shown_counts.get(it[score_key], 0) + 1
        total_counts: Dict[Any, int] = {}
        for f in all_sorted:
            v = getattr(f, fact_attr)
            total_counts[v] = total_counts.get(v, 0) + 1
        rank = 1
        i = 0
        while i < len(items):
            val = items[i][score_key]
            shown_cnt = shown_counts[val]
            tot_cnt = total_counts.get(val, shown_cnt)
            if tot_cnt > shown_cnt:
                label = (
                    f"순변화 {val:+d} (공동 {rank}위, 총 {tot_cnt}개 중 {shown_cnt}개 표시: 보유 기관 수·CUSIP 순)"
                    if score_key == "net_change_score"
                    else f"공동 {rank}위 (총 {tot_cnt}개 중 {shown_cnt}개 표시: 보유 기관 수·CUSIP 순)"
                )
            elif shown_cnt > 1:
                label = (
                    f"순변화 {val:+d} (공동 {rank}위, 총 {tot_cnt}개 중 {shown_cnt}개 표시)"
                    if score_key == "net_change_score"
                    else f"공동 {rank}위 (총 {tot_cnt}개 중 {shown_cnt}개 표시)"
                )
            else:
                label = f"{rank}위"
            for j in range(i, i + shown_cnt):
                items[j]["rank"] = rank
                items[j]["tied_count"] = tot_cnt
                items[j]["shown_tied_count"] = shown_cnt
                items[j]["rank_label"] = label
            rank += shown_cnt
            i += shown_cnt
        return items

    def _to_summary_dict(item: Any) -> Dict[str, Any]:
        inc_total = len(item.institutions_new) + len(item.institutions_increased)
        dec_total = len(item.institutions_decreased)
        drop_total = len(item.institutions_not_in_report)
        is_ntv = bool(getattr(item, "is_new_to_view", False))
        other_prev = int(getattr(item, "other_view_prev_holders_count", 0))

        flow_desc = (
            f"{total_comparable_managers}곳 중 증가 {inc_total}곳 "
            f"(신규 {len(item.institutions_new)}, 증가 {len(item.institutions_increased)}), "
            f"감소 {dec_total}곳, 이번 보고서 미포함 {drop_total}곳"
        )
        if item.is_new_to_pool:
            flow_desc += " [NEW_TO_POOL: 이전 분기 풀 보유 0곳 · 원인 미확인]"
        elif is_ntv:
            flow_desc += f" [NEW_TO_VIEW: 이 보기 이전 분기 0곳 · 전체 풀 이전 분기 보유 {other_prev}곳]"

        return {
            "cusip": item.cusip,
            "name_of_issuer": item.name_of_issuer,
            "title_of_class": getattr(item, "title_of_class", ""),
            "net_flow_description": flow_desc,
            "net_change_score": item.net_buyer_count,
            "current_holders_count": f"{total_comparable_managers}곳 중 {item.total_active_holders}곳 보유",
            "total_active_holders": item.total_active_holders,
            "is_new_to_pool": item.is_new_to_pool,
            "is_new_to_view": is_ntv,
            "other_view_prev_holders_count": other_prev,
            "by_manager_type": item.by_manager_type,
            "institutions_new": item.institutions_new,
            "institutions_increased": item.institutions_increased,
            "institutions_decreased": item.institutions_decreased,
            "institutions_not_in_report": item.institutions_not_in_report,
            "source_accessions": item.source_accessions
        }

    summary_items = _assign_tie_ranks([_to_summary_dict(item) for item in top_items], existing_candidates, "net_change_score", "net_buyer_count")
    ntp_summary_items = _assign_tie_ranks([_to_summary_dict(item) for item in ntp_top_items], new_to_pool_candidates, "total_active_holders", "total_active_holders")
    ntv_summary_items = _assign_tie_ranks([_to_summary_dict(item) for item in ntv_top_items], new_to_view_candidates, "total_active_holders", "total_active_holders")

    pair_meta_by_cusip: Dict[str, Dict[str, Any]] = {}
    if protection_stats:
        for old_c, new_c, prev_cnt, ov_cnt, _ in protection_stats.get("set_replaced_pairs", []):
            meta = {
                "old_cusip": old_c,
                "new_cusip": new_c,
                "prev_holders_count": prev_cnt,
                "overlap_institutions": ov_cnt,
                "display_label": "식별자 집합 교체 의심 (원인 미단정)",
            }
            pair_meta_by_cusip[old_c] = meta
            pair_meta_by_cusip[new_c] = meta
        for old_c, new_c, prev_cnt, ov_cnt, _, old_cat, new_cat in protection_stats.get("set_replaced_adr_pairs", []):
            meta = {
                "old_cusip": old_c,
                "new_cusip": new_c,
                "old_security_category": old_cat,
                "new_security_category": new_cat,
                "prev_holders_count": prev_cnt,
                "overlap_institutions": ov_cnt,
                "display_label": "증권 종류 변경 의심 (예탁증서→보통주 전환 가능, 원인 미단정)",
            }
            pair_meta_by_cusip[old_c] = meta
            pair_meta_by_cusip[new_c] = meta

    cusip_suspect_flags = {"CUSIP_SET_REPLACED", "SECURITY_CLASS_CHANGE_SUSPECTED"}
    suspect_items = [
        {
            "cusip": f.cusip,
            "name_of_issuer": f.name_of_issuer,
            "title_of_class": getattr(f, "title_of_class", ""),
            "event_flag": f.event_flag,
            "total_active_holders": f.total_active_holders,
            "institutions_new": f.institutions_new,
            "institutions_not_in_report": f.institutions_not_in_report,
            **pair_meta_by_cusip.get(f.cusip, {}),
        }
        for f in sorted(
            [x for x in flagged_stocks if x.event_flag in cusip_suspect_flags],
            key=lambda x: (-max(x.total_active_holders, len(x.institutions_not_in_report)), x.cusip),
        )
    ]

    flag_breakdown = {}
    for f in flagged_stocks:
        flag_breakdown[f.event_flag] = flag_breakdown.get(f.event_flag, 0) + 1

    title = f"13F 분기 공시 변화 상위 흐름 요약 {title_suffix}".strip()
    return {
        "title": title,
        "selection_rule": f"기존 보유 종목(NEW_TO_POOL·NEW_TO_VIEW 제외) 중 순변화((신규+증가) - 감소) 내림차순 -> 보유 기관 수 내림차순 -> CUSIP 오름차순 기준 상위 {top_k}개 항목 선정 (NOT_IN_LATEST_REPORT는 순변화에서 차감하지 않고 별도 집계)",
        "new_to_pool_selection_rule": f"이번 분기 13F 풀에 처음 나타난 CUSIP(NEW_TO_POOL) 중 풀 보유 기관 수 내림차순 -> 순변화 내림차순 -> CUSIP 오름차순 기준 상위 {top_k}개 별도 선정",
        "new_to_pool_reason_note": "원인 미확인 — 신규 상장·분사·지주회사 재편·식별자 변경 등으로 처음 나타날 수 있으며 매수 결정과 무관할 수 있습니다.",
        "comparable_managers_denominator": total_comparable_managers,
        "unsubmitted_managers": unsubmitted_managers,
        "total_universe_stocks_evaluated": len(facts_list),
        "excluded_flagged_stocks_count": len(flagged_stocks),
        "flagged_exclusion_reasons": flag_breakdown,
        "tied_stocks_outside_cut_count": tied_outside_cut_count,
        "tied_stocks_outside_cut_cusips": tied_outside_cut_cusips,
        "top_items": summary_items,
        "new_to_pool_tied_outside_cut_count": ntp_tied_count,
        "new_to_pool_tied_outside_cut_cusips": ntp_tied_cusips,
        "new_to_pool_items": ntp_summary_items,
        "new_to_view_tied_outside_cut_count": ntv_tied_count,
        "new_to_view_tied_outside_cut_cusips": ntv_tied_cusips,
        "new_to_view_items": ntv_summary_items,
        "cusip_change_suspect_items": suspect_items,
        "limitations_and_disclaimers": [
            f"본 요약의 비교 대상 기관 수는 총 {total_comparable_managers}곳입니다.",
            "13F 공시는 분기 종료 후 최대 45일의 시차가 있어 현재 보유 상황과 다를 수 있습니다.",
            "주식 수 변동에는 단순 매매 외에도 포트폴리오 리밸런싱, 유상증자, 전환권 행사 등이 포함될 수 있습니다.",
            "보유 종료, 보고 기준 미달, 식별자 변경 등 여러 이유로 이번 보고서에 없을 수 있습니다."
        ]
    }


def annotate_similar_prev_cusips(
    items: List[Dict[str, Any]],
    prev_snapshot_holdings: Dict[str, List[Any]],
    curr_snapshot_holdings: Dict[str, List[Any]],
    min_similarity: float = 0.70,
    min_institutions: int = 2,
) -> List[Dict[str, Any]]:
    """
    NEW_TO_POOL·NEW_TO_VIEW 항목에 대해, 이번 분기 새로 보유한 기관 중
    이전 분기에 이름이 비슷한 다른 CUSIP을 보유한 기관 수 k와 주석(soft flag)을 추가한다.
    (목록 제외·순위 변경 없음, 서로 다른 ETF/펀드 시리즈는 주석 대상에서 제외)
    """
    for it in items:
        new_c = it["cusip"]
        new_name_norm = normalize_issuer_name(it.get("name_of_issuer", ""))
        new_insts = list(it.get("institutions_new") or [])

        # curr에서 new_c의 대표 titleOfClass
        new_cls = ""
        for inst_nm in new_insts:
            for h in curr_snapshot_holdings.get(inst_nm, []):
                if h.cusip == new_c and not getattr(h, "put_call", ""):
                    new_cls = getattr(h, "title_of_class", "")
                    break
            if new_cls:
                break

        new_cat = classify_security_category(new_cls, it.get("name_of_issuer", ""))
        candidate_prev: Dict[str, List[Dict[str, Any]]] = {}

        prev_holders_by_cusip: Dict[str, int] = {}
        for _, hs in prev_snapshot_holdings.items():
            seen_prev_c = set()
            for h in hs:
                if not getattr(h, "put_call", "") and float(h.shares) > 0 and h.cusip not in seen_prev_c:
                    prev_holders_by_cusip[h.cusip] = prev_holders_by_cusip.get(h.cusip, 0) + 1
                    seen_prev_c.add(h.cusip)

        for inst_nm in new_insts:
            curr_new_sh = sum(
                float(h.shares) for h in curr_snapshot_holdings.get(inst_nm, [])
                if h.cusip == new_c and not getattr(h, "put_call", "")
            )
            matched_in_inst: Dict[str, Tuple[str, str, str, str, float, float]] = {}
            for h in prev_snapshot_holdings.get(inst_nm, []):
                if getattr(h, "put_call", "") or h.cusip == new_c or float(h.shares) <= 0:
                    continue
                old_cls = getattr(h, "title_of_class", "")
                old_nm = getattr(h, "name_of_issuer", "")
                old_cat = classify_security_category(old_cls, old_nm)
                # 펀드·ETF 시리즈 구분만 배제하고, 그 외 범주 차이는 배제 대신 표시 정보로 기록
                if new_cat == "펀드·ETF 시리즈" or old_cat == "펀드·ETF 시리즈":
                    if old_cat != new_cat or re.sub(r"\s+", " ", old_cls.upper()).strip() != re.sub(r"\s+", " ", new_cls.upper()).strip():
                        continue
                sim = issuer_name_similarity(old_nm, it.get("name_of_issuer", ""))
                if sim >= min_similarity:
                    prev_rec = matched_in_inst.get(h.cusip)
                    if prev_rec is None or sim > prev_rec[5]:
                        matched_in_inst[h.cusip] = (h.cusip, old_nm, old_cls, old_cat, float(h.shares), sim)

            for old_c, old_nm, old_cls, old_cat, old_sh, sim in matched_in_inst.values():
                candidate_prev.setdefault(old_c, []).append({
                    "institution": inst_nm,
                    "old_cusip": old_c,
                    "old_name": old_nm,
                    "old_title_of_class": old_cls,
                    "new_title_of_class": new_cls,
                    "old_category": old_cat,
                    "new_category": new_cat,
                    "old_shares": old_sh,
                    "new_shares": curr_new_sh,
                    "ratio": round(curr_new_sh / old_sh, 4) if old_sh > 0 else None,
                    "similarity": round(sim, 3),
                })

        eligible = [(oc, dl) for oc, dl in candidate_prev.items() if len(dl) >= min_institutions]
        if eligible:
            eligible.sort(key=lambda kv: (-len(kv[1]), -prev_holders_by_cusip.get(kv[0], 0), kv[0]))
            top_cands = eligible[:3]
            cand_objs = []
            note_parts = []
            for oc, det_list in top_cands:
                k = len(det_list)
                prev_h = prev_holders_by_cusip.get(oc, k)
                d0 = det_list[0]
                diff_cls_note = ""
                if d0["old_category"] != d0["new_category"]:
                    diff_cls_note = f" [증권 종류 다름: 구 {d0['old_title_of_class'] or d0['old_category']}, 신 {d0['new_title_of_class'] or d0['new_category']}]"
                cls_disp = d0["old_title_of_class"] or d0["old_category"]
                note_parts.append(f"{oc} ({d0['old_name']} · {cls_disp}, 전 분기 이 후보 보유 {prev_h}곳 중 {k}곳이 신 CUSIP 신규 편입){diff_cls_note}")
                cand_objs.append({
                    "old_cusip": oc,
                    "old_name": d0["old_name"],
                    "old_title_of_class": d0["old_title_of_class"],
                    "prev_holders_count": prev_h,
                    "institutions_count": k,
                    "details": det_list,
                })
            top0 = cand_objs[0]
            if len(cand_objs) == 1:
                d0 = top0["details"][0]
                diff_cls_note = ""
                if d0["old_category"] != d0["new_category"]:
                    diff_cls_note = f" [증권 종류 다름: 구 {d0['old_title_of_class'] or d0['old_category']}, 신 {d0['new_title_of_class'] or d0['new_category']}]"
                cls_disp0 = top0["old_title_of_class"] or d0["old_category"]
                note_str = (
                    f"이름이 비슷한 이전 분기 CUSIP({top0['old_cusip']})을 같은 기관 {top0['institutions_count']}곳이 보유했습니다 "
                    f"(이전 {top0['prev_holders_count']}곳 중 {top0['institutions_count']}곳 · {cls_disp0}, 식별자 변경·재편 가능, 원인 미확인){diff_cls_note}"
                )
            else:
                note_str = f"이름이 비슷한 이전 분기 CUSIP 후보: {'; '.join(note_parts)} (식별자 변경·재편 가능, 원인 미확인)"
            it["soft_similar_prev_cusip"] = {
                "old_cusip": top0["old_cusip"],
                "old_name": top0["old_name"],
                "institutions_count": top0["institutions_count"],
                "candidates": cand_objs,
                "note": note_str,
                "details": top0["details"],
            }
    return items


def load_sec_13f_list_cusips(txt_path: Path) -> set:
    """SEC Official List of Section 13(f) Securities (.txt)에서 9자리 CUSIP 집합을 추출한다."""
    return set(load_sec_13f_list_entries(txt_path).keys())


def load_sec_13f_list_entries(txt_path: Path) -> Dict[str, str]:
    """SEC Official List (.txt)에서 {cusip: issuer_name} 매핑을 추출한다 (옵션 행 제외)."""
    entries: Dict[str, str] = {}
    if not txt_path.exists():
        return entries
    for line in txt_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if len(line) >= 12:
            c = line[:9].strip().upper()
            if len(c) == 9 and c.isalnum():
                rest = line[10:]
                tail_cls = rest[30:45].upper() if len(rest) > 30 else ""
                if tail_cls.strip() in ("CALL", "PUT"):
                    continue
                issuer = rest[:30].strip()
                entries.setdefault(c, issuer)
    return entries


def compute_sec_13f_list_replacements(prev_txt_path: Path, curr_txt_path: Path) -> Dict[str, Any]:
    """연속 분기 SEC 13(f) 목록의 차집합으로 삭제/신규 추가 및 동일 발행사명 교체 쌍('13(f) 목록에서 교체됨')을 계산한다."""
    prev_map = load_sec_13f_list_entries(prev_txt_path)
    curr_map = load_sec_13f_list_entries(curr_txt_path)
    deleted = set(prev_map.keys()) - set(curr_map.keys())
    added = set(curr_map.keys()) - set(prev_map.keys())

    del_by_norm: Dict[str, List[str]] = {}
    for c in deleted:
        del_by_norm.setdefault(normalize_issuer_name(prev_map[c]), []).append(c)

    replaced_new_to_old: Dict[str, str] = {}
    for nc in sorted(added):
        norm = normalize_issuer_name(curr_map[nc])
        if norm in del_by_norm and del_by_norm[norm]:
            replaced_new_to_old[nc] = del_by_norm[norm][0]

    return {
        "deleted_count": len(deleted),
        "added_count": len(added),
        "deleted_cusips": deleted,
        "added_cusips": added,
        "replaced_new_to_old": replaced_new_to_old,
    }
