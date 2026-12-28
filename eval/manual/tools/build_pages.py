"""Usage: build_pages.py PDF OUT_JSON. Splits the PDF by its outline into pages.json (scorer's sample-page shape)."""
import json, re, subprocess, sys
from pathlib import Path
from pypdf import PdfReader

pdf, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
r = PdfReader(str(pdf))
def walk(o, d=0, acc=None):
    acc = [] if acc is None else acc
    for x in o:
        walk(x, d + 1, acc) if isinstance(x, list) else acc.append((d, x.title.strip(), r.get_destination_page_number(x) + 1))
    return acc
outline = walk(r.outline)
SKIP = ("References", "Appendix A", "Appendix B", "Appendix G")  # references, acronyms, glossary, change log
norm = lambda s: re.sub(r"[\s–—\-]+", " ", s).strip().lower()
HDR = re.compile(r"^(NIST SP 800-82r3|September 2023|Guide to Operational Technology \(OT\) Security|\d{1,3}|This publication is available free of charge.*)$")

def page_lines(n):
    t = subprocess.run(["pdftotext", "-f", str(n), "-l", str(n), str(pdf), "-"], capture_output=True, text=True, check=True).stdout
    return [l.rstrip() for l in t.splitlines() if not HDR.match(l.strip())]

lines = {}  # page -> lines
def get(n):
    if n not in lines: lines[n] = page_lines(n)
    return lines[n]

# locate each heading: (page, line index just after the heading)
pos, starts, cur, fails = [], [], (0, 0), []
for d, title, pg in outline:
    num, _, name = title.partition(" ")
    name = name if re.match(r"^([A-G]\.|\d+\.)", num) or num.startswith("Appendix") else title
    if num.startswith("Appendix"): name = title.split(". ", 1)[-1] if ". " in title else title
    target = norm(name)
    found = None
    for p in (pg, pg + 1):
        L = get(p)
        for i in range(cur[1] if p == cur[0] else 0, len(L)):
            for k in (1, 2, 3):
                cand = norm(re.sub(r"^(\d+\.)+\d*\.?\s*", "", " ".join(L[i:i + k])))
                if cand == target or norm(" ".join(L[i:i + k])) == norm(title):
                    found = (p, i + k); fstart = i; break
            if found: break
        if found: break
    if not found: fails.append(title); found = cur; fstart = cur[1]
    cur = found
    p, e = found; j = fstart  # the heading's own lines start here; a bare number line just above belongs to it
    while j > 0 and not get(p)[j - 1].strip(): j -= 1
    if j > 0 and re.match(r"^([A-G]|\d+)(\.\d+)*\.?$", get(p)[j - 1].strip()): j -= 1
    starts.append((p, j))
    pos.append(found)

def slice_text(a, b):
    (pa, ia), (pb, ib) = a, b
    out = []
    for p in range(pa, pb + 1):
        L = get(p)
        out += L[(ia if p == pa else 0):(ib if p == pb else len(L))]
    return out

def para(ls):
    out, cur = [], ""
    for l in ls:
        s = l.strip()
        if not s:
            if cur: out.append(cur); cur = ""
        elif cur and not re.match(r"^(•|[-–]\s|\(?[a-z0-9]\)\s)", s) and not cur.endswith(":") or (cur and not s.startswith("•") and len(cur) < 0):
            cur += (" " if not cur.endswith("-") else "") + s
        else:
            if cur: out.append(cur)
            cur = s
    if cur: out.append(cur)
    return "\n\n".join(out)

chunks = []
end = (outline[-1][2] + 0, 10**6)
for i, (d, title, pg) in enumerate(outline):
    if title.startswith(SKIP) or title.startswith("Appendix G"): continue
    nxt = starts[i + 1] if i + 1 < len(outline) else end
    body = para(slice_text(pos[i], nxt))
    num, _, name = title.partition(" ")
    t = title if not re.match(r"^[A-G0-9][\.\d]*\.$", num) else f"{num.rstrip('.')} {name}"
    chunks.append({"title": re.sub(r"\s+", " ", t), "page": pos[i][0], "body": body, "depth": d})

wc = lambda s: len(s.split())
# merge tiny chunks (<90 words) forward into the next chunk (parent intro), or back at the end
merged = []
carry = None
for c in chunks:
    if carry:
        c = {**c, "title": carry["title"] + " / " + c["title"], "body": (carry["title"] + ": " + carry["body"] + "\n\n" + c["body"]).strip()}
        carry = None
    if wc(c["body"]) < 60: carry = c; continue
    merged.append(c)
if carry: merged[-1]["title"] += " / " + carry["title"]; merged[-1]["body"] += "\n\n" + carry["title"] + ": " + carry["body"]

# split long ones at paragraph boundaries (~1500 words per part)
final = []
for c in merged:
    ps = c["body"].split("\n\n"); parts, cur = [], []
    for p in ps:
        if cur and wc(" ".join(cur)) + wc(p) > 1500: parts.append(cur); cur = []
        cur.append(p)
    parts.append(cur)
    if len(parts) > 1 and wc(" ".join(parts[-1])) < 200: last = parts.pop(); parts[-1] += last
    for j, pr in enumerate(parts):
        final.append({"title": c["title"] + (f" (part {j + 1})" if len(parts) > 1 else ""), "page": c["page"], "body": "\n\n".join(pr)})

pages = []
for n, c in enumerate(final, 1):
    pages.append({"id": f"82{n:04d}", "title": c["title"], "spaceKey": "SP80082", "body": {"storage": {"value": c["body"]}},
                  "_links": {"webui": f"/spaces/SP80082/pages/82{n:04d}?pdfpage={c['page']}"}, "_pdf": f"file://{pdf}#page={c['page']}"})
out.write_text(json.dumps(pages, indent=1, ensure_ascii=False))
print(len(outline), "outline entries;", len(pages), "pages; not located:", fails)
