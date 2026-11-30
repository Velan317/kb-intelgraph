"""Webhook receivers: verify who sent it, then turn the event into a job. Never trusts a payload's
content beyond ids: the job re-reads the item from its source with the server's own credentials.

Each source is off until its secret is set (unsigned requests are always refused):
  GitHub      INTELGRAPH_GITHUB_SECRET      X-Hub-Signature-256 (HMAC-SHA256 of the body)
  Jira        INTELGRAPH_JIRA_SECRET        X-Hub-Signature (Jira Cloud webhook secret) or X-Intelgraph-Secret
  Confluence  INTELGRAPH_CONFLUENCE_SECRET  X-Hub-Signature or X-Intelgraph-Secret (Automation web request)
  Jenkins     INTELGRAPH_JENKINS_SECRET     X-Intelgraph-Secret
  Gerrit      INTELGRAPH_GERRIT_SECRET      X-Intelgraph-Secret, or ?secret= (the webhooks plugin cannot set headers)
  Slack       SLACK_SIGNING_SECRET          X-Slack-Signature over v0:timestamp:body, max 5 minutes old
"""
import hashlib
import hmac
import json
import os
import re
import time

from .chat import slack_message
from .config import repo_by

SECRETS = {"github": "INTELGRAPH_GITHUB_SECRET", "jira": "INTELGRAPH_JIRA_SECRET",
           "confluence": "INTELGRAPH_CONFLUENCE_SECRET", "jenkins": "INTELGRAPH_JENKINS_SECRET",
           "gerrit": "INTELGRAPH_GERRIT_SECRET", "slack": "SLACK_SIGNING_SECRET"}
JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")


class Rejected(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def _eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _hmac(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(source: str, headers: dict, body: bytes, query: dict) -> None:
    env = SECRETS.get(source)
    if not env:
        raise Rejected(404, f"no webhook for {source!r}")
    secret = os.environ.get(env, "")
    if not secret:
        raise Rejected(403, f"{source} webhooks are off: set {env}")
    h = {k.lower(): v for k, v in headers.items()}
    if source == "slack":
        ts = h.get("x-slack-request-timestamp", "0")
        if not ts.isdigit() or abs(time.time() - int(ts)) > 300:
            raise Rejected(403, "stale or missing Slack timestamp")
        want = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        if not _eq(h.get("x-slack-signature", ""), want):
            raise Rejected(403, "bad Slack signature")
        return
    sig = h.get("x-hub-signature-256") or h.get("x-hub-signature") or ""
    if sig and _eq(sig, _hmac(secret, body)):
        return
    if source != "github" and (_eq(h.get("x-intelgraph-secret", ""), secret)
                               or (source == "gerrit" and _eq(query.get("secret", ""), secret))):
        return
    raise Rejected(403, "bad or missing signature")


def jobs_for(source: str, headers: dict, payload: dict, cfg: dict) -> tuple[list[tuple], dict | None]:
    """The jobs an event asks for, and (Slack) an immediate reply."""
    h = {k.lower(): v for k, v in headers.items()}
    if source == "github":
        event = h.get("x-github-event", "")
        full = (payload.get("repository") or {}).get("full_name", "")
        r = repo_by(cfg, github=full)
        if event == "ping" or not r:
            return [], None
        if event == "push" and payload.get("ref") == f"refs/heads/{r['branch']}":
            return [("repo", r["name"])], None
        if event in ("pull_request", "pull_request_review", "pull_request_review_comment"):
            n = (payload.get("pull_request") or {}).get("number")
            return ([("pr", full, int(n))] if n else []), None
        return [], None
    if source == "jira":
        issue = payload.get("issue") or {}
        key = str(issue.get("key") or payload.get("key") or "")
        if not JIRA_KEY.match(key):
            return [], None
        event = str(payload.get("webhookEvent") or payload.get("event") or "")
        return [("jira", key, "deleted" in event)], None
    if source == "confluence":
        page = payload.get("page") or payload.get("content") or {}
        pid = str(page.get("id") or payload.get("pageId") or payload.get("id") or "")
        if not pid.isdigit():
            return [], None
        event = str(payload.get("event") or payload.get("eventType") or payload.get("webhookEvent") or "").lower()
        return [("conf", pid, any(w in event for w in ("remov", "trash", "delet")))], None
    if source == "jenkins":
        if "build" in payload:  # Notification plugin shape
            b = payload["build"]
            if b.get("phase") not in ("COMPLETED", "FINALIZED"):
                return [], None
            job = "/".join(re.findall(r"job/([^/]+)", payload.get("url", ""))) or payload.get("name", "")
            number = b.get("number")
        else:  # our documented `curl` from a pipeline's post step
            job, number = payload.get("job", ""), payload.get("number")
        return ([("jenkins", job, int(number))] if job and str(number).isdigit() else []), None
    if source == "gerrit":
        change = payload.get("change") or {}
        if payload.get("type") not in ("patchset-created", "change-merged", "comment-added", "change-abandoned"):
            return [], None
        n, project = change.get("number"), change.get("project", "")
        return ([("gerrit", project, int(n))] if project and str(n).isdigit() else []), None
    if source == "slack":
        if payload.get("type") == "url_verification":
            return [], {"challenge": payload.get("challenge", "")}
        ev = payload.get("event") or {}
        channels = (cfg.get("slack") or {}).get("channels", [])
        if ev.get("type") == "message" and ev.get("channel") in channels and ev.get("text"):
            return [("chat", json.dumps(slack_message(ev["channel"], ev)))], None
        return [], None
    return [], None


def handle(source: str, headers: dict, body: bytes, query: dict, cfg: dict, jobs) -> tuple[int, dict]:
    try:
        verify(source, headers, body, query)
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise Rejected(400, "payload must be a JSON object")
        todo, reply = jobs_for(source, headers, payload, cfg)
    except Rejected as e:
        return e.code, {"error": str(e)}
    except json.JSONDecodeError:
        return 400, {"error": "payload must be JSON"}
    if reply:
        return 200, reply
    queued = [list(j[:3]) for j in todo if jobs.put(j)]
    return 202, {"queued": queued, "ignored": not todo}
