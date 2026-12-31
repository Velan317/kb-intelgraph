"""Confluence module: pages, their hierarchy, and the Jira issues they point at.

Live: Confluence Cloud REST v2 (spaces/{id}/pages, body-format=storage, cursor paging).
Offline: a JSON file of pages in the same v2 shape.
Jira references come from the Jira macro's key parameter and /browse/KEY links in the page.
"""
import builtins
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from .atlassian import get_json
from .gitlog import KEY
from .store import Store

MACRO_KEY = re.compile(r'<ac:parameter ac:name="key">\s*([A-Z][A-Z0-9]{1,9}-\d+)\s*</ac:parameter>')
BROWSE = re.compile(r"/browse/([A-Z][A-Z0-9]{1,9}-\d+)")
CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
INLINE_CODE = re.compile(r"<code>(.*?)</code>", re.S)
MD_CODE = re.compile(r"```[^\n]*\n(.*?)```|`([^`\n]+)`", re.S)  # pages exported or fetched as Markdown
CODE_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|ts|tsx|js|jsx|go|java|kt|rb|rs|cs|sql|tf|ya?ml|sh))\b")
CODE_NAME = re.compile(r"\b(?:def |class |func |function )?([A-Za-z_][A-Za-z0-9_]{3,})\s*\(|\b(?:def|class|func|function) ([A-Za-z_][A-Za-z0-9_]{3,})")
PY_MODULE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)+)", re.M)
HTML_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1\s*>", re.S | re.I)
MD_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t#]*$", re.M)
FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)  # a "# comment" in Markdown code is no heading
# Every code container in storage HTML; whatever is inside is never a heading, whatever it looks like.
STORAGE_CODE = re.compile(r"<(pre|code|ac:plain-text-body)\b[^>]*>.*?(?:</\1\s*>|\Z)"
                          r'|<ac:structured-macro\b[^>]*ac:name="(?:code|noformat)"[^>]*>.*?(?:</ac:structured-macro\s*>|\Z)', re.S | re.I)
IS_HTML = re.compile(r"<(?:p|h[1-6]|pre|code|div|span|table|ul|ol|li|br|strong|em|a|ac:[\w-]+|ri:[\w-]+)\b", re.I)
COMMON = set(dir(builtins)) | {"self", "this", "return", "print", "assert", "range", "super", "main", "test", "init", "setup"}


def _space(base_url: str, space_key: str) -> dict:
    spaces = get_json(base_url.rstrip("/") + "/wiki/api/v2/spaces", {"keys": space_key}).get("results", [])
    if not spaces:
        raise RuntimeError(f"Confluence space {space_key!r} not found or not visible")
    return spaces[0]


def _pages_url(base_url: str, space_key: str, space: dict | None = None) -> str:
    return f"{base_url.rstrip('/')}/wiki/api/v2/spaces/{(space or _space(base_url, space_key))['id']}/pages"


def live_ids(base_url: str, space_key: str) -> set[str]:
    """Ids of every page in a space right now (no bodies), to find pages deleted at the source."""
    url, params, ids = _pages_url(base_url, space_key), {"limit": 250}, set()
    while url:
        page = get_json(url, params)
        ids |= {str(p["id"]) for p in page.get("results", [])}
        nxt = (page.get("_links") or {}).get("next")
        url, params = (base_url.rstrip("/") + nxt if nxt and nxt.startswith("/wiki") else nxt), None
    return ids


def fetch(base_url: str, space_key: str, limit: int = 2000, since: str | None = None) -> list[dict]:
    """All pages in a space, or with `since` (ISO time) only pages modified since then, newest first."""
    sp = _space(base_url, space_key)  # the same call names the space: its name and link go on the space node
    url = _pages_url(base_url, space_key, sp)
    params: dict | None = {"body-format": "storage", "limit": 100, "sort": "-modified-date"}
    pages = []
    while url and len(pages) < limit:
        page = get_json(url, params)
        batch = [dict(p, spaceKey=space_key, spaceName=sp.get("name", ""), spaceWebui=(sp.get("_links") or {}).get("webui", ""))
                 for p in page.get("results", [])]
        if since:
            fresh = [p for p in batch if ((p.get("version") or {}).get("createdAt") or "9999") >= since]
            pages += fresh
            if len(fresh) < len(batch):  # sorted newest first: everything after this is older
                break
            batch = []
        pages += batch
        nxt = (page.get("_links") or {}).get("next")
        url, params = (base_url.rstrip("/") + nxt if nxt and nxt.startswith("/wiki") else nxt), None
    return add_names(base_url, pages[:limit])


def add_names(base_url: str, pages: list[dict]) -> list[dict]:
    """Page creator and last editor as display names (the v2 API returns account ids only)."""
    root, names = base_url.rstrip("/") + "/wiki", {}

    def name(aid: str) -> str:
        if aid and aid not in names:
            try:
                names[aid] = get_json(root + "/rest/api/user", {"accountId": aid}).get("displayName", aid)
            except RuntimeError:
                names[aid] = aid
        return names.get(aid, "")
    for p in pages:
        p["authorName"] = name(p.get("authorId", ""))
        if p.get("version"):
            p["version"]["authorName"] = name(p["version"].get("authorId", ""))
    return pages


def read_json(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    return data["results"] if isinstance(data, dict) else data


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out = []

    def handle_data(self, data):
        self.out.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.out.append("\n")


def storage_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    return re.sub(r"\n\s*\n+", "\n", "".join(p.out)).strip()


def headings(html: str) -> list[dict]:
    """The page's own section headings, in order, each with the anchor Confluence gives it (spaces as "-"). Storage HTML:
    h1-h6 outside code containers only; the Markdown "#" rule applies only to a body that is Markdown (no HTML tags), outside
    fences. Caps are the store's (store.map_headings): an over-long one is dropped there."""
    if IS_HTML.search(html):
        found = [storage_text(m.group(2)) for m in HTML_HEADING.finditer(STORAGE_CODE.sub("", html))]
    else:
        found = MD_HEADING.findall(FENCE.sub("", html))
    texts = dict.fromkeys(t for t in (" ".join(x.split()) for x in found) if t)
    return [{"text": t, "anchor": t.replace(" ", "-")} for t in texts]


def jira_refs(html: str) -> set[str]:
    return set(MACRO_KEY.findall(html)) | set(BROWSE.findall(html))


def code_refs(html: str) -> dict:
    """File paths and function/class names written in a page's code blocks and inline code."""
    code = "\n".join(CDATA.findall(html) + INLINE_CODE.findall(html) + [a or b for a, b in MD_CODE.findall(html)])
    names = {a or b for a, b in CODE_NAME.findall(code)} - COMMON
    paths = set(CODE_PATH.findall(code)) | {m.replace(".", "/") + ".py" for m in PY_MODULE.findall(code)}
    return {"paths": sorted(paths)[:200], "names": sorted(names)[:200]}


def load(store: Store, pages: list[dict], base_url: str = "", projects: set[str] | None = None, index_body: bool = True) -> int:
    """The body is read for links, then dropped unless the store keeps content (a local opt-in; see store.py) and
    index_body is on. What stays: title, space name, section headings, link, authors, dates, links. Readers fetch the page live under
    their own permission. One space:<key> node per space (name, link), each page -> in_space -> it."""
    base = base_url.rstrip("/")
    for p in pages:
        html = ((p.get("body") or {}).get("storage") or {}).get("value", "")
        space = p.get("spaceKey") or p.get("spaceId", "")
        space_name = p.get("spaceName") or space
        pid = f"conf:{p['id']}"
        webui = (p.get("_links") or {}).get("webui", "")
        store.add_node(f"space:{space}", "space", space_name, acl=f"confluence:{space}", key=space,
                       url=f"{base}/wiki{p.get('spaceWebui') or '/spaces/' + space}" if base else "")
        heads = headings(html)
        text = "\n".join(x for x in (p.get("title", ""), space_name, *(h["text"] for h in heads), storage_text(html) if index_body else "") if x)
        store.add_node(pid, "page", p.get("title", p["id"]), text=text, headings=heads,  # title, space name, headings: map data, findable
                       acl=f"confluence:{space}", space=space, space_name=space_name, page_id=str(p["id"]),
                       modified=(p.get("version") or {}).get("createdAt", ""), code_refs=code_refs(html),
                       created_by=p.get("authorName") or p.get("authorId", ""), created_at=p.get("createdAt", ""),
                       last_changed_by=(p.get("version") or {}).get("authorName") or (p.get("version") or {}).get("authorId", ""),
                       last_changed_at=(p.get("version") or {}).get("createdAt", ""),
                       url=f"{base_url.rstrip('/')}/wiki{webui}" if base_url and webui else "")
        store.db.execute("DELETE FROM edges WHERE src=? AND rel IN ('child_of','specifies','in_space')", (pid,))  # a re-sync replaces them
        store.add_edge(pid, f"space:{space}", "in_space")
        if p.get("parentId"):
            store.add_node(f"conf:{p['parentId']}", "page", str(p["parentId"]), acl=f"confluence:{space}", stub=True)  # a parent is in the same space
            store.add_edge(pid, f"conf:{p['parentId']}", "child_of")
        refs = jira_refs(html)
        if projects:  # plain-text keys too, but only for known projects
            refs |= {m.group(0) for m in KEY.finditer(storage_text(html)) if m.group(1) in projects}
        for key in refs:
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(pid, f"jira:{key}", "specifies", evidence=p.get("title", ""))
    store.commit()
    return len(pages)


def fetch_page(base_url: str, page_id: str) -> dict | None:
    """One page by id (webhook updates). None if it was deleted or is not visible."""
    try:
        p = get_json(f"{base_url.rstrip('/')}/wiki/api/v2/pages/{page_id}", {"body-format": "storage"})
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    if p.get("spaceId") and not p.get("spaceKey"):
        sp = get_json(f"{base_url.rstrip('/')}/wiki/api/v2/spaces/{p['spaceId']}")
        p["spaceKey"] = sp.get("key", p["spaceId"])
    return add_names(base_url, [p])[0]
