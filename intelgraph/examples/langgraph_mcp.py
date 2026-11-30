"""A LangGraph agent that uses the central intelgraph server over MCP.

    pip install langgraph langchain-mcp-adapters langchain-anthropic
    export INTELGRAPH_URL=https://intelgraph.example.com   # the central server
    export INTELGRAPH_TOKEN=...                            # your token (intelgraph user add)
    python langgraph_mcp.py "What breaks if I change agent_kit/audit.py?"

`--check` runs a LangGraph graph that calls the tools directly, with no model: it proves the
connection, the token and the tools work before you spend model tokens.
"""
import asyncio
import os
import sys

from langchain_core.messages import AIMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

URL = os.environ.get("INTELGRAPH_URL", "http://127.0.0.1:8750").rstrip("/")
SYSTEM = ("You answer questions about our codebase, Jira and Confluence using the intelgraph tools. "
          "Start with search or list_features, read feature_card before opening source, run impact before "
          "proposing a change, and say when a link you rely on is INFERRED.")


def client() -> MultiServerMCPClient:
    return MultiServerMCPClient({"intelgraph": {
        "transport": "streamable_http", "url": f"{URL}/mcp",
        "headers": {"Authorization": f"Bearer {os.environ['INTELGRAPH_TOKEN']}"}}})


async def check() -> None:
    """No model: a two-step LangGraph graph whose 'model' step emits fixed tool calls."""
    tools = await client().get_tools()
    print("tools:", ", ".join(sorted(t.name for t in tools)))

    def plan(state: MessagesState):
        return {"messages": [AIMessage(content="", tool_calls=[
            {"name": "search", "args": {"text": "audit"}, "id": "1"},
            {"name": "accuracy", "args": {"max_tokens": 300}, "id": "2"}])]}
    g = StateGraph(MessagesState)
    g.add_node("plan", plan)
    g.add_node("tools", ToolNode(tools))
    g.add_edge(START, "plan")
    g.add_edge("plan", "tools")
    g.add_edge("tools", END)
    out = await g.compile().ainvoke({"messages": [("user", "smoke test")]})
    for m in out["messages"][2:]:
        print(f"--- {m.name}\n{str(m.content)[:600]}")


async def ask(question: str) -> None:
    from langchain.chat_models import init_chat_model  # pip install langchain langchain-anthropic
    from langgraph.prebuilt import create_react_agent
    tools = await client().get_tools()
    model = init_chat_model(os.environ.get("MODEL", "anthropic:claude-sonnet-5-5"))
    agent = create_react_agent(model, tools, prompt=SYSTEM)
    out = await agent.ainvoke({"messages": [("user", question)]})
    print(out["messages"][-1].content)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        asyncio.run(check())
    else:
        asyncio.run(ask(" ".join(sys.argv[1:]) or "Which features have stale specs?"))
