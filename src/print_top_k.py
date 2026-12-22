import json

top_k = json.load(open('data/processed/facts/top_k_summary_2026-06-30.json', encoding='utf-8'))
print(f"Title: {top_k['title']}")
print(f"Selection Rule: {top_k['selection_rule']}")
print(f"Denominator: {top_k['comparable_managers_denominator']}")
print(f"Unsubmitted: {top_k['unsubmitted_managers']}")
print(f"Evaluated CUSIPs: {top_k['total_universe_stocks_evaluated']}")
print(f"Excluded: {top_k['excluded_flagged_stocks_count']} (Reasons: {top_k['flagged_exclusion_reasons']})")
print("-" * 105)
print(f"{'No':<3} | {'Issuer Name':<32} | {'Net Score':<9} | {'Flow Detail':<25} | {'Holders (Current)'}")
print("-" * 105)

for i, item in enumerate(top_k['top_items'], 1):
    new_cnt = len(item['institutions_new'])
    inc_cnt = len(item['institutions_increased'])
    dec_cnt = len(item['institutions_decreased'])
    drop_cnt = len(item['institutions_not_in_report'])
    flow = f"신규 {new_cnt}, 증가 {inc_cnt}, 감소 {dec_cnt}, 미포함 {drop_cnt}"
    print(f"{i:<3} | {item['name_of_issuer']:<32} | {item['net_change_score']:+3d}     | {flow:<25} | {item['current_holders_count']}")
