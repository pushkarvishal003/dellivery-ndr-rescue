"""TMS client: bounded rate, pagination, transient retries and idempotent writes."""
import asyncio
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
from .config import TMS_BASE_URL


_SHARED_LIMITERS = {}


class TokenBucket:
    def __init__(self, rate: float = 0.5, capacity: int = 5):
        self.rate, self.capacity = rate, capacity
        self.tokens, self.updated = float(capacity), time.monotonic()
        self.lock = asyncio.Lock()

    async def acquire(self):
        async with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(
                    self.capacity,
                    self.tokens + (now - self.updated) * self.rate
                )
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) / self.rate)


class TMSClient:
    MAX_ATTEMPTS = 5
    MAX_RETRY_WAIT = 60

    def __init__(self, api_key: str, base_url: str = TMS_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=5.0,
                read=15.0,
                write=10.0,
                pool=5.0,
            ),
            headers={"Authorization": f"Bearer {api_key}"}
        )
        limiter_key = (api_key, self.base_url)
        if limiter_key not in _SHARED_LIMITERS:
            _SHARED_LIMITERS[limiter_key] = TokenBucket(
                rate=30 / 60,
                capacity=1,
            )
        self.limiter = _SHARED_LIMITERS[limiter_key]

    @staticmethod
    def _retry_after_seconds(value):
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(
                0.0,
                (retry_at - datetime.now(timezone.utc)).total_seconds(),
            )

    async def request(
        self, method: str, path: str, *,
        json=None, params=None, idempotency_key=None
    ):
        headers = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        for attempt in range(self.MAX_ATTEMPTS):
            await self.limiter.acquire()

            try:
                response = await self.client.request(
                    method,
                    self.base_url + path,
                    json=json,
                    params=params,
                    headers=headers
                )

                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == self.MAX_ATTEMPTS - 1:
                        response.raise_for_status()

                    server_wait = self._retry_after_seconds(
                        response.headers.get("Retry-After")
                    )
                    if (
                        server_wait is not None
                        and server_wait > self.MAX_RETRY_WAIT
                    ):
                        response.raise_for_status()

                    backoff = min(8.0, 0.5 * (2 ** attempt))
                    wait = max(
                        server_wait or 0.0,
                        backoff + random.random() * 0.2,
                    )
                    await asyncio.sleep(wait)
                    continue

                response.raise_for_status()
                return response.json() if response.content else {}

            except httpx.RequestError:
                if attempt == self.MAX_ATTEMPTS - 1:
                    raise

                wait = min(8.0, 0.5 * (2 ** attempt))
                await asyncio.sleep(wait + random.random() * 0.2)

            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code < 500 or status_code == 429:
                    raise

                retry_after = self._retry_after_seconds(
                    exc.response.headers.get("Retry-After")
                )
                if (
                    retry_after is not None
                    and retry_after > self.MAX_RETRY_WAIT
                ):
                    raise
                if attempt == self.MAX_ATTEMPTS - 1:
                    raise

                wait = min(8.0, 0.5 * (2 ** attempt))
                wait = max(
                    retry_after or 0.0,
                    wait + random.random() * 0.2,
                )
                await asyncio.sleep(wait)

        raise RuntimeError("TMS retries exhausted")

    MAX_PAGES = 100

    async def get_ndr(
        self,
        status="open",
        per_page=50,
        max_pages=None,
        return_status=False,
        timeout_seconds=None,
    ):
        if not isinstance(per_page, int) or isinstance(per_page, bool) or per_page < 1:
            raise ValueError("per_page must be a positive integer")

        page = 1
        seen_pages = set()
        seen_awbs = set()
        all_rows = []
        warning = None
        complete = True
        page_limit = self.MAX_PAGES if max_pages is None else max_pages
        if not isinstance(page_limit, int) or isinstance(page_limit, bool) or page_limit < 1:
            raise ValueError("max_pages must be a positive integer")
        if timeout_seconds is not None and (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive number")
        deadline = (
            time.monotonic() + timeout_seconds
            if timeout_seconds is not None
            else None
        )

        while page is not None:
            if page in seen_pages:
                if return_status:
                    complete = False
                    warning = f"TMS pagination loop detected at page {page}"
                    break
                raise RuntimeError(f"TMS pagination loop detected at page {page}")

            if len(seen_pages) >= page_limit:
                if return_status:
                    complete = False
                    warning = f"TMS pagination reached the configured limit of {page_limit} pages"
                    break
                raise RuntimeError(
                    f"TMS pagination exceeded maximum of {page_limit} pages"
                )

            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                raise RuntimeError("TMS returned an invalid next_page value")

            remaining = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    complete = False
                    warning = (
                        "TMS NDR fetch exceeded its configured time limit"
                    )
                    break

            seen_pages.add(page)

            try:
                if remaining is None:
                    data = await self.request(
                        "GET",
                        "/v1/ndr",
                        params={
                            "status": status,
                            "page": page,
                            "per_page": per_page
                        }
                    )
                else:
                    data = await asyncio.wait_for(
                        self.request(
                            "GET",
                            "/v1/ndr",
                            params={
                                "status": status,
                                "page": page,
                                "per_page": per_page
                            }
                        ),
                        timeout=remaining,
                    )
            except TimeoutError:
                complete = False
                warning = "TMS NDR fetch exceeded its configured time limit"
                break
            except Exception as exc:
                complete = False
                status_code = getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                )
                if status_code == 401:
                    warning = "TMS authentication failed (HTTP 401)"
                elif status_code == 403:
                    warning = "TMS access was forbidden (HTTP 403)"
                elif status_code == 429:
                    warning = "TMS rate limit was exceeded (HTTP 429)"
                elif status_code is not None and status_code >= 500:
                    warning = (
                        f"TMS server error on page {page} (HTTP {status_code})"
                    )
                elif isinstance(exc, httpx.TimeoutException):
                    warning = f"TMS request timed out on page {page}"
                elif isinstance(exc, httpx.RequestError):
                    warning = f"TMS network error on page {page}"
                else:
                    warning = f"TMS page {page} failed"
                break

            if not isinstance(data, dict):
                raise RuntimeError("TMS returned an invalid pagination response")

            rows = data.get("items", data.get("ndr", data.get("data", [])))
            if not isinstance(rows, list):
                raise RuntimeError("TMS returned an invalid NDR records list")

            for row in rows:
                if not isinstance(row, dict):
                    continue

                awb = row.get("awb")
                if awb:
                    if awb in seen_awbs:
                        continue
                    seen_awbs.add(awb)

                all_rows.append(row)

            next_page = data.get("next_page")
            if next_page is not None:
                if (
                    not isinstance(next_page, int)
                    or isinstance(next_page, bool)
                    or next_page < 1
                ):
                    if return_status:
                        complete = False
                        warning = "TMS returned an invalid next_page value"
                        page = None
                        continue
                    raise RuntimeError("TMS returned an invalid next_page value")

                if next_page in seen_pages:
                    if return_status:
                        complete = False
                        warning = f"TMS pagination loop detected at page {next_page}"
                        page = None
                        continue
                    raise RuntimeError(
                        f"TMS pagination loop detected at page {next_page}"
                    )

            page = next_page

        if len(seen_pages) >= page_limit and page is not None:
            complete = False
            warning = f"TMS pagination reached the configured limit of {page_limit} pages"

        if return_status:
            return {
                "rows": all_rows,
                "complete": complete,
                "warning": warning,
                "fetched_pages": len(seen_pages),
            }
        return all_rows

    async def shipment(self, awb):
        return await self.request("GET", f"/v1/shipments/{awb}")

    async def write(self, awb, action, payload, key):
        paths = {
            "reattempt": "reattempt",
            "address": "address",
            "payment-mode": "payment-mode",
            "rto": "rto",
            "opt-out": "opt-out"
        }

        if action not in paths:
            raise ValueError(f"Unsupported TMS write action: {action}")

        return await self.request(
            "POST",
            f"/v1/shipments/{awb}/{paths[action]}",
            json=payload,
            idempotency_key=key
        )

    async def pincode(self, pin):
        return await self.request("GET", f"/v1/pincodes/{pin}")

    async def close(self):
        await self.client.aclose()
