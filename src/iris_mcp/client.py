import asyncio
import os
import time
from typing import Any, Optional

import httpx


class SlidingWindowRateLimiter:
    """Mirrors the iris-tools sliding-window limiter (cron_close_expired.php)."""

    def __init__(self, max_per_minute: int):
        self._max = max_per_minute
        self._timestamps: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            sleep_for = 0.0
            async with self._lock:
                now = time.monotonic()
                self._timestamps = [t for t in self._timestamps if now - t < 60.0]
                if len(self._timestamps) < self._max:
                    self._timestamps.append(now)
                    return
                sleep_for = 60.0 - (now - self._timestamps[0]) + 0.05
            await asyncio.sleep(sleep_for)


class IrisClient:
    def __init__(
        self,
        host: str,
        api_key: str,
        ua: str,
        rate_limit: int,
        timeout: float,
        insecure: bool,
        per_page: int,
    ):
        self.host = host.rstrip("/")
        self.per_page = per_page
        self._limiter = SlidingWindowRateLimiter(rate_limit)
        self._http = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": ua,
            },
            timeout=timeout,
            verify=not insecure,
            follow_redirects=True,
        )

    @classmethod
    def from_env(cls) -> "IrisClient":
        return cls(
            host=os.environ["IRIS_URL"],
            api_key=os.environ["IRIS_API_KEY"],
            ua=os.environ.get("IRIS_UA", "iris-mcp/1.0 (+DFIR-IRIS)"),
            rate_limit=int(os.environ.get("IRIS_RATE_LIMIT", "150")),
            timeout=float(os.environ.get("IRIS_TIMEOUT", "20")),
            insecure=os.environ.get("IRIS_INSECURE", "0") == "1",
            per_page=int(os.environ.get("IRIS_PER_PAGE", "200")),
        )

    async def get(self, path: str, params: Optional[dict] = None) -> Any:
        await self._limiter.acquire()
        resp = await self._http.get(f"{self.host}{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    async def try_endpoints(self, paths: list[str], params: Optional[dict] = None) -> Any:
        """Try each path in order, return the first successful response."""
        last_exc: Exception = RuntimeError("No endpoints provided")
        for path in paths:
            try:
                return await self.get(path, params)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    last_exc = exc
                    continue
                raise
        raise last_exc

    async def get_cases_page(
        self,
        params: dict,
        page: int = 1,
        per_page: int = 50,
    ) -> tuple[list[dict], int]:
        """Fetch a single page of cases. Returns (entries, total_pages)."""
        p = {**params, "per_page": per_page, "page": page}
        data = await self.get("/manage/cases/filter", p)
        entries = _extract_case_entries(data)
        total_pages = _extract_page_count(data, page, len(entries), per_page)
        return entries, total_pages

    async def paginate_cases(
        self,
        params: dict,
        max_pages: int = 10,
    ) -> list[dict]:
        """Fetch paginated case list. max_pages is a hard server-side cap."""
        params = {**params, "per_page": self.per_page}
        results: list[dict] = []
        for page in range(1, max_pages + 1):
            params["page"] = page
            data = await self.get("/manage/cases/filter", params)
            entries = _extract_case_entries(data)
            results.extend(entries)
            total_pages = _extract_page_count(data, page, len(entries), self.per_page)
            if page >= total_pages:
                break
        return results

    async def close(self) -> None:
        await self._http.aclose()


def _extract_case_entries(data: Any) -> list[dict]:
    inner = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(inner, dict):
        for key in ("entries", "cases", "cases_list"):
            if key in inner and isinstance(inner[key], list):
                return inner[key]
        if "data" in inner and isinstance(inner["data"], list):
            return inner["data"]
    if isinstance(inner, list):
        return inner
    return []


def _extract_page_count(data: Any, current_page: int, fetched: int, per_page: int) -> int:
    inner = data.get("data", data) if isinstance(data, dict) else {}
    for key in ("pages", "last_page"):
        val = inner.get(key)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                pass
    # If a full page was returned, assume there may be more
    return current_page + 1 if fetched >= per_page else current_page


def extract_list(data: Any, keys: list[str]) -> list[dict]:
    """Generic list extractor for sub-resource responses (IOCs, assets, tasks)."""
    inner = data.get("data", data) if isinstance(data, dict) else data
    if isinstance(inner, dict):
        for key in keys:
            val = inner.get(key)
            if isinstance(val, list):
                return val
    if isinstance(inner, list):
        return inner
    return []


_client: Optional[IrisClient] = None


def get_client() -> IrisClient:
    global _client
    if _client is None:
        _client = IrisClient.from_env()
    return _client
