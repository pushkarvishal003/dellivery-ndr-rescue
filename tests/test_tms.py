import asyncio
import httpx
import time
import pytest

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
    monkeypatch.setattr("app.tms.random.random", lambda: 0)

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


def test_shared_limiter_across_client_instances():
    import app.tms as tms_module

    key = "shared-concurrency-test-key"
    tms_module._SHARED_LIMITERS.pop((key, "https://shared.test"), None)
    handler_calls = []

    def handler(request):
        handler_calls.append(time.monotonic())
        return httpx.Response(200, json={"ok": True}, request=request)

    async def run():
        clients = [
            TMSClient(key, "https://shared.test")
            for _ in range(31)
        ]
        for client in clients:
            await client.close()
        limiter = clients[0].limiter
        limiter.rate = 20
        limiter.capacity = 1
        limiter.tokens = 1
        limiter.updated = time.monotonic()
        clients = []
        transports = []
        for _ in range(31):
            client = TMSClient(key, "https://shared.test")
            client.client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=5,
            )
            clients.append(client)

        started = time.monotonic()
        try:
            await asyncio.gather(*[
                client.request("GET", "/test")
                for client in clients
            ])
        finally:
            for client in clients:
                await client.close()
        return time.monotonic() - started

    elapsed = asyncio.run(run())
    assert len(handler_calls) == 31
    assert elapsed >= 1.4


def test_tms_client_rate_limit_does_not_allow_a_burst():
    async def run():
        client = TMSClient(
            "no-burst-limiter-test-key",
            "https://tms.test",
        )
        try:
            assert client.limiter.rate == 30 / 60
            assert client.limiter.capacity == 1
        finally:
            await client.close()

    asyncio.run(run())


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
                json={
                    "data": [{"awb": "AWB1"}],
                    "page": 1,
                    "per_page": 50,
                    "total": 2,
                    "next_page": 2,
                },
                request=request
            )

        return httpx.Response(
            200,
            json={
                "data": [{"awb": "AWB2"}],
                "page": 2,
                "per_page": 50,
                "total": 2,
                "next_page": None,
            },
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


def test_tms_client_uses_bearer_auth_and_separate_timeouts():
    async def run():
        client = TMSClient("test-api-key", "https://tms.test")
        try:
            assert client.client.headers["Authorization"] == "Bearer test-api-key"
            assert client.client.timeout.connect == 5
            assert client.client.timeout.read == 15
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_failures_are_not_retried(status_code):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status_code, request=request)

    async def run():
        client = await make_client(handler)
        try:
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await client.request("GET", "/test")
            assert exc_info.value.response.status_code == status_code
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize(
    "status_code, expected_warning",
    [
        (401, "TMS authentication failed (HTTP 401)"),
        (403, "TMS access was forbidden (HTTP 403)"),
    ],
)
def test_ndr_reports_auth_failures_without_exposing_response_body(
    status_code, expected_warning
):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status_code,
            json={"error": "private provider detail"},
            request=request,
        )

    async def run():
        client = await make_client(handler)
        try:
            result = await client.get_ndr(return_status=True)
            assert result["rows"] == []
            assert result["complete"] is False
            assert result["warning"] == expected_warning
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 1


def test_429_honors_retry_after(monkeypatch):
    calls = []
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)
    monkeypatch.setattr("app.tms.random.random", lambda: 0)

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "2"},
                request=request,
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    async def run():
        client = await make_client(handler)
        try:
            assert await client.request("GET", "/test") == {"ok": True}
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 2
    assert sleeps == [2.0]


def test_429_retry_after_beyond_bound_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "61"},
            request=request,
        )

    async def run():
        client = await make_client(handler)
        try:
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await client.request("GET", "/test")
            assert exc_info.value.response.status_code == 429
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize("status_code", [500, 503])
def test_server_errors_use_bounded_retries(status_code, monkeypatch):
    calls = []
    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)
    monkeypatch.setattr("app.tms.random.random", lambda: 0)

    def handler(request):
        calls.append(request)
        return httpx.Response(status_code, request=request)

    async def run():
        client = await make_client(handler)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await client.request("GET", "/test")
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == TMSClient.MAX_ATTEMPTS
    assert len(sleeps) == TMSClient.MAX_ATTEMPTS - 1


@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectTimeout, httpx.ReadTimeout],
)
def test_connection_and_read_timeouts_retry_a_bounded_number_of_times(
    error_type, monkeypatch
):
    calls = []

    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)

    def handler(request):
        calls.append(request)
        raise error_type("timed out", request=request)

    async def run():
        client = await make_client(handler)
        try:
            with pytest.raises(error_type):
                await client.request("GET", "/test")
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == TMSClient.MAX_ATTEMPTS


def test_empty_ndr_response_is_successful():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [],
                "page": 1,
                "per_page": 50,
                "total": 0,
                "next_page": None,
            },
            request=request,
        )

    async def run():
        client = await make_client(handler)
        try:
            result = await client.get_ndr(return_status=True)
            assert result == {
                "rows": [],
                "complete": True,
                "warning": None,
                "fetched_pages": 1,
            }
        finally:
            await client.close()

    asyncio.run(run())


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

def test_ndr_partial_status_on_failed_page(monkeypatch):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr("app.tms.asyncio.sleep", no_sleep)
    monkeypatch.setattr("app.tms.random.random", lambda: 0)

    def handler(request):
        page = int(request.url.params["page"])
        if page == 1:
            return httpx.Response(
                200,
                json={"items": [{"awb": "AWB1"}], "next_page": 2},
                request=request,
            )
        return httpx.Response(
            500,
            json={"error": "failed"},
            request=request,
        )

    async def run():
        client = await make_client(handler)
        try:
            result = await client.get_ndr(return_status=True)
            assert result["rows"] == [{"awb": "AWB1"}]
            assert result["complete"] is False
            assert "HTTP 500" in result["warning"]
        finally:
            await client.close()

    asyncio.run(run())


def test_ndr_multi_page_loop_preserves_fetched_rows():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(
            200,
            json={
                "items": [{"awb": f"AWB{page}"}],
                "next_page": 2 if page == 1 else 1,
            },
            request=request,
        )

    async def run():
        client = await make_client(handler)
        try:
            result = await client.get_ndr(return_status=True)
            assert result["rows"] == [{"awb": "AWB1"}, {"awb": "AWB2"}]
            assert result["complete"] is False
            assert "pagination loop detected" in result["warning"]
            assert result["fetched_pages"] == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_ndr_overall_deadline_returns_partial_status():
    async def run():
        client = await make_client(
            lambda request: httpx.Response(
                200,
                json={"items": [{"awb": "AWB1"}], "next_page": None},
                request=request,
            )
        )

        async def delayed_request(_method, _path, **_kwargs):
            await asyncio.sleep(0.05)
            return {"items": [{"awb": "AWB1"}], "next_page": None}

        client.request = delayed_request
        try:
            result = await client.get_ndr(
                return_status=True,
                timeout_seconds=0.01,
            )
            assert result["rows"] == []
            assert result["complete"] is False
            assert "time limit" in result["warning"]
        finally:
            await client.close()

    asyncio.run(run())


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
