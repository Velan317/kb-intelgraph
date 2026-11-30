"""Dependency pins: resolve each repo's imports to the exact version of another repo it runs.

Ecosystems: Python (pyproject.toml, requirements.txt; wheels), npm (package.json; `npm pack`
tarballs) and Go (go.mod; vendor/). A repo that pins `dist==X` while the provider's source is at Y
is resolved against the pinned artifact committed in the consumer repo (the code it actually
installs). With no artifact, imports fall back to the provider's current source and a note says
the link may be inaccurate.
"""
import hashlib
import json
import re
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(==|>=|~=|<=|>|<|!=)?\s*([0-9][^;,\s]*)?")
EXACT_NPM = re.compile(r"^=?v?(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)$")
GO_REQ = re.compile(r"^\s*(?:require\s+)?([\w.-]+(?:/[\w.~-]+)+)\s+(v[\w.+-]+)", re.M)
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def packages(root: Path) -> list[str]:
    """Top-level importable Python packages: src/<pkg>/__init__.py, else <pkg>/__init__.py."""
    base = root / "src" if (root / "src").is_dir() else root
    return sorted(p.parent.name for p in base.glob("*/__init__.py"))


def _git_tag(repo: Path) -> str:
    p = subprocess.run(["git", "describe", "--tags", "--abbrev=0"], cwd=repo, capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def manifests(repo: Path) -> dict:
    """What a repo provides and what it depends on, per ecosystem.
    Returns {"provides": [(key, version, info)], "deps": [(key, op, version)]} with keys like
    "py:agent-kit", "npm:@acme/kit", "go:github.com/acme/kit"."""
    provides, deps = [], []
    f = repo / "pyproject.toml"
    if f.is_file():
        try:
            proj = tomllib.loads(f.read_text()).get("project", {})
        except tomllib.TOMLDecodeError:
            proj = {}
        if proj.get("name"):
            provides.append((f"py:{norm(proj['name'])}", str(proj.get("version", "")), {"packages": packages(repo)}))
        for d in proj.get("dependencies", []):
            if m := REQ.match(d):
                deps.append((f"py:{norm(m.group(1))}", m.group(2), m.group(3)))
    f = repo / "requirements.txt"
    if f.is_file():
        for line in f.read_text(errors="replace").splitlines():
            line = line.split("#")[0].strip()
            if line and not line.startswith("-") and (m := REQ.match(line)):
                deps.append((f"py:{norm(m.group(1))}", m.group(2), m.group(3)))
    f = repo / "package.json"
    if f.is_file():
        try:
            pkg = json.loads(f.read_text())
        except json.JSONDecodeError:
            pkg = {}
        if pkg.get("name"):
            provides.append((f"npm:{pkg['name']}", str(pkg.get("version", "")), {}))
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            for name, spec in (pkg.get(section) or {}).items():
                m = EXACT_NPM.match(str(spec).strip())
                deps.append((f"npm:{name}", "==" if m else "range", m.group(1) if m else str(spec)))
    f = repo / "go.mod"
    if f.is_file():
        text = f.read_text(errors="replace")
        if m := re.search(r"^module\s+(\S+)", text, re.M):
            provides.append((f"go:{m.group(1)}", _git_tag(repo) if (repo / ".git").exists() else "", {}))
        own = m.group(1) if m else ""
        for mod, ver in GO_REQ.findall(text):
            if mod != own:
                deps.append((f"go:{mod}", "==", ver))
    return {"provides": provides, "deps": deps}


def find_wheel(repo: Path, dist: str, version: str) -> Path | None:
    for w in sorted(repo.glob("*.whl")) + sorted(repo.glob("*/*.whl")):
        parts = w.name.split("-")  # PEP 427: {dist}-{version}(-{build})?-{python}-{abi}-{platform}.whl
        if len(parts) >= 5 and norm(parts[0]) == dist and parts[1] == version:
            return w
    return None


def find_tarball(repo: Path, name: str, version: str) -> Path | None:
    stem = name.lstrip("@").replace("/", "-") + f"-{version}.tgz"  # npm pack naming
    for t in [repo / stem, *repo.glob(f"*/{stem}")]:
        if t.is_file():
            return t
    return None


def find_vendored(repo: Path, module: str, version: str) -> Path | None:
    d = repo / "vendor" / module
    mods = repo / "vendor" / "modules.txt"
    if d.is_dir() and mods.is_file() and f"# {module} {version}" in mods.read_text(errors="replace"):
        return d
    return None


def _marker_ok(dest: Path, digest: str) -> bool:
    marker = dest / ".snapshot-sha"
    return marker.is_file() and marker.read_text() == digest


def extract_wheel(wheel: Path, dest: Path) -> Path:
    """Unpack once per wheel content; zipfile strips absolute and '..' member paths."""
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()[:16]
    if _marker_ok(dest, digest):
        return dest
    with zipfile.ZipFile(wheel) as z:
        for m in z.namelist():
            if m.endswith(".py") and ".dist-info/" not in m:
                z.extract(m, dest)
    (dest / ".snapshot-sha").write_text(digest)
    return dest


def extract_tarball(tgz: Path, dest: Path) -> Path:
    """Unpack the JS/TS sources of an npm tarball (package/...) once per content."""
    digest = hashlib.sha256(tgz.read_bytes()).hexdigest()[:16]
    if _marker_ok(dest, digest):
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tgz) as t:
        for m in t.getmembers():
            if m.isfile() and m.name.startswith("package/") and m.name.endswith(JS_EXT + ("package.json",)):
                m.name = m.name[len("package/"):]
                t.extract(m, dest, filter="data")  # the data filter refuses absolute paths, '..' and links
    (dest / ".snapshot-sha").write_text(digest)
    return dest


def plan(repos: list[tuple[Path, str]], work: Path, known: dict | None = None) -> dict:
    """Work out, for every consumer repo, which loaded repo (or pinned snapshot) each dependency
    resolves to. `known` carries providers from earlier builds (graph meta), so a single-repo build
    still resolves against repos that aren't checked out on this machine.
    Returns {"resolve": {consumer: {py_package: provider}}, "targets": {consumer: {dep_key: provider}},
             "extra": {snapshot_name: dir}, "providers": {dep_key: {...}}, "notes": [...]}"""
    providers = {(k if ":" in k else f"py:{k}"): v for k, v in (known or {}).items()}
    found = {name: manifests(path) for path, name in repos}
    for (path, name) in repos:
        for key, version, info in found[name]["provides"]:
            providers[key] = {"repo": name, "version": version, **info}
    resolve, targets, extra, notes, seen = {}, {}, {}, [], {}
    for path, name in repos:
        for key, op, ver in found[name]["deps"]:
            prov = providers.get(key)
            if not prov or prov["repo"] == name:
                continue
            target, eco, dist = prov["repo"], key.split(":", 1)[0], key.split(":", 1)[1]
            if op == "==" and ver and prov.get("version") and ver != prov["version"]:
                snap = {"py": lambda: find_wheel(path, dist, ver), "npm": lambda: find_tarball(path, dist, ver),
                        "go": lambda: find_vendored(path, dist, ver)}[eco]()
                if snap:
                    target = f"{prov['repo']}@{ver}"
                    digest = hashlib.sha256(snap.read_bytes()).hexdigest() if snap.is_file() else str(snap)
                    if target in seen and seen[target] != digest:
                        notes.append(f"{name}: its {dist} {ver} copy differs from another repo's copy of the same version")
                    seen.setdefault(target, digest)
                    dest = work / "versions" / target
                    extra.setdefault(target, extract_wheel(snap, dest) if eco == "py" else
                                     extract_tarball(snap, dest) if eco == "npm" else snap)
                    notes.append(f"{name} pins {dist}=={ver} ({prov['repo']} source is {prov['version']}): "
                                 f"imports resolved against the pinned {'wheel' if eco == 'py' else 'tarball' if eco == 'npm' else 'vendored copy'}")
                else:
                    notes.append(f"{name} pins {dist}=={ver} but {prov['repo']} is at {prov['version']} and no {ver} "
                                 f"copy was found in {name}: imports point at {prov['version']} and may be inaccurate")
            targets.setdefault(name, {})[key] = target
            for pkg in prov.get("packages", []):
                resolve.setdefault(name, {})[pkg] = target
    for snap_name in extra:  # a snapshot's own imports of its package resolve to itself
        provider = snap_name.split("@")[0]
        for key, p in providers.items():
            if p["repo"] == provider:
                targets.setdefault(snap_name, {})[key] = snap_name
                resolve.setdefault(snap_name, {}).update({pkg: snap_name for pkg in p.get("packages", [])})
    return {"resolve": resolve, "targets": targets, "extra": extra, "providers": providers, "notes": notes}


def dumps(providers: dict) -> str:
    return json.dumps(providers, sort_keys=True)
