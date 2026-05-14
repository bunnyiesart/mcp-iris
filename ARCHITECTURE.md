# mcp-iris — Architecture & Philosophy

## Background

This MCP server gives an LLM (Claude) read-only access to a DFIR-IRIS incident response platform.

A prior auto-generated MCP server existed in a different project. It exposed 88 tools by generating 1:1 wrappers from the IRIS OpenAPI spec. The problems were clear:

- **Tool overload** — 88 tools overwhelm LLM tool selection; the model picks poorly
- **No guardrails** — the LLM could freely call write/destructive endpoints
- **No intelligence** — no composite logic, no client-side filtering, no defaults
- **Unbounded queries** — calling `list_cases` with no filters dumped hundreds of cases into context and caused real DoS on the production IRIS server
- **Drift risk** — hand-maintaining 1:1 wrappers means paths/param names silently diverge from the real API

This server is a direct response to those failures.

---

## Core Philosophy

### 1. Read-Only, Always

No write endpoints in Phase 1. This is enforced at the server layer — write tools are simply not implemented. There is no code path to invoke them. A prompt instruction saying "don't write" is not a guardrail; not having the tool is.

### 2. Smart Proxy, Not API Mirror

Tools are designed around what a DFIR analyst (or an LLM acting as one) actually needs to do — not around what the API happens to expose. Some tools combine multiple API calls in parallel. Some add filtering the API cannot do. The LLM should never need to think about pagination, fallback endpoints, or day-vs-hour date granularity.

### 3. Tool Count Discipline

The curated tool set covers core SOC workflows without noise. Target: ~8–10 tools, not 88. Every tool needs a clear reason to exist. 1:1 endpoint wrappers that add no logic over the raw API are not included.

### 4. Hard Limits on Everything

All list/search operations have server-enforced defaults and caps:

- `list_cases` default: 15 cases, last 30 days, state=open
- `list_cases` max: 100 cases regardless of what the LLM requests
- `search_ioc_global` max: 20 cases searched
- `find_related_cases` max: 20 candidates scored, 10 returned
- Pagination is capped at `IRIS_MAX_PAGES` (default: 10)
- The LLM controls none of these internal parameters

The LLM can never dump hundreds of cases into context unchecked. These are code constraints, not prompt suggestions.

### 5. Rate Limiting at the Client Layer

Every outgoing HTTP request passes through a shared sliding-window rate limiter (default: 150 req/min, matching the legacy iris-tools scripts). The limiter is in `client.py:SlidingWindowRateLimiter`. The LLM cannot bypass it. Parallel fan-out tools (`search_ioc_global`, `find_related_cases`, `get_case_summary`) all share the same throttle.

### 6. TTL Cache for Reference Data

Lookup tables (states, severities, classifications, users) are stable data. They are cached in memory with a configurable TTL (default: 5 min) and only fetched from the API on a cache miss. This reduces call volume significantly for tools that need to resolve IDs.

### 7. Timezone-Aware Filtering

The IRIS API only accepts `YYYY-MM-DD` date params. The MCP server accepts full ISO datetime input from the LLM, expands the query to cover full UTC day boundaries (so no edge-hour cases are missed), fetches all results, and then applies client-side epoch comparison for hour-precise filtering. This logic is ported from the legacy iris-tools PHP scripts. Timezone is configurable via `IRIS_TZ` (default: `America/Sao_Paulo`, UTC-3).

Datetime fields returned by the API are naive UTC. The server localizes them to the configured timezone before returning results to the LLM.

### 8. Normalization vs. Raw Fields

**`list_cases`** returns raw API case dicts, localized but otherwise unmodified. The LLM chooses which fields to use. The API has evolved its response schema across IRIS versions; normalization is used internally (for filtering comparisons) but not imposed on the output.

**`get_case` and `get_case_summary`** return normalized case objects with a consistent field schema (`case_id`, `case_name`, `customer`, `state`, `severity`, `owner`, `open_date`, etc.). Normalization handles IRIS API variations: Python repr strings, nested dicts, renamed fields across versions.

### 9. Fallback Endpoint Chains

IRIS has changed API paths across versions. Every tool tries multiple endpoint variants in order, stopping on the first success and ignoring 404s. The chains are modeled after the legacy iris-tools scripts. The LLM never sees this complexity.

### 10. Consistent Identity

All requests carry a configurable `User-Agent` header (default: `iris-mcp/1.0 (+DFIR-IRIS)`). This mirrors the iris-tools pattern and makes server-side request logs readable.

---

## Architecture

### Stack

| Layer | Choice |
|---|---|
| Language | Python 3.12+ |
| MCP Framework | `mcp` library — FastMCP, stdio transport |
| HTTP Client | `httpx` (async) |
| Rate Limiting | asyncio sliding-window in `client.py` |
| Caching | In-process TTL dict in `cache.py` |
| Deployment | Docker, single container, stdio |

### Directory Layout

```
mcp-iris/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── ARCHITECTURE.md             # this file
└── src/
    └── iris_mcp/
        ├── server.py           # MCP entry point, tool registration, filter/sort logic
        ├── client.py           # HTTP client: auth, UA, rate limiting, pagination, fallback endpoints
        ├── filtering.py        # Client-side epoch filtering (hour-precise datetime)
        ├── cache.py            # TTL in-memory cache
        └── normalize.py        # Field normalization: handles IRIS API schema variations
```

### Module Responsibilities

**`server.py`**
- Registers all MCP tools via `@mcp.tool()`
- Implements `_apply_case_filters()` — client-side filter logic for state, customer, severity, owner, tags, search
- Implements `_localize_dt()`, `_localize_case()`, `_localize_raw_case()` — timezone conversion for API datetimes
- Implements `_sort_cases_desc()` — newest-first ordering on raw case dicts
- Enforces all hard limits (`_clamp()`)

**`client.py`**
- `IrisClient`: wraps `httpx.AsyncClient`, injects auth + UA headers
- `SlidingWindowRateLimiter`: tracks per-minute request timestamps, sleeps when at limit
- `paginate_cases()`: loops pages of `/manage/cases/filter`, respects `max_pages` cap
- `try_endpoints()`: tries a list of paths, returns first 200, ignores 404s, raises on other errors
- `extract_list()`: generic sub-resource list extractor for variable response shapes
- `get_client()`: module-level singleton, initialized from env vars

**`filtering.py`**
- `parse_user_datetime()`: parses ISO datetime or date string, localizes to user timezone
- `api_date_range()`: expands a local datetime range to UTC day strings for the API query
- `case_epoch_range()`: extracts open-time as float epoch range from a raw case dict
- `filter_cases_by_epoch()`: filters a case list to those overlapping `[start, end]`

**`normalize.py`**
- `normalize_case()`, `normalize_ioc()`, `normalize_asset()`, `normalize_task()`: map variable API field names to a consistent schema
- `_name()`: extracts a display name from values that may be nested dicts, plain strings, or IRIS Python repr strings (uses `ast.literal_eval` + regex fallback)
- `_pick()`: dot-path aware first-hit dict picker across multiple key candidates
- `extract_task_metrics()`: computes done/total/percent from a task list (ported from iris-tools PHP)

**`cache.py`**
- `TTLCache`: minimal in-process key-value store with configurable TTL per instance

---

## Configuration

All configuration is via environment variables. No config files.

| Variable | Default | Description |
|---|---|---|
| `IRIS_URL` | **required** | Base URL, e.g. `https://iris.internal` |
| `IRIS_API_KEY` | **required** | Bearer token |
| `IRIS_UA` | `iris-mcp/1.0 (+DFIR-IRIS)` | User-Agent string |
| `IRIS_TZ` | `America/Sao_Paulo` | Default timezone for datetime display and filtering |
| `IRIS_RATE_LIMIT` | `150` | Max API requests per minute |
| `IRIS_TIMEOUT` | `20` | HTTP request timeout (seconds) |
| `IRIS_INSECURE` | `0` | Set to `1` to skip TLS verification |
| `IRIS_LOOKUP_TTL` | `300` | Seconds to cache reference data |
| `IRIS_PER_PAGE` | `200` | Page size for paginated requests |
| `IRIS_MAX_PAGES` | `10` | Max pages fetched per paginated request |

### Deployment

MCP uses **stdio transport** — Claude Code launches the container and communicates over stdin/stdout. The container runs once per MCP session.

```json
// .mcp.json
{
  "mcpServers": {
    "iris": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "-e", "IRIS_URL", "-e", "IRIS_API_KEY", "iris-mcp:dev"]
    }
  }
}
```

```yaml
# docker-compose.yml
services:
  iris-mcp:
    build: .
    stdin_open: true
    tty: false
    environment:
      - IRIS_URL=${IRIS_URL}
      - IRIS_API_KEY=${IRIS_API_KEY}
```

> **Important:** `IRIS_API_KEY` is always passed as an inherited env var reference (`-e IRIS_API_KEY`), never as a literal value in any config file or command. The key lives only in the host shell environment.

**Rebuilding:** `docker build -t iris-mcp:dev .` updates the image tag but does NOT update the running container. After a rebuild you must kill the existing container and reconnect via `/mcp` in Claude Code.

---

## Tools (Phase 1 — Read Only)

### `list_cases`

Returns raw API case dicts (localized, unmodified) sorted by open date descending.

- **Default:** 15 most recent open cases opened today
- **Hard limit:** 100 cases max, regardless of input
- **Default time window:** today (start of day to now in local timezone)
- **LLM controls:** `start`, `end`, `state`, `customer`, `severity`, `owner`, `tags`, `search`, `limit`
- **Server controls:** page size, page cap, epoch filtering, sorting — LLM never touches these

Filtering is client-side: the API query covers full UTC days, then the server filters by hour-precise epoch range. State/customer/severity/owner filtering is done against normalized field names internally but the raw API response is returned.

### `get_case`

Full details of a single case, normalized to a consistent schema. Tries multiple endpoint variants (fallback chain). Returns a single case object — no sub-resources.

### `get_case_summary`

Enriched one-shot view for case analysis. Fetches case detail, IOCs, assets, and tasks **in parallel** (concurrent httpx calls). Returns a combined object with task completion metrics (`done`/`total`/`percent`). This is the primary tool for starting to analyze a case.

### `list_case_iocs`

Lists IOCs for a case with optional type filter. Returns normalized IOC objects (`ioc_id`, `value`, `type`, `description`, `tags`, `tlp`). Default limit: 100, max: 500.

### `list_case_assets`

Lists assets for a case. Returns normalized asset objects (`asset_id`, `name`, `type`, `ip`, `description`, `compromised`, `tags`). Default limit: 100, max: 500.

### `list_case_tasks`

Lists tasks for a case with completion metrics. Returns normalized task objects plus `done`/`total`/`percent` summary.

### `get_reference_data`

Returns IRIS lookup tables (states, classifications, severities, users) from a TTL cache. Call this to resolve numeric IDs to human-readable names. Accepts optional `types` list to fetch a subset.

### `search_ioc_global`

Cross-case IOC search. Lists open cases in a time window, fans out IOC list fetches in parallel, filters for matches. Returns cases where the IOC appears with match context. Max 20 cases searched, window capped at 90 days.

No IRIS API endpoint does this — it is pure orchestration.

### `find_related_cases`

Given a case, finds other cases related by shared IOCs, shared asset names, or same customer. Fetches the reference case's IOCs and assets, scans candidate cases in parallel, returns results ranked by number of match reasons.

Multi-step orchestration the API cannot express. Max 20 candidates scored, 10 returned.

---

## What This Is Not

- Not a 1:1 translation of IRIS API endpoints
- Not exposing any POST/PUT/DELETE endpoints in Phase 1
- Not allowing the LLM to control pagination, page size, or result limits beyond the exposed `limit` parameter
- Not a general HTTP proxy to IRIS

---

## Known Limitations / Deferred

- **Notes/timeline** endpoints not yet implemented — check IRIS API docs before adding `list_case_notes`
- **Write operations** are deferred entirely to a future phase with explicit human-in-the-loop design
- `modification_history` in `list_cases` output is a raw dict keyed by float epoch strings; the server computes a `modification_date` convenience field from the max epoch
- `search_ioc_global` fan-out is bounded at 20 cases; for large deployments with many open cases this may miss matches beyond the first 20 returned by the date window query
