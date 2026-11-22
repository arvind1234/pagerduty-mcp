"""Scripted demo: talks to the real MCP server over stdio, the same way Claude would.

Runs one scenario per persona (spec §2) and prints each tool call and its result.

    PAGERDUTY_API_TOKEN=... uv run python scripts/demo.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent


async def call(session: ClientSession, name: str, args: dict) -> dict:
    print(f"\n→ {name}({json.dumps(args)})")
    result = await session.call_tool(name, args)
    data = json.loads(result.content[0].text)
    print(json.dumps(data, indent=2)[:2500])
    return data


async def main() -> None:
    if not os.environ.get("PAGERDUTY_API_TOKEN"):
        sys.exit("Set PAGERDUTY_API_TOKEN first.")
    params = StdioServerParameters(command="uv", args=["run", "--directory", str(REPO), "pd-mcp"],
                                   env=dict(os.environ))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("Tools:", ", ".join(t.name for t in tools.tools))

            print("\n=== Exec: 'How bad is it right now? Is anyone on it?' ===")
            await call(session, "get_incident_status_board", {"priorities": []})

            print("\n=== Incident commander: 'Tabulate P1s with on-call and bridge' ===")
            board = await call(session, "get_incident_status_board", {})
            if board.get("rows"):
                await call(session, "who_is_on_call", {"service": board["rows"][0]["service"]["id"]})
            else:
                services = await call(session, "list_services", {"query": "beta"})
                if services.get("services"):
                    await call(session, "who_is_on_call", {"service": services["services"][0]["name"]})

            print("\n=== Responder: 'Summarize the open incidents and find logs/telemetry' ===")
            incidents = await call(session, "list_open_incidents", {})
            if incidents.get("incidents"):
                await call(session, "get_incident_context", {"incident": str(incidents["incidents"][0]["number"])})


if __name__ == "__main__":
    asyncio.run(main())
