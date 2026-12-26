from fastapi import FastAPI, Request
from fastapi.responses import Response
import httpx

app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

UPSTREAM = "http://127.0.0.1:8002/api/webhooks/whatsapp"


@app.api_route(
    "/api/webhooks/whatsapp",
    methods=["GET", "POST"],
)
async def whatsapp_webhook_gateway(request: Request):
    headers = {}

    for name in ("content-type", "x-hub-signature-256"):
        value = request.headers.get(name)
        if value:
            headers[name] = value

    body = await request.body()

    async with httpx.AsyncClient(timeout=25.0) as client:
        upstream = await client.request(
            method=request.method,
            url=UPSTREAM,
            params=request.query_params,
            content=body,
            headers=headers,
        )

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers={
            "content-type": upstream.headers.get(
                "content-type", "application/json"
            )
        },
    )
