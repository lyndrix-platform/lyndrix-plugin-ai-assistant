"""The assistant's own agent on the MCP server: session tokens, ``/mcp/session``.

* the token (signature, expiry, what it names);
* the endpoint: what a token is honoured for, whose permissions apply, the
  per-call delegation key, the approval a real write needs;
* the service: when a bridge session gets a link, how it is renewed and removed;
* the delegation key against the core's real key store.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.api.security as security
from core.api import ApiIdentity, require_permission

from ai_plugin.app.api import mcp as mcp_mod
from ai_plugin.app.api import router as router_mod
from ai_plugin.app.logic import access as access_mod
from ai_plugin.app.logic import service as service_mod
from ai_plugin.app.logic.bridge import BridgeError
from ai_plugin.app.logic.mcp import session_token
from ai_plugin.app.logic.redact import REDACTED, redact
from ai_plugin.app.logic.service import AiAssistantService

P = "lyndrix.plugin.ai_assistant"
CHAT, MCP, MCP_WRITE = f"plugin:{P}:chat", f"plugin:{P}:mcp", f"plugin:{P}:mcp_write"
ORCH = "lyndrix.plugin.iac_orchestrator"
ORCH_READ, ORCH_WRITE = f"plugin:{ORCH}:api:read", f"plugin:{ORCH}:api:write"
ORCH_API = f"/api/plugins/{ORCH}"
URL = f"/api/plugins/{P}/mcp/session"
SID = "0123456789abcdef0123456789abcdef"
KEY = session_token.derive_key("bridge-secret")
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
REAL = {"service": "aac-grafana", "dry_run": False}

USERS = {
    # chat users: what each may do on the platform
    "alice": {CHAT, MCP_WRITE, "api:read", ORCH_READ, ORCH_WRITE},      # operator
    "bob": {CHAT, "api:read"},                                          # plain chat user: no `mcp`, read-only baseline
    "carol": {"api:read", ORCH_READ, MCP, MCP_WRITE},                   # lost `chat` since the session was opened
}


# ───────────────────────────── the token ─────────────────────────────

def test_token_round_trip_and_what_invalidates_it():
    token, expires_at = session_token.mint(KEY, SID, ttl_s=60, now=1000)
    assert token.startswith("lxmcp_") and expires_at == 1060
    assert session_token.verify(KEY, token, now=1059) == SID
    assert session_token.verify(KEY, token, now=1060) is None                       # expired
    assert session_token.verify(session_token.derive_key("other"), token, now=1001) is None
    head, expiry, signature = token.rsplit(".", 2)
    assert session_token.verify(KEY, f"{head}.{int(expiry) + 3600}.{signature}", now=1001) is None   # stretched
    other = "f" * 32
    assert session_token.verify(KEY, f"lxmcp_{other}.{expiry}.{signature}", now=1001) is None        # other session
    for junk in (None, "", "lyk_abc", "lxmcp_", token + "x", token.replace("lxmcp_", "")):
        assert session_token.verify(KEY, junk, now=1001) is None
    assert session_token.mint(KEY, SID, now=1000)[1] == 1000 + session_token.DEFAULT_TTL_S
    with pytest.raises(ValueError):
        session_token.mint(KEY, "has.a.dot")
    with pytest.raises(ValueError):
        session_token.derive_key("")


def test_the_signing_key_is_not_the_bridge_secret():
    assert KEY != b"bridge-secret" and len(KEY) == 32
    assert session_token.derive_key("bridge-secret") == KEY


def test_a_session_token_never_reaches_a_transcript():
    token, _ = session_token.mint(KEY, SID)
    assert redact(f"env says LYNDRIX_MCP_SESSION_TOKEN={token} ok") == f"env says LYNDRIX_MCP_SESSION_TOKEN={REDACTED} ok"


# ───────────────────────────── the endpoint ─────────────────────────────

class _Bridge:
    def __init__(self):
        self.status = "running"
        self.error: BridgeError | None = None
        self.grants: list[tuple[str, dict]] = []        # approvals on record
        self.asked: list[tuple[str, str, dict]] = []

    async def get_session(self, sid):
        if self.error:
            raise self.error
        return {"session_id": sid, "status": self.status}

    async def consume_mcp_grant(self, sid, tool, arguments):
        self.asked.append((sid, tool, arguments))
        if (tool, arguments) in self.grants:
            self.grants.remove((tool, arguments))
            return True
        return False


class _Service:
    """What the endpoint asks the plugin service."""

    def __init__(self):
        self.values = {"mcp_enabled": "true", "runner_use_lyndrix_mcp": "true", "mcp_tool_groups": "read"}
        self.rows = {SID: {"id": SID, "owner": "alice", "archived": False}}
        self.fake_bridge = _Bridge()

    def setting(self, key, default=None):
        return self.values.get(key, default)

    _truthy = staticmethod(AiAssistantService._truthy)

    def runner_mcp_enabled(self):
        return self._truthy(self.setting("mcp_enabled", False)) and self._truthy(self.setting("runner_use_lyndrix_mcp", False))

    async def mcp_session_of(self, token):
        return session_token.verify(KEY, token)

    def get_session(self, sid):
        return self.rows.get(sid)

    def bridge(self):
        return self.fake_bridge


@pytest.fixture
def svc(monkeypatch):
    fake = _Service()
    monkeypatch.setattr(mcp_mod, "ai_service", fake)
    monkeypatch.setattr(mcp_mod, "_plugin_loaded", lambda plugin_id: True)
    return fake


@pytest.fixture
def keys(monkeypatch):
    """The key store: delegation keys exist exactly between mint and drop."""
    store: dict[str, str] = {}
    log: list[tuple[str, str]] = []

    def mint(username):
        raw = f"lyk_delegated-{len(log)}"
        store[raw] = username
        log.append(("mint", username))
        return raw, len(log)

    def drop(key_id, username):
        for raw, owner in list(store.items()):
            if owner == username:
                del store[raw]
        log.append(("drop", username))

    def authenticate(request, *, allow_basic=True):
        header = request.headers.get("Authorization", "")
        owner = store.get(header[7:]) if header.lower().startswith("bearer ") else None
        if owner is None or owner not in USERS:
            return None
        return ApiIdentity(method="user_api_key", username=owner, roles=[], permissions=frozenset(USERS[owner]))

    monkeypatch.setattr(mcp_mod, "mint_delegation_key", mint)
    monkeypatch.setattr(mcp_mod, "drop_delegation_key", drop)
    monkeypatch.setattr(security, "authenticate_request", authenticate)
    store_view = type("Keys", (), {"store": store, "log": log})
    return store_view


@pytest.fixture
def platform(svc, keys):
    """The session router mounted the way the core mounts a public router (no key gate),
    plus platform routes guarded by the core's real ``require_permission``."""
    app = FastAPI()
    app.state.seen = []
    app.include_router(mcp_mod.build_mcp_session_router(), prefix=f"/api/plugins/{P}")

    @app.get("/api/health")
    async def health(identity: ApiIdentity = Depends(require_permission("api:read"))):
        app.state.seen.append(("health", identity.username, len(keys.store)))
        return {"status": "ok"}

    @app.post(f"{ORCH_API}/deploy/service/{{service}}")
    async def deploy(service: str, payload: dict, identity: ApiIdentity = Depends(require_permission(ORCH_WRITE))):
        app.state.seen.append(("deploy", identity.username, service, payload))
        return {"status": "accepted", "job_id": 7, "dry_run": payload["dry_run"]}

    return app


@pytest.fixture
def http(platform):
    return TestClient(platform)


def token_for(sid=SID, **kwargs):
    return session_token.mint(KEY, sid, **kwargs)[0]


def post(http, message, token=None, **headers):
    token = token_for() if token is None else token
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    return http.post(URL, json=message, headers={**auth, **headers})


def call(http, name, arguments=None, token=None):
    res = post(http, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": arguments or {}}}, token)
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    text = result["content"][0]["text"]
    try:
        return result["isError"], json.loads(text)
    except ValueError:
        return result["isError"], text


def tools(http, token=None):
    return {t["name"] for t in post(http, LIST, token).json()["result"]["tools"]}


@pytest.mark.parametrize("values", [
    {"mcp_enabled": "true", "runner_use_lyndrix_mcp": "false"},
    {"mcp_enabled": "false", "runner_use_lyndrix_mcp": "true"},
    {},
])
def test_the_endpoint_is_404_unless_both_switches_are_on(http, svc, values):
    svc.values = values
    assert post(http, PING).status_code == 404
    assert post(http, PING, token="").status_code == 404           # says nothing else to anonymous callers


def test_only_a_valid_session_token_gets_in(http, svc, keys):
    assert post(http, PING).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    for bad in ("", "lyk_some-api-key", "tok-operator", token_for(ttl_s=-1), token_for("f" * 32),
                session_token.mint(session_token.derive_key("forged"), SID)[0]):
        res = post(http, PING, token=bad)
        assert res.status_code == 401 and res.headers["WWW-Authenticate"] == "Bearer", bad
    assert http.post(URL, json=PING, headers={"X-API-Key": token_for()}).status_code == 401   # Bearer only
    for method in ("get", "delete"):
        assert getattr(http, method)(URL, headers={"Authorization": f"Bearer {token_for()}"}).status_code == 405
    assert keys.log == []                                          # ping needs no identity: no key was made


def test_a_token_is_dead_outside_a_running_turn_of_its_session(http, svc):
    svc.fake_bridge.status = "idle"
    assert post(http, LIST).status_code == 401
    svc.fake_bridge.status = "waiting_approval"
    assert post(http, LIST).status_code == 200
    svc.fake_bridge.status = "closed"
    assert post(http, LIST).status_code == 401
    svc.fake_bridge.status = "running"
    svc.fake_bridge.error = BridgeError(404, "unknown session")    # runner restarted: session gone
    assert post(http, LIST).status_code == 401
    svc.fake_bridge.error = BridgeError(503, "runner unreachable")
    res = post(http, LIST)
    assert res.status_code == 503 and res.headers["Retry-After"] == "10"


@pytest.mark.parametrize("row", [
    None,                                                           # purged
    {"id": SID, "owner": "alice", "archived": True},                # closed
    {"id": SID, "owner": "", "archived": False},
    {"id": SID, "owner": "ai-assistant", "archived": False},        # never the bot account
])
def test_a_token_dies_with_its_session(http, svc, row):
    svc.rows = {SID: row} if row else {}
    assert post(http, LIST).status_code == 401


def test_a_session_whose_owner_has_no_account_any_more_gets_nothing(http, svc, keys):
    svc.rows[SID]["owner"] = "mallory"                              # deleted user: the key store resolves nothing
    assert post(http, LIST).status_code == 401
    assert keys.store == {} and keys.log == [("mint", "mallory"), ("drop", "mallory")]


def test_tools_are_those_of_the_chat_user_not_of_a_service_account(http, svc, platform, keys):
    svc.values["mcp_tool_groups"] = "read,write"
    alice = tools(http)
    assert {"lyndrix_health", "iac_jobs", "iac_deploy_service"} <= alice and "lyndrix_cluster" not in alice
    svc.rows[SID]["owner"] = "bob"
    bob = tools(http)
    # `chat` is enough to read what bob may read anyway (the core lets global api:read stand for a
    # plugin's api:read); nothing that needs more
    assert {"lyndrix_health", "iac_jobs"} <= bob and not {"iac_deploy_service", "lyndrix_cluster"} & bob
    svc.rows[SID]["owner"] = "carol"
    assert post(http, LIST).status_code == 403                     # `mcp` does not replace `chat` on this door
    assert keys.store == {}


def test_a_call_runs_as_the_owner_with_a_key_that_exists_only_for_that_call(http, platform, keys):
    assert call(http, "lyndrix_health") == (False, {"status": "ok"})
    assert platform.state.seen == [("health", "alice", 1)]         # the route saw alice, through one live key
    assert keys.store == {} and keys.log == [("mint", "alice"), ("drop", "alice")]
    is_error, text = call(http, "iac_jobs")                        # the route answers 404 here: still cleaned up
    assert is_error and keys.store == {}


def test_the_key_is_dropped_when_the_handler_fails(http, svc, keys, monkeypatch):
    async def boom(self, message, caller, api):
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_mod.McpServer, "handle", boom)
    with pytest.raises(RuntimeError):
        post(http, LIST)
    assert keys.store == {} and keys.log[-1] == ("drop", "alice")


def test_a_real_write_needs_the_approval_on_record(http, svc, platform):
    svc.values["mcp_tool_groups"] = "read,write"
    # dry run: no approval needed here (the chat's normal approval flow covers it)
    assert call(http, "iac_deploy_service", {"service": "aac-grafana"})[1]["dry_run"] is True
    assert svc.fake_bridge.asked == []
    # dry_run=false with nothing on record — e.g. sent with a token read out of the CLI
    is_error, text = call(http, "iac_deploy_service", REAL)
    assert is_error and "approval in the chat" in text and "nothing was changed" in text
    assert svc.fake_bridge.asked == [(SID, "iac_deploy_service", REAL)]
    assert [seen for seen in platform.state.seen if seen[0] == "deploy" and seen[3]["dry_run"] is False] == []
    # the user approved exactly this call
    svc.fake_bridge.grants.append(("iac_deploy_service", REAL))
    is_error, body = call(http, "iac_deploy_service", REAL)
    assert not is_error and body["dry_run"] is False
    assert platform.state.seen[-1] == ("deploy", "alice", "aac-grafana", {"branch": "main", "dry_run": False})
    assert call(http, "iac_deploy_service", REAL)[0] is True       # redeemed once
    # an approval for other arguments does not carry over
    svc.fake_bridge.grants.append(("iac_deploy_service", {"service": "aac-other", "dry_run": False}))
    assert call(http, "iac_deploy_service", REAL)[0] is True


def test_an_unreachable_runner_never_counts_as_an_approval(http, svc, platform):
    svc.values["mcp_tool_groups"] = "read,write"

    async def down(sid, tool, arguments):
        raise BridgeError(503, "runner unreachable")

    svc.fake_bridge.consume_mcp_grant = down
    is_error, text = call(http, "iac_deploy_service", REAL)
    assert is_error and "could not be verified" in text and platform.state.seen == []


def test_write_tools_keep_their_explicit_grant_and_the_tool_group(http, svc, platform):
    svc.fake_bridge.grants.append(("iac_deploy_service", REAL))
    is_error, text = call(http, "iac_deploy_service", REAL)        # group "write" is off
    assert is_error and "mcp_tool_groups" in text
    svc.values["mcp_tool_groups"] = "read,write"
    USERS["dave"] = {CHAT, "api:read", ORCH_READ, ORCH_WRITE}      # may deploy over REST, has no mcp_write
    svc.rows[SID]["owner"] = "dave"
    try:
        is_error, text = call(http, "iac_deploy_service", REAL)
    finally:
        del USERS["dave"]
    assert is_error and MCP_WRITE in text and platform.state.seen == []
    assert svc.fake_bridge.grants == [("iac_deploy_service", REAL)]   # refused before the approval is spent


def test_the_audit_line_names_user_and_session(http, svc, platform, monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(mcp_mod.log, "info", lines.append)
    call(http, "lyndrix_health")
    assert lines == [f"MCP: 'alice' (chat session {SID[:8]}) called lyndrix_health [read] → ok"]
    assert not [line for line in lines if "lxmcp_" in line or "lyk_" in line]


def test_api_key_callers_of_the_public_endpoint_are_not_asked_for_an_approval():
    """``/mcp`` (API keys, external agents) is unchanged: no confirmation step there."""
    assert mcp_mod.Caller(username="x", allows=lambda p: True, groups=frozenset(), group_permissions={},
                          plugin_loaded=lambda p: True).confirm is None


# ───────────────────────────── wiring ─────────────────────────────

def test_the_session_route_is_its_own_public_router():
    session_routes = {(r.path, m) for r in mcp_mod.build_mcp_session_router().routes for m in r.methods}
    assert session_routes == {("/mcp/session", "POST"), ("/mcp/session", "GET"), ("/mcp/session", "DELETE")}
    gated = {r.path for r in router_mod.build_router().routes}
    assert "/mcp" in gated and "/mcp/session" not in gated         # the key-gated router does not carry it


def test_setup_registers_the_session_router_as_public(monkeypatch):
    import ai_plugin.entrypoint as entry

    registered: list[tuple[set, bool]] = []

    class _Ctx:
        log = type("L", (), {"info": staticmethod(lambda *a, **k: None)})()

        def register_routes(self, router, public=False):
            registered.append(({r.path for r in router.routes}, public))

        def subscribe(self, topic):
            return lambda fn: fn

        def on_lease(self, name, acquired, lost):
            pass

    monkeypatch.setattr(entry.ai_service, "bind", lambda ctx, socket_client: None)
    monkeypatch.setattr(entry, "SocketBusClient", lambda ctx: None)
    monkeypatch.setattr(entry.db_instance, "is_connected", False, raising=False)
    entry.setup(_Ctx())
    public = [paths for paths, is_public in registered if is_public]
    assert public == [{"/mcp/session"}]                            # nothing else is ever mounted without the gate
    assert [is_public for paths, is_public in registered if "/mcp" in paths] == [False]


def test_the_link_is_an_opt_in_setting():
    from ai_plugin.entrypoint import manifest

    def field(obj, name):
        return getattr(obj, name) if hasattr(obj, name) else obj[name]

    setting = {field(s, "key"): s for s in manifest.settings_schema}["runner_use_lyndrix_mcp"]
    assert field(setting, "kind") == "bool" and str(field(setting, "default")).lower() == "false"
    assert mcp_mod.PERM_CHAT == CHAT and mcp_mod.SESSION_GROUP_PERMISSIONS == {"read": CHAT, "write": MCP_WRITE}


# ───────────────────────────── the service ─────────────────────────────

class _Ctx:
    def __init__(self, settings):
        self._settings = settings
        self.secrets = {"bridge_token": "bridge-secret"}

    def get_all_settings(self):
        return dict(self._settings)

    def get_secret(self, key):
        return self.secrets.get(key)

    def set_secret(self, key, value):
        self.secrets[key] = value


class _SessionBridge:
    def __init__(self):
        self.created: list[dict] = []
        self.live: dict[str, dict] = {}
        self.mcp_calls: list[tuple] = []

    async def create_session(self, payload):
        self.created.append(payload)
        return {"session_id": payload.get("session_id") or f"s{len(self.created)}"}

    async def get_session(self, sid):
        if sid not in self.live:
            raise BridgeError(404, "unknown session")
        return self.live[sid]

    async def set_mcp(self, sid, mcp, append_system_prompt=None):
        self.mcp_calls.append((sid, mcp, append_system_prompt))
        return {}


ON = {"mcp_enabled": "true", "runner_use_lyndrix_mcp": "true", "agent_api_url": "http://core:8081/"}


def _service(settings, bridge):
    svc = AiAssistantService()
    svc.ctx = _Ctx(settings)
    svc.reload_settings()
    svc.bridge = lambda: bridge  # type: ignore[method-assign]

    async def current():
        return None

    svc.require_current_runner = current  # type: ignore[method-assign]
    return svc


@pytest.fixture(autouse=True)
def _no_registry(monkeypatch):
    monkeypatch.setattr(service_mod, "collect_plugin_index", lambda: [])


@pytest.mark.parametrize("settings, enabled", [
    ({}, False),
    ({"mcp_enabled": "true"}, False),                               # the server alone does not link the chat
    ({"runner_use_lyndrix_mcp": "true"}, False),                    # the link needs the server
    ({"mcp_enabled": "true", "runner_use_lyndrix_mcp": "true"}, True),
    ({"mcp_enabled": True, "runner_use_lyndrix_mcp": "on"}, True),
])
def test_the_link_needs_both_switches(settings, enabled):
    assert _service(settings, _SessionBridge()).runner_mcp_enabled() is enabled


def test_a_new_session_gets_a_link_with_its_own_token_only_when_switched_on():
    bridge = _SessionBridge()
    svc = _service(ON, bridge)
    created = asyncio.run(svc.create_session("alice", "x"))
    payload = bridge.created[0]
    sid = payload["session_id"]
    assert created["id"] == sid and len(sid) == 32
    link = payload["mcp"]
    assert link["url"] == f"http://core:8081/api/plugins/{P}/mcp/session"
    assert link["write_tools"] == ["iac_deploy_service", "iac_rollout", "lyndrix_plugin_upgrade"]
    assert session_token.verify(KEY, link["token"]) == sid          # signed with the key derived from the bridge secret
    assert asyncio.run(svc.mcp_session_of(link["token"])) == sid
    assert asyncio.run(svc.mcp_session_of("lyk_not-a-session-token")) is None
    assert 0 < link["expires_at"] - time.time() <= session_token.DEFAULT_TTL_S
    assert "mcp__lyndrix__" in payload["append_system_prompt"]
    # off: no link, no chosen id, not a word in the system prompt
    plain = _SessionBridge()
    asyncio.run(_service({"mcp_enabled": "true"}, plain).create_session("alice", "x"))
    assert "mcp" not in plain.created[0] and "session_id" not in plain.created[0]
    assert "mcp__lyndrix__" not in plain.created[0]["append_system_prompt"] and "MCP" not in plain.created[0]["append_system_prompt"]


def test_two_sessions_never_share_a_token():
    bridge = _SessionBridge()
    svc = _service(ON, bridge)

    async def run():
        await svc.create_session("alice", "a")
        await svc.create_session("bob", "b")

    asyncio.run(run())
    first, second = (p["mcp"]["token"] for p in bridge.created)
    assert first != second
    assert session_token.verify(KEY, first) == bridge.created[0]["session_id"] != session_token.verify(KEY, second)


def test_a_session_the_runner_lost_is_recreated_with_a_link():
    bridge = _SessionBridge()
    svc = _service(ON, bridge)
    asyncio.run(svc._ensure_bridge_session(SID, "alice"))
    assert bridge.created[0]["session_id"] == SID
    assert session_token.verify(KEY, bridge.created[0]["mcp"]["token"]) == SID


@pytest.mark.parametrize("settings, live_mcp, expected", [
    (ON, {"enabled": True, "expires_at": time.time() + 3600}, None),                 # fresh: leave the CLI alone
    (ON, {"enabled": True, "expires_at": time.time() + 60}, "renewed"),              # about to expire
    (ON, {"enabled": True, "expires_at": 0}, "renewed"),
    (ON, {"enabled": False}, "on"),                                                  # switched on since
    ({"mcp_enabled": "true"}, {"enabled": True, "expires_at": time.time() + 3600}, "off"),   # switched off since
    ({}, {"enabled": False}, None),
    (ON, None, None),                                                                # no field: nothing to align
])
def test_before_a_turn_the_live_session_follows_the_settings(settings, live_mcp, expected):
    bridge = _SessionBridge()
    bridge.live[SID] = {"session_id": SID, "last_seq": 0, **({"mcp": live_mcp} if live_mcp is not None else {})}
    svc = _service(settings, bridge)
    asyncio.run(svc._ensure_bridge_session(SID, "alice"))
    assert bridge.created == []
    if expected is None:
        assert bridge.mcp_calls == []
        return
    (sid, link, prompt), = bridge.mcp_calls
    assert sid == SID
    if expected == "off":
        assert link is None and "mcp__lyndrix__" not in prompt       # the instructions lose the section with it
    else:
        assert session_token.verify(KEY, link["token"]) == SID and "mcp__lyndrix__" in prompt


def test_a_running_turn_is_never_interrupted_to_align_the_link():
    """A mode switch mid-turn also passes here; the bridge cannot restart a CLI under a turn."""
    bridge = _SessionBridge()
    bridge.live[SID] = {"session_id": SID, "last_seq": 0, "status": "running", "mcp": {"enabled": False}}
    svc = _service(ON, bridge)
    asyncio.run(svc._ensure_bridge_session(SID, "alice"))
    assert bridge.mcp_calls == []
    bridge.live[SID]["status"] = "idle"                             # raced: the bridge says 409 → next message

    async def busy(sid, mcp, append_system_prompt=None):
        raise BridgeError(409, "TurnInProgress")

    bridge.set_mcp = busy
    asyncio.run(svc._ensure_bridge_session(SID, "alice"))


def test_the_token_is_not_logged(monkeypatch):
    lines: list[str] = []
    for level in ("info", "warning", "error", "debug"):
        monkeypatch.setattr(service_mod.log, level, lambda msg, *a, **k: lines.append(str(msg)))
    bridge = _SessionBridge()
    bridge.live[SID] = {"session_id": SID, "last_seq": 0, "mcp": {"enabled": False}}
    svc = _service(ON, bridge)

    async def run():
        await svc.create_session("alice", "x")
        await svc._ensure_bridge_session(SID, "alice")

    asyncio.run(run())
    assert lines and not [line for line in lines if "lxmcp_" in line]


# ───────────────────────── delegation keys against the core's key store ─────────────────────────

@pytest.fixture
def core_db(monkeypatch, tmp_path):
    from core.components.auth.logic.models import User, UserApiKey
    from core.components.database.logic.db_service import db_instance

    engine = create_engine(f"sqlite:///{tmp_path / 'core.db'}", connect_args={"check_same_thread": False})
    for model in (User, UserApiKey):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(db_instance, "SessionLocal", factory, raising=False)
    with factory() as s:
        s.add(User(username="alice", hashed_password="x", roles=[], groups=[], extra_permissions=[]))
        s.commit()
    return factory


def test_a_delegation_key_authenticates_as_its_user_until_it_is_dropped(core_db):
    from core.components.auth.logic.models import UserApiKey

    raw, key_id = access_mod.mint_delegation_key("alice")
    identity = mcp_mod._identity_of(raw)                            # the core's own authentication, real key store
    assert identity is not None and identity.username == "alice" and identity.method == "user_api_key"
    assert not identity.is_system and identity.key_scopes is None
    with core_db() as s:
        assert [k.label for k in s.query(UserApiKey).all()] == [access_mod.DELEGATION_KEY_LABEL]
    access_mod.drop_delegation_key(key_id, "alice")
    assert mcp_mod._identity_of(raw) is None
    with core_db() as s:
        assert s.query(UserApiKey).count() == 0                     # the row is gone, not just revoked
    access_mod.drop_delegation_key(key_id, "alice")                 # idempotent, never raises


def test_a_key_for_a_user_that_does_not_exist_opens_nothing(core_db):
    """Core ≥ 1.12 resolves nobody; core 1.11 an identity without a single permission —
    which the endpoint refuses because it lacks `chat`."""
    raw, key_id = access_mod.mint_delegation_key("ghost")
    identity = mcp_mod._identity_of(raw)
    assert identity is None or not identity.allows(CHAT)
    access_mod.drop_delegation_key(key_id, "ghost")


def test_leftover_delegation_keys_are_swept_and_other_keys_stay(core_db):
    from datetime import datetime, timedelta

    from core.components.auth.logic.api_key_service import api_key_service
    from core.components.auth.logic.models import UserApiKey

    api_key_service.create("alice", label="my own key")
    access_mod.mint_delegation_key("alice")                         # in flight right now
    _, stale_id = access_mod.mint_delegation_key("alice")
    with core_db() as s:
        s.get(UserApiKey, stale_id).created_at = datetime.utcnow() - timedelta(hours=1)
        s.commit()
    assert access_mod.purge_delegation_keys() == 1                  # only what no running call can still use
    with core_db() as s:
        assert sorted(k.label for k in s.query(UserApiKey).all()) == [access_mod.DELEGATION_KEY_LABEL, "my own key"]
    assert access_mod.purge_delegation_keys(0) == 1                 # plugin disabled: all of them
    with core_db() as s:
        assert [k.label for k in s.query(UserApiKey).all()] == ["my own key"]
