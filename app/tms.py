"""TMS client: bounded rate, pagination, transient retries and idempotent writes."""
import asyncio
import random
import time

import httpx
from .config import TMS_BASE_URL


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
    MAX_RETRY_WAIT = 30

    def __init__(self, api_key: str, base_url: str = TMS_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.client = httpx.AsyncClient(
            timeout=20,
            headers={"Authorization": f"Bearer {api_key}"}
        )
        self.limiter = TokenBucket(rate=0.45, capacity=3)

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

                if response.status_code == 429:
                    if attempt == self.MAX_ATTEMPTS - 1:
                        response.raise_for_status()

                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        server_wait = max(0.0, float(retry_after))
                    except (TypeError, ValueError):
                        server_wait = 0.0

                    backoff = min(8.0, 0.5 * (2 ** attempt))
                    wait = min(
                        self.MAX_RETRY_WAIT,
                        max(server_wait, backoff)
                    )
                    await asyncio.sleep(wait)
                    continue

                if response.status_code >= 500:
                    response.raise_for_status()

                response.raise_for_status()
                return response.json() if response.content else {}

            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.HTTPStatusError
            ) as exc:
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code < 500
                ):
                    raise

                if attempt == self.MAX_ATTEMPTS - 1:
                    raise

                wait = min(8.0, 0.5 * (2 ** attempt))
                await asyncio.sleep(wait + random.random() * 0.2)

        raise RuntimeError("TMS retries exhausted")

    MAX_PAGES = 100

    async def get_ndr(self, status="open", per_page=50):
        if not isinstance(per_page, int) or isinstance(per_page, bool) or per_page < 1:
            raise ValueError("per_page must be a positive integer")

        page = 1
        seen_pages = set()
        seen_awbs = set()
        all_rows = []

        while page is not None:
            if page in seen_pages:
                raise RuntimeError(f"TMS pagination loop detected at page {page}")

            if len(seen_pages) >= self.MAX_PAGES:
                raise RuntimeError(
                    f"TMS pagination exceeded maximum of {self.MAX_PAGES} pages"
                )

            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                raise RuntimeError("TMS returned an invalid next_page value")

            seen_pages.add(page)

            data = await self.request(
                "GET",
                "/v1/ndr",
                params={
                    "status": status,
                    "page": page,
                    "per_page": per_page
                }
            )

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
                    raise RuntimeError("TMS returned an invalid next_page value")

                if next_page in seen_pages:
                    raise RuntimeError(
                        f"TMS pagination loop detected at page {next_page}"
                    )

            page = next_page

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
