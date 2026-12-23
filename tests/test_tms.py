import asyncio
import httpx

from app.tms import TMSClient


async def make_client(handler):
    client = TMSClient("test-api-key", "https://tms.test")
    await client.close()
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=5
    )
    client.limiter.rate = 10000
    client.limiter.capacity = 10
    client.limiter.tokens = 10
    return client


def test_retries_after_429(monkeypatch):
    calls = []
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                429, headers={"Retry-After": "0"}, request=request
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    async def run():
        client = await make_client(handler)
        try:
            result = await client.request("GET", "/test")
            assert result == {"ok": True}
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 2
    assert sleeps == [0.5]


def test_retries_after_server_error(monkeypatch):
    calls = []

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(500, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    async def run():
        client = await make_client(handler)
        try:
            result = await client.request("GET", "/test")
            assert result == {"ok": True}
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 2


def test_ndr_pagination():
    requested_pages = []

    def handler(request):
        page = int(request.url.params["page"])
        requested_pages.append(page)

        if page == 1:
            return httpx.Response(
                200,
                json={"items": [{"awb": "AWB1"}], "next_page": 2},
                request=request
            )

        return httpx.Response(
            200,
            json={"items": [{"awb": "AWB2"}], "next_page": None},
            request=request
        )

    async def run():
        client = await make_client(handler)
        try:
            rows = await client.get_ndr()
            assert [row["awb"] for row in rows] == ["AWB1", "AWB2"]
        finally:
            await client.close()

    asyncio.run(run())
    assert requested_pages == [1, 2]


def test_write_sends_idempotency_key():
    captured = {}

    def handler(request):
        captured["key"] = request.headers.get("Idempotency-Key")
        captured["path"] = request.url.path
        return httpx.Response(200, json={"success": True}, request=request)

    async def run():
        client = await make_client(handler)
        try:
            result = await client.write(
                "TEST123",
                "reattempt",
                {"slot": "morning"},
                "stable-test-key"
            )
            assert result == {"success": True}
        finally:
            await client.close()

    asyncio.run(run())
    assert captured["key"] == "stable-test-key"
    assert captured["path"] == "/v1/shipments/TEST123/reattempt"


def test_invalid_write_action_rejected():
    async def run():
        client = await make_client(
            lambda request: httpx.Response(200, json={}, request=request)
        )
        try:
            try:
                await client.write("TEST123", "invalid-action", {}, "key")
                assert False, "Expected ValueError"
            except ValueError as exc:
                assert "Unsupported TMS write action" in str(exc)
        finally:
            await client.close()

    asyncio.run(run())

def test_write_retry_after_lost_response_reuses_idempotency_key(monkeypatch):
    requests = []
    committed_writes = {}

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)

    def handler(request):
        key = request.headers.get("Idempotency-Key")
        requests.append(key)

        # Simulate TMS committing the first request,
        # but the response being lost in the network.
        if key not in committed_writes:
            committed_writes[key] = {"success": True, "write_id": "WRITE-001"}
            raise httpx.ReadTimeout(
                "Simulated lost response",
                request=request
            )

        # An idempotent TMS server returns the original result.
        return httpx.Response(
            200,
            json=committed_writes[key],
            request=request
        )

    async def run():
        client = await make_client(handler)
        try:
            result = await client.write(
                "TEST123",
                "reattempt",
                {"slot": "morning"},
                "stable-lost-response-key"
            )
            assert result["write_id"] == "WRITE-001"
        finally:
            await client.close()

    asyncio.run(run())

    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert len(committed_writes) == 1

def test_ndr_repeated_page_detection():
    def handler(request):
        return httpx.Response(
            200,
            json={"items": [{"awb": "AWB1"}], "next_page": 1},
            request=request
        )

    async def run():
        client = await make_client(handler)
        try:
            try:
                await client.get_ndr()
                assert False, "Expected pagination loop error"
            except RuntimeError as exc:
                assert "pagination loop detected" in str(exc)
        finally:
            await client.close()

    asyncio.run(run())


def test_ndr_duplicate_awb_removed():
    def handler(request):
        page = int(request.url.params["page"])

        if page == 1:
            rows = [{"awb": "AWB1"}, {"awb": "AWB2"}]
            next_page = 2
        else:
            rows = [{"awb": "AWB2"}, {"awb": "AWB3"}]
            next_page = None

        return httpx.Response(
            200,
            json={"items": rows, "next_page": next_page},
            request=request
        )

    async def run():
        client = await make_client(handler)
        try:
            rows = await client.get_ndr()
            assert [row["awb"] for row in rows] == [
                "AWB1", "AWB2", "AWB3"
            ]
        finally:
            await client.close()

    asyncio.run(run())


def test_ndr_maximum_page_limit(monkeypatch):
    monkeypatch.setattr(TMSClient, "MAX_PAGES", 2)

    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(
            200,
            json={
                "items": [{"awb": f"AWB{page}"}],
                "next_page": page + 1
            },
            request=request
        )

    async def run():
        client = await make_client(handler)
        try:
            try:
                await client.get_ndr()
                assert False, "Expected maximum page limit error"
            except RuntimeError as exc:
                assert "maximum of 2 pages" in str(exc)
        finally:
            await client.close()

    asyncio.run(run())
