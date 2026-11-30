"""The session's link to the plugin's own Lyndrix MCP server.

* what reaches the CLI: exactly one ``--mcp-config`` server, the token only in the
  process environment (never in argv), nothing at all without a link;
* approvals: read tools run, dry runs follow the session's mode, a real write always
  needs a human — and only a human's OK becomes a grant the plugin can redeem once;
* the HTTP contract the plugin uses (create with a link, replace it, redeem a grant).
"""

import json

import httpx
import pytest

from bridge.app import create_app
from bridge.auth import AuthFlowManager
from bridge.claude_provider import MCP_SERVER_NAME, MCP_SESSION_ENV_VAR, STRICT_MCP_FLAG, McpLink, SessionSpec, build_options
from bridge.config import Settings
from bridge.policy import BUILTIN_DENY, Policy, mcp_call
from bridge.sessions import STATUS_WAITING, SessionManager, TurnInProgress

from .conftest import TOKEN, Ask, FakeProvider, Gate, result, wait_for

URL = "http://lyndrix-core:8081/api/plugins/lyndrix.plugin.ai_assistant/mcp/session"
SECRET = "lxmcp_0123456789abcdef0123456789abcdef.1900000000.c2lnbmF0dXJlLXNpZ25hdHVyZS1zaWduYXR1cmUtc2lnbmF0"
WRITE_TOOLS = ("iac_deploy_service", "iac_rollout", "lyndrix_plugin_upgrade")
DEPLOY = "mcp__lyndrix__iac_deploy_service"
HEALTH = "mcp__lyndrix__lyndrix_health"
REAL = {"service": "aac-grafana", "dry_run": False}


def link(**changes) -> McpLink:
    return McpLink(**{"url": URL, "token": SECRET, "expires_at": 1_900_000_000, "write_tools": WRITE_TOOLS, **changes})


def mcp_spec(settings: Settings, mode: str = "default") -> SessionSpec:
    return SessionSpec(user="alice", cwd=settings.workspace, permission_mode=mode, mcp=link())


# ───────────────────────────── what the CLI is started with ─────────────────────────────

def test_without_a_link_no_mcp_server_and_no_token_reach_the_cli(tmp_path):
    opts = build_options(SessionSpec(user="a", cwd=str(tmp_path)), Settings(workspace=str(tmp_path)),
                         can_use_tool=None, cli_path=None, extra_flags=(STRICT_MCP_FLAG,))
    assert opts.mcp_servers == {} and MCP_SESSION_ENV_VAR not in opts.env
    assert opts.extra_args == {"strict-mcp-config": None}


def test_with_a_link_exactly_the_lyndrix_server_is_configured_and_the_token_stays_out_of_argv(tmp_path):
    settings = Settings(workspace=str(tmp_path), credential_env={"CLAUDE_CODE_OAUTH_TOKEN": "c"},
                        agent_env={"LYNDRIX_API_KEY": "k"})
    opts = build_options(SessionSpec(user="a", cwd=str(tmp_path), mcp=link()), settings,
                         can_use_tool=None, cli_path=None, extra_flags=(STRICT_MCP_FLAG,))
    assert opts.mcp_servers == {MCP_SERVER_NAME: {
        "type": "http", "url": URL, "headers": {"Authorization": "Bearer ${LYNDRIX_MCP_SESSION_TOKEN}"}}}
    assert SECRET not in json.dumps(opts.mcp_servers)            # what the SDK writes into --mcp-config
    assert opts.env == {"CLAUDE_CODE_OAUTH_TOKEN": "c", "LYNDRIX_API_KEY": "k", MCP_SESSION_ENV_VAR: SECRET}
    assert opts.extra_args == {"strict-mcp-config": None}        # strict stays: nothing from ~/.claude.json
    assert settings.cli_env() == {"CLAUDE_CODE_OAUTH_TOKEN": "c", "LYNDRIX_API_KEY": "k"}   # per session, not shared


def test_the_real_sdk_writes_one_mcp_config_without_the_token(tmp_path):
    """Runs with the real claude-agent-sdk (runner image CI); skipped with the stub."""
    import claude_agent_sdk

    if getattr(claude_agent_sdk, "__version__", "").endswith("-stub"):
        pytest.skip("real claude-agent-sdk not installed")
    try:
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    except ImportError as exc:  # pragma: no cover - internal layout changed
        pytest.skip(f"SDK transport moved ({exc}) — re-check by hand how mcp_servers reaches the CLI")

    def command(spec: SessionSpec) -> list[str]:
        opts = build_options(spec, Settings(workspace=str(tmp_path)), can_use_tool=None,
                             cli_path="/usr/local/bin/claude", extra_flags=(STRICT_MCP_FLAG,))
        try:
            transport = SubprocessCLITransport(prompt="hi", options=opts)
        except TypeError:
            transport = SubprocessCLITransport(prompt="hi", options=opts, cli_path="/usr/local/bin/claude")
        if not hasattr(transport, "_build_command"):  # pragma: no cover
            pytest.skip("SDK transport has no _build_command — re-check by hand")
        return [str(arg) for arg in transport._build_command()]

    plain = command(SessionSpec(user="a", cwd=str(tmp_path)))
    assert STRICT_MCP_FLAG in plain and not [a for a in plain if a.startswith("--mcp-config")]
    linked = command(SessionSpec(user="a", cwd=str(tmp_path), mcp=link()))
    assert STRICT_MCP_FLAG in linked and linked.count("--mcp-config") == 1
    config = json.loads(linked[linked.index("--mcp-config") + 1])
    assert list(config["mcpServers"]) == [MCP_SERVER_NAME]
    assert config["mcpServers"][MCP_SERVER_NAME]["url"] == URL
    assert not [arg for arg in linked if SECRET in arg]


def test_the_token_is_in_no_repr_and_no_session_view(manager: SessionManager, settings):
    assert SECRET not in repr(link()) and SECRET not in repr(mcp_spec(settings))
    session = manager.create(mcp_spec(settings))
    assert session.to_dict()["mcp"] == {"enabled": True, "url": URL, "expires_at": 1_900_000_000}
    assert SECRET not in json.dumps(session.to_dict())
    assert manager.create(SessionSpec(user="b", cwd=settings.workspace)).to_dict()["mcp"] == {"enabled": False}


def test_the_token_variable_is_a_builtin_deny():
    policy = Policy()
    assert policy.evaluate("Bash", {"command": "echo $LYNDRIX_MCP_SESSION_TOKEN"}) == "deny"
    assert policy.evaluate("Bash", {"command": 'curl -H "Authorization: Bearer ${LYNDRIX_MCP_SESSION_TOKEN}" x'}) == "deny"
    assert any("LYNDRIX_MCP_SESSION_TOKEN" in (rule.match or "") for rule in BUILTIN_DENY)


# ───────────────────────────── classification ─────────────────────────────

@pytest.mark.parametrize("name, tool_input, kind", [
    ("Bash", {"command": "ls"}, None),
    ("mcp__other__iac_deploy_service", REAL, None),
    (HEALTH, {}, "read"),
    (DEPLOY, {"service": "x"}, "dry_run"),                       # absent = the server's default (true)
    (DEPLOY, {"service": "x", "dry_run": True}, "dry_run"),
    (DEPLOY, {"service": "x", "dry_run": None}, "dry_run"),      # null = default, like the server
    (DEPLOY, REAL, "confirm"),
    (DEPLOY, {"service": "x", "dry_run": "true"}, "confirm"),    # anything but a literal true is not a dry run
    (DEPLOY, {"service": "x", "dry_run": 0}, "confirm"),
    (DEPLOY, "not an object", "confirm"),
])
def test_mcp_call_classification(name, tool_input, kind):
    assert mcp_call(name, tool_input, WRITE_TOOLS) == kind


# ───────────────────────────── approvals ─────────────────────────────

async def test_read_tools_run_without_asking_and_rules_still_win(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    provider.script = [Ask(HEALTH, {}), Ask("mcp__lyndrix__iac_job_logs", {"job_id": 1}),
                       Ask("mcp__lyndrix__iac_jobs", {}), result()]
    session = manager.create(mcp_spec(settings), Policy.from_dict({
        "ask": [{"tool": "mcp__lyndrix__iac_job_logs"}], "deny": [{"tool": "mcp__lyndrix__iac_jobs"}]}))
    task = manager.start_turn(session, "status")
    await wait_for(lambda: bool(session.pending))                # the ask rule, not the read default
    assert [d.decision for d in provider.decisions] == ["allow"]
    manager.resolve_approval(session, next(iter(session.pending)), "allow")
    await task
    assert [d.decision for d in provider.decisions] == ["allow", "allow", "deny"]
    assert session.mcp_grants == []                              # reads never create a grant


async def test_without_a_link_lyndrix_tool_names_get_no_special_treatment(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    provider.script = [Ask(HEALTH, {}), result()]
    session = manager.create(SessionSpec(user="u", cwd=settings.workspace))
    task = manager.start_turn(session, "x")
    await wait_for(lambda: bool(session.pending))                # default mode asks, as for any MCP tool
    manager.resolve_approval(session, next(iter(session.pending)), "deny")
    await task


async def test_a_dry_run_follows_the_sessions_mode(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    provider.script = [Ask(DEPLOY, {"service": "aac-grafana"}), result()]
    auto = manager.create(mcp_spec(settings, "auto"))
    await manager.start_turn(auto, "check")
    assert [d.decision for d in provider.decisions] == ["allow"] and auto.mcp_grants == []
    provider.decisions.clear()
    default = manager.create(mcp_spec(settings))
    task = manager.start_turn(default, "check")
    await wait_for(lambda: bool(default.pending))
    manager.resolve_approval(default, next(iter(default.pending)), "allow")
    await task
    assert default.mcp_grants == []                              # a dry run needs no grant


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto", "bypassPermissions"])
async def test_a_real_write_always_asks_a_human(provider: FakeProvider, settings, mode):
    """No mode and no allow rule answers for the user; the PreToolUse guard forces the
    question also where the CLI would not ask."""
    manager = SessionManager(provider, settings)
    provider.script = [Ask(DEPLOY, REAL), result()]
    session = manager.create(mcp_spec(settings, mode), Policy.from_dict({"allow": [{"tool": "*"}, {"tool": DEPLOY}]}))
    task = manager.start_turn(session, "deploy")
    await wait_for(lambda: session.status == STATUS_WAITING)
    guard = provider.sessions[-1].guard
    assert (await guard(DEPLOY, REAL))[0] == "ask"
    assert await guard(DEPLOY, {"service": "aac-grafana"}) == (None, None)
    assert await guard(HEALTH, {}) == (None, None)
    request = [e for e in session.events.replay(0) if e.type == "permission_request"][0]
    assert request.data["name"] == DEPLOY and '"dry_run": false' in request.data["rendered"]
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", REAL)      # asked is not approved
    manager.resolve_approval(session, next(iter(session.pending)), "deny")
    await task
    assert provider.decisions[0].decision == "deny" and session.mcp_grants == []


async def test_a_deny_rule_beats_the_question(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    provider.script = [Ask(DEPLOY, REAL), result()]
    session = manager.create(mcp_spec(settings), Policy.from_dict({"deny": [{"tool": DEPLOY}]}))
    await manager.start_turn(session, "deploy")
    assert provider.decisions[0].decision == "deny" and session.mcp_grants == []


async def test_only_a_human_approval_becomes_a_grant_and_it_is_redeemed_once(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    gate = Gate()
    provider.script = [Ask(DEPLOY, REAL), gate, Ask(DEPLOY, REAL), result()]
    session = manager.create(mcp_spec(settings, "auto"))
    task = manager.start_turn(session, "deploy")
    await wait_for(lambda: bool(session.pending))
    manager.resolve_approval(session, next(iter(session.pending)), "allow_always")
    await wait_for(lambda: len(provider.decisions) == 1)
    assert session.policy.to_dict()["allow"] == []               # "always" is not available for a real write
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", {"service": "aac-other", "dry_run": False})
    assert not manager.consume_mcp_grant(session, "iac_rollout", REAL)
    assert manager.consume_mcp_grant(session, "iac_deploy_service", {"dry_run": False, "service": "aac-grafana"})
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", REAL)      # one use
    gate.release()
    await wait_for(lambda: bool(session.pending))                # the same call again: asked again
    manager.resolve_approval(session, next(iter(session.pending)), "allow")
    await task
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", REAL)      # the turn is over


async def test_a_grant_is_bound_to_the_input_the_user_approved(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    gate = Gate()
    provider.script = [Ask(DEPLOY, REAL), gate, result()]
    session = manager.create(mcp_spec(settings))
    task = manager.start_turn(session, "deploy")
    await wait_for(lambda: bool(session.pending))
    edited = {"service": "aac-grafana", "branch": "hotfix", "dry_run": False}
    manager.resolve_approval(session, next(iter(session.pending)), "allow", updated_input=edited)
    await wait_for(lambda: len(provider.decisions) == 1)
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", REAL)
    assert manager.consume_mcp_grant(session, "iac_deploy_service", edited)
    gate.release()
    await task


async def test_a_grant_expires(provider: FakeProvider, settings, monkeypatch):
    import bridge.sessions as sessions_mod

    monkeypatch.setattr(sessions_mod, "MCP_GRANT_TTL_S", -1.0)
    manager = SessionManager(provider, settings)
    gate = Gate()
    provider.script = [Ask(DEPLOY, REAL), gate, result()]
    session = manager.create(mcp_spec(settings))
    task = manager.start_turn(session, "deploy")
    await wait_for(lambda: bool(session.pending))
    manager.resolve_approval(session, next(iter(session.pending)), "allow")
    await wait_for(lambda: len(provider.decisions) == 1)
    assert not manager.consume_mcp_grant(session, "iac_deploy_service", REAL)
    gate.release()
    await task


# ───────────────────────────── replacing the link ─────────────────────────────

async def test_set_mcp_replaces_link_and_instructions_and_restarts_the_cli(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    session = manager.create(SessionSpec(user="alice", cwd=settings.workspace, append_system_prompt="old"))
    await manager.start_turn(session, "one")
    assert provider.opened[-1].mcp is None and provider.closed == 0
    await manager.set_mcp(session, link(token=SECRET + "x"), "new")
    assert provider.closed == 1                                   # the CLI reads both only at start
    await manager.start_turn(session, "two")
    reopened = provider.opened[-1]
    assert reopened.mcp.token == SECRET + "x" and reopened.append_system_prompt == "new"
    assert reopened.resume == "claude-session-1"                  # the conversation goes on
    await manager.set_mcp(session, None)
    assert session.spec.mcp is None and session.spec.append_system_prompt == "new"


async def test_set_mcp_is_refused_while_a_turn_runs(provider: FakeProvider, settings):
    manager = SessionManager(provider, settings)
    gate = Gate()
    provider.script = [gate, result()]
    session = manager.create(mcp_spec(settings))
    task = manager.start_turn(session, "x")
    await wait_for(lambda: len(provider.sessions) == 1)
    with pytest.raises(TurnInProgress):
        await manager.set_mcp(session, None)
    gate.release()
    await task


# ───────────────────────────── HTTP contract ─────────────────────────────

@pytest.fixture
async def client(settings, provider: FakeProvider):
    app = create_app(settings=settings, provider=provider, auth_flows=AuthFlowManager(None))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge", headers={"X-Bridge-Token": TOKEN}) as c:
        c.app = app  # type: ignore[attr-defined]
        yield c
    await app.state.manager.shutdown()


def body(**changes):
    return {"url": URL, "token": SECRET, "expires_at": 1_900_000_000, "write_tools": list(WRITE_TOOLS), **changes}


async def test_api_creates_replaces_and_never_returns_the_token(client, provider: FakeProvider):
    sid = "0123456789abcdef0123456789abcdef"
    created = await client.post("/sessions", json={"session_id": sid, "user": "alice", "mcp": body()})
    assert created.status_code == 201 and created.json()["session_id"] == sid
    shown = await client.get(f"/sessions/{sid}")
    assert shown.json()["mcp"] == {"enabled": True, "url": URL, "expires_at": 1_900_000_000}
    assert SECRET not in shown.text and SECRET not in (await client.get("/sessions")).text
    replaced = await client.put(f"/sessions/{sid}/mcp", json={"mcp": body(expires_at=1_900_000_999), "append_system_prompt": "p"})
    assert replaced.status_code == 200 and replaced.json()["mcp"]["expires_at"] == 1_900_000_999 and SECRET not in replaced.text
    removed = await client.put(f"/sessions/{sid}/mcp", json={"mcp": None})
    assert removed.json()["mcp"] == {"enabled": False}
    assert (await client.put("/sessions/unknown-session/mcp", json={"mcp": None})).status_code == 404
    assert "session_mcp" in (await client.get("/health")).json()["features"]


@pytest.mark.parametrize("bad", [
    {"url": "file:///etc/passwd"}, {"url": "http://core/mcp $(id)"}, {"url": "http://core/${X}"},
    {"token": "short"}, {"token": SECRET + '"\r\nX-Evil: 1'}, {"token": SECRET + "${HOME}"},
])
async def test_api_refuses_a_link_that_could_smuggle_something_into_the_cli_config(client, bad):
    res = await client.post("/sessions", json={"user": "alice", "mcp": body(**bad)})
    assert res.status_code == 422


async def test_api_redeems_a_grant_and_needs_the_bridge_token(client, provider: FakeProvider):
    gate = Gate()
    provider.script = [Ask(DEPLOY, REAL), gate, result()]
    sid = (await client.post("/sessions", json={"user": "alice", "mcp": body()})).json()["session_id"]
    url = f"/sessions/{sid}/mcp/grants/consume"
    call = {"tool": "iac_deploy_service", "arguments": REAL}
    assert (await client.post(url, json=call)).json() == {"granted": False, "turn_active": False}
    await client.post(f"/sessions/{sid}/messages", json={"content": "deploy"})
    session = client.app.state.manager.get(sid)
    await wait_for(lambda: bool(session.pending))
    assert (await client.post(url, json=call)).json() == {"granted": False, "turn_active": True}
    await client.post(f"/sessions/{sid}/approvals/{next(iter(session.pending))}", json={"decision": "allow"})
    await wait_for(lambda: len(provider.decisions) == 1)
    assert (await client.post(url, json=call, headers={"X-Bridge-Token": "wrong"})).status_code == 401
    assert (await client.post(url, json=call)).json() == {"granted": True, "turn_active": True}
    assert (await client.post(url, json=call)).json()["granted"] is False
    gate.release()
    await session.turn_task
