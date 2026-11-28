"""MCP server: protocol, access model and tools.

Three layers, each with its own fake:
* ``McpServer`` driven directly (protocol, access rules) with a scripted API;
* single tools against the scripted API (what they request, how they shape it);
* the HTTP endpoint in a FastAPI app that also serves a few platform routes, so
  the in-process call with the caller's forwarded credential runs for real.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

import core.api.security as security
from core.api import ApiIdentity, require_permission

from ai_plugin.app.api import mcp as mcp_mod
from ai_plugin.app.api import router as router_mod
from ai_plugin.app.logic.mcp import Caller, McpServer, build_catalog
from ai_plugin.app.logic.mcp.backend import ApiResponse, LyndrixApi, ToolError, api_path
from ai_plugin.app.logic.mcp.server import MAX_RESULT_CHARS, parse_groups, render_result
from ai_plugin.app.logic.mcp.tools import ArgumentError, validate_arguments

P = "lyndrix.plugin.ai_assistant"
MCP, MCP_WRITE = f"plugin:{P}:mcp", f"plugin:{P}:mcp_write"
ORCH = "lyndrix.plugin.iac_orchestrator"
ORCH_READ, ORCH_WRITE, ORCH_LOGS = (f"plugin:{ORCH}:api:read", f"plugin:{ORCH}:api:write", f"plugin:{ORCH}:iac:logs_read")
ORCH_API = f"/api/plugins/{ORCH}"
EVERYTHING = frozenset({MCP, MCP_WRITE, "api:read", "admin:read", "admin:write", ORCH_READ, ORCH_WRITE, ORCH_LOGS,
                        "plugin:lyndrix.plugin.state_monitoring:api:read",
                        "plugin:lyndrix.plugin.entity_registry:api:read", "plugin:lyndrix.plugin.itsm:api:read"})
READ_TOOLS = {"lyndrix_ready", "lyndrix_health", "lyndrix_cluster", "lyndrix_plugins", "lyndrix_plugin_operations",
              "lyndrix_ai_plugins", "lyndrix_plugin_guide", "iac_jobs", "iac_job_logs", "iac_service_status",
              "monitoring_status", "monitoring_outages", "registry_resolve", "registry_entities", "registry_entity",
              "itsm_records", "itsm_record"}
WRITE_TOOLS = {"iac_deploy_service", "iac_rollout", "lyndrix_plugin_upgrade"}


class ScriptedApi(LyndrixApi):
    """Answers from a ``{(method, path): body | ApiResponse}`` table and records every request."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.requests: list[tuple] = []

    async def request(self, method, path, *, params=None, body=None):
        self.requests.append((method, path, dict(params or {}), body))
        answer = self.routes.get((method, path), ApiResponse(404, {"detail": "Not Found"}))
        return answer if isinstance(answer, ApiResponse) else ApiResponse(200, answer)


def make_caller(permissions=EVERYTHING, groups=("read", "write"), missing_plugins=()):
    return Caller(username="agent-bot", allows=lambda perm: perm in permissions, groups=frozenset(groups),
                  group_permissions=mcp_mod.GROUP_PERMISSIONS, plugin_loaded=lambda pid: pid not in missing_plugins)


@pytest.fixture
def server():
    return mcp_mod.build_server()


def rpc(server, method, params=None, *, caller=None, api=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return asyncio.run(server.handle(message, caller or make_caller(), api or ScriptedApi()))


def call_tool(server, name, arguments=None, *, caller=None, api=None):
    """(isError, text-or-parsed-JSON) of a tools/call."""
    reply = rpc(server, "tools/call", {"name": name, "arguments": arguments or {}}, caller=caller, api=api)
    result = reply["result"]
    text = result["content"][0]["text"]
    try:
        return result["isError"], json.loads(text)
    except ValueError:
        return result["isError"], text


# ───────────────────────────── protocol ─────────────────────────────

def test_initialize_negotiates_the_protocol_version(server):
    result = rpc(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "0"}})["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "lyndrix" and result["serverInfo"]["version"]
    assert "dry_run" in result["instructions"]
    assert rpc(server, "initialize", {"protocolVersion": "2025-03-26"})["result"]["protocolVersion"] == "2025-03-26"
    # a version this server does not speak → it offers its newest, the client decides
    assert rpc(server, "initialize", {"protocolVersion": "2099-01-01"})["result"]["protocolVersion"] == "2025-06-18"


def test_requests_notifications_and_client_responses(server):
    handle = lambda message: asyncio.run(server.handle(message, make_caller(), ScriptedApi()))  # noqa: E731
    assert rpc(server, "ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert rpc(server, "ping", request_id="abc")["id"] == "abc"
    # nothing to answer: notifications (also unknown ones) and responses the client sends
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert handle({"jsonrpc": "2.0", "method": "notifications/whatever", "params": {}}) is None
    assert handle({"jsonrpc": "2.0", "id": 7, "result": {}}) is None


@pytest.mark.parametrize("message,code", [
    ([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], -32600),          # batch
    ({"id": 1, "method": "ping"}, -32600),                               # not JSON-RPC 2.0
    ("ping", -32600),
    ({"jsonrpc": "2.0", "id": 1, "method": 5}, -32600),
    ({"jsonrpc": "2.0", "id": None, "method": "ping"}, -32600),
    ({"jsonrpc": "2.0", "id": True, "method": "ping"}, -32600),
    ({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, -32601),   # capability not offered
    ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": []}, -32602),
    ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "no_such_tool"}}, -32602),
])
def test_protocol_errors(server, message, code):
    reply = asyncio.run(server.handle(message, make_caller(), ScriptedApi()))
    assert reply["error"]["code"] == code and "result" not in reply


def test_tool_descriptors_are_valid_and_complete(server):
    tools = rpc(server, "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == READ_TOOLS | WRITE_TOOLS
    for tool in tools:
        schema = tool["inputSchema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
        assert tool["description"] and tool["title"]
        writes = tool["name"] in WRITE_TOOLS
        assert tool["annotations"]["readOnlyHint"] is (not writes)
        # every write tool has dry_run, and it defaults to "change nothing"
        assert ("dry_run" in schema["properties"]) is writes
        if writes:
            assert schema["properties"]["dry_run"]["default"] is True and "dry_run" not in schema["required"]


# ───────────────────────────── access model ─────────────────────────────

def listed(server, **caller_kwargs):
    return {t["name"] for t in rpc(server, "tools/list", caller=make_caller(**caller_kwargs))["result"]["tools"]}


def test_write_tools_need_the_group_and_the_write_permission(server):
    assert listed(server, groups=("read",)) == READ_TOOLS                          # operator default
    assert listed(server, permissions=EVERYTHING - {MCP_WRITE}) == READ_TOOLS      # group on, no grant
    assert listed(server) == READ_TOOLS | WRITE_TOOLS
    assert listed(server, groups=()) == set()


def test_tools_follow_the_permissions_of_their_routes(server):
    """An MCP-only account sees what needs no further permission — nothing else."""
    assert listed(server, permissions={MCP}) == {"lyndrix_ready"}
    viewer = listed(server, permissions={MCP, "api:read"})
    assert {"lyndrix_health", "lyndrix_plugins", "lyndrix_ai_plugins", "lyndrix_plugin_guide"} <= viewer
    assert "lyndrix_cluster" not in viewer and "iac_jobs" not in viewer            # admin:read / plugin read
    assert "iac_job_logs" not in listed(server, permissions=EVERYTHING - {ORCH_LOGS})
    # write access to the orchestrator does not include upgrading plugins (admin:write)
    operator = listed(server, permissions=EVERYTHING - {"admin:write"})
    assert {"iac_deploy_service", "iac_rollout"} <= operator and "lyndrix_plugin_upgrade" not in operator


def test_tools_of_a_missing_plugin_are_hidden(server):
    names = listed(server, missing_plugins=(ORCH,))
    assert not {n for n in names if n.startswith("iac_")} and "itsm_records" in names


def test_a_refused_call_never_reaches_the_api(server):
    api = ScriptedApi()
    for caller, reason in ((make_caller(groups=("read",)), "switched off"),
                           (make_caller(permissions=EVERYTHING - {MCP_WRITE}), MCP_WRITE),
                           (make_caller(permissions=EVERYTHING - {ORCH_WRITE}), ORCH_WRITE),
                           (make_caller(missing_plugins=(ORCH,)), "not installed")):
        is_error, text = call_tool(server, "iac_deploy_service", {"service": "aac-grafana", "dry_run": False},
                                   caller=caller, api=api)
        assert is_error and reason in text
    assert api.requests == []


def test_tool_calls_are_audited_with_arguments_for_writes_only():
    seen = []
    server = McpServer(build_catalog(), name="lyndrix", title="Lyndrix", version="0", instructions="",
                       audit=lambda caller, tool, args, outcome: seen.append((caller.username, tool.name, args, outcome)))
    api = ScriptedApi({("POST", f"{ORCH_API}/pipeline"): {"status": "accepted", "job_id": 9}})
    call_tool(server, "iac_rollout", {"limit": "docker-hydra"}, api=api)
    call_tool(server, "iac_rollout", {"limit": "docker-hydra"}, caller=make_caller(groups=("read",)), api=api)
    call_tool(server, "lyndrix_health", api=api)                                   # scripted API answers 404
    assert seen == [("agent-bot", "iac_rollout", {"limit": "docker-hydra", "dry_run": True}, "ok"),
                    ("agent-bot", "iac_rollout", {}, "refused"),
                    ("agent-bot", "lyndrix_health", {}, "error")]


# ───────────────────────────── arguments ─────────────────────────────

SCHEMA = {"type": "object", "required": ["name"], "additionalProperties": False, "properties": {
    "name": {"type": "string", "minLength": 1, "maxLength": 5, "pattern": "^[a-z]+$"},
    "count": {"type": "integer", "default": 3, "minimum": 1, "maximum": 9},
    "flag": {"type": "boolean", "default": True},
    "mode": {"type": "string", "enum": ["a", "b"]},
}}


def test_arguments_get_defaults_and_are_checked():
    assert validate_arguments(SCHEMA, {"name": "abc"}) == {"name": "abc", "count": 3, "flag": True}
    assert validate_arguments(SCHEMA, {"name": "abc", "count": None, "mode": "b"})["mode"] == "b"
    for bad in ({}, {"name": ""}, {"name": "abcdef"}, {"name": "ABC"}, {"name": 1}, {"name": "a", "count": 0},
                {"name": "a", "count": 10}, {"name": "a", "count": True}, {"name": "a", "count": "2"},
                {"name": "a", "flag": "false"}, {"name": "a", "mode": "c"}, {"name": "a", "dryrun": False}, ["a"]):
        with pytest.raises(ArgumentError):
            validate_arguments(SCHEMA, bad)


def test_invalid_arguments_are_a_tool_error_the_model_can_read(server):
    api = ScriptedApi()
    for arguments in ({}, {"service": "../../cluster"}, {"service": "-rf"}, {"service": "a b"},
                      {"service": "aac-grafana", "dry_run": "false"}, {"service": "aac-grafana", "dryrun": False}):
        is_error, text = call_tool(server, "iac_deploy_service", arguments, api=api)
        assert is_error and "Invalid arguments" in text
    assert api.requests == []


def test_path_values_cannot_leave_their_segment():
    assert api_path("/api/x/{ref}", ref="INC 1/../../y?z#") == "/api/x/INC%201%2F..%2F..%2Fy%3Fz%23"
    for value in ("", ".", ".."):
        with pytest.raises(ToolError):
            api_path("/api/x/{ref}", ref=value)


def test_settings_value_to_tool_groups():
    assert parse_groups("read") == {"read"}
    assert parse_groups("read,write") == parse_groups(" Read , WRITE ") == {"read", "write"}
    assert parse_groups("") == parse_groups(None) == parse_groups("admin") == frozenset()


def test_long_results_are_cut_with_a_note():
    assert render_result("# guide") == "# guide"
    assert json.loads(render_result({"a": [1]})) == {"a": [1]}
    text = render_result({"rows": ["x" * 100] * 1000})
    assert len(text) < MAX_RESULT_CHARS + 200 and "Result cut" in text


# ───────────────────────────── read tools ─────────────────────────────

def test_plugins_tool_drops_the_ui_payload(server):
    api = ScriptedApi({("GET", "/api/plugins"): {"status": "ok", "count": 1, "plugins": [{
        "id": ORCH, "name": "IaC Orchestrator", "version": "1.8.0", "type": "PLUGIN", "status": "active",
        "is_active": True, "placement": "pinned:runner", "latest_version": "1.9.0", "update_available": True,
        "settings_schema": [{"key": "x"}] * 50, "react_routes": [{}], "panels": [], "icon": "hub"}]}})
    is_error, out = call_tool(server, "lyndrix_plugins", api=api)
    assert not is_error and out["count"] == 1
    plugin = out["plugins"][0]
    assert plugin["version"] == "1.8.0" and plugin["update_available"] is True and plugin["placement"] == "pinned:runner"
    assert "settings_schema" not in plugin and "react_routes" not in plugin


def test_job_logs_are_tailed_cleaned_and_redacted(server):
    lines = [f"line {i}" for i in range(300)] + [
        "\x1b[0;31mfatal: [docker-hydra]: FAILED!\x1b[0m",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
        "token=glpat-" + "x" * 20,
        "y" * 5000,
    ]
    api = ScriptedApi({("GET", f"{ORCH_API}/jobs/42/logs"): {"job_id": 42, "lines": lines, "size": 123456}})
    is_error, out = call_tool(server, "iac_job_logs", {"job_id": 42, "tail": 50, "grep": "fatal"}, api=api)
    assert not is_error
    assert api.requests == [("GET", f"{ORCH_API}/jobs/42/logs", {"tail": 50, "grep": "fatal"}, None)]
    assert out["lines_returned"] == 50 and out["lines_omitted"] == 254 and out["log_size_bytes"] == 123456
    log = out["log"]
    assert "fatal: [docker-hydra]: FAILED!" in log and "\x1b" not in log
    assert "abcdefghijklmnopqrstuvwxyz012345" not in log and "glpat-" not in log and log.count("[redacted]") == 2
    assert "[line cut]" in log and "y" * 2001 not in log
    assert "line 0" not in log
    # tail has an upper bound the caller cannot raise
    assert call_tool(server, "iac_job_logs", {"job_id": 42, "tail": 5000}, api=api)[0] is True


def test_monitoring_status_lists_problems_by_default(server):
    def monitor(name, state, host="docker-hydra"):
        return {"monitor_id": name, "name": name, "latest_state": state, "host_name": host, "metadata": {"big": "x"},
                "latest_error": "timeout" if state == "DOWN" else None}

    dashboard = {"stats": {"monitor_count": 5, "down_count": 1},
                 "monitors": [monitor("grafana", "UP"), monitor("vault", "DOWN", host="host-b"),
                              monitor("emqx", "MAINTENANCE"), monitor("old", "PAUSED"), monitor("new", "UNKNOWN")]}
    api = ScriptedApi({("GET", "/api/plugins/lyndrix.plugin.state_monitoring/dashboard"): dashboard})
    _, out = call_tool(server, "monitoring_status", api=api)
    assert out["stats"]["down_count"] == 1 and [m["name"] for m in out["monitors"]] == ["vault", "emqx", "new"]
    assert out["monitors"][0]["latest_error"] == "timeout" and "metadata" not in out["monitors"][0]
    _, out = call_tool(server, "monitoring_status", {"state": "all", "q": "HYDRA", "limit": 2}, api=api)
    assert out["matching"] == 4 and len(out["monitors"]) == 2
    _, out = call_tool(server, "monitoring_status", {"state": "DOWN"}, api=api)
    assert [m["name"] for m in out["monitors"]] == ["vault"]
    assert call_tool(server, "monitoring_status", {"state": "broken"}, api=api)[0] is True


def test_plugin_guide_is_fetched_live_through_the_ai_index(server):
    guide_url = f"{ORCH_API}/ai/instructions"
    index = {"plugins": [
        {"id": ORCH, "version": "1.8.0", "status": "active", "purpose": "GitOps control plane", "instructions_url": guide_url},
        {"id": "lyndrix.plugin.bingo", "version": "1.2.0", "status": "active", "purpose": "Fun", "instructions_url": None},
        {"id": "lyndrix.plugin.evil", "version": "1", "status": "active", "purpose": "x",
         "instructions_url": "/api/plugins/../system/config"},
    ]}
    api = ScriptedApi({("GET", "/api/ai/plugins"): index,
                       ("GET", guide_url): {"plugin_id": ORCH, "version": "1.8.1", "format": "markdown", "markdown": "# Guide"}})
    _, out = call_tool(server, "lyndrix_plugin_guide", {"plugin_id": ORCH}, api=api)
    assert out["markdown"] == "# Guide" and out["version"] == "1.8.1" and out["purpose"] == "GitOps control plane"
    _, out = call_tool(server, "lyndrix_plugin_guide", {"plugin_id": "lyndrix.plugin.bingo"}, api=api)
    assert out["markdown"] is None and "no operating guide" in out["note"]
    is_error, text = call_tool(server, "lyndrix_plugin_guide", {"plugin_id": "lyndrix.plugin.nope"}, api=api)
    assert is_error and ORCH in text                                   # tells the model what exists
    is_error, text = call_tool(server, "lyndrix_plugin_guide", {"plugin_id": "lyndrix.plugin.evil"}, api=api)
    assert is_error and "Refusing" in text
    assert ("GET", "/api/plugins/../system/config", {}, None) not in api.requests


def test_read_tools_map_arguments_to_the_documented_routes(server):
    api = ScriptedApi()
    reg, itsm = "/api/plugins/lyndrix.plugin.entity_registry", "/api/plugins/lyndrix.plugin.itsm"
    call_tool(server, "registry_resolve", {"ref": "docker-hydra", "type": "host"}, api=api)
    call_tool(server, "registry_entities", {"q": "hydra", "in_maintenance": True}, api=api)
    call_tool(server, "itsm_records", {"type": "incident", "ci": "0b8e", "limit": 5}, api=api)
    call_tool(server, "itsm_record", {"ref": "INC0000042"}, api=api)
    call_tool(server, "iac_jobs", api=api)
    call_tool(server, "iac_service_status", {"service": "aac-grafana"}, api=api)
    call_tool(server, "lyndrix_plugin_operations", {"active": True}, api=api)
    call_tool(server, "lyndrix_plugin_operations", {"operation_id": 12}, api=api)
    assert api.requests == [
        ("GET", f"{reg}/resolve", {"ref": "docker-hydra", "type": "host"}, None),
        ("GET", f"{reg}/entities", {"q": "hydra", "status": "active", "in_maintenance": True, "limit": 50, "offset": 0}, None),
        ("GET", f"{itsm}/records", {"type": "incident", "ci": "0b8e", "include_closed": False, "limit": 5, "offset": 0}, None),
        ("GET", f"{itsm}/records/INC0000042", {}, None),
        ("GET", f"{ORCH_API}/jobs", {"limit": 20}, None),
        ("GET", f"{ORCH_API}/deploy/service/aac-grafana/status", {}, None),
        ("GET", "/api/plugins/operations", {"active": True, "limit": 20}, None),
        ("GET", "/api/plugins/operations/12", {}, None),
    ]


def test_api_failures_become_readable_tool_errors(server):
    api = ScriptedApi({
        ("GET", "/api/cluster"): ApiResponse(403, {"detail": "Missing required permission: admin:read"}),
        ("GET", f"{ORCH_API}/jobs"): ApiResponse(503, {"detail": "IaC Orchestrator is starting"}, retry_after="10"),
        ("GET", "/api/ready"): ApiResponse(503, {"ready": False, "reasons": ["database"]}),
    })
    is_error, text = call_tool(server, "lyndrix_cluster", api=api)
    assert is_error and "answered 403" in text and "admin:read" in text
    is_error, text = call_tool(server, "iac_jobs", api=api)
    assert is_error and "retry in 10 s" in text
    # "not ready" is an answer, not a failure
    assert call_tool(server, "lyndrix_ready", api=api) == (False, {"ready": False, "reasons": ["database"]})


# ───────────────────────────── write tools ─────────────────────────────

def test_deploy_is_a_check_mode_job_unless_dry_run_is_false(server):
    path = f"{ORCH_API}/deploy/service/aac-grafana"
    api = ScriptedApi({("POST", path): {"status": "accepted", "queued": True, "job_id": 77}})
    _, out = call_tool(server, "iac_deploy_service", {"service": "aac-grafana"}, api=api)
    assert out == {"dry_run": True, "dry_run_kind": "check", "result": {"status": "accepted", "queued": True, "job_id": 77}}
    _, out = call_tool(server, "iac_deploy_service", {"service": "aac-grafana", "branch": "dev", "dry_run": False}, api=api)
    assert out["dry_run"] is False
    assert api.requests == [("POST", path, {}, {"branch": "main", "dry_run": True}),
                            ("POST", path, {}, {"branch": "dev", "dry_run": False})]


def test_rollout_sends_the_pipeline_request(server):
    api = ScriptedApi({("POST", f"{ORCH_API}/pipeline"): {"status": "accepted", "job_id": 5}})
    _, out = call_tool(server, "iac_rollout", {"limit": "onprem"}, api=api)
    assert out["dry_run"] is True and out["result"]["job_id"] == 5
    call_tool(server, "iac_rollout", {"limit": "docker-hydra", "dry_run": False}, api=api)
    assert [r[3] for r in api.requests] == [{"pipeline_type": "rollout", "limit": "onprem", "dry_run": True},
                                            {"pipeline_type": "rollout", "limit": "docker-hydra", "dry_run": False}]
    assert call_tool(server, "iac_rollout", {"limit": "all;reboot"}, api=api)[0] is True


def test_plugin_upgrade_dry_run_is_a_preview_that_sends_nothing(server):
    base = "/api/plugins/lyndrix.plugin.itsm"
    api = ScriptedApi({
        ("GET", base): {"status": "ok", "plugin": {"id": "lyndrix.plugin.itsm", "version": "0.4.0", "status": "active",
                                                    "latest_version": "0.5.0", "update_available": True, "placement": "any"}},
        ("POST", f"{base}/upgrade"): {"status": "ok", "action": "upgrade_queued", "operation_id": 31},
    })
    _, out = call_tool(server, "lyndrix_plugin_upgrade", {"plugin_id": "lyndrix.plugin.itsm"}, api=api)
    assert out["dry_run"] is True and out["dry_run_kind"] == "preview"
    plan = out["result"]
    assert (plan["installed_version"], plan["latest_version"], plan["target_version"]) == ("0.4.0", "0.5.0", "latest")
    assert plan["request"] == {"method": "POST", "path": f"{base}/upgrade", "body": {"version": "latest"}}
    assert [r[0] for r in api.requests] == ["GET"] and "started" not in plan

    _, out = call_tool(server, "lyndrix_plugin_upgrade",
                       {"plugin_id": "lyndrix.plugin.itsm", "version": "0.5.0", "dry_run": False}, api=api)
    assert out["result"]["started"]["operation_id"] == 31
    assert api.requests[-1] == ("POST", f"{base}/upgrade", {}, {"version": "0.5.0"})
    # an unknown plugin fails before anything is sent
    is_error, text = call_tool(server, "lyndrix_plugin_upgrade", {"plugin_id": "lyndrix.plugin.nope", "dry_run": False}, api=api)
    assert is_error and "answered 404" in text and api.requests[-1][0] == "GET"


# ───────────────────────────── HTTP endpoint ─────────────────────────────

TOKENS = {
    # token → (username, auth method, permissions)
    "tok-agent": ("agent-bot", "user_api_key", {MCP, "api:read", ORCH_READ}),
    "tok-operator": ("ops-agent", "user_api_key", EVERYTHING),
    "tok-plain": ("bob", "user_api_key", {"api:read", "api:write"}),        # INT_USER baseline, no mcp grant
    "tok-system": ("system", "api_key", EVERYTHING),
    "tok-basic": ("alice", "basic", EVERYTHING),
    "tok-session": ("alice", "session", EVERYTHING),
}


class _Settings:
    """The two things the endpoint asks the plugin service."""

    def __init__(self, **values):
        self.values = values

    def setting(self, key, default=None):
        return self.values.get(key, default)

    @staticmethod
    def _truthy(value):
        return str(value).strip().lower() in ("1", "true", "yes", "on")


@pytest.fixture
def settings(monkeypatch):
    fake = _Settings(mcp_enabled="true", mcp_tool_groups="read")
    monkeypatch.setattr(mcp_mod, "ai_service", fake)
    monkeypatch.setattr(mcp_mod, "_plugin_loaded", lambda plugin_id: True)

    def authenticate(request, *, allow_basic=True):
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else request.headers.get("X-API-Key")
        if token not in TOKENS:
            return None
        username, method, perms = TOKENS[token]
        return ApiIdentity(method=method, username=username, roles=[], permissions=frozenset(perms))

    monkeypatch.setattr(security, "authenticate_request", authenticate)
    return fake


@pytest.fixture
def platform(settings):
    """The plugin's MCP route plus stand-ins for the platform routes the tools call —
    guarded by the core's real ``require_permission``."""
    app = FastAPI()
    app.state.seen = []
    app.include_router(mcp_mod.build_mcp_router(), prefix=f"/api/plugins/{P}", dependencies=[Depends(security.require_api_auth)])

    @app.get("/api/health")
    async def health(identity: ApiIdentity = Depends(require_permission("api:read"))):
        app.state.seen.append(("health", identity.username))
        return {"status": "ok", "plugins": {}}

    @app.get("/api/ready")
    async def ready(identity: ApiIdentity = Depends(require_permission("admin:read"))):   # stricter than the tool assumes
        return {"ready": True}

    @app.get(f"{ORCH_API}/jobs")
    async def jobs(limit: int = 20, identity: ApiIdentity = Depends(require_permission(ORCH_READ))):
        return [{"id": 1, "status": "SUCCESS", "limit_seen": limit, "logs": "must not leak"}]

    @app.post(f"{ORCH_API}/deploy/service/{{service}}")
    async def deploy(service: str, payload: dict, identity: ApiIdentity = Depends(require_permission(ORCH_WRITE))):
        app.state.seen.append(("deploy", identity.username, service, payload))
        return {"status": "accepted", "queued": True, "job_id": 501, "dry_run": payload["dry_run"]}

    @app.get("/api/cluster")
    async def cluster(identity: ApiIdentity = Depends(require_permission("admin:read"))):
        raise HTTPException(status_code=500, detail="boom")

    return app


@pytest.fixture
def http(platform):
    return TestClient(platform)


URL = f"/api/plugins/{P}/mcp"


def post(http, token, message, **headers):
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    return http.post(URL, json=message, headers={**auth, **headers})


def http_call(http, token, name, arguments=None):
    res = post(http, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": arguments or {}}})
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    text = result["content"][0]["text"]
    try:
        return result["isError"], json.loads(text)
    except ValueError:
        return result["isError"], text


PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def test_no_token_is_401_and_a_token_without_the_grant_is_403(http):
    res = post(http, None, PING)
    assert res.status_code == 401 and res.headers["WWW-Authenticate"].startswith("Bearer")
    assert post(http, "tok-unknown", PING).status_code == 401
    assert post(http, "tok-plain", PING).status_code == 403       # api:read/api:write baseline does not open MCP
    assert post(http, "tok-agent", PING).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert http.post(URL, json=PING, headers={"X-API-Key": "tok-agent"}).status_code == 200
    assert post(http, "tok-system", PING).status_code == 200


@pytest.mark.parametrize("token", ["tok-basic", "tok-session"])
def test_only_api_keys_are_accepted(http, token):
    res = post(http, token, PING)
    assert res.status_code == 401 and "API keys only" in res.json()["detail"]


def test_the_server_is_off_by_default(http, settings):
    settings.values.clear()                                       # nothing configured
    assert post(http, "tok-operator", PING).status_code == 404
    assert post(http, None, PING).status_code == 401              # still nothing for anonymous callers
    assert post(http, "tok-plain", PING).status_code == 403
    settings.values["mcp_enabled"] = True
    assert post(http, "tok-operator", PING).status_code == 200
    # groups default to read-only
    names = {t["name"] for t in post(http, "tok-operator", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]}
    assert names == READ_TOOLS


def test_streamable_http_binding(http):
    init = post(http, "tok-agent", {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "gateway", "version": "1"}}},
                Accept="application/json, text/event-stream")
    assert init.status_code == 200 and init.headers["content-type"].startswith("application/json")
    assert init.json()["result"]["protocolVersion"] == "2025-06-18"
    assert "mcp-session-id" not in init.headers                    # stateless
    done = post(http, "tok-agent", {"jsonrpc": "2.0", "method": "notifications/initialized"},
                **{"MCP-Protocol-Version": "2025-06-18"})
    assert done.status_code == 202 and done.content == b""
    assert post(http, "tok-agent", PING, **{"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    bad = http.post(URL, content=b"{not json", headers={"Authorization": "Bearer tok-agent", "Content-Type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
    assert post(http, "tok-agent", [PING]).json()["error"]["code"] == -32600
    for method in ("get", "delete"):
        res = getattr(http, method)(URL, headers={"Authorization": "Bearer tok-agent"})
        assert res.status_code == 405 and res.headers["Allow"] == "POST"
    assert http.get(URL).status_code == 401


def test_tools_run_against_the_platform_api_as_the_caller(http, platform):
    names = {t["name"] for t in post(http, "tok-agent", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]}
    assert {"lyndrix_health", "iac_jobs", "lyndrix_ready"} <= names and "lyndrix_cluster" not in names
    assert http_call(http, "tok-agent", "lyndrix_health") == (False, {"status": "ok", "plugins": {}})
    assert platform.state.seen == [("health", "agent-bot")]           # the route saw the caller's own key
    assert http_call(http, "tok-agent", "iac_jobs", {"limit": 3}) == (
        False, {"count": 1, "jobs": [{"id": 1, "status": "SUCCESS", "limit_seen": 3}]})


def test_the_route_behind_a_tool_has_the_last_word(http):
    """The MCP server adds no rights: a route that wants more than the tool's own
    check refuses the caller's key, and a failing route is a tool error, not a 500."""
    is_error, text = http_call(http, "tok-agent", "lyndrix_ready")
    assert is_error and "answered 403" in text and "admin:read" in text
    is_error, text = http_call(http, "tok-operator", "lyndrix_cluster")
    assert is_error and "answered 500" in text


def test_write_tools_over_http(http, platform, settings):
    assert http_call(http, "tok-operator", "iac_deploy_service", {"service": "aac-grafana"})[0] is True   # group off
    settings.values["mcp_tool_groups"] = "read,write"
    is_error, text = http_call(http, "tok-agent", "iac_deploy_service", {"service": "aac-grafana"})
    assert is_error and MCP_WRITE in text
    assert http_call(http, "tok-operator", "iac_deploy_service", {"service": "aac-grafana"}) == (
        False, {"dry_run": True, "dry_run_kind": "check",
                "result": {"status": "accepted", "queued": True, "job_id": 501, "dry_run": True}})
    assert platform.state.seen == [("deploy", "ops-agent", "aac-grafana", {"branch": "main", "dry_run": True})]


# ───────────────────────────── wiring ─────────────────────────────

def test_the_plugin_router_serves_the_mcp_endpoint():
    routes = {(route.path, method) for route in router_mod.build_router().routes for method in route.methods}
    assert {("/mcp", "POST"), ("/mcp", "GET"), ("/mcp", "DELETE")} <= routes


def test_manifest_declares_the_mcp_permissions_roles_and_settings():
    from ai_plugin.entrypoint import manifest

    def field(obj, name):
        return getattr(obj, name) if hasattr(obj, name) else obj[name]

    assert {"mcp", "mcp_write"} <= {field(c, "id") for c in manifest.custom_permissions}
    roles = {field(r, "id"): set(field(r, "permissions")) for r in manifest.roles}
    assert MCP in roles["mcp_client"] and MCP_WRITE not in roles["mcp_client"]
    assert {MCP, MCP_WRITE} <= roles["mcp_operator"]
    # the write tools are an explicit grant: no other role carries them, not even the plugin admin
    assert [rid for rid, perms in roles.items() if MCP_WRITE in perms] == ["mcp_operator"]
    assert not {MCP, MCP_WRITE} & roles["agent"]
    settings = {field(s, "key"): s for s in manifest.settings_schema}
    assert str(field(settings["mcp_enabled"], "default")).lower() == "false"
    assert field(settings["mcp_tool_groups"], "default") == "read"
    assert mcp_mod.PERM_MCP == MCP and mcp_mod.PERM_MCP_WRITE == MCP_WRITE
