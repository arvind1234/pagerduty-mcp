# PagerDuty MCP Server — Design Spec

Date: 2026-11-22
Status: Draft for review

## 1. Goal

Build a small, reliable set of read-only MCP tools (Python) that let an LLM answer
questions about a PagerDuty account's on-call coverage and active incidents, for the
PagerDuty FDE take-home assignment.

Success means:
- The three required tools exist (who's on call, open incidents, incident context), plus
  a discovery tool and an incident status board.
- The tools behave well under PagerDuty's rate limits: no request storms, no retry
  amplification, and a rate-limit failure is never mistaken for "no data".
- Tests prove the retry/rate-limit behavior without touching the real API.
- A README explains running, connecting Claude, assumptions and tradeoffs.
- Scope fits roughly the suggested 1–2 hour budget, with depth where it counts
  (rate limits, pagination, LLM-friendly output).

## 2. Personas and acceptance scenarios

Personas are used to check the tool set is complete and to drive the demo script.
The tools themselves are persona-agnostic: they return data and the model decides how
to present it. There is no `persona` parameter.

| Persona | Needs |
|---|---|
| Executive / stakeholder | Counts and health: how many P1s, % acknowledged, oldest unacknowledged, which services. No contact details or alert payloads. |
| Incident commander (IC) | Ranked table of incidents with on-call contacts (phone) and bridge; what to focus on first. |
| Responder / on-call engineer | Incident details: alert payloads, links to dashboards/runbooks/logs, timeline, notes; incidents assigned to them. |

Acceptance scenarios (expected tool calls and PagerDuty request counts, single page,
cold cache):

| # | Persona | Question | Tool calls | PD requests |
|---|---|---|---|---|
| A1 | Exec | "How bad is it right now? Is anyone on it?" | `get_incident_status_board()` | 2 |
| A2 | Exec | "What services exist and which are unhealthy?" | `list_services()` | 1 |
| B1 | IC | "Tabulate services with P1s, who's on call, and the bridge." | `get_incident_status_board(priorities=["P1"])` | 2 |
| B2 | IC | "What do I need to focus on immediately?" | `get_incident_status_board()` (ranked rows) | 2 |
| B3 | IC | "Who's on call for Widget Pro Beta?" | `who_is_on_call("Widget Pro Beta")` | 2 (1 if services cached) |
| C1 | Responder | "Are there open high-urgency incidents, and has anyone acked them?" | `list_open_incidents(urgency="high")` | 1 |
| C2 | Responder | "Summarize incident 6 and find logs/telemetry." | `get_incident_context("6")` | 4 |
| C3 | Responder | "What's assigned to me?" | `list_open_incidents(assigned_to="me")` | 2 (user-level token) / asks for identity (account token) |

## 3. Tools

All tools are read-only and declare the MCP `readOnlyHint` annotation. All return plain
dicts with PagerDuty noise removed (`self`, `avatar_url`, `color`, etc.). Every tool
description that takes a service says: *"If you don't know the exact service name,
call `list_services` first."*

### 3.1 `list_services(query: str | None = None)`
Discovery entry point: the model's map of the account.
- **Requests:** `GET /services` (paginated, `limit=100`); result cached for 60s and
  shared with service-name resolution.
- **Returns:** `{"services": [{"id", "name", "status", "escalation_policy": {"id", "name"}}], "count"}`.
  `query` filters by case-insensitive substring on name (applied to the cached list).
- `status` is PagerDuty-computed: `active` (no open incidents), `warning` (acknowledged
  incidents), `critical` (triggered incidents), `maintenance`, `disabled`.
  Shown as an at-a-glance signal only; no logic depends on it except the
  maintenance/disabled warning in `who_is_on_call`.

### 3.2 `who_is_on_call(service: str)`
- **Service resolution** (shared helper, uses the cached service list):
  exact ID → exact name (case-insensitive) → substring match.
  - 1 match: proceed.
  - >1 match: `{"ambiguous": true, "candidates": [{"id", "name"}]}`.
  - 0 matches: `{"error": "not_found", "message": "...call list_services..."}`.
- **Requests:** `GET /oncalls?escalation_policy_ids[]=<EP>&include[]=users&include[]=contact_methods`
  (one call returns users *and* contact methods; avoids per-user N+1 lookups).
- **Returns:**
  ```json
  {
    "service": {"id", "name", "status"},
    "warning": "Service is disabled; it will not page anyone",   // only for maintenance/disabled
    "escalation_policy": {"id", "name"},
    "levels": [
      {"level": 1, "on_call": [
        {"first_name", "last_name", "email", "until",
         "contact_methods": {"email": [...], "phone": ["+1 4155550028"], "sms": [...]}}
      ]}
    ]
  }
  ```
  - Levels sorted ascending; level 1 = primary. Users de-duplicated within a level.
  - `until` = on-call shift end (`null` = permanently on call for that level).
  - Name split: first whitespace-separated token = first name, remainder = last name
    (PagerDuty stores only `name`).
  - Phone/SMS formatted as `+<country_code> <address>`. Push and other contact types omitted.
- **Nobody on call:** `{"levels": [], "message": "No one is currently on call for <service>"}`.
  Never an error, and never confusable with one.

### 3.3 `list_open_incidents(service: str | None = None, urgency: "high" | "low" | None = None, assigned_to: str | None = None, limit: int = 50)`
- **Requests:** `GET /incidents?statuses[]=triggered&statuses[]=acknowledged` with
  server-side filters `service_ids[]`, `urgencies[]`, `user_ids[]`; paginated up to `limit`
  (max 100).
- `assigned_to`: `"me"` → `GET /users/me` (works only with user-level tokens; with an
  account-level token returns an error telling the model to ask the user for their name
  or email). Otherwise a name/email → `GET /users?query=` → exactly 1 match required
  (else ambiguous/not_found as above). `/users/me` result is cached for the process lifetime.
- **Returns:** `{"incidents": [...], "count", "truncated"}`, each incident:
  `id, number, title, status, urgency, priority, service {id,name}, created_at,
  assigned_to [names], acknowledged_by [{name, at}]`.
  - "Acknowledged" is decided by `status == "acknowledged"`, not the `acknowledgements`
    list (acks can time out and revert to triggered while the list remains).
- **No results:** empty list with a message stating the filters used.

### 3.4 `get_incident_context(incident: str)`
Accepts an incident ID or incident number (`/incidents/6` works).
- **Requests (serial, 4 total, no pagination):**
  1. `GET /incidents/{id}`
  2. `GET /incidents/{id}/alerts?limit=10` (most recent 10)
  3. `GET /incidents/{id}/notes`
  4. `GET /incidents/{id}/log_entries?limit=20` (most recent 20)
- **Returns:**
  ```json
  {
    "incident": {"id","number","title","description","status","urgency","priority",
                 "service","escalation_policy","created_at","assigned_to",
                 "acknowledged_by","conference_bridge","html_url"},
    "alerts": [{"id","status","severity","created_at","summary","details"}],
    "links": [{"text","href","source_alert_id"}],
    "notes": [{"author","created_at","content"}],
    "timeline": [{"at","type","summary"}],
    "counts": {"alerts_shown","notes_shown","timeline_shown"}
  }
  ```
  - `details` = the monitoring tool's alert payload (`body.details` / custom details):
    this is the "telemetry" PagerDuty has.
  - `links` = extracted from alert `body.contexts` of type `link`: dashboards, runbooks,
    log searches. The tool description states that PagerDuty does not store application
    logs/metrics and these links point to where they live.
  - `conference_bridge` is `null` when not set.
- The model calls this once per incident. Fan-out across many incidents is bounded by the
  status board suggesting "call `get_incident_context` for the top N".

### 3.5 `get_incident_status_board(priorities: list[str] | None = None, assigned_to: str | None = None)`
The incident commander's situation report. Always **2 requests** regardless of the number
of affected services (plus extra pages for very large accounts).
- **Requests:**
  1. `GET /incidents?statuses[]=triggered&statuses[]=acknowledged` (paginated) →
     filter client-side by priority name (`incident.priority.summary`); an empty list
     means all open incidents.
  2. `GET /oncalls?escalation_policy_ids[]=<affected EPs only>&include[]=users&include[]=contact_methods`
     (EP IDs chunked by 100 if needed). Skipped if there are no rows.
- **"P1" means the priority field only.** High-urgency incidents with no priority are not
  rows; they are reported in `other_open`.
- **Returns:**
  ```json
  {
    "summary": {"total": 4, "acknowledged": 3, "pct_acknowledged": 75,
                "oldest_unacked_minutes": 42, "services_affected": 2,
                "truncated": false},
    "rows": [
      {"service": {"id","name","status"}, "incident": {"id","number","title"},
       "priority": "P1", "urgency": "high", "status": "triggered",
       "age_minutes": 42, "acknowledged_by": [],
       "primary_on_call": [{"name","phone"}],
       "conference_bridge": {"conference_number","conference_url"} | null}
    ],
    "by_service": [{"service","incidents","acknowledged"}],
    "other_open": {"unprioritized_high_urgency": 1, "other_priorities": 0},
    "message": "No open P1 incidents"            // only when rows is empty
  }
  ```
- **Ranking (rows order):** unacknowledged first, oldest first; then acknowledged, oldest first.
- `pct_acknowledged` and `oldest_unacked_minutes` are computed from data already fetched:
  zero extra requests. Age is measured from `created_at`.
- `assigned_to` behaves as in 3.3 (adds `user_ids[]` filter, plus 1 user-lookup request).
- `priorities` defaults to `["P1"]` (implemented as `None` sentinel → `["P1"]` to avoid a
  mutable default); pass `["P1","P2"]` for more, or `[]` for all open incidents.

## 4. PagerDuty client (rate limits, retries, pagination)

One shared client (`client.py`) used by every tool. All retry/rate-limit logic lives here.

### 4.1 Facts it is built on (from PagerDuty docs and the test account)
- 960 requests/minute per API key (all key types). The test token is likely shared by
  many candidates, so 429s can occur even at low local usage.
- 429 responses have **no `Retry-After`**. PagerDuty sends `ratelimit-limit`,
  `ratelimit-remaining`, `ratelimit-reset` (seconds until reset). These headers were
  observed on successful responses too. A 429 may occasionally arrive with no headers.
- PagerDuty recommends making requests serially per token.
- Pagination: `limit` ≤ 100, `offset`, `more`; `offset + limit` ≤ 10,000 (else 400).

### 4.2 Behavior
1. **Serial requests:** a lock ensures one in-flight request per process. Tools never
   issue parallel requests.
2. **Shared cooldown:** a 429 with `ratelimit-reset=N` sets `blocked_until = now + N` on the
   client. Any later request (from any tool call, including the model re-calling a tool)
   checks this first and either waits (if within budget) or fails immediately **without
   sending a request**.
3. **Retry rules:**
   | Condition | Retry? | Wait |
   |---|---|---|
   | 429 with `ratelimit-reset` | yes | `reset` seconds + small jitter (0–0.5s) |
   | 429 without headers | yes | exponential, full jitter: random(0, 2s), random(0, 4s), … |
   | 500, 502, 503, 504, timeout, connection error | yes | exponential, full jitter: random(0, 0.5s), random(0, 1s), random(0, 2s) |
   | 503 with `Retry-After` | yes | `Retry-After` seconds |
   | 400, 401, 403, 404, 501, other 4xx | no | — |
4. **Hard limits (whichever hits first):** max **3 retries** per request; max **10s total
   waiting per tool call** (a per-tool-call deadline set via a context variable when the
   tool starts). If the required wait exceeds the remaining budget, do not retry; fail
   immediately with `retry_after_seconds`.
5. **Proactive throttle:** if `ratelimit-remaining` drops below a threshold (default 20),
   pause briefly (`min(1s, reset / max(remaining, 1))`) before the next request.
6. **Per-request timeout:** 5s.
7. All endpoints used are GETs, so all retries are safe. (Write endpoints would need
   per-request retry-safety; see Phase 2.)

### 4.3 Pagination helper
`paginate(path, key, params, max_items)`: offset/limit loop with `limit=100`, stops when
`more` is false or `max_items` reached, returns `(items, truncated)`. A retried failure on
page N retries page N only. If a page ultimately fails, the whole call fails with the
structured error. **Never return a partial list silently.** Filters are always pushed to
PagerDuty to stay far from the 10,000 offset cap.

### 4.4 Batching rules (fan-out avoidance)
- Use multi-value filters (`escalation_policy_ids[]`, `service_ids[]`, `user_ids[]`)
  instead of one call per item.
- Use `include[]` to embed related records (users, contact methods) instead of N+1 calls.
- Never call an endpoint once per list item.

### 4.5 Configuration
All knobs in `config.py`, overridable by env vars: `PD_MAX_RETRIES=3`,
`PD_WAIT_BUDGET_SECONDS=10`, `PD_SERVER_ERROR_BASE_SECONDS=0.5`,
`PD_RATE_LIMIT_FALLBACK_BASE_SECONDS=2`, `PD_THROTTLE_REMAINING_THRESHOLD=20`,
`PD_REQUEST_TIMEOUT_SECONDS=5`, `PD_SERVICE_CACHE_TTL_SECONDS=60`.
The token comes only from `PAGERDUTY_API_TOKEN`.

## 5. Error contract

Tools never raise to the MCP layer; failures are returned as structured results so the
model can explain them:

```json
{"error": "rate_limited", "retry_after_seconds": 18,
 "message": "PagerDuty rate limit reached. Do not retry before 18s. Tell the user on-call/incident data is temporarily unavailable."}
```

| `error` | When |
|---|---|
| `rate_limited` | 429 and budget/retries exhausted, or shared cooldown active |
| `upstream_unavailable` | 5xx/timeouts after retries |
| `auth_failed` | 401/403 (token missing/invalid/insufficient) |
| `not_found` | 404, or no matching service/user/incident |
| `bad_request` | 400 (e.g. offset cap) |
| `identity_unknown` | `assigned_to="me"` with an account-level token |
| `internal_error` | Any unexpected failure (last resort, so the model never gets a raw traceback) |

Ambiguous matches are a normal result (`{"ambiguous": true, "candidates": [...]}`),
not an error.

## 6. Project layout

```
pagerduty/                      (repo root, ~/dev/pagerduty)
  pyproject.toml                uv-managed; Python 3.12; deps: mcp (v2), httpx; dev: pytest
  src/pd_mcp/
    server.py                   MCP wiring only: tool names, descriptions, params, annotations
    client.py                   PagerDutyClient: auth, serial lock, cooldown, retries, throttle, paginate
    tools.py                    tool logic and response shaping (pure functions over client)
    config.py                   settings from env
  tests/
    test_client.py              retry/429/pagination behavior (httpx.MockTransport, fake sleep/clock)
    test_tools.py               shaping and scenarios (mock transport)
    test_live.py                opt-in smoke tests against real API (PD_LIVE=1)
  scripts/demo.py               scripted MCP-client demo, one scenario per persona
  README.md
  .gitignore                    .env, .venv, __pycache__, the assignment PDF
```

Notes:
- The starter file is named `mcp.py`, which shadows the `mcp` package. We use `server.py`.
- System Python is 3.9; the MCP SDK needs 3.10+. `uv` provides Python 3.12.

## 7. Testing

All non-live tests use `httpx.MockTransport` (no extra dependency) and an injected
sleep/clock, so they run instantly and offline.

**Client tests**
- 429 with `ratelimit-reset` → waits reset (+jitter) then succeeds.
- 429 without headers → exponential 2s→4s base, then succeeds.
- 5xx → short exponential retries, then succeeds.
- Retries exhausted → `rate_limited` / `upstream_unavailable` error.
- Reset larger than remaining budget → fails immediately, no retry sent.
- Cooldown set by one call → next call fails/waits **without sending a request**.
- 401/404/400 → no retry.
- 429 on page 3 → only page 3 retried; final result complete.
- Page failure after retries → error, never a partial list.
- Low `ratelimit-remaining` → throttle pause invoked.

**Tool tests**
- Service resolution: exact ID, exact name, substring, ambiguous, not found.
- Name split (single-token and multi-token names); contact method formatting.
- Nobody on call; maintenance/disabled warning.
- Open incidents: filters passed to PD; acknowledged decided by status (ack-timeout case).
- Incident context: alert details and link extraction; bridge present/absent.
- Status board: priority filtering, `other_open`, ranking order, `pct_acknowledged`,
  `oldest_unacked_minutes`, empty-board message, on-calls fetched in one batched call.
- `assigned_to="me"` with account token → `identity_unknown`.

**Live tests (opt-in, `PD_LIVE=1`)**
One smoke test per tool against the test account (read-only). The test account has no
P1s, bridges or alerts, so those paths are covered by mock tests only (documented).

## 8. Connecting an LLM and the demo

- **Claude Code:** `claude mcp add pagerduty -e PAGERDUTY_API_TOKEN=... -- uv run --directory <repo> python -m pd_mcp.server`
  (exact command finalized during implementation). Claude Desktop config snippet in README.
- **Scripted demo:** `scripts/demo.py` starts the server over stdio as a real MCP client
  and runs one scenario per persona (A1, B1, C2), printing each tool call and result.
  Requires no model; satisfies the assignment's "scripted tool-call sequence" option.
- **Local models:** out of scope. README notes that any MCP client plus an Ollama model
  with tool-calling capability (e.g. `qwen3:8b`) can be used; the installed `phi3` and
  `gemma3:270m` lack tool support.

## 9. Assumptions and tradeoffs (for README)

- Read-only tools: safer to hand to an LLM; writes deferred to Phase 2.
- "P1" = PagerDuty priority field; unprioritized high-urgency incidents reported separately.
- First/last name derived by splitting `name`.
- Account-level token: server cannot know who "me" is, and cannot restrict contact
  details by persona. Real deployments should use per-user tokens and PagerDuty's own
  permissions.
- Service list cached 60s: a just-created service may take up to a minute to appear.
- Alerts capped at 10 and log entries at 20 per incident to bound requests and context size.
- Shared token: honoring `ratelimit-reset` + jitter is the best a single client can do;
  PagerDuty recommends a separate key per deployment.
- Live tests use the shared test account read-only; nothing is created or modified.

## 10. Out of scope / Phase 2: automation

Documented in the README, not implemented:
- **Write tools:** acknowledge/resolve (`PUT /incidents/{id}`), add note
  (`POST /incidents/{id}/notes`); both require a `From: <email>` header with account tokens.
- **Automation loop** lives outside the MCP server (scheduled agent / Agent SDK):
  low priority → investigate, note, acknowledge; high priority → investigate and leave a
  note, leave unacknowledged for a human.
- **Guardrails:** dry-run default, service/priority allowlist, max actions per run,
  a note on every automated action, never auto-resolve, MCP `destructiveHint` so clients
  ask for confirmation.
- **Retry safety for writes:** 429 is always safe to retry; timeouts/5xx on
  non-idempotent writes (notes) are not retried blindly.
- **Event-driven, not polling:** use PagerDuty webhooks to trigger the loop.
- **Mitigation** (runbooks, restarts) belongs to Automation Actions or other systems' MCPs.
- Not testable live: the test account is shared.

## 11. To verify during implementation

- MCP Python SDK v2 API (`mcp.server.mcpserver.MCPServer`, tool annotations) matches the skeleton.
- Shape of `conference_bridge` and alert `body.contexts` / `body.details` (none in test data; use documented shapes).
- `/incidents/{id}/alerts` and `/log_entries` ordering and `limit` behavior.
- Service `status` value meanings against the API reference.
