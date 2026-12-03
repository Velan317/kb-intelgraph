import json, re

import os; ROOT = os.path.dirname(os.path.abspath(__file__)) + '/'
KB = ROOT + 'lab/hw-kb-rag-lab/knowledge_base/'
norm = lambda s: re.sub(r'\s+', ' ', s).strip().lower()
pages = json.load(open(KB + 'manifest.json'))['pages']
txt = {p['id']: norm(open(KB + p['file']).read()) for p in pages}
title = {p['id']: p['title'] for p in pages}
items = json.load(open(ROOT + 'heldout5.json'))['items']
used_pages, used_titles = set(), set()
for f in ('heldout.json', 'heldout2.json', 'heldout3.json', 'heldout4.json'):  # only page/title are read from earlier sets
    for i in json.load(open(ROOT + f))['items']:
        used_pages.add(i.get('page')); used_titles.add(i.get('title'))
errs = []

ids = [i['id'] for i in items]
if len(set(ids)) != len(ids): errs.append('duplicate ids')
if ids != [f'H5-{n:02d}' for n in range(1, 51)]: errs.append('ids not H5-01..H5-50 in order')
ans = [i for i in items if i['kind'] == 'answer']
traps = [i for i in items if i['kind'] == 'trap']
if len(ans) != 40 or len(traps) != 10: errs.append(f'counts {len(ans)}/{len(traps)}')
if len({i['page'] for i in ans}) != len(ans): errs.append('pages not unique')

for i in ans:
    p = i['page']
    if p not in txt: errs.append(f"{i['id']} unknown page"); continue
    if p in used_pages or i['title'] in used_titles: errs.append(f"{i['id']} page used by an earlier set")
    if title[p] != i['title']: errs.append(f"{i['id']} title mismatch")
    if not i['facts']: errs.append(f"{i['id']} no facts")
    for f in map(norm, i['facts']):
        if f not in txt[p]: errs.append(f"{i['id']} fact not on page: {f!r}")
        if f in norm(i['question']): errs.append(f"{i['id']} question contains fact")
    n = sum(norm(i['facts'][0]) in v for k, v in txt.items() if k != p) if i['facts'] else 0
    if n != i['fact_other_pages']: errs.append(f"{i['id']} fact_other_pages {i['fact_other_pages']} != {n}")

for i in traps:
    if not 1 <= len(i['absent_terms']) <= 3: errs.append(f"{i['id']} absent_terms count")
    for t in i['absent_terms']:
        hits = [k for k, v in txt.items() if norm(t) in v]
        if t != t.lower() or hits: errs.append(f"{i['id']} term {t!r} found on {hits[:3]}")

print(f'answer={len(ans)} traps={len(traps)} pages={len(txt)} used_by_earlier_sets={len(used_pages)}')
print('\n'.join(errs) if errs else 'ALL CHECKS PASS')
