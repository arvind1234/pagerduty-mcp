# PagerDuty MCP Server

Read-only MCP tools that let an LLM answer questions about a PagerDuty account's on-call
coverage and active incidents, e.g. *"Who's on call for Widget Pro Beta?"*, *"Are there open
high-urgency incidents, and has anyone acknowledged them?"*, or *"Tabulate the P1s with who's
on call and the bridge."*

## Tools

| Tool | What it answers | PagerDuty requests |
|---|---|---|
| `list_services(query?)` | Discovery: every service with status (`active`/`warning`/`critical`/`maintenance`/`disabled`) and escalation policy | 1 (cached 60s) |
| `who_is_on_call(service)` | People on call by escalation level, with first/last name, email, phone, SMS, shift end | 1–2 |
| `list_open_incidents(service?, urgency?, assigned_to?, limit?, offset?)` | Open incidents with assignees and who acknowledged them. The results will start at the offset, if the offset is specified. | 1 (+1 for `assigned_to`) |
| `get_incident_context(incident)` | One incident: details, bridge, alert payloads, links to dashboards/runbooks/logs, notes, timeline | 4 |
| `get_incident_status_board(priorities?, assigned_to?)` | Ranked situation report: % acknowledged, oldest unacknowledged, services affected out of the total, primary on-call + phone, bridge | 2 (+1 if services not cached) |

### API calls per tool

Each row is one PagerDuty request, in the order the tool makes them. Requests run one at a time
(see [Rate limits and retries](#rate-limits-and-retries)).

| Tool | When | API call | Filtered by PagerDuty | Filtered in Python | Paging |
|---|---|---|---|---|---|
| `list_services` | always | `GET /services` | none | `query` (substring match on name) | all pages, cached 60s |
| `who_is_on_call` | always | `GET /services` | none | resolve the service: exact ID → exact name → substring | all pages, cached 60s |
| | if the service has a policy | `GET /oncalls` | `escalation_policy_ids[]` (the service's default policy); `include[]=users,contact_methods` | group by escalation level | all pages |
| `list_open_incidents` | if `service` is given | `GET /services` | none | resolve the service | all pages, cached 60s |
| | if `assigned_to` = "me" | `GET /users/me` | none | none | one request, result kept for the process |
| | if `assigned_to` = a name or email | `GET /users` | `query` | 1 match → its ID; several → ambiguous | one request |
| | always | `GET /incidents` | `statuses[]` triggered + acknowledged; `service_ids[]`; `urgencies[]`; `user_ids[]` | none | **one page**: `limit` 1–100, `offset`, returns `next_offset` |
| `get_incident_context` | always | `GET /incidents/{ref}` | ID or number | none | one request |
| | always | `GET /incidents/{id}/alerts` | `limit=10` | extract links | one request |
| | always | `GET /incidents/{id}/notes` | none | none | one request |
| | always | `GET /incidents/{id}/log_entries` | `limit=20` | none | one request |
| `get_incident_status_board` | if `assigned_to` is given | `GET /users/me` or `GET /users` | `query` | the same name resolution as above | one request |
| | always | `GET /incidents` | `statuses[]` triggered + acknowledged; `user_ids[]` | **`priorities`** (default P1), plus counts of the non-matching incidents | **all pages**, up to 1,000, `truncated` beyond that |
| | if anything matched | `GET /oncalls` | `escalation_policy_ids[]` (each incident's own policy, 100 per request); `escalation_levels[]=1`; `include[]=users,contact_methods` | keep level 1 only | all pages |
| | if anything matched | `GET /services` | none | look up each service's status | all pages, cached 60s |

The status board filters priority in Python because it also reports what didn't match (for
example, unprioritized high-urgency incidents) and needs the full set for % acknowledged and
ranking. `who_is_on_call` uses the service's default escalation policy; the status board uses
each incident's own policy, which can differ if the incident was reassigned.

Design spec: [`docs/superpowers/specs/2026-11-22-pagerduty-mcp-design.md`](docs/superpowers/specs/2026-11-22-pagerduty-mcp-design.md)

## Quick start

Requires [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you; the MCP SDK needs 3.10+).

```bash
uv sync
export PAGERDUTY_API_TOKEN=<your token>
uv run pytest                          # offline tests, no network needed
uv run python scripts/demo.py          # scripted demo over MCP against the real API
```

The token is read only from `PAGERDUTY_API_TOKEN` and is never stored in the repo.

## Connect to an LLM

**Claude Code**

```bash
claude mcp add pagerduty -e PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN -- uv run --directory /absolute/path/to/this/repo pd-mcp
```

Then ask Claude things like the examples below. All tools are marked read-only.

**Codex** (CLI or the Codex desktop app; both read `~/.codex/config.toml`)

```bash
codex mcp add pagerduty --env PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN -- uv run --directory /absolute/path/to/this/repo pd-mcp
```

Desktop apps opened from the Dock don't load your shell profile, so if `uv` isn't found, use its
full path (`which uv`) as the command.

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "pagerduty": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/this/repo", "pd-mcp"],
      "env": { "PAGERDUTY_API_TOKEN": "<your token>" }
    }
  }
}
```

**MCP Inspector:** `npx @modelcontextprotocol/inspector -e PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN uv run pd-mcp`

**Without a model:** `scripts/demo.py` starts the server over stdio as a real MCP client and
runs one scenario per persona, printing each tool call and result.

## Example questions by persona

The tools are persona-agnostic (they return data; the model decides how to present it), but
they were checked against three kinds of user:

| Persona | Question | Tool calls |
|---|---|---|
| Executive | "How bad is it right now? Is anyone on it?" | `get_incident_status_board` (summary block) |
| Executive | "Which services are unhealthy?" | `list_services` |
| Incident commander | "Tabulate services with P1s, who's on call, and the bridge." | `get_incident_status_board` |
| Incident commander | "What do I need to focus on immediately?" | `get_incident_status_board` (rows are ranked) |
| Incident commander | "Who's on call for Widget Pro Beta?" | `who_is_on_call` |
| Responder | "Any open high-urgency incidents, and has anyone acked them?" | `list_open_incidents(urgency="high")` |
| Responder | "Summarize incident 6 and find logs/telemetry." | `get_incident_context("6")` |
| Responder | "What's assigned to me?" | `list_open_incidents(assigned_to=...)` |

## Rate limits and retries

PagerDuty allows **960 requests/minute per API key**. The test token is likely shared by many
people, so 429s can happen even when this server is quiet. Facts the design is built on (from
PagerDuty's docs and the test account):

- A 429 has **no `Retry-After`**. PagerDuty sends `ratelimit-limit`, `ratelimit-remaining` and
  `ratelimit-reset` (seconds until the window resets), and occasionally a 429 with no headers.
- PagerDuty recommends making requests **serially** per token.

All of the handling lives in one place, [`src/pd_mcp/client.py`](src/pd_mcp/client.py):

| Situation | What the client does |
|---|---|
| 429 with `ratelimit-reset` | Waits exactly that long plus 0–0.5s jitter, then retries. Never retries earlier: that is guaranteed to fail and only adds load. |
| 429 without headers | Exponential backoff with full jitter: random 0–2s, then 0–4s, … |
| 500/502/503/504, timeout, connection error | Short exponential backoff with full jitter: 0–0.5s, 0–1s, 0–2s (503 `Retry-After` honoured) |
| 400/401/403/404 | No retry; returned as a clear error |

Guardrails against making things worse:

- **One request at a time** (a lock), never parallel requests.
- **Shared cooldown:** a 429 with `ratelimit-reset` records "blocked until T" for the whole
  server. Any later request (from another tool, or the model calling again) waits or fails
  immediately **without sending anything to PagerDuty**. One 429 cannot turn into N retries.
- **Hard limits:** at most 3 retries per request and **10s of total retry waiting per tool
  call** (one budget shared by every request in that call). If the required wait is longer
  than what's left, it fails immediately instead of retrying pointlessly. The budget counts
  waiting, not request time: each request also has a 5s timeout, so a call during a PagerDuty
  outage can take longer than 10s in the worst case (see tradeoffs).
- **No sneaking past the cooldown:** the cooldown is set and re-checked while holding the
  request lock, so a call that was queued behind a request that just got a 429 doesn't send.
  A 429 without headers also sets a (shorter) cooldown.
- **Proactive throttle:** when `ratelimit-remaining` drops below 20, pause briefly before the next request.
- **The model sees a structured error, never an empty list:**
  `{"error": "rate_limited", "retry_after_seconds": 18, "message": "... Do not retry before 18s ..."}`.
  For an on-call tool, "couldn't check" must never look like "nobody is on call".

Avoiding fan-out (one question turning into many requests):

- Multi-value filters (`escalation_policy_ids[]`, `service_ids[]`, `user_ids[]`, `statuses[]`)
  instead of one request per item.
- `include[]=users&include[]=contact_methods` on `/oncalls` returns people **and** their
  email/phone/SMS in one request instead of 1 + N.
- The status board answers "all P1s with on-call and bridge" in 2 requests whatever the number
  of services.
- Pagination uses `limit=100`; a 429 on page 3 retries page 3 only; a page that ultimately
  fails fails the whole call (no silently partial lists). Filters are pushed to PagerDuty to
  stay far from the 10,000 offset cap.

All numbers are configurable: `PD_MAX_RETRIES`, `PD_WAIT_BUDGET_SECONDS`,
`PD_SERVER_ERROR_BASE_SECONDS`, `PD_RATE_LIMIT_FALLBACK_BASE_SECONDS`,
`PD_THROTTLE_REMAINING_THRESHOLD`, `PD_REQUEST_TIMEOUT_SECONDS`, `PD_SERVICE_CACHE_TTL_SECONDS`.

What a single client can't control: other processes using the same token. Honouring
`ratelimit-reset` with jitter is the best it can do; PagerDuty recommends a separate key per
deployment.

## Testing

```bash
uv run pytest                                                        # offline tests
PD_LIVE=1 PAGERDUTY_API_TOKEN=... uv run pytest tests/test_live.py   # read-only smoke tests
```

- **Offline tests** use `httpx.MockTransport` and a fake clock, so retry timing is asserted
  exactly and runs instantly: 429 with/without headers, 5xx, budget exhaustion, cooldown
  blocking a second call *without a request*, a 429 mid-pagination, HTML error bodies, plus
  every tool's shaping and edge cases.
- **Why not trigger real 429s?** That means >960 requests/minute on a shared token, which would
  rate-limit everyone else using it and make tests depend on other people's traffic.
- **Live tests** are opt-in, read-only, and assert structure only. The test account has no P1s,
  conference bridges or alert payloads, so those paths are covered by offline tests only.

## Assumptions and tradeoffs

- **Read-only.** Safer to hand to an LLM; write actions are Phase 2 (below).
- **"P1" means PagerDuty's priority field.** High-urgency incidents without a priority are not
  counted as P1s but are reported in `other_open`, so "no P1s" never hides a real incident.
- **"Acknowledged" follows the incident status**, not the acknowledgements list (acks can time
  out and the incident reverts to triggered).
- **First/last name** come from splitting PagerDuty's single `name` field on the first space.
- **Service matching:** exact ID, then exact name, then substring, case-insensitive. Several
  matches return `{"ambiguous": true, "candidates": [...]}` for the model to ask about.
- **Account-level tokens** can't tell who "me" is (`/users/me` fails), so `assigned_to="me"`
  returns `identity_unknown` and the model asks for a name or email. They also can't restrict
  contact details by who is asking; real deployments should use per-user tokens and
  PagerDuty's own permissions.
- **Service status** (`critical` etc.) is PagerDuty-computed and coarse (ignores priority); it
  is shown as a signal and used only to warn when a service is disabled or in maintenance.
- **Bounded detail:** 10 most recent alerts and 20 log entries per incident; incident lists
  capped at 100. PagerDuty doesn't store application logs/metrics, so `get_incident_context`
  returns alert payloads and **links** to where the logs live.
- **Wait budget, not a wall-clock deadline.** Worst case during an outage: 4 attempts × 5s
  timeout + retry waits. A strict wall-clock deadline (shrinking each request's timeout) is a
  straightforward next step if MCP clients in practice time out sooner.
- **Unexpected responses** (non-JSON 200s from proxies, malformed incident references) become
  structured errors; anything truly unexpected returns `internal_error` rather than a traceback.
- **Service list cached 60s**, so a just-created service can take up to a minute to appear.
- **Pagination is eager where the tool computes over the whole set, on demand where it
  only lists.** The status board fetches every page (capped at 1,000 incidents, flagged with
  `truncated`), because % acknowledged and the ranking are wrong on a partial set.
  `list_open_incidents` returns one page per call plus `next_offset`, and the model asks for
  the next page by passing it back as `offset`.
- **Offset paging is stateless.** PagerDuty keeps no cursor between requests, so the model
  must resend the same filters with each page (the tool description says so). If incidents
  open or resolve between calls, a page can skip or repeat an item. An opaque cursor token
  that carries the filters would remove the first risk, not the second.
- **PagerDuty's paging limit (`offset + limit` ≤ 10,000) is left to PagerDuty.** Its 400 is
  passed through as `bad_request` with PagerDuty's message. Copying the limit into this code
  or config would create a second source of truth that drifts if PagerDuty changes it.

## Local models

Any MCP client works. To use Ollama you need a model with tool-calling support (e.g.
`qwen3:8b` or `llama3.1:8b`; `ollama show <model>` lists `tools` under Capabilities) and an
MCP-to-Ollama bridge. That bridge was left out to keep scope small.

## Phase 2: automation (not implemented)

The same tools are building blocks for an agent that triages on its own: investigate and
acknowledge low-priority incidents; investigate high-priority ones and leave a note for a
human to act on. What it would take:

- **Write tools:** acknowledge/resolve (`PUT /incidents/{id}`) and add note
  (`POST /incidents/{id}/notes`), which need a `From: <email>` header with account tokens.
- **The loop lives outside the MCP server** (a scheduled agent), triggered by **PagerDuty
  webhooks**, not polling: polling burns rate limit for nothing most of the time.
- **Guardrails:** dry-run by default, an allowlist of services/priorities, a cap on actions per
  run, a note on every automated action, never auto-resolve, and MCP `destructiveHint` so
  clients ask before running write tools. Auto-acknowledging stops escalation, so a wrong call
  silences a real outage.
- **Retries differ for writes:** a 429 is always safe to retry (nothing happened), but a timeout
  on `POST /notes` may have succeeded, so it must not be retried blindly.
- **Mitigation** (runbooks, restarts) belongs to PagerDuty Automation Actions or other systems.
- Not testable live here: the test account is shared, so writes would affect other users.

## Project layout

```
src/pd_mcp/config.py    settings from environment variables
src/pd_mcp/client.py    PagerDuty HTTP: auth, serial requests, retries, cooldown, budget, pagination
src/pd_mcp/shaping.py   pure functions turning PagerDuty JSON into compact results
src/pd_mcp/tools.py     the five tools (plain methods, testable without MCP)
src/pd_mcp/server.py    MCP wiring: names, descriptions, read-only annotations, error handling
tests/                  offline tests (mock transport) + opt-in live tests
scripts/demo.py         scripted MCP-client demo, one scenario per persona
```

## How AI was used

- Claude Code was used to implement this assignment from start to finish.
- Requirement gathering / brainstorming: I read through the requirement doc and had Claude also do the same. Claude was instructed not to proceed with anything until we were on the same page.
- What to build
  - Based on requirement from assignment -  Claude came up with a set of read-only service specific  - like querying for incidents tied to a service, finding who is oncall for a service. 
  - My overarching instinct was how to present this as a harness-independent demo and to come up with hero personas and flows. 
  - An exec would be interested in: "can you tabulate and show me how bad is it right now and is anyone on it?", "Show me unacknowledged incidents?"
  - An oncall engineer might run queries: "Go through unacknowledged tickets for my service and summarize findings for me", "Root cause ticket 123"
  - [Out of scope]: An automated agent to root cause and mitigate low priority incidents based on runbooks
  - [Out of scope]: An automated agent to root cause high priority incidents based on runbook and present to user before performing any destructive actions.
- Brainstorming
  - Given that certain flows could span across services, I insisted we build a discover services tool that allows the model to find all services given a keyword
    - this allows us to build dashboard that spans multiple services
    - this allows us to disambiguate keywords
    - the assignment listed "payments" service, but the API didn't return a payments service for the test account
  - Keep things read-only as it is a shared API key
  - Moved the automated agents to phase 2 as it involved building webhooks and would require investigation
- Technical design
    - Lots of back and forth on this, I raised concerns around:
      - multi threaded app spamming the service
      - threads across multiple process could end up retrying at the same time
      - how retrying in response to 429 needs to be deliberate and not spam the service
    - Claude and I came up with following:
      - 1 active network call per server process at any given time.
      - Limits: each network request can be retried 3 times, but also every tool call can only spend a budget of 10s for waiting between retries. Whichever runs out first ends the call, with rate_limited or upstream_unavailable plus retry_after_seconds.
      - Tool network timeout is 5s. This caps how long a slow network call could stall other network calls behind it.
      - Network errors and 5xx:
        - we retry with shorter delay
        - error out with `upstream_unavailable` if retries or waiting budget is exhausted
      - 429:
        - I wanted this strategy to be intentional as unbounded retries will swamp services
        - Claude suggested we could honor the `ratelimit-reset` header that comes with 429 and retry after that.
        - If there is no header with 429 we retry with exponential backoff
      - Retrying across different threads:
        - Each tool could be invoked independently by the harness
        - Lock ensures that there is only 1 network request at a time
        - If any tool call gets a 429, it updates a shared variable to say when the next network request could be made, which could then be used by other threads.
      - Adding jitter to randomize the retry time:
        - To randomize the exact times at which the retries are sent out across different processes, we added random jitter
- Claude went to work:
  - Used Claude Code's superpowers plugin (brainstorm → spec → plan → TDD) to spec the requirements out; the spec and plan are in [`docs/superpowers/`](docs/superpowers/)
  - Used the same plugin to do TDD
  - Claude wrote almost all of the code, as I am not well versed in Python
  - Claude coached me through the file structure and code organization
- Independent review:
  - Once the build was done, a separate reviewer agent (a fresh Claude instance that hadn't written the code) reviewed the whole change against the spec and plan.
  - It found real bugs, several of them in exactly the multi-threading area I was worried about:
    - A request already waiting for the lock could still be sent right after another thread got a 429, defeating the shared cooldown. The fix re-checks the cooldown under the lock.
    - A 429 without rate-limit headers didn't set a cooldown, so other threads kept sending.
    - "Assigned to me" combined with a 429 was reported as `identity_unknown` instead of `rate_limited`.
    - Non-JSON responses, string error bodies and malformed incident references leaked raw exceptions instead of structured errors.
    - The status board dropped the `truncated` flag.
  - Each fix started with a test that reproduced the bug and failed, then the fix made it pass (commit `ccaa29f`).
- Disagreement on pagination:
  - Claude and I disagreed on how pagination was done. Claude's implementation was eager pagination, but I was interested in on-demand.
  - It turns out we were both right, for different flows.
  - For the dashboard and other flows where we need to compute values on the total set, we needed eager pagination,
  - while the list of open incidents could use on-demand pagination.
- Code modification:
  - Claude helped me set up my dev environment
  - Claude guided me through the code changes to make the open incidents pagination on-demand
  - It also guided me to write unit tests for the same
- Testing and how the work was checked:
  - 102 offline tests (`uv run pytest`). The rate-limit tests use a fake clock and a fake PagerDuty at the HTTP layer, so 429s, missing headers, timeouts and the wait budget are checked to exact timings without touching the shared token.
  - I suggested splitting testing this way: the real test token only for read-only smoke tests (`PD_LIVE=1`, see [Testing](#testing)), and simulated 429s for everything else.
  - I ran `scripts/demo.py`, which drives the server over MCP the same way Claude does, with one scenario per persona.
  - Claude helped me test the tools inside Claude Code.
  - I also connected the same server to Codex, with no code changes, and asked the same persona questions. It gave the same answer as Claude: it called `list_services` (to get the total service count) and `get_incident_status_board`.
  - That extra `list_services` call led to a small change I made myself: the status board summary now includes `total_services`. Afterwards, "Tabulate all open incidents with who's on call and the bridge and summarize overall health" was answered with a single `get_incident_status_board` call in both Claude Code and Codex ("1 of 22 services"). Questions worded around services ("how bad are my services") still call `list_services` too: the wording drives which tools the model picks.
  - I walked through the code layer by layer with Claude and questioned the parts I didn't understand, then made the on-demand pagination change myself.
  - Ollama integration was dropped from scope; see [Local models](#local-models).

