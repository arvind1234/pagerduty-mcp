# PagerDuty MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Python MCP server with five read-only PagerDuty tools (services, on-call, open incidents, incident context, incident status board) that behaves well under PagerDuty rate limits.

**Architecture:** One `PagerDutyClient` owns everything about talking to PagerDuty (auth, serial requests, shared 429 cooldown, retries within a per-tool-call wait budget, pagination). A `Tools` class turns client responses into compact, LLM-friendly dicts using pure helpers in `shaping.py`. `server.py` only wires `Tools` methods to MCP and converts `PagerDutyError` into the structured error dict.

**Tech Stack:** Python 3.12 (via uv), `mcp` 2.x (`mcp.server.mcpserver.MCPServer`, verified 2.3.0), `httpx` (sync client, `httpx.MockTransport` for tests), `pytest`, `anyio` pytest plugin (ships with mcp).

**Spec:** `docs/superpowers/specs/2026-11-22-pagerduty-mcp-design.md`

## Global Constraints

- `requires-python = ">=3.10"`; develop and test on Python 3.12 via `uv`.
- Runtime deps: `mcp>=2,<3`, `httpx`. Dev deps: `pytest`. No other dependencies.
- Token only from env var `PAGERDUTY_API_TOKEN`; never written to any file in the repo.
- Every PagerDuty request is a GET to `https://api.pagerduty.com` with headers `Authorization: Token token=<token>` and `Accept: application/vnd.pagerduty+json;version=2`.
- One in-flight request per process (lock). No parallel requests. Never one request per list item (use `[]` multi-value filters and `include[]`).
- Retry settings (defaults, env-overridable): `PD_MAX_RETRIES=3`, `PD_WAIT_BUDGET_SECONDS=10`, `PD_SERVER_ERROR_BASE_SECONDS=0.5`, `PD_RATE_LIMIT_FALLBACK_BASE_SECONDS=2`, `PD_THROTTLE_REMAINING_THRESHOLD=20`, `PD_REQUEST_TIMEOUT_SECONDS=5`, `PD_SERVICE_CACHE_TTL_SECONDS=60`.
- Tools never raise to MCP; errors are `{"error": <code>, "message": ..., "retry_after_seconds"?: int}` with codes `rate_limited`, `upstream_unavailable`, `auth_failed`, `not_found`, `bad_request`, `identity_unknown`.
- Ambiguous matches are results, not errors: `{"ambiguous": true, "candidates": [{"id", "name"}]}`.
- All tools carry MCP annotation `ToolAnnotations(readOnlyHint=True)`.
- Tool descriptions that take a service include: *"If you don't know the exact service name, call list_services first."*
- Run tests with `uv run pytest` from the repo root. Live tests run only when `PD_LIVE=1`.
- Commit after every task; end commit messages with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Service name typed with odd spacing/case (`"  widget PRO beta "`) → resolves like the exact name (test in Task 5).
2. A 5xx with an HTML/non-JSON body (proxy 502) → retried, then `upstream_unavailable`; never a JSON decode traceback (test in Task 2).
3. On-call user with a one-word name (`"Cher"`), no contact methods, or a phone with `country_code: null` → no KeyError; empty last name, empty lists, number without `+` prefix (test in Task 5).
4. Incident given as `"#6"` or `" 6 "` → treated as `"6"` (test in Task 7).
5. `PAGERDUTY_API_TOKEN` unset at startup → one clear line on stderr and exit code 1, not a traceback (test in Task 1, wired in Task 9).

---

## File Structure

```
pyproject.toml                 package pd_mcp (src layout), script pd-mcp = pd_mcp.server:main
src/pd_mcp/__init__.py         empty
src/pd_mcp/config.py           Settings dataclass + load_settings(env)
src/pd_mcp/client.py           PagerDutyError, PagerDutyClient (get, paginate, deadline)
src/pd_mcp/shaping.py          pure functions: name split, contact methods, on-call levels, incident summaries, alert links
src/pd_mcp/tools.py            Tools class: five tool methods + service/user resolution + service cache
src/pd_mcp/server.py           build_server(tools) -> MCPServer, main()
tests/conftest.py              FakePD mock router + make_client fixture helper
tests/fixtures.py              builders for PD-shaped JSON (service, user, oncall, incident, alert)
tests/test_config.py
tests/test_client.py
tests/test_shaping.py
tests/test_tools.py
tests/test_server.py
tests/test_live.py             skipped unless PD_LIVE=1
scripts/demo.py                MCP stdio client running persona scenarios A1, B1, C2
README.md
```

`shaping.py` is a split of the spec's `tools.py` so the pure formatting logic is testable without HTTP.

---

### Task 1: Project scaffold and settings

**Files:**
- Create: `pyproject.toml`, `src/pd_mcp/__init__.py`, `src/pd_mcp/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class Settings:
      api_token: str
      base_url: str = "https://api.pagerduty.com"
      max_retries: int = 3
      wait_budget_seconds: float = 10.0
      server_error_base_seconds: float = 0.5
      rate_limit_fallback_base_seconds: float = 2.0
      throttle_remaining_threshold: int = 20
      request_timeout_seconds: float = 5.0
      service_cache_ttl_seconds: float = 60.0

  def load_settings(env: Mapping[str, str] | None = None) -> Settings  # env defaults to os.environ
  # raises ValueError("PAGERDUTY_API_TOKEN is not set") when missing/blank
  ```

- [ ] **Step 1: Create `pyproject.toml`** with `[project] name="pd-mcp"`, `requires-python=">=3.10"`, deps `mcp>=2,<3`, `httpx`; `[project.scripts] pd-mcp = "pd_mcp.server:main"`; `[dependency-groups] dev = ["pytest"]`; hatchling build backend with `packages = ["src/pd_mcp"]`; `[tool.pytest.ini_options] testpaths = ["tests"]`. Run `uv python pin 3.12 && uv sync`. Expected: `.venv` created, no errors.

- [ ] **Step 2: Write the failing tests**

```python
from pd_mcp.config import load_settings, Settings
import pytest

def test_defaults():
    s = load_settings({"PAGERDUTY_API_TOKEN": "tok"})
    assert s == Settings(api_token="tok")
    assert (s.max_retries, s.wait_budget_seconds, s.throttle_remaining_threshold) == (3, 10.0, 20)

def test_env_overrides():
    s = load_settings({"PAGERDUTY_API_TOKEN": "tok", "PD_MAX_RETRIES": "5",
                       "PD_WAIT_BUDGET_SECONDS": "2.5", "PD_SERVICE_CACHE_TTL_SECONDS": "0"})
    assert (s.max_retries, s.wait_budget_seconds, s.service_cache_ttl_seconds) == (5, 2.5, 0.0)

@pytest.mark.parametrize("env", [{}, {"PAGERDUTY_API_TOKEN": "  "}])
def test_missing_token(env):
    with pytest.raises(ValueError, match="PAGERDUTY_API_TOKEN is not set"):
        load_settings(env)
```

- [ ] **Step 3: Run** `uv run pytest tests/test_config.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 4: Implement `config.py`** per the Interfaces block; env var names are the Global Constraints names.
- [ ] **Step 5: Run** `uv run pytest tests/test_config.py -v`. Expected: 4 passed.
- [ ] **Step 6: Commit** `git add pyproject.toml uv.lock .python-version src tests && git commit -m "feat: project scaffold and settings"`

---

### Task 2: Client requests, error mapping and retries

**Files:**
- Create: `src/pd_mcp/client.py`, `tests/conftest.py`
- Test: `tests/test_client.py`

**Interfaces:**
- Consumes: `Settings` (Task 1).
- Produces:
  ```python
  class PagerDutyError(Exception):
      def __init__(self, code: str, message: str, retry_after_seconds: float | None = None): ...
      code: str; message: str; retry_after_seconds: float | None
      def to_dict(self) -> dict  # {"error", "message"} + "retry_after_seconds": math.ceil(x) when not None

  class PagerDutyClient:
      def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None,
                   sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic,
                   rand: Callable[[float, float], float] = random.uniform): ...
      blocked_until: float   # monotonic time until which the shared 429 cooldown applies (0.0 initially)
      def get(self, path: str, params: list[tuple[str, str | int]] | None = None) -> dict
  ```
  `params` is a list of tuples so repeated keys like `statuses[]` work.
- Produces (tests/conftest.py):
  ```python
  class FakePD:
      requests: list[httpx.Request]
      def add(self, path: str, *responses: dict | httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]) -> None
      # queued per path in order; the last one repeats; dict -> 200 JSON; Exception -> raised from transport
      def transport(self) -> httpx.MockTransport
  def rl(status: int = 429, reset: int | None = None, remaining: int | None = None, body: dict | str | None = None, headers: dict | None = None) -> httpx.Response
  # builds a response with lowercase ratelimit-* headers when given
  def make_client(fake: FakePD, **settings_overrides) -> tuple[PagerDutyClient, list[float]]
  # fake clock starting at 0 that advances by each sleep; rand=lambda a, b: b (always max); returns (client, sleeps)
  ```

Retry algorithm in `get` (the part the tests don't fully determine):
```
budget = current deadline's remaining seconds (Task 3), else settings.wait_budget_seconds
attempt = 0
loop:
    (cooldown check — Task 3)
    try: resp = http GET under lock
    except httpx.TimeoutException | httpx.TransportError: kind = "server", wait = rand(0, server_base * 2**attempt)
    if resp 2xx: (throttle — Task 3); return resp.json()
    if 429: if ratelimit-reset header: wait = reset + rand(0, 0.5); blocked_until = clock() + reset (Task 3 uses it)
            else: wait = rand(0, fallback_base * 2**attempt); kind = "rate"
    elif status in (500, 502, 503, 504): wait = Retry-After if 503 and header present else rand(0, server_base * 2**attempt)
    else: raise mapped non-retryable error (401/403 auth_failed, 404 not_found, other 4xx bad_request)
    if attempt == max_retries or wait > budget: raise rate_limited / upstream_unavailable with retry_after_seconds=wait
    sleep(wait); budget -= wait; attempt += 1
```
`rate_limited` message: `"PagerDuty rate limit reached. Do not retry before {N}s. Tell the user on-call/incident data is temporarily unavailable."` Non-JSON error bodies must never be parsed.

- [ ] **Step 1: Write `tests/conftest.py`** per the Interfaces block.
- [ ] **Step 2: Write the failing tests**

```python
def test_sends_auth_and_accept_headers(): # 200 -> returns json; headers exact per Global Constraints
def test_429_with_reset_waits_reset_plus_jitter():
    fake.add("/services", rl(reset=3), {"services": []})
    assert client.get("/services") == {"services": []} and sleeps == [3.5]
def test_429_without_headers_backs_off_2_then_4():
    fake.add("/x", rl(), rl(), {"ok": 1}); client.get("/x"); assert sleeps == [2.0, 4.0]
def test_429_without_headers_stops_when_budget_exceeded():
    fake.add("/x", rl())  # repeats
    with pytest.raises(PagerDutyError) as e: client.get("/x")
    assert e.value.code == "rate_limited" and e.value.retry_after_seconds == 8.0
    assert sleeps == [2.0, 4.0] and len(fake.requests) == 3
def test_5xx_retries_short_backoff():
    fake.add("/x", rl(500), rl(502), rl(504), {"ok": 1}); client.get("/x"); assert sleeps == [0.5, 1.0, 2.0]
def test_5xx_gives_up_after_3_retries():
    fake.add("/x", rl(500)); # -> upstream_unavailable, len(fake.requests) == 4
def test_503_honours_retry_after():
    fake.add("/x", rl(503, headers={"Retry-After": "1"}), {"ok": 1}); client.get("/x"); assert sleeps == [1.0]
def test_html_502_body_is_retried_not_parsed():
    fake.add("/x", rl(502, body="<html>bad gateway</html>"), {"ok": 1}); assert client.get("/x") == {"ok": 1}
def test_connect_error_is_retried():
    fake.add("/x", httpx.ConnectError("boom"), {"ok": 1}); assert client.get("/x") == {"ok": 1}
@pytest.mark.parametrize("status,code", [(401, "auth_failed"), (403, "auth_failed"), (404, "not_found"), (400, "bad_request")])
def test_non_retryable(status, code):
    # raises PagerDutyError(code); len(fake.requests) == 1; sleeps == []
def test_error_to_dict_rounds_retry_after_up():
    assert PagerDutyError("rate_limited", "m", 17.2).to_dict() == {"error": "rate_limited", "message": "m", "retry_after_seconds": 18}
```

- [ ] **Step 3: Run** `uv run pytest tests/test_client.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 4: Implement `PagerDutyError` and `PagerDutyClient.get`** per the algorithm (cooldown and throttle hooks may be no-ops until Task 3). `httpx.Client(base_url=settings.base_url, timeout=settings.request_timeout_seconds, transport=transport)`; a `threading.Lock` around the send.
- [ ] **Step 5: Run** `uv run pytest tests/test_client.py -v`. Expected: all pass.
- [ ] **Step 6: Commit** `git commit -am "feat: PagerDuty client with retry policy"` (add new files first).

---

### Task 3: Shared cooldown, per-tool-call deadline, proactive throttle

**Files:**
- Modify: `src/pd_mcp/client.py`
- Test: `tests/test_client.py`

**Interfaces:**
- Produces:
  ```python
  # on PagerDutyClient
  @contextmanager
  def deadline(self, seconds: float | None = None) -> Iterator[None]
  # sets a contextvar holding the remaining wait budget (default settings.wait_budget_seconds)
  # for every get()/paginate() inside the block; nested calls share one budget
  ```
- Behavior:
  - Before sending, if `clock() < blocked_until`: needed = `blocked_until - clock()`; if needed > remaining budget raise `rate_limited` with `retry_after_seconds=needed` **without sending**; else sleep(needed) and deduct.
  - After a 2xx with `ratelimit-remaining < threshold` and a `ratelimit-reset` header: sleep `min(1.0, reset / max(remaining, 1), remaining budget)` and deduct.

- [ ] **Step 1: Write the failing tests**

```python
def test_cooldown_blocks_next_call_without_request():
    fake.add("/x", rl(reset=30))
    with pytest.raises(PagerDutyError) as e1: client.get("/x")
    assert e1.value.retry_after_seconds == pytest.approx(30.5)   # reset + max jitter > budget
    with pytest.raises(PagerDutyError) as e2: client.get("/x")
    assert e2.value.code == "rate_limited" and e2.value.retry_after_seconds == pytest.approx(30)
    assert len(fake.requests) == 1
def test_cooldown_waits_when_within_budget():
    client.blocked_until = 4.0; fake.add("/x", {"ok": 1}); client.get("/x"); assert sleeps == [4.0]
def test_deadline_budget_is_shared_across_calls():
    fake.add("/a", rl(), {"ok": 1}); fake.add("/b", rl(), rl(), {"ok": 1})
    with client.deadline(5):
        client.get("/a")              # sleeps 2.0, 3.0 left
        with pytest.raises(PagerDutyError): client.get("/b")   # needs 2.0 then 4.0 > 1.0 left
    assert sleeps == [2.0, 2.0]
def test_throttle_pauses_when_remaining_low():
    fake.add("/x", rl(200, reset=10, remaining=5, body={"ok": 1})); client.get("/x"); assert sleeps == [1.0]
    fake.add("/y", rl(200, reset=1, remaining=2, body={"ok": 1})); client.get("/y"); assert sleeps[-1] == 0.5
def test_no_throttle_when_remaining_high():
    fake.add("/x", rl(200, reset=10, remaining=900, body={"ok": 1})); client.get("/x"); assert sleeps == []
```

- [ ] **Step 2: Run** `uv run pytest tests/test_client.py -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** `deadline`, the cooldown check and the throttle in `client.py`.
- [ ] **Step 4: Run** `uv run pytest tests/test_client.py -v`. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: shared 429 cooldown, per-call wait budget, throttle"`

---

### Task 4: Pagination

**Files:**
- Modify: `src/pd_mcp/client.py`
- Test: `tests/test_client.py`

**Interfaces:**
- Produces:
  ```python
  def paginate(self, path: str, key: str, params: list[tuple[str, str | int]] | None = None,
               max_items: int = 1000) -> tuple[list[dict], bool]   # (items, truncated)
  ```
  Requests `limit=100` and `offset=0,100,…`; stops when `more` is false or `max_items` reached; `truncated` is True when items were cut off or `more` was still true. Each page goes through `get`, so retries apply per page. Any page failure propagates (no partial result).

- [ ] **Step 1: Write the failing tests** (use a callable route that reads `offset` from the request URL and serves slices of 250 fake items)

```python
def test_paginates_until_more_false():
    items, truncated = client.paginate("/services", "services")
    assert len(items) == 250 and truncated is False
    assert [int(r.url.params["offset"]) for r in fake.requests] == [0, 100, 200]
def test_429_mid_pagination_retries_only_that_page():
    # route returns rl(reset=1) once for offset=100
    items, _ = client.paginate("/services", "services")
    assert len(items) == 250
    assert [int(r.url.params["offset"]) for r in fake.requests] == [0, 100, 100, 200]
def test_max_items_truncates():
    items, truncated = client.paginate("/services", "services", max_items=120)
    assert len(items) == 120 and truncated is True
def test_page_failure_raises_not_partial():
    # offset=100 always 500 -> pytest.raises(PagerDutyError) code "upstream_unavailable"
def test_passes_filters_through():
    client.paginate("/incidents", "incidents", [("statuses[]", "triggered"), ("statuses[]", "acknowledged")])
    assert fake.requests[0].url.params.get_list("statuses[]") == ["triggered", "acknowledged"]
```

- [ ] **Step 2: Run** `uv run pytest tests/test_client.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement `paginate`.**
- [ ] **Step 4: Run** `uv run pytest tests/test_client.py -v`. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: offset pagination without silent partial results"`

---

### Task 5: Shaping helpers, service resolution, `list_services`, `who_is_on_call`

**Files:**
- Create: `src/pd_mcp/shaping.py`, `src/pd_mcp/tools.py`, `tests/fixtures.py`
- Test: `tests/test_shaping.py`, `tests/test_tools.py`

**Interfaces:**
- Consumes: `PagerDutyClient.get/paginate`, `PagerDutyError` (Tasks 2–4), `FakePD`, `make_client` (Task 2).
- Produces (`shaping.py`):
  ```python
  def split_name(name: str) -> tuple[str, str]                    # ("Kyle", "Martinez"); ("Cher", "")
  def format_contact_methods(methods: list[dict]) -> dict[str, list[str]]
  # {"email": [...], "phone": ["+1 4155550028"], "sms": [...]}; types email_/phone_/sms_contact_method; others dropped;
  # phone/sms "+{country_code} {address}", just address when country_code is null
  def shape_oncall_levels(oncalls: list[dict]) -> list[dict]
  # [{"level": int, "on_call": [{"first_name","last_name","email","until","contact_methods"}]}], levels ascending, users de-duplicated per level
  ```
- Produces (`tools.py`):
  ```python
  class AmbiguousMatch(Exception):
      candidates: list[dict]            # [{"id", "name"}]
      def to_dict(self) -> dict         # {"ambiguous": True, "candidates": [...]}

  class Tools:
      def __init__(self, client: PagerDutyClient, settings: Settings,
                   now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                   clock: Callable[[], float] = time.monotonic): ...
      def list_services(self, query: str | None = None) -> dict
      def resolve_service(self, service: str) -> dict     # raw PD service dict; raises AmbiguousMatch / PagerDutyError("not_found")
      def who_is_on_call(self, service: str) -> dict
  ```
  Service list comes from `paginate("/services", "services")`, cached for `settings.service_cache_ttl_seconds` using `clock`. Resolution matches on stripped, case-insensitive input: exact id → exact name → substring. `not_found` message: `"No service matches '<input>'. Call list_services to see available services."`
- Produces (`tests/fixtures.py`): `service(id, name, ep_id, status="active") -> dict`, `user(id, name, email, phone=None, country_code=1) -> dict` (with `contact_methods`), `oncall(ep_id, level, user, end=None) -> dict`, `incident(id, number, title, service_id, service_name, ep_id, status="triggered", urgency="high", priority=None, created_at="2026-11-22T10:00:00Z", acked_by=None, assignees=(), bridge=None) -> dict`, `alert(id, summary, details=None, links=()) -> dict`. Shapes follow what the real API returned (see spec §3).

- [ ] **Step 1: Write failing shaping tests**

```python
def test_split_name(): assert split_name("Kyle Martinez") == ("Kyle", "Martinez"); assert split_name("Mary Ann Smith") == ("Mary", "Ann Smith"); assert split_name("Cher") == ("Cher", "")
def test_contact_methods_formatting():
    # email, phone cc=1, sms cc=1, push type, phone cc=None
    assert out == {"email": ["k@example.com"], "phone": ["+1 4155550028", "4155550000"], "sms": ["+1 4155550028"]}
def test_contact_methods_empty(): assert format_contact_methods([]) == {"email": [], "phone": [], "sms": []}
def test_oncall_levels_sorted_and_deduped():  # level 2 entry before level 1 in input; same user twice at level 1 (two schedules)
    assert [l["level"] for l in out] == [1, 2] and len(out[0]["on_call"]) == 1
```

- [ ] **Step 2: Write failing tool tests**

```python
def test_list_services_shape_and_query():
    out = tools.list_services("pro")
    assert out["count"] == 2 and out["services"][0] == {"id": "PG6HW8H", "name": "Widget Pro Beta", "status": "critical", "escalation_policy": {"id": "P24Y8QQ", "name": "Widget Pro Beta Escalation"}}
def test_services_are_cached():  # two calls -> one /services request
@pytest.mark.parametrize("q", ["PG6HW8H", "widget pro beta", "  widget PRO beta "])
def test_resolve_service_exact(q): assert tools.resolve_service(q)["id"] == "PG6HW8H"
def test_resolve_service_ambiguous(): # "Widget Pro" with "Widget Pro Beta" + "Widget Pro 10" -> AmbiguousMatch with 2 candidates
def test_resolve_service_not_found(): # PagerDutyError code "not_found", message mentions list_services
def test_who_is_on_call():
    out = tools.who_is_on_call("Widget Pro Beta")
    req = fake.requests[-1]
    assert req.url.path == "/oncalls"
    assert req.url.params.get_list("include[]") == ["users", "contact_methods"]
    assert req.url.params.get_list("escalation_policy_ids[]") == ["P24Y8QQ"]
    assert out["levels"][0]["on_call"][0]["first_name"] == "Kyle"
    assert out["levels"][0]["on_call"][0]["contact_methods"]["phone"] == ["+1 4155550028"]
    assert "warning" not in out
def test_who_is_on_call_nobody(): assert out["levels"] == [] and out["message"] == "No one is currently on call for Default Mobilization"
@pytest.mark.parametrize("status", ["disabled", "maintenance"])
def test_who_is_on_call_warns_when_service_wont_page(status): assert "will not page" in out["warning"]
```

- [ ] **Step 3: Run** `uv run pytest tests/test_shaping.py tests/test_tools.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 4: Implement** `shaping.py`, `tests/fixtures.py`, and `Tools.__init__`, `list_services`, `resolve_service`, `who_is_on_call`. `who_is_on_call` returns `{"service": {"id","name","status"}, "escalation_policy": {"id","name"}, "levels": [...]}` plus `warning` / `message` as above. Warning text: `"Service is <status>; it will not page anyone right now."`
- [ ] **Step 5: Run** the same command. Expected: all pass.
- [ ] **Step 6: Commit** `git commit -m "feat: list_services and who_is_on_call"` (after `git add`).

---

### Task 6: `list_open_incidents` and `assigned_to` resolution

**Files:**
- Modify: `src/pd_mcp/shaping.py`, `src/pd_mcp/tools.py`
- Test: `tests/test_shaping.py`, `tests/test_tools.py`

**Interfaces:**
- Produces (`shaping.py`):
  ```python
  def incident_summary(inc: dict) -> dict
  # {"id","number","title","status","urgency","priority" (priority.summary or None),
  #  "service": {"id","name"}, "created_at", "assigned_to": [names], "acknowledged_by": [{"name","at"}]}
  # acknowledged_by is [] unless status == "acknowledged"
  ```
- Produces (`tools.py`):
  ```python
  def resolve_user_id(self, assigned_to: str) -> str
  # "me" -> GET /users/me -> user id; any PagerDutyError from that call -> PagerDutyError("identity_unknown",
  #   "This server uses an account-level token, so it can't tell who 'me' is. Ask the user for their name or email.")
  # otherwise GET /users?query=<assigned_to> -> exactly one -> id; 0 -> not_found; >1 -> AmbiguousMatch
  # "me" result cached for the process lifetime
  def list_open_incidents(self, service: str | None = None, urgency: str | None = None,
                          assigned_to: str | None = None, limit: int = 50) -> dict
  # {"incidents": [...], "count", "truncated"}; empty -> also "message": "No open incidents matching <filters>"
  ```
  Request: `paginate("/incidents", "incidents", [("statuses[]","triggered"),("statuses[]","acknowledged"), + service_ids[] / urgencies[] / user_ids[]], max_items=clamp(limit, 1, 100))`.

- [ ] **Step 1: Write failing tests**

```python
def test_incident_summary_ack_timeout_counts_as_unacked():
    inc = incident(..., status="triggered", acked_by="Kyle Martinez")   # stale acknowledgements list
    assert incident_summary(inc)["acknowledged_by"] == []
def test_incident_summary_acknowledged(): assert incident_summary(acked)["acknowledged_by"] == [{"name": "Kyle Martinez", "at": "2026-11-22T10:05:00Z"}]
def test_list_open_incidents_filters_are_server_side():
    tools.list_open_incidents(service="Widget Pro Beta", urgency="high")
    p = fake.requests[-1].url.params
    assert p.get_list("statuses[]") == ["triggered", "acknowledged"]
    assert p.get_list("service_ids[]") == ["PG6HW8H"] and p.get_list("urgencies[]") == ["high"]
def test_list_open_incidents_empty_message(): assert out["incidents"] == [] and "No open incidents" in out["message"]
def test_assigned_to_me_with_account_token():
    fake.add("/users/me", rl(400, body={"error": {"message": "account-level access token"}}))
    with pytest.raises(PagerDutyError) as e: tools.list_open_incidents(assigned_to="me")
    assert e.value.code == "identity_unknown"
def test_assigned_to_name(): # /users?query=Kyle -> one user P8FOW6X -> user_ids[] == ["P8FOW6X"]
def test_assigned_to_ambiguous(): # two users -> AmbiguousMatch
def test_limit_clamped(): # limit=500 -> at most 100 items returned
```

- [ ] **Step 2: Run** `uv run pytest tests/test_shaping.py tests/test_tools.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement** `incident_summary`, `resolve_user_id`, `list_open_incidents`.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: list_open_incidents with assigned_to"`

---

### Task 7: `get_incident_context`

**Files:**
- Modify: `src/pd_mcp/shaping.py`, `src/pd_mcp/tools.py`
- Test: `tests/test_shaping.py`, `tests/test_tools.py`

**Interfaces:**
- Produces (`shaping.py`):
  ```python
  def shape_alert(alert: dict) -> dict          # {"id","status","severity","created_at","summary","details"}; tolerates body None
  def extract_links(alerts: list[dict]) -> list[dict]   # from body.contexts type "link": {"text","href","source_alert_id"}; de-duplicated by href
  ```
- Produces (`tools.py`):
  ```python
  def get_incident_context(self, incident: str) -> dict
  ```
  Normalizes input with `.strip().lstrip("#").strip()`. Requests in order: `GET /incidents/{ref}`, then using the returned `incident.id`: `GET /incidents/{id}/alerts` (`limit=10`), `GET /incidents/{id}/notes`, `GET /incidents/{id}/log_entries` (`limit=20`). Output keys exactly per spec §3.4: `incident`, `alerts`, `links`, `notes`, `timeline`, `counts`. `incident` = `incident_summary(...)` plus `description`, `escalation_policy {id,name}`, `conference_bridge` (or `None`), `html_url`. Timeline `type` drops the `_log_entry` suffix. Notes: `{"author": user.summary, "created_at", "content"}`.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("ref", ["6", "#6", " 6 ", "Q1V5DUDCJXCNJT"])
def test_incident_ref_normalised(ref): tools.get_incident_context(ref); assert fake.requests[0].url.path in ("/incidents/6", "/incidents/Q1V5DUDCJXCNJT")
def test_context_makes_four_requests_using_real_id():
    out = tools.get_incident_context("6")
    assert [r.url.path for r in fake.requests] == ["/incidents/6", "/incidents/Q1V5DUDCJXCNJT/alerts", "/incidents/Q1V5DUDCJXCNJT/notes", "/incidents/Q1V5DUDCJXCNJT/log_entries"]
    assert fake.requests[1].url.params["limit"] == "10" and fake.requests[3].url.params["limit"] == "20"
def test_context_extracts_telemetry_and_links():
    # alert with details {"error_rate": "12%"} and contexts [link to grafana, link to runbook]
    assert out["alerts"][0]["details"] == {"error_rate": "12%"}
    assert out["links"] == [{"text": "Grafana", "href": "https://grafana.example/d/1", "source_alert_id": "A1"}, {"text": "Runbook", "href": "https://wiki.example/rb", "source_alert_id": "A1"}]
def test_context_bridge_present_and_absent(): # bridge dict passed through; missing -> None
def test_context_timeline_types(): assert out["timeline"][0]["type"] == "notify"
def test_alert_with_null_body(): assert shape_alert({"id": "A", "body": None, ...})["details"] is None
def test_incident_not_found(): # /incidents/999 -> 404 -> PagerDutyError not_found
```

- [ ] **Step 2: Run** `uv run pytest tests/test_shaping.py tests/test_tools.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement** `shape_alert`, `extract_links`, `get_incident_context`.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: get_incident_context with telemetry and links"`

---

### Task 8: `get_incident_status_board`

**Files:**
- Modify: `src/pd_mcp/tools.py`
- Test: `tests/test_tools.py`

**Interfaces:**
- Consumes: `incident_summary`, `shape_oncall_levels`, `resolve_user_id`, `paginate`.
- Produces:
  ```python
  def get_incident_status_board(self, priorities: list[str] | None = None,
                                assigned_to: str | None = None) -> dict
  ```
  `None` → `["P1"]`; `[]` → all open incidents. Priority matching is case-insensitive on `priority.summary`. Requests: one paginated `/incidents` (open statuses, `user_ids[]` if assigned_to), then — only if rows exist — one `/oncalls` with all affected `escalation_policy_ids[]` (chunks of 100) and `include[]=users&include[]=contact_methods`, plus `escalation_levels[]=1`. Row fields and `summary`, `by_service`, `other_open`, `message` exactly per spec §3.5. `primary_on_call` = level-1 users for that incident's escalation policy as `{"name", "phone"}` (first phone or `None`). `age_minutes` = whole minutes from `created_at` to `now()`. Rows: unacknowledged first, then acknowledged; oldest first within each. `pct_acknowledged` = `round(100 * acked / total)`; with no rows `pct_acknowledged` and `oldest_unacked_minutes` are `None`. `service.status` comes from the cached service list (no extra request when cached; one `/services` call when cold).

- [ ] **Step 1: Write failing tests** (fixture: now = 2026-11-22T11:00Z; incidents: I1 P1 triggered 10:18 svc A; I2 P1 acknowledged 10:00 svc A; I3 P1 triggered 10:40 svc B with bridge; I4 no priority high urgency; I5 P3)

```python
def test_board_rows_ranked():
    out = tools.get_incident_status_board()
    assert [r["incident"]["id"] for r in out["rows"]] == ["I1", "I3", "I2"]
def test_board_summary():
    assert out["summary"] == {"total": 3, "acknowledged": 1, "pct_acknowledged": 33, "oldest_unacked_minutes": 42, "services_affected": 2}
def test_board_other_open(): assert out["other_open"] == {"unprioritized_high_urgency": 1, "other_priorities": 1}
def test_board_by_service(): assert {"service": "A", "incidents": 2, "acknowledged": 1} in out["by_service"]
def test_board_oncall_single_batched_request():
    oncall_reqs = [r for r in fake.requests if r.url.path == "/oncalls"]
    assert len(oncall_reqs) == 1
    assert sorted(oncall_reqs[0].url.params.get_list("escalation_policy_ids[]")) == ["EPA", "EPB"]
def test_board_row_fields():
    row = next(r for r in out["rows"] if r["incident"]["id"] == "I3")
    assert row["conference_bridge"] == {"conference_number": "+1 555 0100", "conference_url": "https://zoom.example/j/1"}
    assert row["primary_on_call"] == [{"name": "Kyle Martinez", "phone": "+1 4155550028"}]
    assert row["age_minutes"] == 20
def test_board_empty(): # only I4 open
    assert out["rows"] == [] and out["message"] == "No open P1 incidents"
    assert out["summary"]["pct_acknowledged"] is None and out["other_open"]["unprioritized_high_urgency"] == 1
    assert not any(r.url.path == "/oncalls" for r in fake.requests)
def test_board_all_priorities(): assert len(tools.get_incident_status_board(priorities=[])["rows"]) == 5
```

- [ ] **Step 2: Run** `uv run pytest tests/test_tools.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement** `get_incident_status_board`.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: incident status board"`

---

### Task 9: MCP server wiring

**Files:**
- Create: `src/pd_mcp/server.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `Tools`, `PagerDutyClient.deadline`, `PagerDutyError.to_dict`, `AmbiguousMatch.to_dict`, `load_settings`.
- Produces:
  ```python
  def build_server(tools: Tools) -> MCPServer
  # MCPServer("pagerduty", instructions=<one paragraph: read-only PagerDuty tools; start with list_services
  #   or get_incident_status_board; respect retry_after_seconds>)
  # registers 5 tools with the same names/params as the Tools methods, each
  #   @server.tool(annotations=ToolAnnotations(readOnlyHint=True), description=...)
  # each wrapper: with tools.client.deadline(): return method(...); except PagerDutyError/AmbiguousMatch: return e.to_dict()
  def main() -> None
  # load_settings(); on ValueError print the message to stderr and sys.exit(1);
  # build PagerDutyClient + Tools; build_server(...).run()   (stdio)
  ```
  Tool descriptions state what the tool returns and when to use it; `get_incident_context`'s states that PagerDuty has no application logs and `links` point to where they live; every service-taking tool includes the Global Constraints sentence.

- [ ] **Step 1: Write failing tests** (`@pytest.mark.anyio`; `anyio_backend` fixture returning `"asyncio"`)

```python
async def test_lists_five_read_only_tools():
    tools_ = await server.list_tools()
    assert sorted(t.name for t in tools_) == ["get_incident_context", "get_incident_status_board", "list_open_incidents", "list_services", "who_is_on_call"]
    assert all(t.annotations.read_only_hint for t in tools_)
async def test_rate_limit_becomes_structured_result():
    fake.add("/services", rl(reset=30))
    result = await server.call_tool("list_services", {})
    data = json.loads(result.content[0].text)
    assert data["error"] == "rate_limited" and data["retry_after_seconds"] == 31
async def test_ambiguous_becomes_result(): # who_is_on_call("Widget Pro") -> data["ambiguous"] is True
def test_main_without_token_exits_cleanly(monkeypatch, capsys):
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    with pytest.raises(SystemExit) as e: main()
    assert e.value.code == 1 and "PAGERDUTY_API_TOKEN is not set" in capsys.readouterr().err
```

- [ ] **Step 2: Run** `uv run pytest tests/test_server.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 3: Implement `server.py`.** If `call_tool`'s result shape differs from `result.content[0].text` in mcp 2.3, adjust the test helper to read the tool's JSON output from the result, not the assertions.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Smoke-test with the real server:** `PAGERDUTY_API_TOKEN=<token> uv run pd-mcp` starts and waits on stdin (Ctrl-C to stop) with no traceback.
- [ ] **Step 6: Commit** `git add src tests && git commit -m "feat: MCP server wiring"`

---

### Task 10: Live smoke tests, persona demo, README

**Files:**
- Create: `tests/test_live.py`, `scripts/demo.py`, `README.md`

**Interfaces:**
- Consumes: the `pd-mcp` entry point; `mcp.ClientSession`, `mcp.StdioServerParameters`, `mcp.client.stdio.stdio_client`.

- [ ] **Step 1: Write `tests/test_live.py`** — module-level `pytestmark = pytest.mark.skipif(os.environ.get("PD_LIVE") != "1", reason="set PD_LIVE=1 to hit the real API")`; builds real `Tools` from `load_settings()`. Structural assertions only (shared data may change):

```python
def test_live_list_services(): assert tools.list_services()["count"] > 0
def test_live_who_is_on_call(): out = tools.who_is_on_call(tools.list_services()["services"][0]["id"]); assert "levels" in out
def test_live_open_incidents(): assert "incidents" in tools.list_open_incidents()
def test_live_incident_context(): # for the first open incident, if any: keys == {"incident","alerts","links","notes","timeline","counts"}
def test_live_status_board(): assert set(tools.get_incident_status_board(priorities=[])["summary"]) >= {"total", "pct_acknowledged"}
```

- [ ] **Step 2: Run** `uv run pytest -v` → live tests skipped, rest pass. Then `PD_LIVE=1 PAGERDUTY_API_TOKEN=<token> uv run pytest tests/test_live.py -v` → 5 passed.
- [ ] **Step 3: Write `scripts/demo.py`** — starts `uv run pd-mcp` over stdio (passing through `PAGERDUTY_API_TOKEN`), lists tools, then runs and pretty-prints three scenarios labelled by persona: A1 Exec `get_incident_status_board {"priorities": []}`, B1 IC `get_incident_status_board {}` then `who_is_on_call` for the first affected service (or `list_services` if none), C2 Responder `list_open_incidents {}` then `get_incident_context` on the first incident. Run `PAGERDUTY_API_TOKEN=<token> uv run python scripts/demo.py`. Expected: three labelled sections, no tracebacks.
- [ ] **Step 4: Write `README.md`** with sections: Overview (5 tools, one line each); Quick start (`uv sync`, `export PAGERDUTY_API_TOKEN=...`, `uv run pytest`, demo command); Connect to Claude Code (`claude mcp add pagerduty -e PAGERDUTY_API_TOKEN=$PAGERDUTY_API_TOKEN -- uv run --directory /absolute/path/to/repo pd-mcp`) and Claude Desktop JSON snippet; Example questions per persona (spec §2 table); Rate limits and retries (spec §4 rules and the reasoning: no Retry-After, shared cooldown, budget, jitter, serial requests, batching); Testing (mock vs. opt-in live, and which paths only mocks cover); Assumptions and tradeoffs (spec §9); Local models (spec §8 note); Phase 2: automation (spec §10); How AI was used (placeholder heading for the candidate to fill in — the only intentional placeholder).
- [ ] **Step 5: Run** `uv run pytest -v` one final time. Expected: all pass, live skipped.
- [ ] **Step 6: Commit** `git add tests scripts README.md && git commit -m "docs: README, persona demo, live smoke tests"`
