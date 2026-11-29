"""Lyndrix MCP server (Model Context Protocol, Streamable HTTP).

``server``  — protocol: JSON-RPC dispatch, access rules, result rendering
``tools``   — what a tool is; argument validation
``catalog`` — the tools, each a view on an existing API route
``backend`` — how a tool calls the platform API (in process, caller's credential)
"""
from .backend import CREDENTIAL_HEADERS, InProcessApi, LyndrixApi, ToolError
from .catalog import build_catalog
from .server import (
    LATEST_PROTOCOL_VERSION,
    PARSE_ERROR,
    SUPPORTED_PROTOCOL_VERSIONS,
    Caller,
    McpServer,
    error_response,
    parse_groups,
)
from .tools import GROUP_READ, GROUP_WRITE, Tool

__all__ = [
    "CREDENTIAL_HEADERS", "GROUP_READ", "GROUP_WRITE", "LATEST_PROTOCOL_VERSION", "PARSE_ERROR",
    "SUPPORTED_PROTOCOL_VERSIONS", "Caller", "InProcessApi", "LyndrixApi", "McpServer", "Tool", "ToolError",
    "build_catalog", "error_response", "parse_groups",
]
