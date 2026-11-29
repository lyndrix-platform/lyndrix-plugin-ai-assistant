"""How MCP tools reach Lyndrix: through the platform's own HTTP API, in process.

A tool never touches a service, the database or another plugin's internals. It
issues an ordinary API request — carrying the *caller's own* credential — against
the core's ASGI app. Every route therefore authenticates and authorizes the call
exactly as if the client had sent it itself: the MCP server can never do more
than the presented API key can do over REST.
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

import httpx

DEFAULT_TIMEOUT_S = 30.0
_DETAIL_MAX_CHARS = 500
# Headers a client may authenticate with; forwarded verbatim, never logged.
CREDENTIAL_HEADERS = ("authorization", "x-api-key")


class ToolError(Exception):
    """A tool could not do its job. The message is shown to the MCP client
    (``isError`` result), so it must never contain a credential."""


@dataclass(frozen=True)
class ApiResponse:
    status: int
    data: Any
    retry_after: Optional[str] = None


class ApiCallError(ToolError):
    """The platform API answered with a status the tool does not accept."""

    def __init__(self, method: str, path: str, response: ApiResponse) -> None:
        self.status = response.status
        super().__init__(f"{method} {path} answered {response.status}: {self._detail(response)}{self._hint(response)}")

    @staticmethod
    def _detail(response: ApiResponse) -> str:
        data = response.data
        detail = data.get("detail") if isinstance(data, dict) else data
        return str(detail if detail not in (None, "") else "no detail")[:_DETAIL_MAX_CHARS]

    @staticmethod
    def _hint(response: ApiResponse) -> str:
        if response.status == 403:
            return " (the API key lacks this permission — the MCP server never adds any)"
        if response.status == 503:
            wait = f" in {response.retry_after} s" if response.retry_after else " shortly"
            return f" (the plugin is starting, in maintenance or runs on another instance — retry{wait})"
        return ""


def api_path(template: str, **values: Any) -> str:
    """``template`` with every ``{name}`` replaced by the URL-quoted value.

    A value can never add a path segment: ``/`` is quoted, and the dot segments
    a server would normalise away are refused."""
    quoted = {}
    for name, value in values.items():
        text = str(value)
        if text in ("", ".", ".."):
            raise ToolError(f"Invalid value for '{name}'")
        quoted[name] = quote(text, safe="")
    return template.format(**quoted)


class LyndrixApi(ABC):
    """The platform API as a tool sees it."""

    @abstractmethod
    async def request(self, method: str, path: str, *, params: Optional[Mapping[str, Any]] = None,
                      body: Any = None) -> ApiResponse:
        """One API request; never raises for an HTTP status."""

    async def call(self, method: str, path: str, *, params: Optional[Mapping[str, Any]] = None,
                   body: Any = None, ok: Sequence[int] = (200,)) -> Any:
        """The decoded body, or :class:`ApiCallError` for a status outside ``ok``."""
        response = await self.request(method, path, params=params, body=body)
        if response.status not in ok:
            raise ApiCallError(method, path, response)
        return response.data


class InProcessApi(LyndrixApi):
    """Dispatches into the running core app (no socket, no TLS, no base URL to
    configure) with the credential headers of the MCP request."""

    def __init__(self, app: Any, credentials: Mapping[str, str], *, timeout: float = DEFAULT_TIMEOUT_S,
                 user_agent: str = "lyndrix-mcp") -> None:
        self._app = app
        self._headers = {**credentials, "Accept": "application/json", "User-Agent": user_agent}
        self._timeout = timeout

    @staticmethod
    def _query(params: Optional[Mapping[str, Any]]) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in (params or {}).items():
            if value is None:
                continue
            out[key] = ("true" if value else "false") if isinstance(value, bool) else str(value)
        return out

    async def request(self, method: str, path: str, *, params: Optional[Mapping[str, Any]] = None,
                      body: Any = None) -> ApiResponse:
        # An exception inside the app becomes a 500 here instead of propagating
        # into the MCP handler.
        transport = httpx.ASGITransport(app=self._app, raise_app_exceptions=False, client=("127.0.0.1", 0))
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://lyndrix.internal") as client:
                response = await asyncio.wait_for(
                    client.request(method, path, params=self._query(params), json=body, headers=self._headers),
                    timeout=self._timeout,
                )
        except asyncio.TimeoutError as exc:
            raise ToolError(f"{method} {path} did not answer within {self._timeout:.0f} s") from exc
        try:
            data = response.json()
        except ValueError:
            data = response.text[:_DETAIL_MAX_CHARS]
        return ApiResponse(status=response.status_code, data=data, retry_after=response.headers.get("Retry-After"))
