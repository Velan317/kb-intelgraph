"""MCP smoke test: start the real server over stdio, list tools, call one."""
import asyncio
import sys

import pytest

mcp = pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from intelgraph.store import Store  # noqa: E402


def test_server_tools(tmp_path):
    db = tmp_path / "g.db"
    s = Store(db)
    s.add_node("feature:X-1", "feature", "Refunds", acl="jira:X", anchor="", draft=False)
    s.set_card("feature:X-1", "# Refunds card")
    s.close()

    async def run():
        params = StdioServerParameters(command=sys.executable,
                                       args=["-m", "intelgraph.cli", "--db", str(db), "serve"])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            card = await session.call_tool("feature_card", {"feature_id": "feature:X-1"})
            feats = await session.call_tool("list_features", {})
            return names, card.content[0].text, feats.content[0].text

    names, card, feats = asyncio.run(run())
    assert {"feature_card", "draft_artifacts", "impact", "path", "source", "search"} <= names
    assert card == "# Refunds card" and "feature:X-1" in feats
