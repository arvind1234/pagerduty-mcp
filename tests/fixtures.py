"""Builders for PagerDuty-shaped JSON, modelled on what the real API returned for the test account."""

from __future__ import annotations


def ref(id: str, summary: str, type: str) -> dict:
    return {"id": id, "type": type, "summary": summary,
            "self": f"https://api.pagerduty.com/x/{id}", "html_url": f"https://pd.example/x/{id}"}


def service(id: str, name: str, ep_id: str, status: str = "active") -> dict:
    return {"id": id, "name": name, "status": status, "type": "service",
            "escalation_policy": ref(ep_id, f"{name} Escalation", "escalation_policy_reference")}


def user(id: str, name: str, email: str, phone: str | None = None, country_code: int | None = 1) -> dict:
    methods = [{"type": "email_contact_method", "address": email, "label": "Default"}]
    if phone:
        methods += [
            {"type": "phone_contact_method", "address": phone, "country_code": country_code},
            {"type": "sms_contact_method", "address": phone, "country_code": country_code},
        ]
    return {"id": id, "name": name, "email": email, "type": "user", "avatar_url": "https://x",
            "color": "purple", "contact_methods": methods}


def oncall(ep_id: str, level: int, u: dict, end: str | None = None) -> dict:
    return {"escalation_policy": ref(ep_id, "EP", "escalation_policy_reference"),
            "escalation_level": level, "schedule": None, "user": u,
            "start": None if end is None else "2026-11-22T00:00:00Z", "end": end}


def incident(id: str, number: int, title: str, service_id: str, service_name: str, ep_id: str,
             status: str = "triggered", urgency: str = "high", priority: str | None = None,
             created_at: str = "2026-11-22T10:00:00Z", acked_by: str | None = None,
             assignees: tuple[str, ...] = (), bridge: dict | None = None) -> dict:
    inc = {
        "id": id, "incident_number": number, "title": title, "description": title,
        "status": status, "urgency": urgency, "type": "incident",
        "priority": None if priority is None else {"id": f"PR_{priority}", "summary": priority, "name": priority},
        "service": ref(service_id, service_name, "service_reference"),
        "escalation_policy": ref(ep_id, f"{service_name} Escalation", "escalation_policy_reference"),
        "created_at": created_at,
        "assignments": [{"at": created_at, "assignee": ref(f"U{i}", a, "user_reference")}
                        for i, a in enumerate(assignees)],
        "acknowledgements": [] if acked_by is None else [
            {"at": "2026-11-22T10:05:00Z", "acknowledger": ref("UACK", acked_by, "user_reference")}],
        "html_url": f"https://pd.example/incidents/{id}",
    }
    if bridge is not None:
        inc["conference_bridge"] = bridge
    return inc


def alert(id: str, summary: str, details: dict | None = None,
          links: tuple[tuple[str, str], ...] = ()) -> dict:
    return {"id": id, "status": "triggered", "severity": "critical",
            "created_at": "2026-11-22T10:00:00Z", "summary": summary,
            "body": {"type": "alert_body", "details": details,
                     "contexts": [{"type": "link", "href": href, "text": text} for text, href in links]}}
