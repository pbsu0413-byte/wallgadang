import pandas as pd

df = pd.read_csv("data/processed/options_breakdown_audit.csv")
print(f"{'Institution':<32} | {'Type':<12} | {'Common ($B)':<11} | {'Call ($B)':<10} | {'Put ($B)':<10} | {'Bond ($B)':<10} | {'Summary ($B)':<12} | {'Diff'}")
print("-" * 115)
for idx, r in df.iterrows():
    inst = r['institution'][:32]
    m_type = r['manager_type']
    com = r['common_value_usd'] / 1e9
    call = r['call_value_usd'] / 1e9
    put = r['put_value_usd'] / 1e9
    bond = r['bond_value_usd'] / 1e9
    summary = r['summary_value_usd'] / 1e9 if pd.notnull(r['summary_value_usd']) else 0.0
    diff = r['diff_parsed_vs_summary']
    print(f"{inst:<32} | {m_type:<12} | ${com:9.2f}B | ${call:8.2f}B | ${put:8.2f}B | ${bond:8.2f}B | ${summary:10.2f}B | ${diff:,.0f}")
