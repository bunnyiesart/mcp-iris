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

All list/search operations have server-enforced caps:

- `list_cases` page size: 50 cases per page, no artificial total cap — iterate pages
- `list_untreated_cases` max: 50 cases, fixed 48-hour window, Open state only
- `search_ioc_global` max: 20 cases searched
- `find_related_cases` max: 20 candidates scored, 10 returned
- Fan-out pagination capped at `IRIS_MAX_PAGES` (default: 10)
- The LLM controls none of these internal parameters

The LLM can never dump hundreds of cases into context unchecked. These are code constraints, not prompt suggestions.

### 5. Rate Limiting at the Client Layer

Every outgoing HTTP request passes through a shared sliding-window rate limiter (default: 150 req/min, matching the legacy iris-tools scripts). The limiter is in `client.py:SlidingWindowRateLimiter`. The LLM cannot bypass it. Parallel fan-out tools (`search_ioc_global`, `find_related_cases`, `get_case_summary`) all share the same throttle.

### 6. TTL Cache for Reference Data

Lookup tables (states, severities, classifications, users) are stable data. They are cached in memory with a configurable TTL (default: 5 min) and only fetched from the API on a cache miss. This reduces call volume significantly for tools that need to resolve IDs.

### 7. Timezone-Aware Filtering

The IRIS API only accepts `YYYY-MM-DD` date params. The MCP server accepts full ISO datetime input from the LLM, expands the query to cover full UTC day boundaries (so no edge-hour cases are missed), fetches all results, and then applies client-side epoch comparison for hour-precise filtering. This logic is ported from the legacy iris-tools PHP scripts. Timezone is configurable via `IRIS_TZ` (default: `America/Sao_Paulo`, UTC-3).

Datetime fields returned by the API are naive UTC. The server localizes them to the configured timezone before returning results to the LLM.

Cases that fall outside the exact time window due to the day-granular API expansion are returned under `outside_time_range` with minimal detail (`case_id`, `case_name`, `open_date`) so the LLM understands why `count` may differ from the page size. If a page yields no in-range results the next page is fetched automatically until results are found or all pages are exhausted.

### 8. Output Size Discipline

List tools return the minimum fields needed for their use case:

- **`list_cases`** returns raw API case dicts, localized. Full fidelity for general queries.
- **`list_untreated_cases`** returns compact normalized dicts: `case_id`, `case_name`, `customer`, `severity`, `owner`, `classification`, `open_date` only. Heavy fields (description, modification history, SOC correlation ID, nested audit arrays) are stripped.
- **`get_case` and `get_case_summary`** return normalized case objects with a consistent field schema. Used when full detail is needed for a specific case.

### 9. API-Native Filtering

`list_cases` filters map 1:1 to the IRIS `/manage/cases/filter` API params. All filtering is server-side — no client-side name matching. ID-based filters (`case_state_id`, `case_severity_id`, `case_owner_id`, `case_classification_id`, `case_customer_id`) require numeric IDs resolved via `get_reference_data`.

### 10. Fallback Endpoint Chains

IRIS has changed API paths across versions. Every tool tries multiple endpoint variants in order, stopping on the first success and ignoring 404s. The chains are modeled after the legacy iris-tools scripts. The LLM never sees this complexity.

### 11. Consistent Identity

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
| Deployment | Docker, multi-arch (amd64 + arm64), stdio |

### Directory Layout

```
mcp-iris/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── ARCHITECTURE.md             # this file
├── .github/
│   └── workflows/
│       └── docker.yml          # CI/CD: build + push to ghcr.io on push to main
└── src/
    └── iris_mcp/
        ├── server.py           # MCP entry point, tool registration, output helpers
        ├── client.py           # HTTP client: auth, UA, rate limiting, pagination, fallback endpoints
        ├── filtering.py        # Client-side epoch filtering (hour-precise datetime)
        ├── cache.py            # TTL in-memory cache
        └── normalize.py        # Field normalization: handles IRIS API schema variations
```

### Module Responsibilities

**`server.py`**
- Registers all MCP tools via `@mcp.tool()`
- `_localize_dt()`, `_localize_case()`, `_localize_raw_case()` — timezone conversion for API datetimes
- `_sort_cases_desc()` — newest-first ordering on raw case dicts
- `_minimal_case()` — extracts `case_id`, `case_name`, `open_date` for `outside_time_range` entries
- `_compact_case()` — 7-field normalized output for `list_untreated_cases`
- `_clamp()` — enforces hard limits on IOC/asset/search counts
- `_OPEN_STATE_ID = 3` — hardcoded Open state ID for this IRIS instance

**`client.py`**
- `IrisClient`: wraps `httpx.AsyncClient`, injects auth + UA headers
- `SlidingWindowRateLimiter`: tracks per-minute request timestamps, sleeps when at limit
- `get_cases_page()`: fetches a single page of cases, returns `(entries, total_pages)`
- `paginate_cases()`: multi-page fetch for fan-out tools (`search_ioc_global`, `find_related_cases`), respects `max_pages` cap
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
| `IRIS_PER_PAGE` | `200` | Page size for `paginate_cases()` (fan-out tools only) |
| `IRIS_MAX_PAGES` | `10` | Max pages fetched per `paginate_cases()` call |

> `IRIS_PER_PAGE` and `IRIS_MAX_PAGES` apply only to `paginate_cases()` used by `search_ioc_global` and `find_related_cases`. The `list_cases` and `list_untreated_cases` tools use a fixed page size of 50 via `get_cases_page()`.

### Deployment — Local Dev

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

### Deployment — Production (ghcr.io)

The CI/CD pipeline (`.github/workflows/docker.yml`) builds and pushes a multi-arch image to GitHub Container Registry on every push to `main`:

```
ghcr.io/<owner>/mcp-iris:latest
ghcr.io/<owner>/mcp-iris:<commit-sha>
```

To use the published image instead of building locally:

```json
// .mcp.json
{
  "mcpServers": {
    "iris": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "-e", "IRIS_URL", "-e", "IRIS_API_KEY", "ghcr.io/<owner>/mcp-iris:latest"]
    }
  }
}
```

---

## Tools (Phase 1 — Read Only)

### `list_untreated_cases`

Primary triage tool. Returns the 50 most recent Open cases from the last 48 hours.

- **State:** always `Open` (state_id=3, hardcoded)
- **Window:** last 48 hours to now; `start` can be overridden to narrow (e.g. since noon)
- **Output:** compact 7-field objects — `case_id`, `case_name`, `customer`, `severity`, `owner`, `classification`, `open_date`
- **Optional filters:** `case_customer_id`, `case_owner_id`, `case_severity_id`, `case_soc_id`

### `list_cases`

General-purpose paginated case listing. 50 cases per page, sorted newest first.

- **Default:** all cases opened today (no state filter)
- **Pagination:** `page` param; iterate until `has_more=false` for complete datasets
- **Filters:** map 1:1 to IRIS API — `case_state_id`, `case_customer_id`, `case_severity_id`, `case_owner_id`, `case_opening_user_id`, `case_classification_id`, `case_name`, `case_description`, `case_soc_id`, `search`
- **ID resolution:** use `get_reference_data` to resolve state/severity/user names to IDs
- **`outside_time_range`:** cases on the first/last page that fall outside the hour-precise window, returned with minimal fields for transparency

### `get_case`

Full details of a single case, normalized to a consistent schema. Tries multiple endpoint variants (fallback chain). Returns a single case object — no sub-resources.

### `get_case_summary`

Enriched one-shot view for case analysis. Fetches case detail, IOCs, assets, and tasks **in parallel** (concurrent httpx calls). Returns a combined object with task completion metrics (`done`/`total`/`percent`). Use this when starting to analyze a specific case.

### `list_case_iocs`

Lists IOCs for a case with optional type filter. Returns normalized IOC objects (`ioc_id`, `value`, `type`, `description`, `tags`, `tlp`). Default limit: 100, max: 500.

### `list_case_assets`

Lists assets for a case. Returns normalized asset objects (`asset_id`, `name`, `type`, `ip`, `description`, `compromised`, `tags`). Default limit: 100, max: 500.

### `list_case_tasks`

Lists tasks for a case with completion metrics. Returns normalized task objects plus `done`/`total`/`percent` summary.

### `get_reference_data`

Returns IRIS lookup tables (states, classifications, severities, users) from a TTL cache. Call this to resolve numeric IDs to human-readable names before using ID-based filters in `list_cases`. Accepts optional `types` list to fetch a subset.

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
- Not allowing the LLM to control page size, fan-out depth, or rate limits
- Not a general HTTP proxy to IRIS

---

## Known Limitations / Deferred

- **Notes/timeline** endpoints not yet implemented — check IRIS API docs before adding `list_case_notes`
- **Write operations** are deferred entirely to a future phase with explicit human-in-the-loop design
- `search_ioc_global` fan-out is bounded at 20 cases; for large deployments with many open cases this may miss matches beyond the first 20 returned by the date window query
- `_OPEN_STATE_ID = 3` is hardcoded for this IRIS instance — installations with different state IDs must update this constant
