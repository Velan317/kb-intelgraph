"""Score intelgraph's traceability on Apache Kafka against an answer key it did not read.

Answer key (gold): trunk merge commits "KAFKA-N: title (#PR)" - written by the committer at merge time,
with the files the merge changed - plus each ticket's parent from Jira and each KIP page's ticket keys.
intelgraph builds its links from PR titles/bodies/branches, commit messages, page HTML and Jira fields.

  T1 ticket <-> PR     PR -mentions-> ticket, vs the merge commit's keys for that PR
  T2 PR -> files       PR -touches-> file, vs the merge commit's files (that still exist at HEAD)
  T3 page -> ticket    page -specifies-> ticket, vs keys in the page
  T4 ticket -> parent  child_of, vs Jira's parent field
  T5 page -> code      walking the graph from a KIP page (tickets, their subtasks, PRs and commits,
                       files) vs the files of every merge whose ticket or parent the KIP names
  T6 code -> page      from a changed file back to the KIP that explains it (the reverse question)
"""
import json, re, statistics as st, sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path.home() / "Projects/intelgraph/src"))
from intelgraph.store import Store

S = Store(HERE / "kafka.db")
K = re.compile(r"\bKAFKA-\d+\b")
commits = json.loads((HERE / "commits.json").read_text())
issues = {i["key"]: i for i in json.loads((HERE / "jira.json").read_text())}
pages = json.loads((HERE / "confluence.json").read_text())
prs = json.loads((HERE / "prs.json").read_text())
head_files = {n["id"].split(":", 2)[2] for n in S.nodes(prefix="file:kafka:")}
parent = {k: (i["fields"].get("parent") or {}).get("key") for k, i in issues.items()}
by_pr = {c["pr"]: c for c in commits if c["pr"]}


def pr_score(name, got, gold):
    tp = len(got & gold)
    return tp, len(got), len(gold)


def pr_line(name, rows):
    tp, g, t = (sum(x) for x in zip(*rows)) if rows else (0, 0, 0)
    p = tp / g if g else float("nan"); r = tp / t if t else float("nan")
    print(f"{name:22} precision {p:6.1%} ({tp}/{g})  recall {r:6.1%} ({tp}/{t})")
    return p, r


out = {}
# T1, T2: per sampled PR
t1, t2 = [], []
for pr in prs:
    n = pr["number"]; c = by_pr.get(n)
    if not c:
        continue
    pid = f"pr:kafka:{n}"
    got_keys = {e["dst"].split(":", 1)[1] for e in S.edges(src=pid, rel="mentions") if e["dst"].startswith("jira:")}
    t1.append(pr_score("t1", got_keys, set(c["keys"])))
    got_files = {e["dst"].split(":", 2)[2] for e in S.edges(src=pid, rel="touches")}
    t2.append(pr_score("t2", got_files, set(c["files"]) & head_files))
out["T1 ticket<->PR"] = pr_line("T1 ticket <-> PR", t1)
out["T2 PR->files"] = pr_line("T2 PR -> files", t2)

# T3: page -> ticket
t3 = []
for p in pages:
    got = {e["dst"].split(":", 1)[1] for e in S.edges(src=f"conf:{p['id']}", rel="specifies")}
    t3.append(pr_score("t3", got, set(K.findall(p["body"]["storage"]["value"]))))
out["T3 page->ticket"] = pr_line("T3 page -> ticket", t3)

# T4: ticket -> parent
t4 = []
for k, par in parent.items():
    got = {e["dst"].split(":", 1)[1] for e in S.edges(src=f"jira:{k}", rel="child_of")}
    t4.append(pr_score("t4", got, {par} if par else set()))
out["T4 ticket->parent"] = pr_line("T4 ticket -> parent", t4)


# T5 / T6: KIP page <-> code, by walking the graph
def tickets_of_page(pid):
    direct = {e["dst"] for e in S.edges(src=pid, rel="specifies")}
    kids = {e["src"] for t in direct for e in S.edges(dst=t, rel="child_of")}
    return direct | kids


def files_of_tickets(tickets, via=("pr:kafka:",)):
    files = set()
    for t in tickets:
        for e in S.edges(dst=t):
            if e["src"].startswith(via) and e["rel"] == "mentions":
                files |= {x["dst"].split(":", 2)[2] for x in S.edges(src=e["src"], rel="touches")}
    return files


kip_keys = {p["id"]: set(K.findall(p["body"]["storage"]["value"])) for p in pages}
sampled = {pr["number"] for pr in prs}
gold_files, gold_all = defaultdict(set), defaultdict(set)
for c in commits:
    for k in c["keys"]:
        for pid, keys in kip_keys.items():
            if k in keys or parent.get(k) in keys:
                gold_all[pid] |= set(c["files"]) & head_files
                if c["pr"] in sampled:  # independent check: only merges whose PR intelgraph loaded
                    gold_files[pid] |= set(c["files"]) & head_files
t5, per_kip = [], []
for pid, gold in gold_files.items():
    if not gold:
        continue
    got = files_of_tickets(tickets_of_page(f"conf:{pid}"))
    t5.append(pr_score("t5", got, gold))
    per_kip.append((len(got & gold) / len(gold), len(got & gold) / len(got) if got else 0.0))
out["T5 page->code"] = pr_line("T5 page->code (PRs)", t5)
t5b = [pr_score("t5b", files_of_tickets(tickets_of_page(f"conf:{pid}"), ("pr:kafka:", "git:kafka:")), gold)
       for pid, gold in gold_all.items() if gold]
out["T5b page->code (+commits)"] = pr_line("T5b +commits*", t5b)
print(f"{'':22} * walks commit messages too - the same text the answer key comes from, so not independent")
print(f"{'':22} per KIP ({len(per_kip)} KIPs): median recall {st.median(r for r, _ in per_kip):.1%}, "
      f"median precision {st.median(p for _, p in per_kip):.1%}")

# T6: from a changed file, which KIPs does the graph lead back to?
file_kips_gold = defaultdict(set)
for pid, files in gold_all.items():  # the walk follows every merge in the window, so does the key
    for f in files:
        file_kips_gold[f].add(pid)
window = {c["sha"][:12] for c in commits}
t6 = []
for f, gold in list(file_kips_gold.items())[:400]:
    got = set()
    for e in S.edges(dst=f"file:kafka:{f}", rel="touches"):
        if e["src"].startswith("git:") and e["src"].split(":")[2] not in window:
            continue  # the graph reads 5,000 commits (back into 2024); the answer key covers merges since 2025-06
        for m in S.edges(src=e["src"]):
            if m["dst"].startswith("jira:"):
                t = m["dst"]
                for up in {t} | {x["dst"] for x in S.edges(src=t, rel="child_of")}:
                    got |= {x["src"].split(":", 1)[1] for x in S.edges(dst=up, rel="specifies")}
    t6.append(pr_score("t6", got, gold))
out["T6 code->page"] = pr_line("T6 file -> KIP page", t6)

rels = S.db.execute("select rel, prov, count(*) n from edges group by rel, prov order by n desc").fetchall()
print("edge mix:", [(r["rel"], r["prov"], r["n"]) for r in rels][:14])
(HERE / "trace_result.json").write_text(json.dumps({k: {"precision": v[0], "recall": v[1]} for k, v in out.items()}, indent=1))
