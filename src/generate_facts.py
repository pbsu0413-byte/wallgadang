"""
3개 기관 대상 최신 연속 두 보고 기간(2026-03-31 vs 2026-06-30) 사실 JSON 생성 스크립트.
"""

import json
import yaml
import sys
from pathlib import Path
import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.sec_downloader import SecEdgarDownloader
from src.holdings import HoldingsManager
from src.changes import calculate_holdings_changes, apply_multi_institution_split_protection
from src.facts_schema import escape_external_string, FactItem, ManagerQuarterFacts, MultiManagerQuarterFacts

PROJECT_ROOT = Path(__file__).parent.parent


def generate_facts():
    downloader = SecEdgarDownloader(cache_dir=str(PROJECT_ROOT / "data/raw"))
    holdings_mgr = HoldingsManager(cache_dir=str(PROJECT_ROOT / "data/raw"))

    target_managers = ["BERKSHIRE HATHAWAY INC", "CITADEL ADVISORS LLC", "GREENLIGHT CAPITAL INC"]
    with open(PROJECT_ROOT / "config/institutions.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    mgr_configs = {m["name"]: [c["cik"] for c in m.get("ciks", [])] for m in config["institutions"]}

    prev_p = "2026-03-31"
    curr_p = "2026-06-30"

    managers_facts_list = []
    all_changes = []
    summary_audit_list = []

    for m_name in target_managers:
        ciks = mgr_configs[m_name]
        
        filings_by_period = {prev_p: [], curr_p: []}
        for cik in ciks:
            sub = downloader.get_company_submissions(cik)
            recent = sub.get("filings", {}).get("recent", {})
            for f, d, acc, p, dt in zip(recent.get("form", []), recent.get("filingDate", []), recent.get("accessionNumber", []), recent.get("reportDate", []), recent.get("acceptanceDateTime", [])):
                if "13F" in f and p in filings_by_period:
                    filings_by_period[p].append({
                        "cik": cik,
                        "form_type": f,
                        "filing_date": d,
                        "acceptance_datetime": dt,
                        "accession_number": acc,
                        "period_of_report": p
                    })
                    
        prev_h, prev_checks = holdings_mgr.build_snapshot_for_manager_period(m_name, ciks, prev_p, filings_by_period[prev_p])
        curr_h, curr_checks = holdings_mgr.build_snapshot_for_manager_period(m_name, ciks, curr_p, filings_by_period[curr_p])
        summary_audit_list.extend(prev_checks + curr_checks)

        changes = calculate_holdings_changes(prev_h, curr_h, threshold_pct=10.0)
        all_changes.extend(changes)

        prev_filing_date = filings_by_period[prev_p][0]["filing_date"] if filings_by_period[prev_p] else "N/A"
        curr_filing_date = filings_by_period[curr_p][0]["filing_date"] if filings_by_period[curr_p] else "N/A"
        lag_days = (pd.to_datetime(curr_filing_date) - pd.to_datetime(curr_p)).days if curr_filing_date != "N/A" else 45

        fact_items = []
        for c in changes:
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
            institution=m_name,
            prev_period_of_report=prev_p,
            curr_period_of_report=curr_p,
            prev_filing_date=prev_filing_date,
            curr_filing_date=curr_filing_date,
            filing_lag_days=lag_days,
            is_amended_used=any(c.form_type == "13F-HR/A" for c in (prev_checks + curr_checks)),
            source_accessions=list(set([c.accession_number for c in (prev_checks + curr_checks)])),
            items=fact_items
        )
        managers_facts_list.append(m_facts)

    # 이벤트 보호 적용
    apply_multi_institution_split_protection(all_changes)

    out_dir = PROJECT_ROOT / "data/processed/facts"
    out_dir.mkdir(parents=True, exist_ok=True)
    for mf in managers_facts_list:
        clean_name = mf.institution.replace(" ", "_").replace(".", "").replace(",", "")
        fname = out_dir / f"{clean_name}_{curr_p}.json"
        fname.write_text(json.dumps(mf.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved fact JSON to {fname} (Items: {len(mf.items)})")

    # 요약 일치 검증 결과 저장
    audit_df = pd.DataFrame([vars(s) for s in summary_audit_list])
    audit_file = PROJECT_ROOT / "data/processed/parser_summary_audit.csv"
    audit_df.to_csv(audit_file, index=False, encoding="utf-8-sig")
    print(f"Saved parser summary audit to {audit_file}")
    print(audit_df[["institution", "period_of_report", "parsed_entries", "summary_entries", "is_match"]])


if __name__ == "__main__":
    generate_facts()
