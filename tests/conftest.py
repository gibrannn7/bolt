"""Shared pytest configuration for BOLT (async execution handled by pytest-asyncio auto mode)."""

from typing import Any

import httpx
import pytest


@pytest.fixture(autouse=True)
def _block_unmocked_external_http(monkeypatch: pytest.MonkeyPatch) -> Any:
    """
    Guarantees zero real external HTTP calls (Hyperliquid, Polymarket, DeepSeek,
    Gemini, xAI, Telegram) during pytest execution. Only localhost/127.0.0.1
    ephemeral test servers are permitted over real AsyncHTTPTransport; all
    external API calls must use httpx.MockTransport or mocked clients.
    Also records any blocked request and asserts on teardown so even code
    that catches `Exception` cannot silently issue unmocked external requests.
    """
    orig_async_handle = httpx.AsyncHTTPTransport.handle_async_request
    orig_sync_handle = httpx.HTTPTransport.handle_request
    blocked_requests: list[str] = []

    async def _guarded_async(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return await orig_async_handle(self, request)
        msg = f"{request.method} {request.url}"
        blocked_requests.append(msg)
        raise AssertionError(
            f"Blocked unmocked external async HTTP request in pytest: {msg}"
        )

    def _guarded_sync(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return orig_sync_handle(self, request)
        msg = f"{request.method} {request.url}"
        blocked_requests.append(msg)
        raise AssertionError(
            f"Blocked unmocked external sync HTTP request in pytest: {msg}"
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _guarded_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _guarded_sync)
    yield
    assert not blocked_requests, (
        f"Test attempted unmocked external HTTP request(s): {blocked_requests}"
    )
