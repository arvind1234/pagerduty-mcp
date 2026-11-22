"""The five read-only tools, written as plain methods so they can be tested without MCP.

Each method makes as few PagerDuty requests as possible: filters are pushed to the API,
related records come back via include[], and nothing is fetched once per list item.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Callable

from pd_mcp.client import PagerDutyClient, PagerDutyError
from pd_mcp.config import Settings
from pd_mcp.shaping import shape_oncall_levels

WONT_PAGE_STATUSES = {"disabled", "maintenance"}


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
