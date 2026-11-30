"""Checks heldout3.json against the KB. Run: python3 -I heldout3_check.py"""
import collections, glob, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
KB = os.path.join(HERE, "lab/hw-kb-rag-lab/knowledge_base")
norm = lambda s: re.sub(r"\s+", " ", s).strip().lower()

pages = {os.path.basename(f)[:-3]: norm(open(f, encoding="utf-8").read())
         for f in glob.glob(os.path.join(KB, "pages/*.md"))}
titles = {p["id"]: p["title"] for p in json.load(open(os.path.join(KB, "manifest.json")))["pages"]}
items = json.load(open(os.path.join(HERE, "heldout3.json")))["items"]
errs = []
err = lambda i, msg: errs.append(f"{i.get('id')}: {msg}")

ids = [i["id"] for i in items]
if len(set(ids)) != len(ids):
    errs.append("duplicate ids")
ans = [i for i in items if i["kind"] == "answer"]
traps = [i for i in items if i["kind"] == "trap"]
if ids != [f"D{n:02d}" for n in range(1, 51)]:
    errs.append("ids must be D01..D50 in order")
if [i["id"] for i in ans] != ids[:40] or len(traps) != 10:
    errs.append(f"counts: {len(ans)} answer / {len(traps)} trap (want 40 at D01-D40 / 10)")
styles = collections.Counter(i["style"] for i in ans)
if styles != {s: 10 for s in ("paraphrase", "loose-name", "component", "long-request")}:
    errs.append(f"answer styles not 10 each: {dict(styles)}")
tstyles = collections.Counter(i["style"] for i in traps)
if tstyles != {"component": 5, "paraphrase": 5}:
    errs.append(f"trap styles not 5/5: {dict(tstyles)}")
if len({i["page"] for i in ans}) != len(ans):
    errs.append("answer pages not unique")

over = 0
for i in ans:
    if titles.get(i["page"]) != i["title"]:
        err(i, "title mismatch with manifest")
    if len(i["facts"]) != 1:
        err(i, "need exactly 1 fact")
        continue
    f = norm(i["facts"][0])
    if len(i["facts"][0].split()) > 8:
        err(i, "fact > 8 words")
    if f not in pages.get(i["page"], ""):
        err(i, "fact not on its page")
    other = sum(f in t for p, t in pages.items() if p != i["page"])
    if other != i["fact_other_pages"]:
        err(i, f"fact_other_pages {i['fact_other_pages']} != actual {other}")
    over += other > 0
    if f in norm(i["question"]):
        err(i, "question contains fact")
    if norm(i["question"]) == norm(i["title"]) or norm(i["title"]) in norm(i["question"]):
        err(i, "question copies title")
    if i["style"] == "long-request" and not 25 <= len(i["question"].split()) <= 45:
        err(i, f"long-request has {len(i['question'].split())} words")
if over > 1:
    errs.append(f"{over} answers with fact_other_pages > 0 (max 1)")

for i in traps:
    if i["page"] is not None or i["title"] is not None or i["facts"]:
        err(i, "trap must have null page/title and no facts")
    at = i.get("absent_terms", [])
    if not 1 <= len(at) <= 3 or any(t != t.lower() for t in at):
        err(i, "absent_terms must be 1-3 lowercase strings")
    for t in at:
        hits = [p for p, txt in pages.items() if norm(t) in txt]
        if hits:
            err(i, f"absent term {t!r} found on {hits[:3]}")

print(f"pages={len(pages)} answer={len(ans)} trap={len(traps)} styles={dict(styles)} trap_styles={dict(tstyles)}")
print("\n".join(errs) if errs else "OK: all checks passed")
sys.exit(1 if errs else 0)
