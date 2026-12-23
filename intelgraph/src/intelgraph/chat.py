"""Slack and Microsoft Teams messages that name a ticket or a file: decisions made in chat.

Only messages that mention a known Jira key or name a file in the graph are kept; everything else
in a channel is ignored. Each channel is its own access scope (acl chat:<source>:<channel>), so an
INTELGRAPH_ALLOW list or a user's allow list can hide it.
Slack: conversations.history with SLACK_BOT_TOKEN (scope channels:history), or the Events API.
Teams: Microsoft Graph channel messages with MS_GRAPH_TOKEN (ChannelMessage.Read.All), polled.
"""
import os
import re
from datetime import datetime, timezone
from html import unescape

from .gitlog import keys_in
from .net import get_json
from .store import Store

DECISION = re.compile(r"\b(decided|decision|we will|we'll go with|agreed|going with|let's go with|final call)\b", re.I)
PATHLIKE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.\w{1,5})\b")


def slack_fetch(channel: str, oldest: str | None = None, limit: int = 1000) -> list[dict]:
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise RuntimeError("set SLACK_BOT_TOKEN to read Slack channels")
    params = {"channel": channel, "limit": 200}
    if oldest:
        params["oldest"] = str(datetime.fromisoformat(oldest).timestamp())
    out, cursor = [], None
    while len(out) < limit:
        if cursor:
            params["cursor"] = cursor
        page = get_json("https://slack.com/api/conversations.history", params, {"Authorization": f"Bearer {token}"})
        if not page.get("ok"):
            raise RuntimeError(f"Slack: {page.get('error', 'unknown error')}")
        out += [slack_message(channel, m) for m in page.get("messages", []) if m.get("text")]
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return out[:limit]


def slack_message(channel: str, m: dict) -> dict:
    ts = m.get("ts", "0")
    return {"source": "slack", "channel": channel, "id": ts, "author": m.get("user", ""),
            "at": datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds"),
            "text": m.get("text", ""), "url": f"https://slack.com/archives/{channel}/p{ts.replace('.', '')}"}


def teams_fetch(team: str, channel: str, since: str | None = None, limit: int = 500) -> list[dict]:
    token = os.environ.get("MS_GRAPH_TOKEN")
    if not token:
        raise RuntimeError("set MS_GRAPH_TOKEN (ChannelMessage.Read.All) to read Teams channels")
    url = f"https://graph.microsoft.com/v1.0/teams/{team}/channels/{channel}/messages"
    out, params = [], {"$top": 50}
    while url and len(out) < limit:
        page = get_json(url, params, {"Authorization": f"Bearer {token}"})
        params = None
        for m in page.get("value", []):
            at = m.get("lastModifiedDateTime") or m.get("createdDateTime") or ""
            if since and at < since:
                continue
            text = re.sub(r"<[^>]+>", " ", unescape((m.get("body") or {}).get("content", "")))
            out.append({"source": "teams", "channel": channel, "id": m["id"], "at": at, "text": text.strip(),
                        "author": ((m.get("from") or {}).get("user") or {}).get("displayName", ""), "url": m.get("webUrl", "")})
        url = page.get("@odata.nextLink")
    return out[:limit]


def load(store: Store, messages: list[dict], projects: set[str]) -> int:
    """Keep the messages that point at something in the graph; returns how many were kept."""
    files = [f["id"] for f in store.nodes(kind="file") if "@" not in f["attrs"].get("repo", "")]
    kept = 0
    for m in messages:
        keys = keys_in(m["text"], projects)
        paths = {}
        for p in PATHLIKE.findall(m["text"]):
            hits = [f for f in files if f.endswith(":" + p) or f.endswith("/" + p)]
            if len(hits) == 1:
                paths[p] = hits[0]
        if not keys and not paths:
            continue
        mid = f"msg:{m['source']}:{m['channel']}:{m['id']}"
        store.add_node(mid, "message", m["text"][:90], text=m["text"][:4000], acl=f"chat:{m['source']}:{m['channel']}",
                       source=m["source"], channel=m["channel"], author=m.get("author", ""), at=m.get("at", ""),
                       url=m.get("url", ""), decision=bool(DECISION.search(m["text"])))
        for key in keys:
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(mid, f"jira:{key}", "mentions", evidence=f"message mentions {key}")  # never the text
        for p, fid in paths.items():
            store.add_edge(mid, fid, "names_code", evidence=f"message names {p}")
        kept += 1
    store.commit()
    return kept
