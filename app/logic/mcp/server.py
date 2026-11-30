"""MCP server core: JSON-RPC 2.0 messages in, JSON-RPC messages out.

Implements the server side of the Model Context Protocol (spec 2025-06-18) for
the ``tools`` capability — ``initialize``, ``ping``, ``tools/list`` and
``tools/call``. Transport-free on purpose: the Streamable HTTP binding lives in
``app/api/mcp.py``, and the tests drive this class directly.

The server is stateless (no session id): every message carries all it needs, so
any instance can answer any request and a gateway may reconnect at will.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Sequence

from core.api import get_logger

from .backend import LyndrixApi, ToolError
from .tools import GROUPS, ArgumentError, Tool, validate_arguments

log = get_logger("Plugin:AI:MCP")

# Newest first. A client asking for another version is offered the newest one.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

# One result must fit an agent's context comfortably.
MAX_RESULT_CHARS = 40_000


class JsonRpcError(Exception):
    """A protocol-level failure, answered as a JSON-RPC ``error`` object."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def parse_groups(value: Any) -> frozenset[str]:
    """The enabled tool groups from the setting value (``"read"`` / ``"read,write"``)."""
    return frozenset(part.strip().lower() for part in str(value or "").split(",")) & frozenset(GROUPS)


@dataclass(frozen=True)
class Caller:
    """Who sends a message and what this deployment lets them reach."""

    username: str
    allows: Callable[[str], bool]            # Lyndrix permission check of the caller's identity
    groups: frozenset[str]                   # tool groups the operator enabled
    group_permissions: dict[str, str]        # group → permission needed to use that group
    plugin_loaded: Callable[[str], bool]     # is the plugin behind a tool there at all?
    # Asked before a write tool really changes something (dry_run is not true), with the
    # arguments exactly as the client sent them: a reason to refuse, or None to go ahead.
    # None = no confirmation step (API-key callers answer for themselves).
    confirm: Optional[Callable[[Tool, dict[str, Any]], Awaitable[Optional[str]]]] = None
    via: str = ""                            # how the caller came in, for the audit line


Audit = Callable[[Caller, Tool, dict[str, Any], str], None]


def render_result(result: Any) -> str:
    """The text of a tool result: Markdown/plain as is, everything else as JSON,
    cut to :data:`MAX_RESULT_CHARS` with a note that says so."""
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str, indent=1)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return (f"{text[:MAX_RESULT_CHARS]}\n\n[Result cut: {MAX_RESULT_CHARS} of {len(text)} characters shown. "
            f"Narrow the request (filter, smaller limit, grep).]")


class McpServer:
    """Dispatches MCP messages to the tool catalog for one caller at a time."""

    def __init__(self, tools: Sequence[Tool], *, name: str, title: str, version: str, instructions: str,
                 audit: Optional[Audit] = None) -> None:
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("duplicate tool name in the MCP catalog")
        self._info = {"name": name, "title": title, "version": version}
        self._instructions = instructions
        self._audit = audit
        self._methods: dict[str, Callable[[dict[str, Any], Caller, LyndrixApi], Awaitable[dict[str, Any]]]] = {
            "initialize": self._initialize,
            "ping": self._ping,
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
        }

    # ------------------------------------------------------------------ access

    def refusal(self, tool: Tool, caller: Caller) -> Optional[str]:
        """Why ``caller`` may not use ``tool`` — ``None`` when they may."""
        if tool.group not in caller.groups:
            return f"the tool group '{tool.group}' is switched off in the plugin settings (mcp_tool_groups)"
        missing = [perm for perm in (caller.group_permissions.get(tool.group), *tool.permissions)
                   if perm and not caller.allows(perm)]
        if missing:
            return f"missing permission: {', '.join(missing)}"
        if tool.plugin_id and not caller.plugin_loaded(tool.plugin_id):
            return f"the plugin {tool.plugin_id} is not installed or not active"
        return None

    def visible_tools(self, caller: Caller) -> list[Tool]:
        return [tool for tool in self._tools.values() if self.refusal(tool, caller) is None]

    # ------------------------------------------------------------------ dispatch

    async def handle(self, message: Any, caller: Caller, api: LyndrixApi) -> Optional[dict[str, Any]]:
        """Answer one JSON-RPC message; ``None`` for notifications and for
        responses a client sends (nothing to answer — HTTP 202)."""
        if isinstance(message, list):
            return error_response(None, INVALID_REQUEST, "JSON-RPC batches are not supported (MCP 2025-06-18)")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error_response(None, INVALID_REQUEST, "Not a JSON-RPC 2.0 message")
        method = message.get("method")
        if method is None and ("result" in message or "error" in message):
            return None
        if not isinstance(method, str):
            return error_response(message.get("id"), INVALID_REQUEST, "Missing method")
        if "id" not in message:
            return None     # notification (notifications/initialized, notifications/cancelled, …)
        request_id = message["id"]
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            return error_response(None, INVALID_REQUEST, "id must be a string or an integer")
        handler = self._methods.get(method)
        if handler is None:
            return error_response(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error_response(request_id, INVALID_PARAMS, "params must be an object")
        try:
            result = await handler(params, caller, api)
        except JsonRpcError as exc:
            return error_response(request_id, exc.code, exc.message)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    # ------------------------------------------------------------------ methods

    async def _initialize(self, params: dict[str, Any], caller: Caller, api: LyndrixApi) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": self._info,
            "instructions": self._instructions,
        }

    async def _ping(self, params: dict[str, Any], caller: Caller, api: LyndrixApi) -> dict[str, Any]:
        return {}

    async def _tools_list(self, params: dict[str, Any], caller: Caller, api: LyndrixApi) -> dict[str, Any]:
        return {"tools": [tool.descriptor() for tool in self.visible_tools(caller)]}

    async def _tools_call(self, params: dict[str, Any], caller: Caller, api: LyndrixApi) -> dict[str, Any]:
        name = params.get("name")
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        # From here on failures are tool results (isError): the model reads them
        # and can correct itself, which a protocol error would not allow.
        refusal = self.refusal(tool, caller)
        if refusal:
            return self._failed(caller, tool, {}, "refused", f"Tool '{tool.name}' is not available: {refusal}.")
        try:
            args = validate_arguments(tool.input_schema(), params.get("arguments"))
        except ArgumentError as exc:
            return self._failed(caller, tool, {}, "invalid_arguments", f"Invalid arguments for '{tool.name}': {exc}.")
        if caller.confirm is not None and not tool.read_only and args.get("dry_run", True) is not True:
            raw = params.get("arguments")
            reason = await caller.confirm(tool, raw if isinstance(raw, dict) else {})
            if reason:
                return self._failed(caller, tool, args, "unconfirmed", f"Tool '{tool.name}' was not run: {reason}")
        try:
            result = await tool.run(args, api)
        except ToolError as exc:
            return self._failed(caller, tool, args, "error", str(exc))
        except Exception:  # noqa: BLE001 — a tool bug must not take the endpoint down or leak a traceback
            log.exception(f"MCP tool '{tool.name}' failed")
            return self._failed(caller, tool, args, "error", f"Tool '{tool.name}' failed unexpectedly (see the core log).")
        self._record(caller, tool, args, "ok")
        return {"content": [{"type": "text", "text": render_result(result)}], "isError": False}

    def _failed(self, caller: Caller, tool: Tool, args: dict[str, Any], outcome: str, text: str) -> dict[str, Any]:
        self._record(caller, tool, args, outcome)
        return {"content": [{"type": "text", "text": text}], "isError": True}

    def _record(self, caller: Caller, tool: Tool, args: dict[str, Any], outcome: str) -> None:
        if self._audit is not None:
            self._audit(caller, tool, args, outcome)
