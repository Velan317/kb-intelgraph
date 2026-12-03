import json, re
from collections import Counter

import os; ROOT = os.path.dirname(os.path.abspath(__file__)) + '/'
KB = ROOT + 'lab/hw-kb-rag-lab/knowledge_base/'
norm = lambda s: re.sub(r'\s+', ' ', s).strip().lower()
pages = json.load(open(KB + 'manifest.json'))['pages']
txt = {p['id']: norm(open(KB + p['file']).read()) for p in pages}
title = {p['id']: p['title'] for p in pages}
items = json.load(open(ROOT + 'heldout2.json'))['items']
errs = []

ids = [i['id'] for i in items]
if len(set(ids)) != len(ids): errs.append('duplicate ids')
ans = [i for i in items if i['kind'] == 'answer']
traps = [i for i in items if i['kind'] == 'trap']
styles = Counter(i['style'] for i in ans)
if len(ans) != 40 or len(traps) != 10: errs.append(f'counts {len(ans)}/{len(traps)}')
if any(styles[s] != 10 for s in ('paraphrase', 'loose-name', 'component', 'long-request')): errs.append(f'styles {dict(styles)}')
if ids != [f'F{n:02d}' for n in range(1, 51)]: errs.append('ids not F01-F50 in order')
if len({i['page'] for i in ans}) != 40: errs.append('pages not unique')

nonzero = 0
for i in ans:
    f = norm(i['facts'][0]); p = i['page']
    if len(i['facts']) != 1 or len(f.split()) > 8: errs.append(f"{i['id']} fact shape")
    if f not in txt[p]: errs.append(f"{i['id']} fact not on page")
    if title[p] != i['title']: errs.append(f"{i['id']} title mismatch")
    n = sum(f in v for k, v in txt.items() if k != p)
    if n != i['fact_other_pages']: errs.append(f"{i['id']} fact_other_pages {i['fact_other_pages']} != {n}")
    nonzero += n > 0
    if f in norm(i['question']): errs.append(f"{i['id']} question contains fact")
    if i['style'] == 'long-request' and not 25 <= len(i['question'].split()) <= 45:
        errs.append(f"{i['id']} long-request has {len(i['question'].split())} words")
if nonzero > 1: errs.append(f'{nonzero} questions with fact_other_pages > 0')

for i in traps:
    if not 1 <= len(i['absent_terms']) <= 3: errs.append(f"{i['id']} absent_terms count")
    for t in i['absent_terms']:
        hits = [k for k, v in txt.items() if norm(t) in v]
        if t != t.lower() or hits: errs.append(f"{i['id']} term {t!r} found on {hits[:3]}")

print(f'answer={len(ans)} traps={len(traps)} styles={dict(styles)} nonzero_fact_pages={nonzero}')
print('\n'.join(errs) if errs else 'ALL CHECKS PASS')
