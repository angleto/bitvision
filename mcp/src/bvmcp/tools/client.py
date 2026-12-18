"""The backend client every tool call goes through.

One ``httpx.AsyncClient`` per process, so calls reuse connections to the
backend instead of opening one each (measured before: a new client, and
a new TCP connection, per tool call). The HTTP transport opens it in its
lifespan and closes it on shutdown; the stdio transport opens it on
first use. The transport underneath is a seam: :func:`use_transport`
replaces it, which is how tests put a fake backend behind the real
client instead of patching ``httpx``.
"""

from __future__ import annotations

import json as _json

import httpx

from bvmcp.config import Settings, get_settings
from bvmcp.principal import current_principal

_client: httpx.AsyncClient | None = None
_transport: httpx.AsyncBaseTransport | None = None


def use_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Send every backend call through ``transport`` (``None``: the
    network). Takes effect on the next client opened."""
    global _transport, _client
    _transport = transport
    _client = None


def backend() -> httpx.AsyncClient:
    """The process's backend client, opened on first use."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            transport=_transport,
            timeout=get_settings().backend_timeout_seconds,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return _client


async def close_backend() -> None:
    global _client
    if _client is not None:
        client, _client = _client, None
        await client.aclose()


def get_auth_header(settings: Settings) -> dict[str, str]:
    """The Authorization header for backend calls.

    Over HTTP, the bearer of the in-flight MCP request: the backend
    resolves it again and enforces the assistant's permissions itself.
    Over stdio, the configured token. Empty means anonymous (dev only).
    """
    principal = current_principal()
    if principal is not None:
        return {"Authorization": f"Bearer {principal.bearer}"}
    token = settings.agent_token or settings.user_token
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _get_headers() -> dict[str, str]:
    settings = get_settings()
    headers: dict[str, str] = {"accept": "application/json"}
    headers.update(get_auth_header(settings))
    return headers


async def api_get(path: str, params: dict | None = None) -> dict | list:
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    client = backend()
    resp = await client.get(url, headers=_get_headers(), params=params)
    resp.raise_for_status()
    return resp.json()


async def api_post(path: str, json: dict | None = None) -> dict | list:
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    client = backend()
    resp = await client.post(url, headers=_get_headers(), json=json)
    resp.raise_for_status()
    return resp.json()


async def api_get_bytes(path: str, params: dict | None = None) -> tuple[bytes, str]:
    """GET a binary resource. Returns ``(content, content_type)``.

    Auth headers mirror :func:`api_get`; ``accept`` is left unset so the
    backend chooses a content type (e.g. ``image/jpeg`` for thumbnails).
    """
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _get_headers()
    headers.pop("accept", None)
    client = backend()
    # Image payloads are larger than JSON answers.
    resp = await client.get(url, headers=headers, params=params, timeout=60.0)
    resp.raise_for_status()
    return resp.content, resp.headers.get("content-type", "application/octet-stream")


async def api_post_raw(path: str, json: dict | None = None) -> httpx.Response:
    """POST returning the raw Response so callers can inspect non-2xx status
    codes (e.g. surface 400 validation errors to the LLM instead of raising)."""
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    client = backend()
    return await client.post(url, headers=_get_headers(), json=json)


async def api_post_multipart(
    path: str, files: dict, *, data: dict | None = None, timeout: float = 120.0
) -> dict | list:
    """POST a multipart upload. The JSON accept header is dropped so
    httpx writes the multipart boundary header itself."""
    settings = get_settings()
    headers = _get_headers()
    headers.pop("accept", None)
    resp = await backend().post(
        f"{settings.backend_base_url}{path}",
        headers=headers,
        files=files,
        data=data,
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


async def api_post_for_bytes(
    path: str, json: dict | None = None, *, timeout: float = 60.0
) -> tuple[bytes, dict[str, str]]:
    """POST JSON to an endpoint that answers with a binary body; returns
    ``(content, response_headers)``."""
    settings = get_settings()
    resp = await backend().post(
        f"{settings.backend_base_url}{path}", headers=_get_headers(), json=json, timeout=timeout
    )
    resp.raise_for_status()
    return resp.content, dict(resp.headers)


def _augment_headers(
    *,
    if_match: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    headers = _get_headers()
    if if_match:
        # Strong ETag values are quoted per RFC 9110. The phoenix
        # ``parse_if_match`` helper is forgiving but we send the canonical
        # form so callers can copy/paste the ETag straight from a GET
        # response.
        headers["If-Match"] = (
            if_match if if_match.startswith('"') or if_match.startswith("W/") else f'"{if_match}"'
        )
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


async def api_patch(
    path: str,
    json: dict | None = None,
    *,
    params: dict | None = None,
    if_match: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[dict | list, dict[str, str]]:
    """PATCH a resource; returns ``(json_body, response_headers)``.

    ``response_headers`` carries the ``ETag`` post-write so the caller
    can use it as the ``If-Match`` for the next mutation without a
    re-fetch.
    """
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _augment_headers(if_match=if_match, idempotency_key=idempotency_key)
    client = backend()
    resp = await client.patch(url, headers=headers, json=json, params=params)
    resp.raise_for_status()
    return resp.json(), dict(resp.headers)


async def api_patch_bytes(path: str, body: bytes, *, upload_offset: int) -> dict | list:
    """PATCH raw bytes with an ``Upload-Offset`` header (resumable upload chunk).

    The backend reads the raw request body + Upload-Offset (no multipart). Used
    by the MCP upload-session chunk tool so an agent can stream a (small)
    document end-to-end without the GUI. Returns the FileStateOut JSON.
    """
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _get_headers()
    headers["content-type"] = "application/octet-stream"
    headers["Upload-Offset"] = str(upload_offset)
    client = backend()
    resp = await client.patch(url, headers=headers, content=body, timeout=60.0)
    resp.raise_for_status()
    return resp.json()


async def api_post_with_headers(
    path: str,
    json: dict | None = None,
    *,
    params: dict | None = None,
    idempotency_key: str | None = None,
    if_match: str | None = None,
) -> tuple[dict | list, dict[str, str]]:
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _augment_headers(if_match=if_match, idempotency_key=idempotency_key)
    client = backend()
    resp = await client.post(url, headers=headers, json=json, params=params, timeout=60.0)
    resp.raise_for_status()
    return resp.json(), dict(resp.headers)


async def api_put(
    path: str,
    json: dict | None = None,
    *,
    if_match: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[dict | list, dict[str, str]]:
    """PUT a resource; returns ``(json_body, response_headers)``.

    Used for idempotent upserts (e.g. assigning an event to a care
    phase) where POST would imply a fresh row each call.
    """
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _augment_headers(if_match=if_match, idempotency_key=idempotency_key)
    client = backend()
    resp = await client.put(url, headers=headers, json=json)
    resp.raise_for_status()
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return body, dict(resp.headers)


def format_http_error(exc: httpx.HTTPStatusError, *, hint: str = "") -> str:
    """Render a non-2xx backend response as a JSON string the LLM can read.

    ``raise_for_status()`` collapses 4xx into a one-line ``HTTPStatusError``
    that loses the response body. Tool handlers should catch the exception
    and feed it through this helper so the caller sees the structured
    ``detail`` (Pydantic ``loc``/``msg``/``type``, RFC 7807 problem, raw
    text fallback) instead of just ``"400 Client Error"``.
    """
    resp = exc.response
    status = resp.status_code
    method = exc.request.method
    path = exc.request.url.path
    body: object
    try:
        body = resp.json()
    except ValueError:
        body = resp.text or None
    payload = {
        "error": "backend_error",
        "http_status": status,
        "request": f"{method} {path}",
        "detail": body,
    }
    if hint:
        payload["hint"] = hint
    return _json.dumps(payload, indent=2, ensure_ascii=False)


async def api_delete(
    path: str,
    *,
    params: dict | None = None,
    if_match: str | None = None,
) -> int:
    """DELETE returning the response status code (typically 204)."""
    settings = get_settings()
    url = f"{settings.backend_base_url}{path}"
    headers = _augment_headers(if_match=if_match)
    client = backend()
    resp = await client.delete(url, headers=headers, params=params)
    resp.raise_for_status()
    return resp.status_code
