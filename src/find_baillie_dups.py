from src.sec_edgar import parse_13f_xml_table, clean_13f_holdings
from pathlib import Path
from collections import Counter

content = Path('data/raw/0001088875_0001088875-26-000057_infotable.xml').read_text(encoding='utf-8')
parsed = parse_13f_xml_table(content, include_options=True)
df = clean_13f_holdings(parsed)

keys = [f"{r['cusip']}_{r['put_call']}" for _, r in df.iterrows()]
counts = Counter(keys)
dups = [k for k, v in counts.items() if v > 1]
print('Duplicate keys in clean_df:', dups)

lost_val = 0
for k in dups:
    c = k.split('_')[0]
    sub = df[df['cusip'] == c]
    print('--- CUSIP:', c, '---')
    for idx, (_, r) in enumerate(sub.iterrows()):
        print(f"  [{idx}] Issuer: {r['name_of_issuer']} | Val: {int(r['value_usd'])} | Shares: {int(r['shares'])}")
        if idx == 0:  # the overwritten one
            lost_val += int(r['value_usd'])

print('Total lost value by overwriting:', lost_val)
