"""
DFIR-IRIS read-only MCP server.
All tools enforce hard server-side limits — the LLM cannot bypass rate limits,
pagination caps, or result counts. No write operations are implemented.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP

from iris_mcp.cache import TTLCache
from iris_mcp.client import extract_list, get_client
from iris_mcp.filtering import (
    api_date_range,
    filter_cases_by_epoch,
    parse_user_datetime,
)
from iris_mcp.normalize import (
    extract_task_metrics,
    normalize_asset,
    normalize_case,
    normalize_ioc,
    normalize_task,
)

mcp = FastMCP("DFIR-IRIS")
_BUILD_ID = "localize-open-date"  # bump to detect stale image

_LOOKUP_TTL = float(os.environ.get("IRIS_LOOKUP_TTL", "300"))
_TZ_NAME = os.environ.get("IRIS_TZ", "America/Sao_Paulo")
_MAX_PAGES = int(os.environ.get("IRIS_MAX_PAGES", "10"))

_lookup_cache = TTLCache(_LOOKUP_TTL)

CASES_PER_PAGE = 50
MAX_IOC_LIMIT = 500
_OPEN_STATE_ID = 3  # "Open" state_id in this IRIS instance
MAX_ASSET_LIMIT = 500
MAX_SEARCH_CASES = 20


def _tz() -> ZoneInfo:
    return ZoneInfo(_TZ_NAME)


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(value, hi))


def _now_local() -> datetime:
    return datetime.now(_tz())


def _json(obj) -> str:
    return json.dumps(obj, indent=2, default=str)


def _localize_dt(val: Optional[str]) -> Optional[str]:
    """Convert a naive UTC datetime string to local timezone ISO format."""
    if not val:
        return val
    try:
        from dateutil.parser import parse as dp
        dt = dp(str(val))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_tz()).isoformat()
    except Exception:
        return val


def _localize_case(nc: dict) -> dict:
    """Rewrite datetime fields from naive UTC to local timezone with offset."""
    out = dict(nc)
    for field in ("open_date", "initial_date", "close_date", "modification_date"):
        if field in out and out[field]:
            out[field] = _localize_dt(out[field])
    return out


def _localize_raw_case(case: dict) -> dict:
    """Localize datetime fields in a raw API case dict."""
    out = dict(case)
    for field in ("initial_date", "open_date", "close_date"):
        if field in out and out[field]:
            out[field] = _localize_dt(out[field])
    # modification_history: localize each entry's timestamp key → add human-readable field
    hist = out.get("modification_history")
    if isinstance(hist, dict) and hist:
        try:
            latest_epoch = max(float(k) for k in hist)
            out["modification_date"] = _localize_dt(
                datetime.fromtimestamp(latest_epoch, tz=timezone.utc).isoformat()
            )
        except Exception:
            pass
    return out


def _sort_cases_desc(cases: list[dict]) -> list[dict]:
    def sort_key(c):
        for field in ("initial_date", "open_date", "creation_date"):
            d = c.get(field)
            if d:
                try:
                    from dateutil.parser import parse as dp
                    return dp(str(d)).timestamp()
                except Exception:
                    pass
        return 0.0
    return sorted(cases, key=sort_key, reverse=True)


def _ilike(val: str, pattern: str) -> bool:
    return val.lower() == pattern.lower()


def _icontains(val: str, sub: str) -> bool:
    return sub.lower() in val.lower()


def _minimal_case(case: dict) -> dict:
    nc = normalize_case(case)
    return {
        "case_id": nc.get("case_id"),
        "case_name": nc.get("case_name"),
        "open_date": _localize_dt(nc.get("open_date")),
    }


def _compact_case(case: dict) -> dict:
    nc = normalize_case(case)
    return {
        "case_id": nc.get("case_id"),
        "case_name": nc.get("case_name"),
        "customer": nc.get("customer"),
        "severity": nc.get("severity"),
        "owner": nc.get("owner"),
        "classification": nc.get("classification"),
        "open_date": _localize_dt(nc.get("open_date")),
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(name="iris_list_cases")
async def list_cases(
    start: Optional[str] = None,
    end: Optional[str] = None,
    case_state_id: Optional[int] = None,
    case_customer_id: Optional[int] = None,
    case_name: Optional[str] = None,
    case_description: Optional[str] = None,
    case_classification_id: Optional[int] = None,
    case_owner_id: Optional[int] = None,
    case_opening_user_id: Optional[int] = None,
    case_severity_id: Optional[int] = None,
    case_soc_id: Optional[str] = None,
    search: Optional[str] = None,
    page: int = 1,
) -> str:
    """
    List IRIS cases matching optional filters. Returns up to 50 cases per page sorted by open date
    descending.

    With no arguments: returns the first page of all cases opened today.

    Filters map 1:1 to the IRIS /manage/cases/filter API. ID-based filters require numeric IDs —
    call get_reference_data to resolve names (states, severities, users) to IDs before filtering.

    IMPORTANT — time-range filtering behaviour: The IRIS API accepts only day-granular date params
    (YYYY-MM-DD). Cases are fetched for the full UTC day(s) covering the requested window, then
    filtered client-side for hour precision. Cases outside your exact time window appear under
    `outside_time_range` with minimal detail (case_id, case_name, open_date). If a page yields no
    in-range results the next page is fetched automatically until results are found or all pages are
    exhausted. For complete datasets (weekly reports, bulk triage) iterate pages until has_more=false.

    Args:
        start: Start of time window, ISO datetime or YYYY-MM-DD. Defaults to start of today.
        end: End of time window, ISO datetime or YYYY-MM-DD. Defaults to now.
        case_state_id: Filter by case state ID. Use get_reference_data(types=["states"]) to resolve.
        case_customer_id: Filter by customer ID.
        case_name: Filter by case name (substring, case-insensitive).
        case_description: Filter by case description (substring, case-insensitive).
        case_classification_id: Filter by classification ID. Use get_reference_data(types=["classifications"]).
        case_owner_id: Filter by case owner user ID. Use get_reference_data(types=["users"]) to resolve.
        case_opening_user_id: Filter by the user who opened the case.
        case_severity_id: Filter by severity ID. Use get_reference_data(types=["severities"]) to resolve.
        case_soc_id: Filter by SOC alert ID (exact match).
        search: Substring search in case name.
        page: Page number to fetch. Default: 1.
    """
    tz = _tz()
    now = _now_local()
    end_dt = parse_user_datetime(end, tz) if end else now
    start_dt = parse_user_datetime(start, tz) if start else now.replace(hour=0, minute=0, second=0, microsecond=0)

    api_start, api_end = api_date_range(start_dt, end_dt)
    api_params: dict = {"start_open_date": api_start, "end_open_date": api_end, "sort": "desc"}

    if case_state_id is not None:
        api_params["case_state_id"] = case_state_id
    if case_customer_id is not None:
        api_params["case_customer_id"] = case_customer_id
    if case_name is not None:
        api_params["case_name"] = case_name
    if case_description is not None:
        api_params["case_description"] = case_description
    if case_classification_id is not None:
        api_params["case_classification_id"] = case_classification_id
    if case_owner_id is not None:
        api_params["case_owner_id"] = case_owner_id
    if case_opening_user_id is not None:
        api_params["case_opening_user_id"] = case_opening_user_id
    if case_severity_id is not None:
        api_params["case_severity_id"] = case_severity_id
    if case_soc_id is not None:
        api_params["case_soc_id"] = case_soc_id
    if search is not None:
        api_params["search[value]"] = search

    client = get_client()
    current_page = page
    entries: list[dict] = []
    in_range_entries: list[dict] = []
    total_pages = page

    while True:
        entries, total_pages = await client.get_cases_page(api_params, current_page, CASES_PER_PAGE)
        in_range_entries = filter_cases_by_epoch(entries, start_dt, end_dt)
        if in_range_entries or current_page >= total_pages:
            break
        current_page += 1

    cases = _sort_cases_desc([_localize_raw_case(c) for c in in_range_entries])
    in_range_ids = {id(c) for c in in_range_entries}
    outside_time_range = [_minimal_case(c) for c in entries if id(c) not in in_range_ids]

    return _json({
        "page": current_page,
        "total_pages": total_pages,
        "has_more": current_page < total_pages,
        "count": len(cases),
        "cases": cases,
        "outside_time_range": outside_time_range,
    })


@mcp.tool(name="iris_list_untreated_cases")
async def list_untreated_cases(
    start: Optional[str] = None,
    case_customer_id: Optional[int] = None,
    case_owner_id: Optional[int] = None,
    case_severity_id: Optional[int] = None,
    case_soc_id: Optional[str] = None,
) -> str:
    """
    List the 50 most recent untreated (Open) cases for analyst triage, sorted newest first.

    Use this as the primary tool to determine what needs attention next. Returns at most 50
    cases in state "Open" (state_id=3). End is always now. Default start is 48 hours ago —
    override start to narrow the window (e.g. "2026-05-20T12:00:00" for cases since noon).

    Args:
        start: Start of time window, ISO datetime or YYYY-MM-DD. Defaults to 48 hours ago.
        case_customer_id: Filter by customer ID.
        case_owner_id: Filter by case owner user ID. Use get_reference_data(types=["users"]) to resolve.
        case_severity_id: Filter by severity ID. Use get_reference_data(types=["severities"]) to resolve.
        case_soc_id: Filter by SOC alert ID (exact match).
    """
    tz = _tz()
    now = _now_local()
    start_dt = parse_user_datetime(start, tz) if start else now - timedelta(days=2)

    api_start, api_end = api_date_range(start_dt, now)
    api_params: dict = {
        "start_open_date": api_start,
        "end_open_date": api_end,
        "sort": "desc",
        "case_state_id": _OPEN_STATE_ID,
    }

    if case_customer_id is not None:
        api_params["case_customer_id"] = case_customer_id
    if case_owner_id is not None:
        api_params["case_owner_id"] = case_owner_id
    if case_severity_id is not None:
        api_params["case_severity_id"] = case_severity_id
    if case_soc_id is not None:
        api_params["case_soc_id"] = case_soc_id

    client = get_client()
    entries, _ = await client.get_cases_page(api_params, page=1, per_page=CASES_PER_PAGE)
    in_range_entries = filter_cases_by_epoch(entries, start_dt, now)

    cases = [_compact_case(c) for c in _sort_cases_desc(list(in_range_entries))[:50]]

    return _json({"count": len(cases), "cases": cases})


@mcp.tool(name="iris_get_case")
async def get_case(case_id: int) -> str:
    """
    Get details of a single IRIS case by its numeric ID.

    Args:
        case_id: The IRIS case ID.
    """
    client = get_client()
    data = await client.try_endpoints([
        f"/manage/cases/{case_id}",
        f"/manage/case/{case_id}",
        f"/api/v2/cases/{case_id}",
    ])
    inner = data.get("data", data)
    if isinstance(inner, dict):
        case = inner.get("case", inner)
    else:
        case = inner
    return _json(_localize_case(normalize_case(case)))


@mcp.tool(name="iris_get_case_summary")
async def get_case_summary(case_id: int) -> str:
    """
    Enriched case view: case details, IOCs, assets, and tasks fetched in parallel.
    Use this as the primary tool when starting to analyze a case.

    Args:
        case_id: The IRIS case ID.
    """
    client = get_client()

    case_task, ioc_task, asset_task, tasks_task = await asyncio.gather(
        client.try_endpoints([
            f"/manage/cases/{case_id}",
            f"/manage/case/{case_id}",
        ]),
        client.try_endpoints([
            f"/case/ioc/list?cid={case_id}",
            f"/manage/cases/{case_id}/iocs",
            f"/api/v2/cases/{case_id}/iocs",
        ]),
        client.try_endpoints([
            f"/case/assets/list?cid={case_id}",
            f"/manage/cases/{case_id}/assets",
            f"/api/v2/cases/{case_id}/assets",
        ]),
        client.try_endpoints([
            f"/case/tasks/list?cid={case_id}",
            f"/manage/cases/{case_id}/tasks",
            f"/api/v2/cases/{case_id}/tasks",
        ]),
        return_exceptions=True,
    )

    case_inner = case_task.get("data", case_task) if isinstance(case_task, dict) else {}
    case = _localize_case(normalize_case(case_inner.get("case", case_inner) if isinstance(case_inner, dict) else {}))

    raw_iocs = extract_list(ioc_task if isinstance(ioc_task, dict) else {}, ["ioc", "iocs", "data"])
    raw_assets = extract_list(asset_task if isinstance(asset_task, dict) else {}, ["assets", "data"])
    raw_tasks = extract_list(tasks_task if isinstance(tasks_task, dict) else {}, ["tasks", "data"])

    iocs = [normalize_ioc(i) for i in raw_iocs[:MAX_IOC_LIMIT]]
    assets = [normalize_asset(a) for a in raw_assets[:MAX_ASSET_LIMIT]]
    tasks_normalized = [normalize_task(t) for t in raw_tasks]
    metrics = extract_task_metrics(raw_tasks)

    return _json({
        **case,
        "iocs": iocs,
        "assets": assets,
        "tasks": {**metrics, "items": tasks_normalized},
    })


@mcp.tool(name="iris_list_case_iocs")
async def list_case_iocs(
    case_id: int,
    ioc_type: Optional[str] = None,
    limit: int = 100,
) -> str:
    """
    List IOCs (indicators of compromise) for a case.

    Args:
        case_id: The IRIS case ID.
        ioc_type: Optional filter by IOC type (e.g. 'ip', 'domain', 'hash', 'url').
        limit: Max IOCs to return. Default 100, max 500.
    """
    limit = _clamp(limit, 1, MAX_IOC_LIMIT)
    client = get_client()
    data = await client.try_endpoints([
        f"/case/ioc/list?cid={case_id}",
        f"/manage/cases/{case_id}/iocs",
        f"/api/v2/cases/{case_id}/iocs",
    ])
    raw = extract_list(data, ["ioc", "iocs", "data"])
    iocs = [normalize_ioc(i) for i in raw]

    if ioc_type:
        iocs = [i for i in iocs if _icontains(i.get("type") or "", ioc_type)]

    return _json({"case_id": case_id, "count": min(len(iocs), limit), "iocs": iocs[:limit]})


@mcp.tool(name="iris_list_case_assets")
async def list_case_assets(case_id: int, limit: int = 100) -> str:
    """
    List assets associated with a case.

    Args:
        case_id: The IRIS case ID.
        limit: Max assets to return. Default 100, max 500.
    """
    limit = _clamp(limit, 1, MAX_ASSET_LIMIT)
    client = get_client()
    data = await client.try_endpoints([
        f"/case/assets/list?cid={case_id}",
        f"/manage/cases/{case_id}/assets",
        f"/api/v2/cases/{case_id}/assets",
    ])
    raw = extract_list(data, ["assets", "data"])
    assets = [normalize_asset(a) for a in raw[:limit]]
    return _json({"case_id": case_id, "count": len(assets), "assets": assets})


@mcp.tool(name="iris_list_case_tasks")
async def list_case_tasks(case_id: int) -> str:
    """
    List tasks and their completion status for a case.

    Args:
        case_id: The IRIS case ID.
    """
    client = get_client()
    data = await client.try_endpoints([
        f"/case/tasks/list?cid={case_id}",
        f"/manage/cases/{case_id}/tasks",
        f"/api/v2/cases/{case_id}/tasks",
    ])
    raw = extract_list(data, ["tasks", "data"])
    tasks = [normalize_task(t) for t in raw]
    metrics = extract_task_metrics(raw)
    return _json({"case_id": case_id, **metrics, "tasks": tasks})


@mcp.tool(name="iris_get_reference_data")
async def get_reference_data(types: Optional[list[str]] = None) -> str:
    """
    Return IRIS lookup tables: states, classifications, severities, users.
    Results are cached for 5 minutes. Call this to resolve IDs to names.

    Args:
        types: Subset to fetch, e.g. ['states', 'users']. Defaults to all.
    """
    want = set(types) if types else {"states", "classifications", "severities", "users"}
    client = get_client()
    result = {}

    fetch_map = {
        "states": (["states", "case_states", "data"], [
            "/manage/case-states/list",
        ]),
        "classifications": (["classifications", "data"], [
            "/manage/case-classifications/list",
        ]),
        "severities": (["severities", "data"], [
            "/manage/severities/list",
        ]),
        "users": (["users", "data"], [
            "/manage/users/list",
        ]),
    }

    for key, (extract_keys, endpoints) in fetch_map.items():
        if key not in want:
            continue
        cached = _lookup_cache.get(key)
        if cached is not None:
            result[key] = cached
            continue
        try:
            data = await client.try_endpoints(endpoints)
            items = extract_list(data, extract_keys)
            _lookup_cache.set(key, items)
            result[key] = items
        except Exception as exc:
            result[key] = {"error": str(exc)}

    return _json(result)


@mcp.tool(name="iris_search_ioc_global")
async def search_ioc_global(
    ioc_value: str,
    window_days: int = 30,
    limit: int = MAX_SEARCH_CASES,
) -> str:
    """
    Search for an IOC value across open cases in a time window.
    Fans out IOC lookups across cases — use for threat hunting.

    Args:
        ioc_value: The IOC to search (IP, hash, domain, URL, etc.).
        window_days: How many days back to search. Default 30.
        limit: Max number of cases to search. Default and max: 20.
    """
    limit = _clamp(limit, 1, MAX_SEARCH_CASES)
    tz = _tz()
    end_dt = _now_local()
    start_dt = end_dt - timedelta(days=min(window_days, 90))
    api_start, api_end = api_date_range(start_dt, end_dt)

    client = get_client()
    raw_cases = await client.paginate_cases(
        params={"start_open_date": api_start, "end_open_date": api_end, "sort": "desc"},
        max_pages=3,
    )

    open_cases = [
        c for c in raw_cases
        if _ilike(
            normalize_case(c).get("state") or "",
            "open",
        )
    ][:limit]

    ioc_lower = ioc_value.lower().strip()
    matches = []

    async def check_case(case: dict) -> Optional[dict]:
        nc = _localize_case(normalize_case(case))
        cid = nc.get("case_id")
        if not cid:
            return None
        try:
            data = await client.try_endpoints([
                f"/case/ioc/list?cid={cid}",
                f"/manage/cases/{cid}/iocs",
            ])
            raw_iocs = extract_list(data, ["ioc", "iocs", "data"])
            matched_iocs = [
                normalize_ioc(i) for i in raw_iocs
                if ioc_lower in str(i.get("ioc_value") or i.get("value") or "").lower()
            ]
            if matched_iocs:
                return {
                    "case_id": cid,
                    "case_name": nc.get("case_name"),
                    "state": nc.get("state"),
                    "customer": nc.get("customer"),
                    "open_date": nc.get("open_date"),
                    "matched_iocs": matched_iocs,
                }
        except Exception:
            pass
        return None

    results = await asyncio.gather(*[check_case(c) for c in open_cases])
    matches = [r for r in results if r is not None]

    return _json({
        "ioc_value": ioc_value,
        "cases_searched": len(open_cases),
        "matches_found": len(matches),
        "cases": matches,
    })


@mcp.tool(name="iris_find_related_cases")
async def find_related_cases(
    case_id: int,
    window_days: int = 30,
    match_on: Optional[list[str]] = None,
    limit: int = 10,
) -> str:
    """
    Find cases related to a given case by shared IOCs, assets, or customer.

    Args:
        case_id: The reference IRIS case ID.
        window_days: Time window to search for related cases. Default 30.
        match_on: What to match on: ['iocs', 'assets', 'customer']. Defaults to all.
        limit: Max related cases to return. Default 10, max 20.
    """
    limit = _clamp(limit, 1, 20)
    match_on = set(match_on) if match_on else {"iocs", "assets", "customer"}

    client = get_client()
    tz = _tz()
    end_dt = _now_local()
    start_dt = end_dt - timedelta(days=min(window_days, 90))
    api_start, api_end = api_date_range(start_dt, end_dt)

    # Fetch reference case details + IOCs + assets in parallel
    case_data, ioc_data, asset_data = await asyncio.gather(
        client.try_endpoints([f"/manage/cases/{case_id}", f"/manage/case/{case_id}"]),
        client.try_endpoints([f"/case/ioc/list?cid={case_id}", f"/manage/cases/{case_id}/iocs"]),
        client.try_endpoints([f"/case/assets/list?cid={case_id}", f"/manage/cases/{case_id}/assets"]),
        return_exceptions=True,
    )

    ref_inner = case_data.get("data", case_data) if isinstance(case_data, dict) else {}
    ref_case = normalize_case(ref_inner.get("case", ref_inner) if isinstance(ref_inner, dict) else {})
    ref_customer = (ref_case.get("customer") or "").lower()

    ref_ioc_values: set[str] = set()
    if isinstance(ioc_data, dict) and "iocs" in match_on:
        for i in extract_list(ioc_data, ["ioc", "iocs", "data"]):
            val = str(i.get("ioc_value") or i.get("value") or "").strip().lower()
            if val:
                ref_ioc_values.add(val)

    ref_asset_names: set[str] = set()
    if isinstance(asset_data, dict) and "assets" in match_on:
        for a in extract_list(asset_data, ["assets", "data"]):
            name = str(a.get("asset_name") or a.get("name") or "").strip().lower()
            if name:
                ref_asset_names.add(name)

    # Fetch candidate cases in window
    raw_cases = await client.paginate_cases(
        params={"start_open_date": api_start, "end_open_date": api_end, "sort": "desc"},
        max_pages=3,
    )
    candidates = [c for c in raw_cases if normalize_case(c).get("case_id") != case_id]

    scored: list[tuple[int, dict]] = []

    async def score_candidate(case: dict) -> Optional[tuple[int, dict]]:
        nc = _localize_case(normalize_case(case))
        cid = nc.get("case_id")
        reasons: list[str] = []

        if "customer" in match_on and ref_customer and _icontains(nc.get("customer") or "", ref_customer):
            reasons.append("same_customer")

        if ref_ioc_values and "iocs" in match_on:
            try:
                ioc_resp = await client.try_endpoints([
                    f"/case/ioc/list?cid={cid}",
                    f"/manage/cases/{cid}/iocs",
                ])
                for i in extract_list(ioc_resp, ["ioc", "iocs", "data"]):
                    val = str(i.get("ioc_value") or i.get("value") or "").strip().lower()
                    if val and val in ref_ioc_values:
                        reasons.append(f"shared_ioc:{val}")
            except Exception:
                pass

        if ref_asset_names and "assets" in match_on:
            try:
                asset_resp = await client.try_endpoints([
                    f"/case/assets/list?cid={cid}",
                    f"/manage/cases/{cid}/assets",
                ])
                for a in extract_list(asset_resp, ["assets", "data"]):
                    name = str(a.get("asset_name") or a.get("name") or "").strip().lower()
                    if name and name in ref_asset_names:
                        reasons.append(f"shared_asset:{name}")
            except Exception:
                pass

        if not reasons:
            return None
        return (len(reasons), {**nc, "match_reasons": reasons})

    # Only score up to MAX_SEARCH_CASES candidates to bound API calls
    scored_results = await asyncio.gather(*[score_candidate(c) for c in candidates[:MAX_SEARCH_CASES]])
    scored = [r for r in scored_results if r is not None]
    scored.sort(key=lambda x: x[0], reverse=True)
    related = [case for _, case in scored[:limit]]

    return _json({
        "reference_case_id": case_id,
        "related_count": len(related),
        "related_cases": related,
    })


def main():
    mcp.run()


if __name__ == "__main__":
    main()
