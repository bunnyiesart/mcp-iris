"""
Normalizes IRIS API case/IOC/asset field name variations into a consistent schema.
IRIS has evolved its API responses across versions; we handle known variations.
"""

import ast
import re
from typing import Any, Optional


def _pick(src: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        parts = k.split(".")
        val = src
        for p in parts:
            if not isinstance(val, dict):
                val = None
                break
            val = val.get(p)
        if val is not None:
            return val
    return default


def _str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _name(val: Any, *name_keys: str) -> Optional[str]:
    """Extract a name from a value that may be a nested dict or an IRIS Python-repr string."""
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("{"):
            try:
                parsed = ast.literal_eval(stripped)
                if isinstance(parsed, dict):
                    val = parsed
            except Exception:
                # Regex fallback: IRIS may embed datetime or other non-literal values
                # that break ast.literal_eval; extract the target key by pattern matching.
                for k in name_keys:
                    m = re.search(
                        rf"['\"]?{re.escape(k)}['\"]?\s*:\s*['\"]([^'\"]+)['\"]",
                        stripped,
                    )
                    if m:
                        return m.group(1).strip()
                return None
    if isinstance(val, dict):
        for k in name_keys:
            v = val.get(k)
            if v is not None and not isinstance(v, (dict, list)):
                return _str(v)
        return None
    return _str(val)


def _tags(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(t).strip() for t in val if t]
    if isinstance(val, str):
        return [t.strip() for t in val.split(",") if t.strip()]
    return []


def normalize_case(case: dict) -> dict:
    return {
        "case_id": _pick(case, "case_id", "id", "case_num"),
        "case_name": _str(_pick(case, "case_name", "name", "title")),
        "customer": _name(
            _pick(case, "customer_name", "client_name", "client", "customer"),
            "customer_name", "name",
        ),
        "state": _name(
            _pick(case, "state", "status", "state_name", "status_name"),
            "state_name", "name",
        ),
        "severity": _name(
            _pick(case, "severity_name", "case_severity", "severity"),
            "severity_name", "name",
        ),
        "owner": _name(
            _pick(case, "owner_name", "case_owner", "owner", "assigned_to"),
            "user_name", "user_login", "name",
        ),
        "open_date": _str(_pick(
            case,
            "initial_date",
            "open_date",
            "case_open_date",
            "creation_date",
            "opened_at",
        )),
        "classification": _str(_pick(
            case,
            "classification",
            "classification_name",
            "case_classification",
        )),
        "tags": _tags(_pick(case, "case_tags", "tags")),
        "description": _str(_pick(case, "case_description", "description", "summary")),
        "outcome": _str(_pick(case, "outcome", "outcome_status", "status_name")),
        "ioc_count": _pick(case, "ioc_count", "iocs_count", default=None),
        "asset_count": _pick(case, "asset_count", "assets_count", default=None),
    }


def normalize_ioc(ioc: dict) -> dict:
    return {
        "ioc_id": _pick(ioc, "ioc_id", "id"),
        "value": _str(_pick(ioc, "ioc_value", "value", "indicator")),
        "type": _str(_pick(ioc, "ioc_type", "ioc_type_name", "type")),
        "description": _str(_pick(ioc, "ioc_description", "description")),
        "tags": _tags(_pick(ioc, "ioc_tags", "tags")),
        "tlp": _str(_pick(ioc, "ioc_tlp", "tlp")),
    }


def normalize_asset(asset: dict) -> dict:
    return {
        "asset_id": _pick(asset, "asset_id", "id"),
        "name": _str(_pick(asset, "asset_name", "name")),
        "type": _str(_pick(asset, "asset_type", "asset_type_name", "type")),
        "ip": _str(_pick(asset, "asset_ip", "ip_address", "ip")),
        "description": _str(_pick(asset, "asset_description", "description")),
        "compromised": _pick(asset, "asset_compromised", "compromised"),
        "tags": _tags(_pick(asset, "asset_tags", "tags")),
    }


def normalize_task(task: dict) -> dict:
    return {
        "task_id": _pick(task, "task_id", "id"),
        "title": _str(_pick(task, "task_title", "title", "name")),
        "status": _str(_pick(task, "task_status", "status", "task_status_name")),
        "assignee": _str(_pick(task, "task_assignees", "assignee", "assigned_to")),
        "description": _str(_pick(task, "task_description", "description")),
        "due_date": _str(_pick(task, "task_due_date", "due_date")),
    }


def extract_task_metrics(tasks: list[dict]) -> dict:
    """
    Compute done/total/percent from a task list.
    Ported from iris-tools src/tasks.php extractTaskMetrics().
    """
    if not tasks:
        return {"done": 0, "total": 0, "percent": 0}

    done_statuses = {"done", "completed", "closed", "resolved", "finish", "finished"}
    total = len(tasks)
    done = 0
    for t in tasks:
        status = _str(_pick(t, "task_status", "status", "task_status_name")) or ""
        if status.lower() in done_statuses:
            done += 1

    percent = round(done / total * 100) if total else 0
    return {"done": done, "total": total, "percent": percent}
