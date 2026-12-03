"""One live, read-only check per source for the Settings page's "Test connection" buttons.

Trust model: the target host, paths and credentials all come from the STORED settings (re-validated here
before each call), never from the browser. The calls are the same GETs and auth the graph build makes
(Confluence v2 spaces, Jira enhanced search, GitHub repo/branch), so a pass here means the build can read
the same thing. Redirects are not followed (so credentials never travel to another host) and the timeout
is 10 s. The result is a short sentence composed from status codes: no response body, URL or credential is
ever put in it.
"""
from __future__ import annotations

import os
from urllib.parse import quote

import httpx

from kb.settings_store import clean_config, clean_token

TIMEOUT = 10.0


def default_client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, follow_redirects=False)


def _status(code: int, what: str) -> str:
    if code == 401:
        return "Atlassian rejected the email or token" if what == "atlassian" else "GitHub rejected the token"
    if code == 403:
        return ("that account is not allowed to read this" if what == "atlassian"
                else "GitHub refused the request (no access, or the rate limit was reached)")
    if code == 404:
        return "not found at that site" if what == "atlassian" else "repository or branch not found (private repositories need a token)"
    if code == 400:
        return "the site rejected the request as malformed"
    if code == 429:
        return "the site is rate limiting requests; try again shortly"
    if 300 <= code < 400:
        return "the site redirected the request; check the site URL"
    return f"the site answered with an unexpected status ({code})" if code < 500 else f"the site had an error ({code})"


def _get(client: httpx.Client, url: str, what: str, **kw) -> tuple[httpx.Response | None, str]:
    """(response, "") on HTTP 200; (None, plain sentence) on anything else."""
    try:
        r = client.get(url, timeout=TIMEOUT, follow_redirects=False, **kw)
    except httpx.TimeoutException:
        return None, "timed out after 10 seconds"
    except httpx.TransportError:
        return None, "could not connect to that host"
    return (r, "") if r.status_code == 200 else (None, _status(r.status_code, what))


def _json(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return None


def _atlassian(doc: dict, token: str | None):
    a = doc.get("atlassian")
    if not a or not token:
        return None
    return a["url"], (a["email"], token)


def confluence(doc: dict, token: str | None, client: httpx.Client) -> dict:
    doc = clean_config(doc)
    acct = _atlassian(doc, token)
    if "confluence" not in doc or not acct:
        return {"ok": False, "detail": "Not connected: save the Atlassian account and the Confluence spaces first."}
    spaces = doc["confluence"]["spaces"]
    r, why = _get(client, acct[0] + "/wiki/api/v2/spaces", "atlassian", auth=acct[1], params={"keys": ",".join(spaces)},
                  headers={"Accept": "application/json"})
    if r is None:
        return {"ok": False, "detail": why[0].upper() + why[1:] + "."}
    body = _json(r)
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        return {"ok": False, "detail": "Signed in, but the reply was not what Confluence normally sends."}
    found = {s.get("key") for s in body["results"] if isinstance(s, dict)}
    missing = [s for s in spaces if s not in found]
    if missing:
        return {"ok": False, "detail": "Signed in, but these spaces were not found or are not visible: " + ", ".join(missing) + "."}
    return {"ok": True, "detail": "Signed in. Found " + ", ".join(spaces) + "."}


def jira(doc: dict, token: str | None, client: httpx.Client) -> dict:
    doc = clean_config(doc)
    acct = _atlassian(doc, token)
    if "jira" not in doc or not acct:
        return {"ok": False, "detail": "Not connected: save the Atlassian account and the Jira query first."}
    r, why = _get(client, acct[0] + "/rest/api/3/search/jql", "atlassian", auth=acct[1],
                  params={"jql": doc["jira"]["jql"], "maxResults": 1, "fields": "key"}, headers={"Accept": "application/json"})
    if r is None:
        return {"ok": False, "detail": ("Jira did not accept that query." if why.startswith("the site rejected") else why[0].upper() + why[1:] + ".")}
    body = _json(r)
    if not isinstance(body, dict) or not isinstance(body.get("issues"), list):
        return {"ok": False, "detail": "Signed in, but the reply was not what Jira normally sends."}
    total = body.get("total")  # the enhanced search does not always give one
    n = f"{total} matching issues" if isinstance(total, int) else ("at least one matching issue" if body["issues"] else "no matching issues")
    return {"ok": True, "detail": f"Signed in. The query runs and finds {n}."}


def github(doc: dict, token: str | None, client: httpx.Client) -> dict:
    doc = clean_config(doc)
    if "github" not in doc:
        return {"ok": False, "detail": "Not connected: save at least one repository first.", "repos": []}
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")  # deployer's, never the browser's
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + clean_token(token)
    out = []
    for r in doc["github"]["repos"]:
        resp, why = _get(client, f"{base}/repos/{r['github']}/branches/{quote(r['branch'], safe='/')}", "github", headers=headers)
        out.append({"name": r["name"], "ok": resp is not None, "detail": "Repository and branch are readable." if resp is not None else why[0].upper() + why[1:] + "."})
    bad = [o["name"] for o in out if not o["ok"]]
    return {"ok": not bad, "repos": out,
            "detail": f"All {len(out)} {'repository is' if len(out) == 1 else 'repositories are'} readable." if not bad else f"Cannot read: {', '.join(bad)}."}


PROBES = {"confluence": confluence, "jira": jira, "github": github}
