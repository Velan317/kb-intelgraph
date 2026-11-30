"""Collect a real, public traceability test bed from Apache Kafka (read-only, anonymous / public APIs).

  pages   KIP design pages modified since 2025-01-01 (cwiki KAFKA space) -> confluence.json
  commits trunk merge commits since 2025-06-01: "KAFKA-N: title (#PR)" + files    -> commits.json
  issues  every Jira key in those commits and pages, plus parents                -> jira.json
  prs     the PRs of commits whose ticket a KIP names (+ an equal sample of others) -> prs.json

usage: collect.py pages|commits|issues|prs
"""
import json, re, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = {"User-Agent": "intelgraph-eval"}
KEY = re.compile(r"\bKAFKA-\d+\b")


def get(url: str, params: dict | None = None) -> dict:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return json.loads(r.read())
        except Exception as exc:  # transient network/rate limit: back off, then give up loudly
            if attempt == 3:
                raise
            print("retry", url[:90], exc, file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def pages() -> None:
    out, start = [], 0
    while True:
        d = get("https://cwiki.apache.org/confluence/rest/api/content/search", {
            "cql": 'space=KAFKA and type=page and title~"KIP" and lastmodified>="2025-01-01"',
            "limit": 25, "start": start, "expand": "body.storage,space,version,ancestors"})
        for p in d["results"]:  # cwiki is Confluence Server; reshape to the Cloud fields intelgraph reads
            v = p.get("version") or {}
            out.append({"id": p["id"], "title": p["title"], "spaceKey": p["space"]["key"], "body": p["body"],
                        "parentId": (p.get("ancestors") or [{}])[-1].get("id"),
                        "version": {"createdAt": v.get("when", ""), "authorName": (v.get("by") or {}).get("displayName", "")},
                        "_links": {"webui": p["_links"]["webui"]}})
        start += len(d["results"])
        print("pages", start, "/", d.get("totalSize"), file=sys.stderr)
        if not d["results"] or start >= d.get("totalSize", 0):
            break
        time.sleep(1)
    (HERE / "confluence.json").write_text(json.dumps(out))


def commits() -> None:
    fmt = "%x1e%H%x1f%s%x1f%an%x1f%aI"
    log = subprocess.run(["git", "-C", str(HERE / "kafka"), "log", "--since=2025-06-01", "--name-only", f"--format={fmt}"],
                         capture_output=True, text=True, check=True).stdout
    out = []
    for rec in log.split("\x1e")[1:]:
        head, _, files = rec.partition("\n")
        sha, subject, author, at = head.split("\x1f")
        pr = re.search(r"\(#(\d+)\)\s*$", subject)
        out.append({"sha": sha, "subject": subject, "author": author, "at": at, "keys": sorted(set(KEY.findall(subject))),
                    "pr": int(pr.group(1)) if pr else None, "files": [f for f in files.strip().splitlines() if f]})
    (HERE / "commits.json").write_text(json.dumps(out))
    print(len(out), "commits;", sum(bool(c["keys"] and c["pr"]) for c in out), "with key + PR", file=sys.stderr)


def issues() -> None:
    keys = {k for c in json.loads((HERE / "commits.json").read_text()) for k in c["keys"]}
    keys |= {k for p in json.loads((HERE / "confluence.json").read_text()) for k in KEY.findall(p["body"]["storage"]["value"])}
    got, todo = {}, sorted(keys)
    fields = "summary,description,issuetype,status,resolution,parent,issuelinks,labels,reporter,assignee,created,updated,comment"
    while todo:
        batch, todo = todo[:50], todo[50:]
        d = get("https://issues.apache.org/jira/rest/api/2/search", {"jql": f"key in ({','.join(batch)})",
                                                                       "maxResults": 50, "fields": fields})
        for i in d["issues"]:
            got[i["key"]] = i
            parent = (i["fields"].get("parent") or {}).get("key")
            if parent and parent not in got and parent not in todo:
                todo.append(parent)
        print("issues", len(got), "left", len(todo), file=sys.stderr)
        time.sleep(1)
    (HERE / "jira.json").write_text(json.dumps(list(got.values())))


def prs() -> None:
    sys.path.insert(0, str(Path.home() / "Projects/intelgraph/src"))
    from intelgraph import github
    commits = json.loads((HERE / "commits.json").read_text())
    issues = {i["key"]: i for i in json.loads((HERE / "jira.json").read_text())}
    kip_keys = {k for p in json.loads((HERE / "confluence.json").read_text()) for k in KEY.findall(p["body"]["storage"]["value"])}
    def kip_linked(c):  # the ticket, or its parent, is named on a KIP page
        return any(k in kip_keys or (issues.get(k, {}).get("fields", {}).get("parent") or {}).get("key") in kip_keys for k in c["keys"])
    import random
    rng = random.Random(7)  # fixed sample: 150 KIP-linked PRs + 150 others (distractors), GitHub rate limit
    linked = rng.sample([c["pr"] for c in commits if c["pr"] and kip_linked(c)], 150)
    others = rng.sample([c["pr"] for c in commits if c["pr"] and not kip_linked(c)], 150)
    out = []
    for n in linked + others:
        out.append(github.fetch_one("apache/kafka", n))
        if len(out) % 20 == 0:
            print("prs", len(out), "/", len(linked) + len(others), file=sys.stderr)
    (HERE / "prs.json").write_text(json.dumps(out))
    print(len(linked), "KIP-linked PRs,", len(others), "others", file=sys.stderr)


if __name__ == "__main__":
    {"pages": pages, "commits": commits, "issues": issues, "prs": prs}[sys.argv[1]]()
