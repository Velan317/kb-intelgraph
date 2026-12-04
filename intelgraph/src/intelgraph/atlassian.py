"""Minimal read-only Atlassian Cloud REST client shared by the Jira and Confluence modules.

Auth: ATLASSIAN_EMAIL + ATLASSIAN_API_TOKEN (basic auth). Only GET is ever sent.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .net import OPENER


def get_json(url: str, params: dict | None = None, retries: int = 3) -> dict:
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    email, token = os.environ.get("ATLASSIAN_EMAIL"), os.environ.get("ATLASSIAN_API_TOKEN")
    if not (email and token):
        raise RuntimeError("set ATLASSIAN_EMAIL and ATLASSIAN_API_TOKEN, or use the --*-json export options")
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
    for attempt in range(retries):
        try:
            with OPENER.open(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or attempt == retries - 1:
                raise RuntimeError(f"GET {url} -> HTTP {e.code}") from e
            time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
        except urllib.error.URLError as e:
            if attempt == retries - 1:
                raise RuntimeError(f"GET {url} failed: {e.reason}") from e
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def adf_text(node) -> str:
    """Flatten Atlassian Document Format (Jira descriptions) to plain text."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if node.get("type") == "text":
            return node.get("text", "")
        if node.get("type") == "inlineCard":
            return " " + node.get("attrs", {}).get("url", "") + " "
        inner = "".join(adf_text(c) for c in node.get("content", []))
        return inner + ("\n" if node.get("type") in ("paragraph", "heading", "listItem") else "")
    if isinstance(node, list):
        return "".join(adf_text(c) for c in node)
    return ""
