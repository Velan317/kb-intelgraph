"""MCP server: the agent-facing surface. Every tool answers under a token budget.

Two transports, same tools: stdio for one person's Claude Code (`intelgraph serve`), and
streamable HTTP at /mcp on the central server (`intelgraph central`), where each call runs as the
caller's token: their access list and roles apply. Agents can propose drafts; only a person with
the approve role can publish them (not exposed here).
"""
import json
from contextvars import ContextVar
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from . import query

# Set per HTTP request by the central server's auth middleware; None = local stdio user.
CURRENT_USER: ContextVar[dict | None] = ContextVar("intelgraph_user", default=None)

INSTRUCTIONS = """intelgraph: one graph over code, Jira, Confluence, pull requests, CI and chat.
Start with list_features or search, then feature_card (one call instead of reading many files).
Use impact before changing code, owners to find reviewers, changes for what moved recently.
Links marked INFERRED are guesses: say so when you rely on one."""


def build(app, **settings) -> FastMCP:
    mcp = FastMCP("intelgraph", instructions=INSTRUCTIONS, **settings)

    def call(method: str, path: str, max_tokens: int, **args) -> str:
        try:
            out = app.call(method, path, {k: v for k, v in args.items() if v not in (None, "")}, CURRENT_USER.get())
        except LookupError as e:
            return f"not found: {e}"
        except (PermissionError, ValueError) as e:
            return f"refused: {e}"
        text = out if isinstance(out, str) else json.dumps(out, indent=1, default=str)
        return query.clip(text, max_tokens)

    @mcp.tool()
    def list_features(max_tokens: int = 1200) -> str:
        """Every feature in the graph. draft=true means derived from code only (no Jira epic yet)."""
        return call("GET", "/api/features", max_tokens)

    @mcp.tool()
    def feature_card(feature_id: str, max_tokens: int = 600) -> str:
        """Spec pages, tickets with status, code files, entry points, owners, dependencies and gaps
        for one feature, in one call. Read this before opening any files."""
        try:
            return query.clip(app.call("GET", "/api/card", {"id": feature_id}, CURRENT_USER.get())["card"], max_tokens)
        except LookupError:
            return f"no feature {feature_id}"

    @mcp.tool()
    def search(text: str, max_tokens: int = 600) -> str:
        """Find files, features, functions, tickets and pages by text."""
        return call("GET", "/api/search", max_tokens, q=text)

    @mcp.tool()
    def locate(question: str, max_tokens: int = 800) -> str:
        """Before answering from Jira, Confluence or code: the pages, tickets and code to read,
        ranked, with why each was picked. Fetch pages live; read code with `source`."""
        return call("GET", "/api/locate", max_tokens, q=question)

    @mcp.tool()
    def neighbours(node_id: str, max_tokens: int = 600) -> str:
        """Direct connections of any node, with each edge's provenance (EXTRACTED or INFERRED)."""
        return call("GET", "/api/neighbours", max_tokens, id=node_id)

    @mcp.tool()
    def path(a: str, b: str, max_tokens: int = 400) -> str:
        """How two nodes connect, e.g. a Confluence page to a function."""
        return call("GET", "/api/path", max_tokens, a=a, b=b)

    @mcp.tool()
    def impact(node_id: str, max_tokens: int = 800) -> str:
        """What a change to a file, symbol or feature reaches: files, features, other repos."""
        return call("GET", "/api/impact", max_tokens, id=node_id)

    @mcp.tool()
    def source(node_id: str, lines: int = 30, max_tokens: int = 800) -> str:
        """Source lines for one code node. Fetch only what you need."""
        return call("GET", "/api/source", max_tokens, id=node_id, lines=str(lines))

    @mcp.tool()
    def owners(node_id: str, max_tokens: int = 300) -> str:
        """Who made and last changed any object: a function, file, ticket, page, PR, commit or
        Databricks job/endpoint/app. Files and features also get CODEOWNERS and top committers;
        a file lists the author of each function in it."""
        return call("GET", "/api/owners", max_tokens, id=node_id)

    @mcp.tool()
    def changes(since: str = "", repo: str = "", src_repo: str = "", dst_repo: str = "", max_tokens: int = 1200) -> str:
        """What changed since an ISO date (default 7 days): per repo, new or removed cross-repo
        dependencies, features and tickets. With src_repo and dst_repo, also when src first
        depended on dst."""
        return call("GET", "/api/changes", max_tokens, since=since, repo=repo, src_repo=src_repo, dst_repo=dst_repo, limit="50")

    @mcp.tool()
    def stale_docs(max_tokens: int = 800) -> str:
        """Spec pages whose code changed a lot since the page was last edited."""
        return call("GET", "/api/stale", max_tokens)

    @mcp.tool()
    def accuracy(max_tokens: int = 1500) -> str:
        """How accurate the graph is, measured: import and call audits, runtime traces, gold set,
        reviewer verdicts. Quote these numbers rather than assuming the graph is right."""
        return call("GET", "/api/accuracy", max_tokens)

    @mcp.tool()
    def draft_artifacts(feature_id: str, max_tokens: int = 1500) -> str:
        """Draft epic, stories and a Confluence page for a feature, with evidence ids. Read-only."""
        return call("GET", "/api/draft", max_tokens, id=feature_id)

    @mcp.tool()
    def propose_drafts(feature_id: str, max_tokens: int = 300) -> str:
        """Queue a feature's drafts for human approval. Nothing reaches Jira or Confluence until a
        person with the approve role approves each one."""
        return call("POST", "/api/drafts", max_tokens, feature=feature_id)

    @mcp.tool()
    def list_drafts(status: str = "proposed", max_tokens: int = 1200) -> str:
        """Drafts waiting for approval (or with another status: approved, published, rejected, failed)."""
        return call("GET", "/api/drafts", max_tokens, status=status)

    @mcp.tool()
    def review_queue(mode: str = "boundary", limit: int = 10, max_tokens: int = 1500) -> str:
        """Inferred links worth checking (needs the review role). mode=boundary: most uncertain first;
        mode=sample: random, for an unbiased precision estimate."""
        return call("GET", "/api/review", max_tokens, mode=mode, limit=str(limit))

    @mcp.tool()
    def record_verdict(src: str, dst: str, rel: str, verdict: str, note: str = "", mode: str = "manual") -> str:
        """Confirm or reject an inferred link (needs the review role). Only do this when a person
        has checked the link or you verified it against the source code."""
        return call("POST", "/api/feedback", 200, src=src, dst=dst, rel=rel, verdict=verdict, note=note, mode=mode)

    return mcp


def serve(db: Path) -> None:
    from .api import App
    build(App(db)).run()
