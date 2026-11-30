"""Approved drafts become Jira issues and Confluence pages. Nothing is written without approval.

Flow: an agent or person proposes (from `draft()` or their own text) -> it waits as 'proposed' ->
someone with the approve role approves (or rejects) it -> only then is it created, one item at a
time, with a separate write-enabled account:
  INTELGRAPH_WRITEBACK=1, ATLASSIAN_WRITE_EMAIL, ATLASSIAN_WRITE_TOKEN
The read-only sync account is never used for writes. With write-back off, approving records the
decision and returns the exact request that would have been sent.
"""
import html
import json
import os
import re
from datetime import datetime, timezone

from .net import basic, post_json
from .store import Store

KINDS = ("epic", "story", "page")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate(kind: str, payload: dict) -> dict:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    title = str(payload.get("summary") or payload.get("title") or "").strip()
    if not title or len(title) > 250:
        raise ValueError("a draft needs a summary/title of 1-250 characters")
    body = str(payload.get("description") or payload.get("body_markdown") or "")
    if len(body) > 30000:
        raise ValueError("draft body is over 30,000 characters")
    out = {"title": title, "body": body, "evidence": [str(e) for e in payload.get("evidence", [])][:50]}
    for k in ("project", "space", "parent", "parent_page"):
        if payload.get(k):
            out[k] = str(payload[k])
    return out


def propose(store: Store, kind: str, payload: dict, by: str, feature: str = "") -> int:
    clean = validate(kind, payload)
    cur = store.db.execute("INSERT INTO st.drafts (feature, kind, payload, proposed_by, proposed_at) VALUES (?,?,?,?,?)",
                           (feature, kind, json.dumps(clean), by, _now()))
    store.commit()
    return cur.lastrowid


def propose_feature(store: Store, feature_id: str, by: str) -> list[int]:
    """Turn generate.draft() for a feature into proposals: the epic (if it has none), stories, the page."""
    from .generate import draft
    d = draft(store, feature_id)
    ids = []
    if d["epic"]:
        ids.append(propose(store, "epic", {"summary": d["epic"]["summary"], "evidence": d["epic"]["evidence"],
                                           "description": "Components:\n" + "\n".join(f"- {c}" for c in d["epic"]["components"])},
                           by, feature_id))
    for s in d["stories"]:
        ids.append(propose(store, "story", {"summary": s["summary"], "evidence": s["evidence"],
                                            "description": s["scope"] + ("\nEntry points: " + ", ".join(s["entry_points"]) if s["entry_points"] else ""),
                                            "parent": d["existing_epic"] or ""}, by, feature_id))
    if d["page"]:
        ids.append(propose(store, "page", {"title": d["page"]["title"], "body_markdown": d["page"]["body_markdown"]},
                           by, feature_id))
    return ids


def drafts(store: Store, status: str = "") -> list[dict]:
    sql = "SELECT * FROM st.drafts" + (" WHERE status=?" if status else "") + " ORDER BY id DESC"
    rows = [dict(r) for r in store.db.execute(sql, (status,) if status else ())]
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows


def _adf(text: str) -> dict:
    paras = [p for p in text.split("\n\n") if p.strip()] or [""]
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": p}] if p else []} for p in paras]}


def _storage(md: str) -> str:
    """Markdown subset (#, -, paragraphs, `code`) -> Confluence storage format, all text escaped."""
    out, in_list = [], False
    for line in md.splitlines():
        esc = re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(line.strip()))
        if line.startswith("- "):
            out.append(("" if in_list else "<ul>") + f"<li>{esc[2:]}</li>")
            in_list = True
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if m := re.match(r"^(#{1,6}) (.*)", line):
            n = len(m.group(1))
            head = re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(m.group(2)))  # outside the f-string: 3.11 runtimes
            out.append(f"<h{n}>{head}</h{n}>")
        elif line.strip():
            out.append(f"<p>{esc}</p>")
    return "".join(out) + ("</ul>" if in_list else "")


def request_for(draft: dict, cfg: dict) -> tuple[str, dict]:
    """(url path, JSON body) that publishing this draft sends."""
    wb, p = cfg.get("writeback") or {}, draft["payload"]
    evidence = ("\n\nEvidence (intelgraph): " + ", ".join(p["evidence"])) if p.get("evidence") else ""
    if draft["kind"] == "page":
        space_id = p.get("space") or wb.get("confluence_space_id", "")
        if not str(space_id).isdigit():
            raise ValueError("pages need a numeric Confluence space id: set writeback.confluence_space_id")
        body = {"spaceId": space_id, "status": "current", "title": p["title"],
                "body": {"representation": "storage", "value": _storage(p["body"] + evidence)}}
        if p.get("parent_page"):
            body["parentId"] = p["parent_page"]
        return "/wiki/api/v2/pages", body
    fields = {"project": {"key": p.get("project") or wb.get("jira_project", "")}, "summary": p["title"],
              "issuetype": {"name": "Epic" if draft["kind"] == "epic" else "Story"},
              "description": _adf(p["body"] + evidence)}
    if p.get("parent"):
        fields["parent"] = {"key": p["parent"]}
    return "/rest/api/3/issue", {"fields": fields}


def decide(store: Store, draft_id: int, verdict: str, by: str, cfg: dict) -> dict:
    """approve -> publish (if write-back is enabled); reject -> closed. Returns the draft's outcome."""
    row = next((d for d in drafts(store) if d["id"] == draft_id), None)
    if not row:
        raise KeyError(f"draft {draft_id}")
    if row["status"] != "proposed":
        raise ValueError(f"draft {draft_id} is already {row['status']}")
    if verdict not in ("approve", "reject"):
        raise ValueError("verdict must be approve or reject")
    try:
        path, body = request_for(row, cfg)
        problem = ""
    except ValueError as e:
        if verdict == "approve" and enabled(cfg):
            raise  # can't publish: leave it proposed and say why
        path, body, problem = "", {}, str(e)
    status, result = ("rejected", "") if verdict == "reject" else ("approved", "")
    if verdict == "approve" and enabled(cfg):
        base = (cfg.get("jira") or {}).get("url", "") if path.startswith("/rest") else (
            (cfg.get("confluence") or {}).get("url") or (cfg.get("jira") or {}).get("url", ""))
        try:
            resp = post_json(base.rstrip("/") + path, body, basic(os.environ["ATLASSIAN_WRITE_EMAIL"],
                                                                 os.environ["ATLASSIAN_WRITE_TOKEN"]), retries=1)
            status = "published"
            result = resp.get("key") or ((resp.get("_links") or {}).get("base", "") + (resp.get("_links") or {}).get("webui", "")) \
                or str(resp.get("id", ""))
        except RuntimeError as e:
            status, result = "failed", str(e)[:500]
    store.db.execute("UPDATE st.drafts SET status=?, decided_by=?, decided_at=?, result=? WHERE id=?",
                     (status, by, _now(), result, draft_id))
    store.commit()
    out = {"id": draft_id, "status": status, "result": result}
    if status == "approved":
        out["note"] = "write-back is off: nothing was created. " + (
            f"Publishing would fail: {problem}" if problem else "This is the request that would be sent.")
        out["request"] = {"path": path, "body": body}
    return out


def enabled(cfg: dict) -> bool:
    return (os.environ.get("INTELGRAPH_WRITEBACK") == "1" and bool((cfg.get("writeback") or {}).get("enabled"))
            and bool(os.environ.get("ATLASSIAN_WRITE_EMAIL")) and bool(os.environ.get("ATLASSIAN_WRITE_TOKEN")))
