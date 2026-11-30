"""The same intelgraph operations as plain LangChain tools over the REST API, for agents that
don't speak MCP. Each tool is one HTTP call; the server applies your token's access list.

    pip install langgraph langchain-core httpx
    export INTELGRAPH_URL=... INTELGRAPH_TOKEN=...
    python langgraph_rest.py --check
"""
import json
import os
import sys

import httpx
from langchain_core.tools import tool

URL = os.environ.get("INTELGRAPH_URL", "http://127.0.0.1:8750").rstrip("/")
http = httpx.Client(base_url=URL, timeout=60,
                    headers={"Authorization": f"Bearer {os.environ.get('INTELGRAPH_TOKEN', '')}"})


def _get(path: str, **params) -> str:
    r = http.get(path, params={k: v for k, v in params.items() if v})
    return r.text if r.status_code != 200 else json.dumps(r.json())[:6000]


@tool
def search(text: str) -> str:
    """Find files, features, functions, tickets and pages by text."""
    return _get("/api/search", q=text)


@tool
def feature_card(feature_id: str) -> str:
    """Everything known about one feature in ~350 tokens: spec, tickets, code, owners, gaps."""
    return _get("/api/card", id=feature_id)


@tool
def impact(node_id: str) -> str:
    """What a change to a file, symbol or feature reaches: files, features and other repos."""
    return _get("/api/impact", id=node_id)


@tool
def owners(node_id: str) -> str:
    """Who created and last changed any node (function, file, ticket, page, Databricks job); owners for files."""
    return _get("/api/owners", id=node_id)


@tool
def changes(since: str = "", src_repo: str = "", dst_repo: str = "") -> str:
    """What changed since an ISO date; with src_repo and dst_repo, when src first depended on dst."""
    return _get("/api/changes", since=since, src_repo=src_repo, dst_repo=dst_repo, limit="50")


@tool
def accuracy() -> str:
    """Measured accuracy of the graph (import/call audits, traces, gold set, reviews)."""
    return _get("/api/accuracy")


TOOLS = [search, feature_card, impact, owners, changes, accuracy]

if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:  # no model: a fixed tool call through a LangGraph graph
        from langchain_core.messages import AIMessage
        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.prebuilt import ToolNode
        g = StateGraph(MessagesState)
        g.add_node("plan", lambda s: {"messages": [AIMessage(content="", tool_calls=[
            {"name": "search", "args": {"text": "hashchain"}, "id": "1"},
            {"name": "impact", "args": {"node_id": "file:agent-kit:src/agent_kit/audit.py"}, "id": "2"}])]})
        g.add_node("tools", ToolNode(TOOLS))
        g.add_edge(START, "plan")
        g.add_edge("plan", "tools")
        g.add_edge("tools", END)
        for m in g.compile().invoke({"messages": [("user", "check")]})["messages"][2:]:
            print(f"--- {m.name}\n{m.content[:400]}")
