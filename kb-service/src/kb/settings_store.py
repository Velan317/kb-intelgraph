"""Where the Settings page keeps its sources, and the rules every value must pass before it is stored or used.

Trust model: only an admin (web_settings) can write, but the browser is still untrusted input, so every
value is validated here on write AND again before it is turned into a request or a build config (the
stored document could have been edited on disk or in the secret scope). The page never supplies an API
base: Atlassian hosts are limited to *.atlassian.net or hosts the deployer lists in KB_SOURCE_HOSTS, and
the GitHub API base comes from GITHUB_API_URL. Tokens live apart from the config, are never returned
by any route, and reach the graph build only through the child process's environment.

Two backends, chosen at startup:
  local       <data>/settings/sources.json + secrets.json, directory 0700, files 0600, written atomically.
  Databricks  a secret scope (env KB_SOURCES_SCOPE): config under key "sources-config", tokens under their
              own keys. NOT YET RUN AGAINST A REAL WORKSPACE: written to the installed databricks-sdk's
              signatures (secrets.put_secret / get_secret / delete_secret) and tested with a fake client only.
              The app's service principal needs WRITE on the scope (databricks secrets put-acl); the build job needs READ.
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_KEY = "sources-config"
DISABLED_KEY = "disabled-agents"
TOKEN_KEYS = {"atlassian": "atlassian-api-token", "github": "github-token"}
SOURCES = ("atlassian", "confluence", "jira", "github")
SPACE = re.compile(r"~?[A-Za-z0-9_-]{1,64}")
PROJECT = re.compile(r"[A-Z][A-Z0-9_]{1,19}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,100}")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
MAX_LIST = 20


def _dots(s: str) -> bool:
    return not s.strip(".")  # "." and ".." would walk the API path


def _keys(values, pattern: re.Pattern, what: str) -> list[str]:
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"{what} must be a list of text values")
    out = list(dict.fromkeys(v.strip() for v in values))
    if len(out) > MAX_LIST or any(not pattern.fullmatch(v) for v in out):
        raise ValueError(f"{what}: up to {MAX_LIST}, each like {pattern.pattern}")
    return out


def clean_url(value) -> str:
    """https://<site>.atlassian.net (or an allow-listed host) and nothing else; returns the normalised URL."""
    v = value.strip() if isinstance(value, str) else ""
    if not v or not v.isascii() or not v.isprintable() or any(c in v for c in " \\@"):
        raise ValueError("site URL must look like https://yoursite.atlassian.net")
    try:
        u = urlsplit(v)
        host, port = (u.hostname or ""), u.port
    except ValueError:
        raise ValueError("site URL must look like https://yoursite.atlassian.net")
    allowed = {h.strip().lower() for h in os.environ.get("KB_SOURCE_HOSTS", "").split(",") if h.strip()}
    if (u.scheme != "https" or port is not None or u.netloc.lower() != host or u.path not in ("", "/") or u.query
            or u.fragment or not HOST.fullmatch(host)):
        raise ValueError("site URL must be https://<host> only: no port, path, query or login in it")
    if not (host.endswith(".atlassian.net") and len(host) > len(".atlassian.net")) and host not in allowed:
        raise ValueError("that host is not allowed: use your *.atlassian.net site")
    return "https://" + host


def clean_token(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isascii() \
            or not value.isprintable() or any(c.isspace() for c in value):
        raise ValueError("token must be 1-512 printable characters with no spaces")
    return value


def clean_source(name: str, body) -> dict:
    """The stored shape of one source, from untrusted input. Unknown fields are dropped, never kept."""
    if not isinstance(body, dict):
        raise ValueError("send a JSON object")
    if name == "atlassian":
        email = body.get("email")
        if not isinstance(email, str) or len(email.strip()) > 254 or not EMAIL.fullmatch(email.strip()) \
                or not email.isprintable():
            raise ValueError("email must look like name@company.com (254 characters at most)")
        return {"url": clean_url(body.get("url")), "email": email.strip()}
    if name == "confluence":
        spaces = _keys(body.get("spaces"), SPACE, "space keys")
        if not spaces:
            raise ValueError("give at least one space key")
        return {"spaces": spaces, "titles_open": body.get("titles_open") is True, "titles_only": body.get("titles_only") is True}
    if name == "jira":
        jql = body.get("jql")
        if not isinstance(jql, str) or not 1 <= len(jql.strip()) <= 1000 or not jql.isprintable():
            raise ValueError("JQL must be 1-1000 characters on one line")
        return {"jql": jql.strip(), "project_keys": _keys(body.get("project_keys", []), PROJECT, "project keys"),
                "titles_open": body.get("titles_open") is True}
    if name == "github":
        repos, seen = body.get("repos"), set()
        if not isinstance(repos, list) or not 1 <= len(repos) <= MAX_LIST:
            raise ValueError(f"give 1-{MAX_LIST} repositories")
        out = []
        for r in repos:
            if not isinstance(r, dict) or not all(isinstance(r.get(k), str) for k in ("name", "github", "branch")):
                raise ValueError("each repository needs name, github and branch")
            n, g, b = r["name"].strip(), r["github"].strip(), r["branch"].strip()
            if not REPO.fullmatch(g) or any(_dots(p) for p in g.split("/")):
                raise ValueError(f"repository {g[:40]!r} must look like owner/name")
            if not BRANCH.fullmatch(b) or ".." in b:
                raise ValueError(f"branch {b[:40]!r} is not a valid branch name")
            if not NAME.fullmatch(n) or _dots(n):
                raise ValueError(f"short name {n[:40]!r} may use letters, digits, . _ - (64 at most)")
            if n in seen:
                raise ValueError(f"short name {n!r} is used twice")
            seen.add(n)
            out.append({"name": n, "github": g, "branch": b})
        return {"repos": out}
    raise ValueError("unknown source")


def clean_config(doc) -> dict:
    """A whole stored document, checked again before it is used for a request or a build."""
    doc = doc if isinstance(doc, dict) else {}
    return {n: clean_source(n, doc[n]) for n in SOURCES if n in doc}


def _quote(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid TOML basic string; values are printable-only


def to_toml(config: dict, db_path, workdir) -> str:
    """The intelgraph config for this document. GitHub repos are `remote = true`: read through the API, never cloned."""
    c = clean_config(config)
    out = [f"db = {_quote(str(db_path))}", f"workdir = {_quote(str(workdir))}"]
    keys = c.get("jira", {}).get("project_keys", [])
    out.append("project_keys = [" + ", ".join(_quote(k) for k in keys) + "]")
    for r in c.get("github", {}).get("repos", []):
        out += ["", "[[repos]]", f"name = {_quote(r['name'])}", "remote = true", f"github = {_quote(r['github'])}",
                f"branch = {_quote(r['branch'])}"]
    url = c.get("atlassian", {}).get("url", "")
    if "jira" in c:
        out += ["", "[jira]", f"url = {_quote(url)}", f"jql = {_quote(c['jira']['jql'])}"]
    if "confluence" in c:
        out += ["", "[confluence]", f"url = {_quote(url)}",
                "spaces = [" + ", ".join(_quote(s) for s in c["confluence"]["spaces"]) + "]"]
        if c["confluence"].get("titles_only"):
            out.append("index_body = false")  # the page text is read for links, then dropped
    return "\n".join(out) + "\n"


def _atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    path.chmod(0o600)


class SettingsStore:
    """Config + tokens behind one interface. `scope` set = Databricks backend; `workspace` makes its client."""

    def __init__(self, directory: Path | None = None, scope: str = "", workspace=None):
        self.scope, self._workspace, self._lock = scope, workspace, threading.Lock()
        self.dir = Path(directory) if directory else None
        if not scope:
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.dir.chmod(0o700)

    @classmethod
    def from_env(cls, directory: Path, workspace=None) -> "SettingsStore":
        return cls(directory, os.environ.get("KB_SOURCES_SCOPE", ""), workspace)

    # -- backend: one string per key, None when absent
    def _secrets(self):
        if self._workspace is None:
            from databricks.sdk import WorkspaceClient
            self._workspace = WorkspaceClient
        return self._workspace().secrets

    def _read(self, key: str) -> str | None:
        if self.scope:
            from databricks.sdk.errors import NotFound
            try:
                return base64.b64decode(self._secrets().get_secret(self.scope, key).value).decode()  # the API returns base64
            except NotFound:
                return None
        path = self.dir / ("sources.json" if key == CONFIG_KEY else "secrets.json")
        try:
            text = path.read_text()
        except FileNotFoundError:
            return None
        return text if key == CONFIG_KEY else json.loads(text).get(key)

    def _write(self, key: str, value: str | None) -> None:
        if self.scope:
            from databricks.sdk.errors import NotFound
            try:
                if value is None:
                    self._secrets().delete_secret(self.scope, key)
                else:
                    self._secrets().put_secret(self.scope, key, string_value=value)
            except NotFound:
                pass  # deleting what is not there
            return
        if key == CONFIG_KEY:
            return _atomic(self.dir / "sources.json", value or "{}")
        path = self.dir / "secrets.json"
        have = json.loads(path.read_text()) if path.exists() else {}
        if value is None:
            have.pop(key, None)
        else:
            have[key] = value
        _atomic(path, json.dumps(have))

    # -- what the rest of the service uses
    def config(self) -> dict:
        try:
            return clean_config(json.loads(self._read(CONFIG_KEY) or "{}"))
        except ValueError:
            return {}  # a damaged document reads as "nothing connected" rather than being half-used

    def save(self, name: str, section: dict | None, token: str | None = None) -> None:
        """Replace one source's config (None removes it); a token of None leaves the stored one alone."""
        with self._lock:
            doc = self.config()
            if section is None:
                doc.pop(name, None)
            else:
                doc[name] = section
            self._write(CONFIG_KEY, json.dumps(doc))
            if token is not None:
                self._write(TOKEN_KEYS[name], token)

    def disconnect(self, name: str) -> None:
        with self._lock:
            doc = self.config()
            for n in (("atlassian", "confluence", "jira") if name == "atlassian" else (name,)):
                doc.pop(n, None)
            self._write(CONFIG_KEY, json.dumps(doc))
            if name in TOKEN_KEYS:
                self._write(TOKEN_KEYS[name], None)

    def disabled_agents(self) -> list[str]:
        """Agents an admin switched off. A damaged value raises ValueError: the caller keeps its last known list."""
        v = json.loads(self._read(DISABLED_KEY) or "[]")
        if not isinstance(v, list) or not all(isinstance(n, str) for n in v):
            raise ValueError("damaged disabled-agent list")
        return v

    def set_agent_disabled(self, name: str, off: bool) -> None:
        with self._lock:
            cur = set(self.disabled_agents())
            (cur.add if off else cur.discard)(name)
            self._write(DISABLED_KEY, json.dumps(sorted(cur)))

    def token(self, name: str) -> str | None:
        return self._read(TOKEN_KEYS[name]) or None

    def secret_values(self) -> list[str]:
        return [t for t in (self.token(n) for n in TOKEN_KEYS) if t]
