"""Tiny HTTP JSON client shared by the source modules: retries on 429/5xx, honours Retry-After.

Credentials always come from the caller (read from environment variables there), never from config
files. Sources only ever GET; POST is used for alerts and for approved write-back drafts.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never carry credentials to a different host or scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
            if (a.scheme, a.hostname, a.port) != (b.scheme, b.hostname, b.port):
                for h in ("Authorization", "Cookie"):
                    new.headers.pop(h, None)
                    new.unredirected_hdrs.pop(h, None)
        return new


OPENER = urllib.request.build_opener(_SameHostRedirect)


def request(method: str, url: str, params: dict | None = None, headers: dict | None = None,
            body: dict | list | None = None, retries: int = 3, strip_xssi: bool = False, timeout: int = 60):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Accept": "application/json", **({"Content-Type": "application/json"} if data else {}), **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    for attempt in range(retries):
        try:
            with OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                if strip_xssi and raw.startswith(")]}'"):  # Gerrit prefixes JSON to stop XSSI
                    raw = raw[4:]
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == retries - 1:
                detail = e.read()[:300].decode("utf-8", "replace") if e.fp else ""
                raise RuntimeError(f"{method} {url.split('?')[0]} -> HTTP {e.code} {detail}".strip()) from e
            time.sleep(min(60.0, float(e.headers.get("Retry-After") or 2 ** attempt)))
        except urllib.error.URLError as e:
            if attempt == retries - 1:
                raise RuntimeError(f"{method} {url.split('?')[0]} failed: {e.reason}") from e
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def get_json(url: str, params: dict | None = None, headers: dict | None = None, **kw):
    return request("GET", url, params, headers, **kw)


def post_json(url: str, body, headers: dict | None = None, **kw):
    return request("POST", url, None, headers, body=body, **kw)


def basic(user: str, secret: str) -> dict:
    import base64
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()}
