"""
Phase 10: 풀 단위 집계 및 기업 이벤트 보호 실행 스크립트 (src/run_pool_aggregation.py).
- 21개 전체 기관의 2026-03-31 vs 2026-06-30 공시 상태 분류
- 20개 제출 기관의 infotable 및 primary doc 파싱, 정정본 반영
- 옵션(CALL/PUT)과 보통주 분리 및 요약 합계(tableValueTotal) 일치 검증
- 보통주 대상 풀 단위 기업 이벤트 보호 (SPLIT_SUSPECTED, EVENT_UNVERIFIED, CUSIP_CHANGE_SUSPECTED, CUSIP_MIGRATION_SUSPECTED)
- 플래그별 무작위 30건 표본 CSV 저장
- 이벤트 보호 적용 전후 상위 15개 영향도 비교 CSV 생성
- 개별 기관 사실 JSON (20개) 저장
- 풀 단위 CUSIP 집계 JSON 저장
- LLM 전달용 상위 K 요약 JSON 생성:
  1) 전체 버전 (top_k_summary_2026-06-30.json, 분모 20)
  2) 멀티전략·퀀트 제외 버전 (top_k_summary_active_only_2026-06-30.json, 분모 14)
"""

import json
import yaml
import sys
import random
from pathlib import Path
from typing import Dict, List, Any
from dataclasses import asdict
import pandas as pd

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader
from src.holdings import HoldingsManager, HoldingRecord, FilingSummaryCheck
from src.changes import calculate_holdings_changes
from src.facts_schema import escape_external_string, FactItem, ManagerQuarterFacts
from src.pool_aggregation import (
    StockAggregateFact,
    apply_pool_wide_event_protection,
    aggregate_pool_changes,
    build_top_k_summary_json
)


def run_pipeline():
    random.seed(42)  # 재현성을 위한 고정 시드
    raw_dir = PROJECT_ROOT / "data/raw"
    facts_dir = PROJECT_ROOT / "data/processed/facts"
    processed_dir = PROJECT_ROOT / "data/processed"
    facts_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)

    downloader = SecEdgarDownloader(cache_dir=str(raw_dir))
    holdings_mgr = HoldingsManager(cache_dir=str(raw_dir))

    with open(PROJECT_ROOT / "config/institutions.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    prev_p = "2026-03-31"
    curr_p = "2026-06-30"

    print("=" * 80)
    print("Step 1: Check filing status for all 21 institutions")
    print("=" * 80)

    filing_status_list = []
    manager_filings = {}

    for inst in config["institutions"]:
        name = inst["name"]
        m_type = inst.get("manager_type", "기타")
        ciks = [c["cik"] for c in inst.get("ciks", [])]

        p_filings = []
        c_filings = []

        for cik in ciks:
            sub = downloader.get_company_submissions(cik)
            recent = sub.get("filings", {}).get("recent", {})
            for f, d, acc, p, dt in zip(
                recent.get("form", []),
                recent.get("filingDate", []),
                recent.get("accessionNumber", []),
                recent.get("reportDate", []),
                recent.get("acceptanceDateTime", [])
            ):
                if "13F" in f:
                    rec = {
                        "cik": cik,
                        "form_type": f,
                        "filing_date": d,
                        "acceptance_datetime": dt,
                        "accession_number": acc,
                        "period_of_report": p
                    }
                    if p == prev_p:
                        p_filings.append(rec)
                    elif p == curr_p:
                        c_filings.append(rec)

        if len(p_filings) > 0 and len(c_filings) > 0:
            status = "BOTH_SUBMITTED"
        elif len(p_filings) == 0 and len(c_filings) > 0:
            status = "LATEST_ONLY"
        elif len(p_filings) > 0 and len(c_filings) == 0:
            status = "PREVIOUS_ONLY"
        else:
            status = "UNSUBMITTED"

        filing_status_list.append({
            "name": name,
            "manager_type": m_type,
            "prev_filings_count": len(p_filings),
            "curr_filings_count": len(c_filings),
            "status": status,
            "ciks": ciks
        })
        manager_filings[name] = {"prev": p_filings, "curr": c_filings, "status": status, "type": m_type, "ciks": ciks}

    status_df = pd.DataFrame(filing_status_list)
    print(status_df[["name", "manager_type", "prev_filings_count", "curr_filings_count", "status"]])
    
    comparable_managers = [s["name"] for s in filing_status_list if s["status"] == "BOTH_SUBMITTED"]
    unsubmitted_managers = [s["name"] for s in filing_status_list if s["status"] != "BOTH_SUBMITTED"]
    print(f"\nComparable managers count (Denominator): {len(comparable_managers)}")
    print(f"Unsubmitted managers: {unsubmitted_managers}")

    print("\n" + "=" * 80)
    print("Step 2: Parse Holdings, Reconcile Summary, and Separate Options")
    print("=" * 80)

    all_summary_checks: List[FilingSummaryCheck] = []
    options_reconciliation = []
    manager_changes_dict = {}
    all_common_changes: List[Any] = []
    manager_facts_raw = {}

    for name in comparable_managers:
        data = manager_filings[name]
        ciks = data["ciks"]

        prev_holdings, prev_checks = holdings_mgr.build_snapshot_for_manager_period(name, ciks, prev_p, data["prev"])
        curr_holdings, curr_checks = holdings_mgr.build_snapshot_for_manager_period(name, ciks, curr_p, data["curr"])
        all_summary_checks.extend(prev_checks + curr_checks)

        # 옵션 및 자산군 분리 대조 (최신 분기 기준)
        curr_com = [h for h in curr_holdings if not h.put_call]
        curr_call = [h for h in curr_holdings if h.put_call == "CALL"]
        curr_put = [h for h in curr_holdings if h.put_call == "PUT"]
        curr_bond = [h for h in curr_holdings if h.put_call == "BOND"]
        curr_other = [h for h in curr_holdings if h.put_call not in ("", "CALL", "PUT", "BOND")]

        val_com = sum(h.value_usd for h in curr_com)
        val_call = sum(h.value_usd for h in curr_call)
        val_put = sum(h.value_usd for h in curr_put)
        val_bond = sum(h.value_usd for h in curr_bond)
        val_other = sum(h.value_usd for h in curr_other)
        val_total = val_com + val_call + val_put + val_bond + val_other

        # 최신 primary doc summary의 합계
        latest_check = curr_checks[-1] if curr_checks else None
        sum_val = latest_check.summary_value_usd if latest_check else None

        options_reconciliation.append({
            "institution": name,
            "manager_type": data["type"],
            "period": curr_p,
            "common_entries": len(curr_com),
            "common_value_usd": val_com,
            "call_entries": len(curr_call),
            "call_value_usd": val_call,
            "put_entries": len(curr_put),
            "put_value_usd": val_put,
            "bond_entries": len(curr_bond),
            "bond_value_usd": val_bond,
            "total_parsed_entries": len(curr_holdings),
            "total_parsed_value_usd": val_total,
            "summary_value_usd": sum_val,
            "diff_parsed_vs_summary": val_total - (sum_val or 0.0)
        })

        # 보통주 기준 보유 변화 계산 (옵션 제외)
        prev_com = [h for h in prev_holdings if not h.put_call]
        changes = calculate_holdings_changes(prev_com, curr_com, threshold_pct=10.0)
        manager_changes_dict[name] = changes
        all_common_changes.extend(changes)

        # 메타데이터 준비
        p_date = data["prev"][0]["filing_date"] if data["prev"] else "N/A"
        c_date = data["curr"][0]["filing_date"] if data["curr"] else "N/A"
        lag = (pd.to_datetime(c_date) - pd.to_datetime(curr_p)).days if c_date != "N/A" else 45
        is_amend = any("13F-HR/A" in f["form_type"] for f in (data["prev"] + data["curr"]))
        accessions = list(set(c["accession_number"] for c in (data["prev"] + data["curr"])))

        manager_facts_raw[name] = {
            "prev_date": p_date,
            "curr_date": c_date,
            "lag_days": lag,
            "is_amended": is_amend,
            "accessions": accessions
        }

    opt_df = pd.DataFrame(options_reconciliation)
    opt_file = processed_dir / "options_breakdown_audit.csv"
    opt_df.to_csv(opt_file, index=False, encoding="utf-8-sig")
    print(f"Saved options reconciliation to {opt_file}")

    citadel_opt = opt_df[opt_df["institution"] == "CITADEL ADVISORS LLC"].iloc[0]
    print(f"\nCitadel Reconciliation Verification:")
    print(f"  Common: {citadel_opt['common_entries']} entries, ${citadel_opt['common_value_usd']:,.0f}")
    print(f"  Call:   {citadel_opt['call_entries']} entries, ${citadel_opt['call_value_usd']:,.0f}")
    print(f"  Put:    {citadel_opt['put_entries']} entries, ${citadel_opt['put_value_usd']:,.0f}")
    print(f"  Bond:   {citadel_opt['bond_entries']} entries, ${citadel_opt['bond_value_usd']:,.0f}")
    print(f"  Total:  {citadel_opt['total_parsed_entries']} entries, ${citadel_opt['total_parsed_value_usd']:,.0f}")
    print(f"  Summary:{citadel_opt['summary_value_usd']:,.0f}")
    print(f"  Diff:   ${citadel_opt['diff_parsed_vs_summary']:,.0f} (Exact match: {citadel_opt['diff_parsed_vs_summary'] == 0.0})")

    print("\n" + "=" * 80)
    print("Step 3: Pool-wide Corporate Event Protection")
    print("=" * 80)

    # 매니저 타입 맵 생성
    manager_type_map = {inst["name"]: inst.get("manager_type", "기타") for inst in config["institutions"]}

    # 이벤트 보호 적용
    protected_changes, event_stats = apply_pool_wide_event_protection(all_common_changes)
    print(f"Event Protection Stats:")
    print(f"  SPLIT_SUSPECTED count:       {event_stats['split_suspected_count']}")
    print(f"  EVENT_UNVERIFIED count:      {event_stats['event_unverified_count']}")
    print(f"  CUSIP_CHANGE_SUSPECTED:      {event_stats['cusip_change_count']} (Pairs: {event_stats['cusip_change_pairs_count']})")
    print(f"  CUSIP_MIGRATION_SUSPECTED:   {event_stats['cusip_migration_count']} (Pairs: {len(event_stats['cusip_migration_pairs'])})")

    # 플래그별 무작위 30건 표본 CSV 저장
    flags_to_sample = ["SPLIT_SUSPECTED", "EVENT_UNVERIFIED", "CUSIP_CHANGE_SUSPECTED", "CUSIP_MIGRATION_SUSPECTED"]
    for flag in flags_to_sample:
        flagged_recs = [r for r in protected_changes if r.event_flag == flag]
        sample_size = min(30, len(flagged_recs))
        sampled = random.sample(flagged_recs, sample_size) if flagged_recs else []
        
        sample_rows = []
        for s in sampled:
            sample_rows.append({
                "institution": s.institution,
                "cusip": s.cusip,
                "name_of_issuer": s.name_of_issuer,
                "title_of_class": getattr(s, "title_of_class", "COM"),
                "change_type": s.change_type,
                "prev_shares": s.prev_shares,
                "curr_shares": s.curr_shares,
                "shares_change_pct": s.shares_change_pct,
                "event_flag": s.event_flag,
                "reason": f"{flag} criteria triggered"
            })
        sample_df = pd.DataFrame(sample_rows)
        sample_file = processed_dir / f"flag_samples_{flag}.csv"
        sample_df.to_csv(sample_file, index=False, encoding="utf-8-sig")
        print(f"Saved {len(sample_rows)} samples for {flag} to {sample_file}")

    print("\n" + "=" * 80)
    print("Step 4: Save Individual Manager Facts JSONs (20 managers)")
    print("=" * 80)

    by_inst_protected: Dict[str, List[Any]] = {}
    for c in protected_changes:
        by_inst_protected.setdefault(c.institution, []).append(c)

    for name in comparable_managers:
        meta = manager_facts_raw[name]
        c_list = by_inst_protected.get(name, [])

        fact_items = []
        for c in c_list:
            fact_items.append(FactItem(
                cusip=c.cusip,
                name_of_issuer=escape_external_string(c.name_of_issuer),
                change_type=c.change_type,
                prev_shares=c.prev_shares,
                curr_shares=c.curr_shares,
                shares_diff=c.shares_diff,
                shares_change_pct=c.shares_change_pct,
                prev_weight=round(c.prev_weight, 6),
                curr_weight=round(c.curr_weight, 6),
                weight_diff=round(c.weight_diff, 6),
                event_flag=c.event_flag,
                source_accession=c.source_accession
            ))

        m_facts = ManagerQuarterFacts(
            institution=name,
            prev_period_of_report=prev_p,
            curr_period_of_report=curr_p,
            prev_filing_date=meta["prev_date"],
            curr_filing_date=meta["curr_date"],
            filing_lag_days=meta["lag_days"],
            is_amended_used=meta["is_amended"],
            source_accessions=meta["accessions"],
            items=fact_items
        )

        clean_fname = name.replace(" ", "_").replace(".", "").replace(",", "")
        out_path = facts_dir / f"{clean_fname}_{curr_p}.json"
        out_path.write_text(json.dumps(m_facts.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Successfully saved {len(comparable_managers)} manager fact JSON files in {facts_dir}")

    print("\n" + "=" * 80)
    print("Step 5: Pool Aggregates, Event Protection Impact & Dual Top-K Summary")
    print("=" * 80)

    # 1. 이벤트 보호 적용 전후 비교 (Top 15 변화)
    unprotected_aggs = aggregate_pool_changes(
        all_common_changes,
        total_comparable_managers=len(comparable_managers),
        manager_type_map=manager_type_map
    )
    unprotected_top = build_top_k_summary_json(
        unprotected_aggs,
        k=15,
        comparable_managers_count=len(comparable_managers),
        unsubmitted_managers=unsubmitted_managers,
        filter_label="이벤트 보호 미적용"
    )

    # 2. 전체 풀 집계 (이벤트 보호 적용)
    pool_aggregates = aggregate_pool_changes(
        protected_changes,
        total_comparable_managers=len(comparable_managers),
        manager_type_map=manager_type_map
    )

    # Full Pool Aggregate JSON 저장
    pool_agg_data = {
        "title": "2026Q2 전체 기관 13F CUSIP 단위 변화 풀 집계",
        "period_of_report": curr_p,
        "comparable_managers_denominator": len(comparable_managers),
        "unsubmitted_managers": unsubmitted_managers,
        "total_cusips": len(pool_aggregates),
        "stocks": [asdict(a) for a in pool_aggregates]
    }
    pool_agg_file = facts_dir / f"pool_aggregate_{curr_p}.json"
    pool_agg_file.write_text(json.dumps(pool_agg_data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved full pool aggregates to {pool_agg_file}")

    # Top-K 요약 1: 전체 풀 버전 (20개 기관)
    top_k_full = build_top_k_summary_json(
        pool_aggregates,
        k=15,
        comparable_managers_count=len(comparable_managers),
        unsubmitted_managers=unsubmitted_managers,
        filter_label="전체 20개 기관 풀"
    )
    top_k_full_file = facts_dir / f"top_k_summary_{curr_p}.json"
    top_k_full_file.write_text(json.dumps(top_k_full, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved Full Top-K summary JSON to {top_k_full_file}")

    # Top-K 요약 2: 멀티전략·퀀트 제외 버전 (액티브 및 기타 14개 기관)
    active_other_managers = [m for m in comparable_managers if manager_type_map.get(m) in ("액티브", "기타")]
    active_changes = [c for c in protected_changes if manager_type_map.get(c.institution) in ("액티브", "기타")]
    
    active_aggregates = aggregate_pool_changes(
        active_changes,
        total_comparable_managers=len(active_other_managers),
        manager_type_map=manager_type_map
    )
    top_k_active = build_top_k_summary_json(
        active_aggregates,
        k=15,
        comparable_managers_count=len(active_other_managers),
        unsubmitted_managers=unsubmitted_managers,
        filter_label="멀티전략·퀀트 제외 (액티브·기타 14곳)"
    )
    top_k_active_file = facts_dir / f"top_k_summary_excluding_quant_{curr_p}.json"
    top_k_active_file.write_text(json.dumps(top_k_active, indent=2, ensure_ascii=False), encoding="utf-8")
    # 하위 호환용 복사본 유지
    (facts_dir / f"top_k_summary_active_only_{curr_p}.json").write_text(json.dumps(top_k_active, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved Excluding-Quant Top-K summary JSON to {top_k_active_file}")

    # 이벤트 보호 전후 Top 15 비교표 생성
    impact_rows = []
    for rank in range(15):
        unprot_item = unprotected_top["top_items"][rank] if rank < len(unprotected_top["top_items"]) else {}
        prot_item = top_k_full["top_items"][rank] if rank < len(top_k_full["top_items"]) else {}
        impact_rows.append({
            "rank": rank + 1,
            "unprotected_name": unprot_item.get("name_of_issuer", ""),
            "unprotected_score": unprot_item.get("net_change_score", ""),
            "unprotected_cusip": unprot_item.get("cusip", ""),
            "protected_name": prot_item.get("name_of_issuer", ""),
            "protected_score": prot_item.get("net_change_score", ""),
            "protected_cusip": prot_item.get("cusip", ""),
            "is_new_to_pool": prot_item.get("is_new_to_pool", False)
        })
    impact_df = pd.DataFrame(impact_rows)
    impact_file = processed_dir / "top_15_event_protection_impact.csv"
    impact_df.to_csv(impact_file, index=False, encoding="utf-8-sig")
    print(f"Saved Event Protection impact comparison to {impact_file}")

    # 결과 출력
    print("\n[Full Pool] Top 15 Stocks by Net Change Score:")
    for idx, item in enumerate(top_k_full["top_items"], 1):
        print(f" {idx:2d}. {item['name_of_issuer']:<32} | {item['net_flow_description']:<45} | 점수: {item['net_change_score']:+2d}")

    print("\n[Active-Only Pool] Top 15 Stocks by Net Change Score:")
    for idx, item in enumerate(top_k_active["top_items"], 1):
        print(f" {idx:2d}. {item['name_of_issuer']:<32} | {item['net_flow_description']:<45} | 점수: {item['net_change_score']:+2d}")

    # 요약 일치 검증 저장
    audit_df = pd.DataFrame([vars(s) for s in all_summary_checks])
    audit_file = processed_dir / "parser_summary_audit.csv"
    audit_df.to_csv(audit_file, index=False, encoding="utf-8-sig")
    print(f"\nSaved parser summary audit to {audit_file} (Total checks: {len(audit_df)})")


if __name__ == "__main__":
    run_pipeline()
