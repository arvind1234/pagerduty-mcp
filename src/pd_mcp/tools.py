"""The five read-only tools, written as plain methods so they can be tested without MCP.

Each method makes as few PagerDuty requests as possible: filters are pushed to the API,
related records come back via include[], and nothing is fetched once per list item.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Callable

from pd_mcp.client import PagerDutyClient, PagerDutyError
from pd_mcp.config import Settings
from pd_mcp.shaping import (
    extract_links,
    format_contact_methods,
    incident_summary,
    shape_alert,
    shape_oncall_levels,
)

WONT_PAGE_STATUSES = {"disabled", "maintenance"}
INCIDENT_REF = re.compile(r"[A-Za-z0-9]+")
OPEN_STATUSES = [("statuses[]", "triggered"), ("statuses[]", "acknowledged")]


class AmbiguousMatch(Exception):
    """More than one record matched what the user typed; the model should ask which one."""

    def __init__(self, candidates: list[dict]):
        super().__init__("ambiguous match")
        self.candidates = candidates

    def to_dict(self) -> dict:
        return {"ambiguous": True, "candidates": self.candidates}


def _ref(obj: dict | None) -> dict | None:
    """PagerDuty reference -> {"id", "name"}."""
    if not obj:
        return None
    return {"id": obj.get("id"), "name": obj.get("summary") or obj.get("name")}


class Tools:
    def __init__(
        self,
        client: PagerDutyClient,
        settings: Settings,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.settings = settings
        self._now = now
        self._clock = clock
        self._services_cache: tuple[float, list[dict]] | None = None
        self._me: str | None = None

    # --- services -------------------------------------------------------------------------

    def _services(self) -> list[dict]:
        """All services, cached briefly because they rarely change."""
        if self._services_cache is not None:
            fetched_at, services = self._services_cache
            if self._clock() - fetched_at < self.settings.service_cache_ttl_seconds:
                return services
        services, _ = self.client.paginate("/services", "services")
        self._services_cache = (self._clock(), services)
        return services

    @staticmethod
    def _service_summary(s: dict) -> dict:
        return {"id": s["id"], "name": s["name"], "status": s.get("status"),
                "escalation_policy": _ref(s.get("escalation_policy"))}

    def list_services(self, query: str | None = None) -> dict:
        services = self._services()
        if query and query.strip():
            q = query.strip().lower()
            services = [s for s in services if q in s["name"].lower()]
        return {"services": [self._service_summary(s) for s in services], "count": len(services)}

    def resolve_service(self, service: str) -> dict:
        """Match a service by exact ID, then exact name, then substring (case-insensitive)."""
        q = (service or "").strip()
        services = self._services()
        for s in services:
            if s["id"] == q:
                return s
        lowered = q.lower()
        exact = [s for s in services if s["name"].lower() == lowered]
        if len(exact) == 1:
            return exact[0]
        partial = exact or [s for s in services if lowered and lowered in s["name"].lower()]
        if len(partial) == 1:
            return partial[0]
        if partial:
            raise AmbiguousMatch([{"id": s["id"], "name": s["name"]} for s in partial])
        raise PagerDutyError(
            "not_found", f"No service matches '{q}'. Call list_services to see available services.")

    # --- on-call --------------------------------------------------------------------------

    def _oncalls(self, escalation_policy_ids: list[str], primary_only: bool = False) -> list[dict]:
        """On-call entries with users and contact methods embedded, in one request per 100 policies."""
        entries: list[dict] = []
        for i in range(0, len(escalation_policy_ids), 100):
            params = [("escalation_policy_ids[]", ep) for ep in escalation_policy_ids[i:i + 100]]
            params += [("include[]", "users"), ("include[]", "contact_methods")]
            if primary_only:
                params.append(("escalation_levels[]", 1))
            found, _ = self.client.paginate("/oncalls", "oncalls", params)
            entries.extend(found)
        return entries

    def who_is_on_call(self, service: str) -> dict:
        svc = self.resolve_service(service)
        ep = svc.get("escalation_policy") or {}
        levels = shape_oncall_levels(self._oncalls([ep["id"]])) if ep.get("id") else []
        result = {
            "service": {"id": svc["id"], "name": svc["name"], "status": svc.get("status")},
            "escalation_policy": _ref(ep),
            "levels": levels,
        }
        if svc.get("status") in WONT_PAGE_STATUSES:
            result["warning"] = f"Service is {svc['status']}; it will not page anyone right now."
        if not levels:
            result["message"] = f"No one is currently on call for {svc['name']}"
        return result

    # --- users ----------------------------------------------------------------------------

    def resolve_user_id(self, assigned_to: str) -> str:
        """"me" -> the token's own user (user-level tokens only); otherwise a name/email search."""
        q = (assigned_to or "").strip()
        if q.lower() == "me":
            if self._me is None:
                try:
                    self._me = self.client.get("/users/me")["user"]["id"]
                except PagerDutyError as e:
                    if e.code not in ("bad_request", "not_found", "auth_failed"):
                        raise  # rate limits and outages must keep their own error
                    raise PagerDutyError(
                        "identity_unknown",
                        "This server uses an account-level token, so it can't tell who 'me' is. "
                        "Ask the user for their name or email.") from None
            return self._me
        users = self.client.get("/users", [("query", q)]).get("users", [])
        if len(users) == 1:
            return users[0]["id"]
        if not users:
            raise PagerDutyError("not_found", f"No PagerDuty user matches '{q}'.")
        raise AmbiguousMatch([{"id": u["id"], "name": u.get("name"), "email": u.get("email")} for u in users])

    # --- incidents ------------------------------------------------------------------------

    def list_open_incidents(self, service: str | None = None, urgency: str | None = None,
                                assigned_to: str | None = None, limit: int = 50, offset: int = 0) -> dict:
        params = list(OPEN_STATUSES)
        filters = []
        if service:
            svc = self.resolve_service(service)
            params.append(("service_ids[]", svc["id"]))
            filters.append(f"service={svc['name']}")
        if urgency:
            params.append(("urgencies[]", urgency))
            filters.append(f"urgency={urgency}")
        if assigned_to:
            params.append(("user_ids[]", self.resolve_user_id(assigned_to)))
            filters.append(f"assigned_to={assigned_to}")
        page = self.client.get(
            "/incidents", params + [("limit",  max(1, min(int(limit), 100))), ("offset", offset)])
        incidents = page.get("incidents", [])
        more = bool(page.get("more"))
        result = {"incidents": [incident_summary(i) for i in incidents],
                  "count": len(incidents), "truncated": more, "next_offset": offset + len(incidents) if more else None}
        if not incidents:
            result["message"] = "No open incidents" + (f" matching {', '.join(filters)}" if filters else "")
        return result

    def get_incident_context(self, incident: str) -> dict:
        """Everything needed to start investigating one incident: 4 requests, no pagination."""
        ref = (incident or "").strip().lstrip("#").strip()
        if not INCIDENT_REF.fullmatch(ref):
            raise PagerDutyError("bad_request", "Incident must be an incident ID or number, e.g. '6'.")
        inc = self.client.get(f"/incidents/{ref}")["incident"]
        inc_id = inc["id"]
        alerts = self.client.get(f"/incidents/{inc_id}/alerts", [("limit", 10)]).get("alerts", [])
        notes = self.client.get(f"/incidents/{inc_id}/notes").get("notes", [])
        log = self.client.get(f"/incidents/{inc_id}/log_entries", [("limit", 20)]).get("log_entries", [])
        details = {
            **incident_summary(inc),
            "description": inc.get("description"),
            "escalation_policy": _ref(inc.get("escalation_policy")),
            "conference_bridge": inc.get("conference_bridge"),
            "html_url": inc.get("html_url"),
        }
        shaped_notes = [{"author": (n.get("user") or {}).get("summary"), "created_at": n.get("created_at"),
                         "content": n.get("content")} for n in notes]
        timeline = [{"at": e.get("created_at"), "type": (e.get("type") or "").removesuffix("_log_entry"),
                     "summary": e.get("summary")} for e in log]
        return {
            "incident": details,
            "alerts": [shape_alert(a) for a in alerts],
            "links": extract_links(alerts),
            "notes": shaped_notes,
            "timeline": timeline,
            "counts": {"alerts_shown": len(alerts), "notes_shown": len(shaped_notes),
                       "timeline_shown": len(timeline)},
        }

    # --- status board ---------------------------------------------------------------------

    def _age_minutes(self, created_at: str | None) -> int | None:
        if not created_at:
            return None
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return int((self._now() - created).total_seconds() // 60)

    def get_incident_status_board(self, priorities: list[str] | None = None,
                                  assigned_to: str | None = None) -> dict:
        """Ranked P1 (by default) incidents with primary on-call and bridge, in 2 requests (+1 if services not cached)."""
        wanted = ["P1"] if priorities is None else list(priorities)
        wanted_lower = {p.strip().lower() for p in wanted}
        params = list(OPEN_STATUSES)
        if assigned_to:
            params.append(("user_ids[]", self.resolve_user_id(assigned_to)))
        incidents, truncated = self.client.paginate("/incidents", "incidents", params)

        matching, unprioritized_high, other_priorities = [], 0, 0
        for inc in incidents:
            priority = (inc.get("priority") or {}).get("summary")
            if not wanted_lower or (priority and priority.lower() in wanted_lower):
                matching.append(inc)
            elif priority is None and inc.get("urgency") == "high":
                unprioritized_high += 1
            else:
                other_priorities += 1

        # One batched /oncalls request for every affected escalation policy.
        ep_ids = sorted({(i.get("escalation_policy") or {}).get("id") for i in matching} - {None})
        primaries: dict[str, list[dict]] = {}
        for entry in self._oncalls(ep_ids, primary_only=True) if ep_ids else []:
            if entry.get("escalation_level") != 1:
                continue
            user = entry.get("user") or {}
            people = primaries.setdefault((entry.get("escalation_policy") or {}).get("id"), [])
            phones = format_contact_methods(user.get("contact_methods", []))["phone"]
            person = {"name": user.get("name"), "phone": phones[0] if phones else None}
            if person not in people:
                people.append(person)

        services = self._services()
        status_by_service = {s["id"]: s.get("status") for s in services} if matching else {}
        rows = []
        for inc in matching:
            summary = incident_summary(inc)
            rows.append({
                "service": {**summary["service"], "status": status_by_service.get(summary["service"]["id"])},
                "incident": {"id": summary["id"], "number": summary["number"], "title": summary["title"]},
                "priority": summary["priority"],
                "urgency": summary["urgency"],
                "status": summary["status"],
                "age_minutes": self._age_minutes(summary["created_at"]),
                "acknowledged_by": summary["acknowledged_by"],
                "primary_on_call": primaries.get((inc.get("escalation_policy") or {}).get("id"), []),
                "conference_bridge": inc.get("conference_bridge"),
            })
        # Unacknowledged first, oldest first within each group.
        rows.sort(key=lambda r: (r["status"] == "acknowledged", -(r["age_minutes"] or 0)))

        acked = sum(1 for r in rows if r["status"] == "acknowledged")
        unacked_ages = [r["age_minutes"] for r in rows if r["status"] != "acknowledged" and r["age_minutes"] is not None]
        by_service: dict[str, dict] = {}
        for r in rows:
            entry = by_service.setdefault(r["service"]["name"], {"service": r["service"]["name"],
                                                                 "incidents": 0, "acknowledged": 0})
            entry["incidents"] += 1
            entry["acknowledged"] += r["status"] == "acknowledged"

        result = {
            "summary": {
                "total": len(rows),
                "acknowledged": acked,
                "pct_acknowledged": round(100 * acked / len(rows)) if rows else None,
                "oldest_unacked_minutes": max(unacked_ages) if unacked_ages else None,
                "services_affected": len(by_service),
                "total_services": len(services),
                "truncated": truncated,
            },
            "rows": rows,
            "by_service": list(by_service.values()),
            "other_open": {"unprioritized_high_urgency": unprioritized_high, "other_priorities": other_priorities},
        }
        if truncated:
            result["warning"] = ("More than 1000 open incidents; this board covers only the first 1000 "
                                 "returned by PagerDuty, so counts and percentages are incomplete.")
        if not rows:
            label = "/".join(wanted) + " " if wanted else ""
            result["message"] = f"No open {label}incidents"
        return result
