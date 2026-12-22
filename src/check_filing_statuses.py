import json
import yaml
from pathlib import Path

PROJECT_ROOT = Path("C:/Users/campus4D052/Desktop/프로젝트/미쿠의 주식일기")
raw = PROJECT_ROOT / "data/raw"

with open(PROJECT_ROOT / "config/institutions.yaml", "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

print(f"Total institutions in config: {len(config['institutions'])}")

statuses = []
for inst in config["institutions"]:
    name = inst["name"]
    m_type = inst.get("manager_type", "미분류")
    ciks = [c["cik"] for c in inst.get("ciks", [])]
    
    filings_2026_03 = 0
    filings_2026_06 = 0
    
    for cik in ciks:
        sub_file = raw / f"submissions_{cik}.json"
        if not sub_file.exists():
            continue
        sub = json.loads(sub_file.read_text(encoding="utf-8"))
        recent = sub.get("filings", {}).get("recent", {})
        for form, r_date in zip(recent.get("form", []), recent.get("reportDate", [])):
            if "13F" in form:
                if r_date == "2026-03-31":
                    filings_2026_03 += 1
                elif r_date == "2026-06-30":
                    filings_2026_06 += 1
                    
    if filings_2026_03 > 0 and filings_2026_06 > 0:
        status = "BOTH_SUBMITTED"
    elif filings_2026_03 == 0 and filings_2026_06 > 0:
        status = "LATEST_ONLY"
    elif filings_2026_03 > 0 and filings_2026_06 == 0:
        status = "PREVIOUS_ONLY"
    else:
        status = "UNSUBMITTED"
        
    statuses.append({
        "name": name,
        "manager_type": m_type,
        "filings_2026_03": filings_2026_03,
        "filings_2026_06": filings_2026_06,
        "status": status
    })

print(f"{'Institution':<42} | {'Type':<12} | {'2026-03':<7} | {'2026-06':<7} | {'Status'}")
print("-" * 85)
for s in statuses:
    print(f"{s['name']:<42} | {s['manager_type']:<12} | {s['filings_2026_03']:<7} | {s['filings_2026_06']:<7} | {s['status']}")

# Summary by status
by_status = {}
for s in statuses:
    by_status[s["status"]] = by_status.get(s["status"], 0) + 1
print("\nStatus summary:", by_status)
