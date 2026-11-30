"""MCP wiring: tool names, descriptions and parameters. All logic lives in tools.py.

Every tool call runs inside one wait budget (client.deadline()), and failures come back
as structured results instead of exceptions, so the model can explain them to the user.
"""

from __future__ import annotations

import sys
import traceback
from typing import Callable, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from pd_mcp.client import PagerDutyClient, PagerDutyError
from pd_mcp.config import load_settings
from pd_mcp.tools import AmbiguousMatch, Tools

INSTRUCTIONS = (
    "Read-only tools for a PagerDuty account's on-call coverage and active incidents. "
    "Start with get_incident_status_board for 'what's going on / what should I focus on', "
    "or list_services to discover service names. If a result contains 'error' with "
    "retry_after_seconds, do not call PagerDuty tools again before that many seconds; tell the "
    "user the data is temporarily unavailable. If a result is 'ambiguous', ask the user which "
    "candidate they meant. An empty on-call or incident list is a real answer, not an error."
)
FIND_SERVICE = "If you don't know the exact service name, call list_services first."
READ_ONLY = ToolAnnotations(readOnlyHint=True)


def _safe(tools: Tools, fn: Callable[[], dict]) -> dict:
    """Run one tool call under a single wait budget and turn failures into results."""
    with tools.client.deadline():
        try:
            return fn()
        except (PagerDutyError, AmbiguousMatch) as e:
            return e.to_dict()
        except Exception as e:  # last resort: never hand the model a raw traceback
            traceback.print_exc(file=sys.stderr)
            return {"error": "internal_error",
                    "message": f"Unexpected {type(e).__name__} while reading PagerDuty data. "
                               "Tell the user the tool failed; do not guess the answer."}


def build_server(tools: Tools) -> MCPServer:
    server = MCPServer("pagerduty", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY, description=(
        "List PagerDuty services with their status and escalation policy. Use this to discover "
        "exact service names. status: active = no open incidents, warning = acknowledged "
        "incidents, critical = triggered (unacknowledged) incidents, maintenance/disabled = "
        "will not page. Optional query filters by name."))
    def list_services(query: str | None = None) -> dict:
        return _safe(tools, lambda: tools.list_services(query))

    @server.tool(annotations=READ_ONLY, description=(
        "Who is on call right now for a service (name or ID): people grouped by escalation "
        "level (level 1 = primary), with first name, last name, email, phone and SMS, and when "
        f"their shift ends. {FIND_SERVICE}"))
    def who_is_on_call(service: str) -> dict:
        return _safe(tools, lambda: tools.who_is_on_call(service))

    @server.tool(annotations=READ_ONLY, description=(
        "List open (triggered or acknowledged) incidents, newest PagerDuty data, optionally "
        "filtered by service, urgency, or assignee. Each incident shows who it is assigned to "
        "and who acknowledged it. assigned_to accepts a name, email, or 'me' (only works with "
        "a user-level token). offset is used for stateless pagination and tells PagerDuty how many records to skip. "
        "Set offset to next_offset from the previous response if next_offset is a number and "
        f"pass same values for service, urgency, assigned_to from previous requests. {FIND_SERVICE}"))
    def list_open_incidents(service: str | None = None,
                            urgency: Literal["high", "low"] | None = None,
                            assigned_to: str | None = None,
                            limit: int = 50,
                            offset: int = 0) -> dict:
        return _safe(tools, lambda: tools.list_open_incidents(service, urgency, assigned_to, limit, offset))

    @server.tool(annotations=READ_ONLY, description=(
        "Everything needed to start investigating one incident (ID or number, e.g. '6'): "
        "details, conference bridge, the latest alerts with the payload the monitoring tool "
        "sent, links to dashboards/runbooks/log searches, notes, and the recent timeline. "
        "PagerDuty does not store application logs or metrics; the 'links' field points to "
        "where they live."))
    def get_incident_context(incident: str) -> dict:
        return _safe(tools, lambda: tools.get_incident_context(incident))

    @server.tool(annotations=READ_ONLY, description=(
        "Situation report for open incidents of the given priorities (default ['P1']; pass [] "
        "for all). Returns a summary (count, % acknowledged, oldest unacknowledged age, "
        "services affected, total services in the account), rows "
        "ranked by what needs attention first (unacknowledged, oldest first) with primary "
        "on-call and phone and the conference bridge, and counts of other open incidents "
        "(e.g. high urgency with no priority). Use for 'what should I focus on' or tables of "
        "P1s with on-call and bridge. Call get_incident_context on the top rows for detail."))
    def get_incident_status_board(priorities: list[str] | None = None,
                                  assigned_to: str | None = None) -> dict:
        return _safe(tools, lambda: tools.get_incident_status_board(priorities, assigned_to))

    return server


def main() -> None:
    try:
        settings = load_settings()
    except ValueError as e:
        print(f"pd-mcp: {e}", file=sys.stderr)
        sys.exit(1)
    tools = Tools(PagerDutyClient(settings), settings)
    build_server(tools).run()


if __name__ == "__main__":
    main()
