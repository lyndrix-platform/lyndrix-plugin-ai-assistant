"""AI Assistant service singleton.

Owns the workspace, the runner container, the session records and the
transcript recorder. Everything blocking (git, docker, DB) is offloaded;
``setup()`` only wires and schedules.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from sqlalchemy import delete, select

from core.api import get_logger

from ..model.database import db_ready, ensure_tables, get_session, retry_write
from ..model.models import AiMessage, AiSession
from .access import (
    assistant_key_valid,
    ensure_assistant_user,
    issue_api_key,
    parse_vault_spaces,
    purge_delegation_keys,
    read_vault_space,
    revoke_assistant_keys,
)
from .bridge import BridgeClient, BridgeError
from .instructions import collect_plugin_index, render_instructions
from .mcp import session_token
from .mcp.catalog import build_catalog
from .redact import redact, redact_obj
from .runner import RunnerConfig, RunnerManager
from .workspace import WorkspaceManager

log = get_logger("Plugin:AI:Service")

PLUGIN_VERSION = "0.5.0"              # kept in sync with entrypoint.manifest.version by tests
PLUGIN_ID = "lyndrix.plugin.ai_assistant"
PROVIDERS = ("claude-code",)           # "hermes" follows once the Hermes provider exists
# "auto" = the bridge allows every call the guardrails do not deny or flag "ask";
# unlike bypassPermissions it keeps the deny/ask rules in force.
PERMISSION_MODES = ("default", "acceptEdits", "plan", "auto", "bypassPermissions")
# Modes every chat user may pick. "auto" (no human in the loop for unmatched calls)
# needs the permission auto_mode, "bypassPermissions" (no guardrails at all) plugin
# admin — the router computes the caller's set, the service enforces it (AI-02).
SAFE_MODES = ("default", "acceptEdits", "plan")
# The runner image this plugin release is tested with: runner/VERSION, which the image
# CI publishes as :<VERSION> (tests keep both equal). Pinned instead of :latest — every
# recreate used to pull whatever was pushed last, with all secrets in its env (AI-08).
RUNNER_VERSION = "0.3.0"
IMAGE_REPO = "ghcr.io/lyndrix-platform/lyndrix-ai-runner"
DEFAULT_IMAGE = f"{IMAGE_REPO}:{RUNNER_VERSION}"
# The old manifest default; a stored copy of it means "the default", not "follow latest".
LEGACY_DEFAULT_IMAGE = f"{IMAGE_REPO}:latest"
TRANSCRIPT_MAX_CHARS = 6000
PRUNE_INTERVAL_S = 6 * 3600          # retention sweep cadence on the runner host
PURGE_BATCH = 500                    # rows per DELETE (stays far below the DB statement cap)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AiAssistantService:
    def __init__(self) -> None:
        self.ctx = None
        self.storage_dir = Path("/data/storage")
        self.workspace: Optional[WorkspaceManager] = None
        self.runner: Optional[RunnerManager] = None
        self.settings: dict[str, Any] = {}
        self._tables_ready = False
        self._bootstrap_lock = asyncio.Lock()
        self._runner_lock = asyncio.Lock()       # one ensure() at a time — never two spawns
        self._watchdog: asyncio.Task | None = None
        self._login_task: asyncio.Task | None = None
        self.login_last: dict[str, Any] | None = None    # outcome of the last code submission
        self._recorders: dict[str, asyncio.Task] = {}
        self._seqs: dict[str, int] = {}          # last bridge event seq seen per session
        self._health_cache: tuple[float, dict] | None = None
        self.is_runner_host = False      # set by the lease: this instance drives the container
        self._last_prune = 0.0
        self._mcp_key: Optional[bytes] = None    # signing key of the MCP session tokens (derived, in memory only)
        self._own_api_url: Optional[str] = None  # http://<this container>:8081, resolved once

    # ------------------------------------------------------------------ wiring

    def bind(self, ctx, socket_client) -> None:
        self.ctx = ctx
        try:
            from config import settings as core_settings  # TODO(agent): expose STORAGE_DIR via core.api

            self.storage_dir = Path(getattr(core_settings, "STORAGE_DIR", "/data/storage"))
        except Exception:
            pass
        self.runner = RunnerManager(socket_client, self.storage_dir)
        # git commands that must run in the agent-writable repository run in the runner
        self.workspace = WorkspaceManager(self.storage_dir, sandbox_git=self.runner.sandbox_git)

    @property
    def is_ready(self) -> bool:
        return self._tables_ready and db_ready()

    # ------------------------------------------------------------------ settings

    def reload_settings(self) -> dict:
        """Blocking: read the schema-driven settings (Vault)."""
        getter = getattr(self.ctx, "get_all_settings", None)
        values = {}
        if callable(getter):
            try:
                values = getter() or {}
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Settings unreadable — {exc}")
        self.settings = values
        return values

    def setting(self, key: str, default: Any = None) -> Any:
        val = self.settings.get(key)
        return default if val in (None, "") else val

    def auth_env(self) -> dict[str, str]:
        """Exactly one credential for the runner (OAuth token wins when both exist)."""
        mode = str(self.setting("claude_auth_mode", "oauth_token"))
        token = self.setting("claude_oauth_token")
        key = self.setting("anthropic_api_key")
        if mode == "api_key" and key:
            return {"ANTHROPIC_API_KEY": str(key)}
        if token:
            return {"CLAUDE_CODE_OAUTH_TOKEN": str(token)}
        if key:
            return {"ANTHROPIC_API_KEY": str(key)}
        return {}

    def auth_mode(self) -> str:
        env = self.auth_env()
        return "oauth" if "CLAUDE_CODE_OAUTH_TOKEN" in env else "api_key" if env else "none"

    # ------------------------------------------------------------------ bootstrap

    async def bootstrap(self) -> None:
        """Tables, settings, workspace — on every instance that hosts the plugin."""
        async with self._bootstrap_lock:
            if db_ready() and not self._tables_ready:
                try:
                    await asyncio.to_thread(ensure_tables)
                    self._tables_ready = True
                except Exception as exc:  # noqa: BLE001
                    log.error(f"Table bootstrap failed — {exc}")
            await asyncio.to_thread(self.reload_settings)
            await self.sync_workspace()
            if self._tables_ready:
                try:    # delegation keys a crashed MCP request left behind
                    await asyncio.to_thread(purge_delegation_keys)
                except Exception as exc:  # noqa: BLE001
                    log.warning(f"Could not sweep leftover MCP delegation keys — {exc}")
        if self.is_runner_host:
            # The agent's API key only exists once the DB is up — (re)apply the env now.
            await self.ensure_runner()

    async def sync_workspace(self) -> dict:
        if self.workspace is None:
            return {"ok": False, "error": "not bound"}
        result = await asyncio.to_thread(
            self.workspace.sync,
            repo_url=self.setting("workspace_repo_url"),
            branch=str(self.setting("workspace_branch", "main")),
            token=self.setting("workspace_git_token"),
            extra_instructions=self.setting("extra_instructions"),
            lyndrix_mcp=self.runner_mcp_enabled(),
        )
        return result

    def instructions_text(self) -> str:
        """The agent's instructions, built from the core's own data (base text, plugin
        index from the registry, operator notes). Sent to the CLI as
        ``append_system_prompt``; never read back from the agent-writable workspace,
        where any session could rewrite CLAUDE.md for everybody (AI-04)."""
        return render_instructions(collect_plugin_index(), self.setting("extra_instructions"),
                                   lyndrix_mcp=self.runner_mcp_enabled())

    async def refresh_instructions(self) -> dict:
        if self.workspace is None:
            return {"ok": False}
        return await asyncio.to_thread(self.workspace.regenerate_instructions, self.setting("extra_instructions"),
                                       self.runner_mcp_enabled())

    # ------------------------------------------------------------------ the agent's own MCP link

    def runner_mcp_enabled(self) -> bool:
        """Whether the assistant's own Claude Code gets the Lyndrix MCP server: the
        server must be on at all (``mcp_enabled``) and the link opted into
        (``runner_use_lyndrix_mcp``, default off — it changes whose permissions the
        agent acts with, from the bot account to the chatting user)."""
        return self._truthy(self.setting("mcp_enabled", False)) and self._truthy(self.setting("runner_use_lyndrix_mcp", False))

    async def _mcp_signing_key(self) -> bytes:
        if self._mcp_key is None:
            self._mcp_key = session_token.derive_key(await self._bridge_token())
        return self._mcp_key

    async def mcp_session_of(self, token: Optional[str]) -> Optional[str]:
        """The chat session id a presented session token is valid for, else ``None``."""
        if not token or not token.startswith(session_token.PREFIX):
            return None
        return session_token.verify(await self._mcp_signing_key(), token)

    async def _agent_api_url(self) -> str:
        """How the runner reaches this instance (setting ``agent_api_url``, else the
        core container's name on the Docker network the runner shares)."""
        url = str(self.setting("agent_api_url") or "").strip()
        if not url:
            if self._own_api_url is None:       # one `docker inspect`, not one per session
                import socket

                name = await asyncio.to_thread(self.runner.own_container_name) if self.runner else None  # type: ignore[union-attr]
                self._own_api_url = f"http://{name or socket.gethostname()}:8081"
            url = self._own_api_url
        return url.rstrip("/")

    async def mcp_link(self, session_id: str) -> Optional[dict]:
        """The ``mcp`` part of a bridge session: URL of this plugin's session endpoint, a
        fresh token for exactly this chat session and the names of the write tools.
        ``None`` while the link is off. The token is returned to the bridge only —
        never logged, never stored."""
        if not self.runner_mcp_enabled():
            return None
        token, expires_at = session_token.mint(await self._mcp_signing_key(), session_id)
        return {
            "url": f"{await self._agent_api_url()}/api/plugins/{PLUGIN_ID}/mcp/session",
            "token": token,
            "expires_at": expires_at,
            "write_tools": sorted(tool.name for tool in build_catalog() if not tool.read_only),
        }

    async def _sync_mcp_link(self, session_id: str, live: dict) -> None:
        """Before a turn: make the live bridge session match the settings — link switched
        on or off since the session was opened, or its token about to expire. The bridge
        then restarts that session's CLI with the next turn (the conversation resumes)."""
        current = (live or {}).get("mcp")
        if not isinstance(current, dict):
            return      # the session answers without the field: nothing to align
        if (live or {}).get("status") in ("running", "waiting_approval"):
            return      # the CLI cannot be restarted under a running turn (e.g. a mode switch mid-turn)
        wanted = self.runner_mcp_enabled()
        has = bool(current.get("enabled"))
        fresh = int(current.get("expires_at") or 0) - time.time() > session_token.REFRESH_MARGIN_S
        if wanted == has and (not wanted or fresh):
            return
        try:
            await self.bridge().set_mcp(session_id, await self.mcp_link(session_id), self.instructions_text())
        except BridgeError as exc:
            if exc.status != 409:
                raise
            return      # a turn started meanwhile: the next message aligns it
        log.info(f"Session {session_id[:8]}: MCP link {'renewed' if wanted and has else 'switched on' if wanted else 'switched off'}.")

    # ------------------------------------------------------------------ runner

    async def _bridge_token(self) -> str:
        """Shared secret between plugin and bridge, kept in Vault across restarts."""
        get_secret = getattr(self.ctx, "get_secret", None)
        set_secret = getattr(self.ctx, "set_secret", None)
        token = None
        if callable(get_secret):
            try:
                token = await asyncio.to_thread(get_secret, "bridge_token")
            except Exception:  # noqa: BLE001
                token = None
        if not token:
            token = RunnerManager.new_bridge_token()
            if callable(set_secret):
                try:
                    await asyncio.to_thread(set_secret, "bridge_token", token)
                except Exception as exc:  # noqa: BLE001
                    log.warning(f"Could not persist the bridge token in Vault — {exc}")
        self._mcp_key = session_token.derive_key(str(token))    # follows the secret it is derived from
        return str(token)

    async def runner_config(self) -> RunnerConfig:
        host_storage = await self.runner.host_storage_dir()  # type: ignore[union-attr]
        auth_env = dict(self.auth_env())
        auth_env.update(await self._agent_access_env())
        return RunnerConfig(
            image=self.runner_image(),
            auth_env=auth_env,
            bridge_token=await self._bridge_token(),
            model=self.setting("model"),
            host_workspace=f"{host_storage.rstrip('/')}/ai_workspace/repo",
            network=await asyncio.to_thread(RunnerManager.own_network),
        )

    def runner_image(self) -> str:
        image = str(self.setting("runner_image", DEFAULT_IMAGE)).strip()
        return DEFAULT_IMAGE if image in ("", LEGACY_DEFAULT_IMAGE) else image

    def runner_limits(self) -> dict[str, str]:
        """Resource caps for the runner container (``docker update``): a runaway or
        injected agent must not starve the runner host, which also runs the
        orchestrator's jobs (AI-08). Empty or 0 = no cap for that resource."""
        limits: dict[str, str] = {}
        for key, flag, default in (("runner_memory", "memory", "4g"), ("runner_cpus", "cpus", "2"),
                                   ("runner_pids_limit", "pids", "1024")):
            value = str(self.setting(key, default)).strip().lower()
            if value and value not in ("0", "none", "off"):
                limits[flag] = value
        return limits

    async def _agent_access_env(self) -> dict[str, str]:
        """``LYNDRIX_API_URL`` / ``LYNDRIX_API_KEY`` for the agent's own Lyndrix
        identity (setting ``agent_lyndrix_access``, default on)."""
        if not self._truthy(self.setting("agent_lyndrix_access", True)) or not self.is_ready:
            return {}
        get_secret = getattr(self.ctx, "get_secret", None)
        set_secret = getattr(self.ctx, "set_secret", None)
        try:
            await asyncio.to_thread(ensure_assistant_user)
            key = await asyncio.to_thread(get_secret, "assistant_api_key") if callable(get_secret) else None
            if key and not await asyncio.to_thread(assistant_key_valid, key):
                log.warning("The stored assistant API key is no longer valid (revoked?) — issuing a new one.")
                key = None
            if not key:
                key = await asyncio.to_thread(issue_api_key)
                if callable(set_secret):
                    await asyncio.to_thread(set_secret, "assistant_api_key", key)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Assistant account/API key not available — {exc}")
            return {}
        return {"LYNDRIX_API_URL": await self._agent_api_url(), "LYNDRIX_API_KEY": str(key)}

    @staticmethod
    def _truthy(value: Any) -> bool:
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def guardrail_policy(self) -> dict:
        """Settings ``guardrails_allow`` / ``guardrails_ask`` / ``guardrails_deny``:
        one rule per line, ``Tool`` or ``Tool: <regex>`` (regex against the
        command / path of the tool call). Evaluated by the bridge: deny → allow → ask."""
        policy: dict[str, list] = {"allow": [], "ask": [], "deny": []}
        for key in policy:
            raw = str(self.setting(f"guardrails_{key}") or "")
            for line in raw.replace(";", "\n").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                tool, _, match = line.partition(":")
                rule = {"tool": tool.strip() or "*"}
                if match.strip():
                    rule["match"] = match.strip()
                policy[key].append(rule)
        return policy

    async def store_oauth_token(self, token: str, *, by: str) -> None:
        """Login through the UI succeeded: keep the token (Vault settings) and
        bring the runner up with it."""
        from core.components.vault.logic.kv_helper import read_secret_dict, write_secret_dict  # TODO(agent): core.api surface

        path = self.ctx._get_settings_vault_path()  # type: ignore[union-attr]
        data = await asyncio.to_thread(read_secret_dict, path) or {}
        data["claude_oauth_token"] = token
        data["claude_auth_mode"] = "oauth_token"
        await asyncio.to_thread(write_secret_dict, path, data)
        log.info(f"Claude OAuth token stored by '{by}' — restarting the runner with it.")
        await asyncio.to_thread(self.reload_settings)
        # The core announces settings it writes itself; this write bypasses it, so tell
        # every instance (bridged topic, never the value) — peers kept the old token.
        emit = getattr(self.ctx, "emit", None)
        if callable(emit):
            try:
                emit("plugin:settings_changed", {"plugin_id": PLUGIN_ID, "keys": ["claude_oauth_token", "claude_auth_mode"],
                                                 "by": by}, cluster=True)
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Could not announce the new Claude token to the other instances — {exc}")
        await self.ensure_runner(force=True)

    def start_login_finisher(self, auth_id: str, *, by: str) -> None:
        """After the code was handed to the bridge: follow the exchange in the
        background and store the token — independent of the browser request."""
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        self.login_last = {"ok": None, "auth_id": auth_id, "phase": "exchanging", "at": _utcnow().isoformat()}
        create = getattr(self.ctx, "create_task", None) or asyncio.create_task
        self._login_task = create(self._finish_login(auth_id, by), name=f"ai_assistant:login:{auth_id}")

    async def _finish_login(self, auth_id: str, by: str, timeout: float = 150.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(1.5)
                try:
                    status = await self.bridge()._call("GET", "/auth/status")
                except BridgeError as exc:
                    log.warning(f"Login finisher: bridge status unavailable — {exc.detail}")
                    continue
                if status.get("auth_id") != auth_id:
                    self.login_last = {"ok": False, "auth_id": auth_id, "phase": "failed",
                                       "error": "login flow vanished (cancelled or expired)", "at": _utcnow().isoformat()}
                    return
                if not status.get("result_available"):
                    continue
                res = await self.bridge()._call("POST", "/auth/result", json={"auth_id": auth_id})
                if res.get("ok") and res.get("token"):
                    self.login_last = {"ok": True, "auth_id": auth_id, "phase": "storing", "at": _utcnow().isoformat()}
                    await self.store_oauth_token(str(res["token"]), by=by)
                    # The runner was recreated with the token: prove it works end to end.
                    verified = None
                    try:
                        verified = await self.bridge()._call("POST", "/auth/verify", timeout=100)
                    except BridgeError as exc:
                        log.warning(f"Login finisher: verification unavailable — {exc.detail}")
                    self.login_last = {"ok": True, "auth_id": auth_id, "phase": "done", "verified": verified,
                                       "at": _utcnow().isoformat()}
                else:
                    err = str(res.get("error") or "sign-in failed")
                    log.warning(f"Login finisher: exchange failed — {err[:400]}")
                    self.login_last = {"ok": False, "auth_id": auth_id, "phase": "failed", "error": err, "at": _utcnow().isoformat()}
                return
            self.login_last = {"ok": False, "auth_id": auth_id, "phase": "failed",
                               "error": f"no outcome within {int(timeout)} s", "at": _utcnow().isoformat()}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error(f"Login finisher failed — {exc}")
            self.login_last = {"ok": False, "auth_id": auth_id, "phase": "failed", "error": str(exc)[:400], "at": _utcnow().isoformat()}

    def allowed_vault_spaces(self) -> list[str]:
        return parse_vault_spaces(self.setting("vault_spaces"))

    def read_vault_space(self, space: str) -> dict:
        return read_vault_space(space, self.allowed_vault_spaces())

    def log_access(self, who: str, what: str) -> None:
        log.info(f"ACCESS: '{who}' read {what}")

    async def ensure_runner(self, *, force: bool = False) -> dict:
        """Lease holder only: make the container match the settings. The runner
        also starts without a Claude credential — the login flow (``/auth/*``)
        runs inside it; sessions simply fail until a credential exists."""
        if self.runner is None:
            return {"status": "not_bound"}
        async with self._runner_lock:
            cfg = await self.runner_config()
            cfg.limits = self.runner_limits()
            health = await self.runner.ensure(cfg, force=force)
            self._health_cache = None
            await self._reattach_recorders()
            if self.workspace is not None and self.workspace.update_pending:
                # a remote update fetched while no runner was up: merge it in the sandbox now
                await asyncio.to_thread(self.workspace.apply_pending_update)
            if self.workspace is not None and self.workspace.credentials_scrub_pending:
                await asyncio.to_thread(self.workspace.scrub_remote_credentials)
            return health

    @staticmethod
    def _version_tuple(value: Any) -> Optional[tuple[int, ...]]:
        parts = str(value or "").strip().lstrip("v").split("-", 1)[0].split(".")
        try:
            return tuple(int(p) for p in parts) if parts and parts[0] else None
        except ValueError:
            return None

    def runner_outdated(self, health: Optional[dict]) -> Optional[str]:
        """Why the answering bridge is too old for this plugin, else ``None``.

        The plugin pins the runner it was tested with (``RUNNER_VERSION``). When that
        image cannot be pulled, the previous container keeps running — and an older
        bridge lacks the isolation this plugin relies on (bridge token outside the agent
        env, no workspace settings, PreToolUse hook). It answers ``/health`` "ok", so
        the version is the only signal (D-AI-2). A bridge that reports no parsable
        version counts as too old; one that does not answer at all is not "outdated"
        but unavailable (handled elsewhere)."""
        if not health or health.get("status") not in ("ok", "degraded"):
            return None
        have = self._version_tuple(health.get("bridge_version"))
        need = self._version_tuple(RUNNER_VERSION)
        if have is not None and need is not None and have >= need:
            return None
        return (f"runner bridge {health.get('bridge_version') or 'unknown'} is older than the required "
                f"{RUNNER_VERSION} — chat is disabled until the runner image {self.runner_image()} is running")

    async def require_current_runner(self) -> None:
        """Fail closed: no session, message or approval goes to a bridge older than
        ``RUNNER_VERSION`` (D-AI-2)."""
        reason = self.runner_outdated(await self.runner_health())
        if reason:
            raise BridgeError(503, reason)

    async def _runner_watchdog(self, interval: float = 60.0) -> None:
        """Lease holder: bring the runner back when the image appears later, the
        container died or the bridge stopped answering."""
        while self.is_runner_host:
            await asyncio.sleep(interval)
            if not self.is_runner_host or self.runner is None:
                break
            try:
                health = await self.runner.health()
                # Also when the previous ensure could not pull the image (the old container
                # answers "ok", so only last_error/the bridge version tell) — D-AI-2.
                if (health.get("status") in ("not_started", "unreachable", "error")
                        or self.runner_outdated(health)
                        or getattr(self.runner, "last_error", None)):
                    await self.ensure_runner()
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Runner watchdog: {exc}")
            await self.maybe_prune()

    async def start_runner_role(self) -> None:
        """``on_lease`` acquired: this instance drives the container."""
        self.is_runner_host = True
        if self._watchdog is None or self._watchdog.done():
            create = getattr(self.ctx, "create_task", None) or asyncio.create_task
            self._watchdog = create(self._runner_watchdog(), name="ai_assistant:runner_watchdog")
        if db_ready() and not self._tables_ready:
            await self.bootstrap()        # ends with ensure_runner()
        else:
            await self.ensure_runner()

    async def stop_runner_role(self) -> None:
        """``on_lease`` lost: stop driving (the container keeps running for the peer)."""
        self.is_runner_host = False

    async def shutdown(self, *, disabling: bool) -> None:
        """Plugin teardown. Reload/upgrade/core shutdown: stop this incarnation's loops,
        leave the runner running (sessions continue; the next incarnation re-attaches).
        Disabled: no container with the operator's Claude credential and the agent's key
        may outlive the plugin, so remove the runner of this host, revoke the agent's
        keys and forget the stored one (a re-enable issues a fresh key) — AI-10.

        TODO(agent): uninstall is indistinguishable from a reload here (core 1.11 calls
        the same teardown); it needs a core uninstall hook. Until then: disable first."""
        self.is_runner_host = False
        for task in (self._watchdog, self._login_task):
            if task is not None and not task.done():
                task.cancel()
        if not disabling:
            return
        if self.is_ready:
            # Keys first: `docker rm -f` may take up to 60 s, core 1.12 waits only its
            # teardown budget (15 s) — the revocation must not sit behind it (D-AI-5).
            try:
                await asyncio.to_thread(revoke_assistant_keys)
                await asyncio.to_thread(purge_delegation_keys, 0)
            except Exception as exc:  # noqa: BLE001 — never fail the teardown
                log.warning(f"Could not revoke the assistant's API keys — {exc}")
        if self.runner is not None:
            await self.runner.remove()
        if self.is_ready:
            # The bridge sessions went with the container: no turn of a busy row goes on.
            try:
                for sid in await asyncio.to_thread(self._busy_session_ids):
                    await self._set_status(sid, "idle")
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Could not reset busy sessions — {exc}")
        set_secret = getattr(self.ctx, "set_secret", None)
        if callable(set_secret):
            try:
                await asyncio.to_thread(set_secret, "assistant_api_key", "")
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Could not clear the stored assistant key — {exc}")
        log.info("KI-Assistent disabled: runner removed, agent keys revoked.")

    async def runner_health(self, max_age_s: float = 15.0) -> dict:
        import time

        if self._health_cache and time.monotonic() - self._health_cache[0] < max_age_s:
            return self._health_cache[1]
        health = await self.runner.health() if self.runner else {"status": "not_bound"}
        self._health_cache = (time.monotonic(), health)
        return health

    def bridge(self) -> BridgeClient:
        if self.runner is None or self.runner.client is None:
            raise BridgeError(503, "runner not started on this instance")
        return self.runner.client

    # ------------------------------------------------------------------ status

    async def status(self) -> dict:
        ws = await asyncio.to_thread(self.workspace.status) if self.workspace else {}
        runner = await self.runner_health()
        outdated = self.runner_outdated(runner)
        return {
            "provider": str(self.setting("provider", "claude-code")),
            "auth_mode": self.auth_mode(),
            "runner": {**runner, "status": "degraded"} if outdated else runner,
            "runner_host": self.is_runner_host,
            "runner_error": outdated or getattr(self.runner, "last_error", None),
            "runner_outdated": bool(outdated),
            "runner_required_version": RUNNER_VERSION,
            "workspace": ws,
            "db_ready": self.is_ready,
            "permission_mode": str(self.setting("permission_mode", "default")),
            "model": self.setting("model"),
        }

    # ------------------------------------------------------------------ sessions

    def _row_to_dict(self, row: AiSession) -> dict:
        return {
            "id": row.id, "owner": row.owner, "title": row.title, "provider": row.provider, "model": row.model,
            "permission_mode": row.permission_mode, "claude_session_id": row.claude_session_id,
            "status": row.status, "turns": row.turns, "total_cost_usd": row.total_cost_usd,
            "archived": row.archived,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "last_activity": row.last_activity.isoformat() if row.last_activity else None,
        }

    def list_sessions(self, owner: Optional[str], include_archived: bool = False) -> list[dict]:
        if not self.is_ready:
            return []
        with get_session() as s:
            q = select(AiSession).order_by(AiSession.last_activity.desc())
            if owner:
                q = q.where(AiSession.owner == owner)
            if not include_archived:
                q = q.where(AiSession.archived.is_(False))
            return [self._row_to_dict(r) for r in s.scalars(q).all()]

    def get_session(self, session_id: str) -> Optional[dict]:
        if not self.is_ready:
            return None
        with get_session() as s:
            row = s.get(AiSession, session_id)
            return self._row_to_dict(row) if row else None

    def messages(self, session_id: str, limit: int = 200) -> list[dict]:
        if not self.is_ready:
            return []
        with get_session() as s:
            rows = s.scalars(
                select(AiMessage).where(AiMessage.session_id == session_id)
                .order_by(AiMessage.id.desc()).limit(limit)
            ).all()
        return [
            {"id": r.id, "role": r.role, "kind": r.kind, "content": r.content, "meta": r.meta,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in reversed(rows)
        ]

    def _start_mode(self, requested: Optional[str], allowed_modes: Iterable[str]) -> str:
        """The mode a session starts (or restarts) in. An explicit request the caller may
        not use is refused; the operator default only applies when the caller may use it
        — a default of auto/bypassPermissions must not hand those modes to everyone."""
        allowed = set(allowed_modes)
        if requested:
            if requested not in PERMISSION_MODES:
                raise ValueError(f"permission_mode must be one of {PERMISSION_MODES}")
            if requested not in allowed:
                raise PermissionError(f"permission mode '{requested}' is not available to you")
            return requested
        default = str(self.setting("permission_mode", "default"))
        return default if default in allowed and default in PERMISSION_MODES else "default"

    def _max_turns(self) -> Optional[int]:
        """``max_turns`` setting; an unusable value means "no limit from us" instead of a 500."""
        raw = self.setting("max_turns")
        try:
            value = int(str(raw).strip()) if raw not in (None, "") else None
        except ValueError:
            log.warning(f"Setting max_turns={raw!r} is not a number — ignored.")
            return None
        return value if value and 1 <= value <= 1000 else None

    async def create_session(self, owner: str, title: Optional[str] = None,
                             permission_mode: Optional[str] = None, *,
                             allowed_modes: Iterable[str] = SAFE_MODES) -> dict:
        await self.require_current_runner()
        mode = self._start_mode(permission_mode, allowed_modes)
        payload = {
            "user": owner, "title": title or "Neue Unterhaltung", "cwd": "/workspace",
            "permission_mode": mode, "model": self.setting("model") or None,
            "policy": self.guardrail_policy(),
            "append_system_prompt": self.instructions_text(),
        }
        max_turns = self._max_turns()
        if max_turns:
            payload["max_turns"] = max_turns
        if self.runner_mcp_enabled():
            # The token names the session, so the id is ours to choose (the bridge takes it).
            payload["session_id"] = uuid.uuid4().hex
            payload["mcp"] = await self.mcp_link(payload["session_id"])
        created = await self.bridge().create_session(payload)
        sid = str(created.get("session_id") or uuid.uuid4())
        if payload.get("mcp") and sid != payload["session_id"]:
            raise BridgeError(502, "the runner did not open the session under the requested id")
        now = _utcnow()

        def _insert():
            with get_session() as s:
                s.add(AiSession(id=sid, owner=owner, title=payload["title"], provider="claude-code",
                                model=payload["model"], permission_mode=mode, status="idle",
                                created_at=now, last_activity=now))
                s.commit()

        if self.is_ready:
            await asyncio.to_thread(retry_write, _insert)
        # sync SQLAlchemy/pymysql: never on the loop (a hung DB would stall the runner
        # instance's lease renewals — the 2026-11-11 "No runner online" pattern, AI-09)
        row = await asyncio.to_thread(self.get_session, sid)
        return row or {"id": sid, "owner": owner, "title": payload["title"], "status": "idle"}

    async def send_message(self, session_id: str, owner: str, content: str, *,
                           allowed_modes: Iterable[str] = SAFE_MODES) -> dict:
        content = (content or "").strip()
        if not content:
            raise ValueError("empty message")
        await self.require_current_runner()
        now = _utcnow()

        def _record_user():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is None:
                    return                       # purged meanwhile: no orphan transcript rows
                row.status = "running"
                row.last_activity = now
                if row.turns == 0 and row.title == "Neue Unterhaltung":
                    title = redact(content)
                    row.title = title[:60] + ("…" if len(title) > 60 else "")
                s.add(AiMessage(session_id=session_id, role="user", kind="text", content=redact(content), created_at=now))
                s.commit()

        if self.is_ready:
            await asyncio.to_thread(retry_write, _record_user)
        await self._ensure_bridge_session(session_id, owner, allowed_modes)
        result = await self.bridge().send_message(session_id, content)
        self._start_recorder(session_id)
        return result or {"accepted": True}

    async def _ensure_bridge_session(self, session_id: str, owner: str,
                                     allowed_modes: Iterable[str] = SAFE_MODES) -> None:
        """The bridge keeps sessions in memory: after a runner restart (or a core
        restart) the DB row exists but the bridge has never heard of it. Recreate
        it under the same id, resuming the Claude conversation when we know it,
        and align the recorder's event cursor so old events are not re-recorded.

        A session never runs in a mode the caller may not use (AI-02): a stored or live
        auto/bypassPermissions mode — e.g. from before this check existed, or the caller
        lost the right since — is reset to ``default``."""
        allowed = set(allowed_modes)
        bridge = self.bridge()
        try:
            live = await bridge.get_session(session_id)
        except BridgeError as exc:
            if exc.status != 404:
                raise
            row = await asyncio.to_thread(self.get_session, session_id) or {}
            mode = row.get("permission_mode") or "default"
            if mode not in allowed or mode not in PERMISSION_MODES:
                await self._downgrade_mode(session_id, mode, live=False)
                mode = "default"
            payload = {
                "session_id": session_id, "user": row.get("owner") or owner, "title": row.get("title") or "Unterhaltung",
                "cwd": "/workspace", "permission_mode": mode,
                "model": self.setting("model") or None, "policy": self.guardrail_policy(),
                "resume": row.get("claude_session_id") or None,
                "append_system_prompt": self.instructions_text(),
            }
            max_turns = self._max_turns()
            if max_turns:
                payload["max_turns"] = max_turns
            link = await self.mcp_link(session_id)
            if link:
                payload["mcp"] = link
            await bridge.create_session(payload)
            self._seqs.pop(session_id, None)
            log.info(f"Recreated bridge session {session_id[:8]} (resume={'yes' if payload['resume'] else 'no'})")
            return
        live_mode = (live or {}).get("permission_mode")
        if live_mode and live_mode not in allowed:
            await self._downgrade_mode(session_id, str(live_mode), live=True)
        await self._sync_mcp_link(session_id, live or {})
        if session_id not in self._seqs:
            self._seqs[session_id] = int((live or {}).get("last_seq") or 0)

    async def _downgrade_mode(self, session_id: str, mode: str, *, live: bool) -> None:
        log.warning(f"Session {session_id[:8]}: mode '{mode}' is not available to the caller — reset to 'default'.")
        if live:
            await self.bridge().set_permission_mode(session_id, "default")

        def _tx():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is not None:
                    row.permission_mode = "default"
                    s.commit()

        if self.is_ready:
            await asyncio.to_thread(retry_write, _tx)

    async def approve(self, session_id: str, approval_id: str, decision: str,
                      updated_input: dict | None = None, message: str | None = None) -> dict:
        if decision != "deny":
            await self.require_current_runner()
        res = await self.bridge().approve(session_id, approval_id, decision, updated_input, message)
        return res or {"ok": True}

    async def set_permission_mode(self, session_id: str, owner: str, mode: str, *,
                                  allowed_modes: Iterable[str] = SAFE_MODES) -> dict:
        """Switch a session's approval mode (bridge + DB row)."""
        if mode not in PERMISSION_MODES:
            raise ValueError(f"permission_mode must be one of {PERMISSION_MODES}")
        if mode not in set(allowed_modes):
            raise PermissionError(f"permission mode '{mode}' is not available to you")
        await self._ensure_bridge_session(session_id, owner, allowed_modes)
        res = await self.bridge().set_permission_mode(session_id, mode)

        def _tx():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is not None:
                    row.permission_mode = mode
                    row.last_activity = _utcnow()
                    s.commit()

        if self.is_ready:
            await asyncio.to_thread(retry_write, _tx)
        return res or {"session_id": session_id, "permission_mode": mode}

    async def interrupt(self, session_id: str) -> dict:
        return (await self.bridge().interrupt(session_id)) or {"ok": True}

    async def close_session(self, session_id: str) -> None:
        try:
            await self.bridge().close_session(session_id)
        except BridgeError as exc:
            if exc.status != 404:
                raise

        def _archive():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is not None:
                    row.status = "closed"
                    row.archived = True
                    row.last_activity = _utcnow()
                    s.commit()

        if self.is_ready:
            await asyncio.to_thread(retry_write, _archive)

    # ------------------------------------------------------------------ retention (AI-12)

    def _delete_sessions(self, session_ids: list[str]) -> int:
        """Delete the transcript entries (in short committed batches) and then the rows of
        ``session_ids``. Blocking. Returns the number of transcript entries removed."""
        removed = 0
        for sid in session_ids:
            while True:
                def _batch() -> int:
                    with get_session() as s:
                        ids = s.scalars(select(AiMessage.id).where(AiMessage.session_id == sid).limit(PURGE_BATCH)).all()
                        if ids:
                            s.execute(delete(AiMessage).where(AiMessage.id.in_(ids)))
                            s.commit()
                        return len(ids)

                n = retry_write(_batch)
                removed += n
                if n < PURGE_BATCH:
                    break

            def _row():
                with get_session() as s:
                    s.execute(delete(AiSession).where(AiSession.id == sid))
                    s.commit()

            retry_write(_row)
        return removed

    async def purge_session(self, session_id: str) -> dict:
        """Hard delete of one conversation (owner or admin): the bridge session, every
        transcript entry and the row. ``DELETE`` without purge only archives."""
        try:
            await self.bridge().close_session(session_id)
        except BridgeError as exc:
            if exc.status not in (404, 503, 504):
                raise
        # Stop the recorder BEFORE deleting: a running turn's recorder would otherwise
        # write its next entries after the delete (found in review). Late writers are
        # also refused by _store/_finish once the row is gone.
        task = self._recorders.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=10)
        self._seqs.pop(session_id, None)
        removed = await asyncio.to_thread(self._delete_sessions, [session_id]) if self.is_ready else 0
        log.info(f"Session {session_id[:8]} purged ({removed} transcript entries).")
        return {"ok": True, "purged": session_id, "messages": removed}

    def retention_days(self) -> int:
        try:
            return max(0, int(str(self.setting("transcript_retention_days", 0)).strip() or 0))
        except ValueError:
            return 0

    def prune_transcripts(self, days: Optional[int] = None) -> dict:
        """Delete conversations inactive for more than ``days`` (setting
        ``transcript_retention_days``; 0 = keep). Running turns are kept. Blocking."""
        days = self.retention_days() if days is None else days
        if days <= 0 or not self.is_ready:
            return {"ok": True, "sessions": 0, "messages": 0, "retention_days": days}
        cutoff = _utcnow() - timedelta(days=days)
        with get_session() as s:
            ids = [str(x) for x in s.scalars(
                select(AiSession.id).where(AiSession.last_activity < cutoff,
                                           AiSession.status.notin_(("running", "waiting_approval")))
            ).all()]
        removed = self._delete_sessions(ids)
        orphans = self._delete_orphan_messages()
        if ids or orphans:
            log.info(f"Retention: removed {len(ids)} conversation(s), {removed} transcript entries older than {days} days"
                     f" and {orphans} orphaned entries.")
        return {"ok": True, "sessions": len(ids), "messages": removed + orphans, "retention_days": days}

    def _delete_orphan_messages(self) -> int:
        """Transcript entries whose session row is gone (written by a recorder that
        outlived a purge before this was fixed). Short committed batches. Blocking."""
        removed = 0
        while True:
            def _batch() -> int:
                with get_session() as s:
                    ids = s.scalars(select(AiMessage.id).where(AiMessage.session_id.not_in(select(AiSession.id)))
                                    .limit(PURGE_BATCH)).all()
                    if ids:
                        s.execute(delete(AiMessage).where(AiMessage.id.in_(ids)))
                        s.commit()
                    return len(ids)

            n = retry_write(_batch)
            removed += n
            if n < PURGE_BATCH:
                return removed

    async def maybe_prune(self) -> None:
        """Retention sweep from the runner host's watchdog, at most every few hours."""
        if self.retention_days() <= 0 or time.monotonic() - self._last_prune < PRUNE_INTERVAL_S:
            return
        self._last_prune = time.monotonic()
        try:
            await asyncio.to_thread(self.prune_transcripts)
        except Exception as exc:  # noqa: BLE001 — retried on the next sweep
            log.warning(f"Retention sweep failed — {exc}")

    # ------------------------------------------------------------------ recorder

    def _start_recorder(self, session_id: str, *, mid_turn: bool = False) -> None:
        task = self._recorders.get(session_id)
        if task and not task.done():
            return
        create = getattr(self.ctx, "create_task", None) or asyncio.create_task
        self._recorders[session_id] = create(self._record_turn(session_id, mid_turn=mid_turn),
                                             name=f"ai:record:{session_id[:8]}")

    def _busy_session_ids(self) -> list[str]:
        """Rows a recorder left "running"/"waiting_approval". Blocking."""
        with get_session() as s:
            q = select(AiSession.id).where(AiSession.status.in_(("running", "waiting_approval")),
                                           AiSession.archived.is_(False))
            return [str(sid) for sid in s.scalars(q).all()]

    async def _reattach_recorders(self) -> None:
        """A recorder dies with its plugin incarnation (reload, upgrade, core restart)
        while the turn goes on in the runner. Follow such turns again — from the bridge's
        current position, so the rest of the turn and the final answer are recorded —
        and set rows idle whose turn is over or whose bridge session is gone (AI-10)."""
        if not self.is_ready or self.runner is None or self.runner.client is None:
            return
        try:
            busy = await asyncio.to_thread(self._busy_session_ids)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Recorder re-attach skipped — {exc}")
            return
        for sid in busy:
            task = self._recorders.get(sid)
            if task is not None and not task.done():
                continue
            try:
                live = await self.bridge().get_session(sid)
            except BridgeError:
                live = None
            if (live or {}).get("status") in ("running", "waiting_approval"):
                self._seqs[sid] = int((live or {}).get("last_seq") or 0)
                self._start_recorder(sid, mid_turn=True)
                log.info(f"Recorder re-attached to the running turn of {sid[:8]}.")
            else:
                await self._set_status(sid, "idle")

    async def _abandon(self, session_id: str, text_parts: list[str]) -> None:
        """The recorder is being cancelled: keep the text streamed so far. The row keeps its
        status on purpose — the next incarnation's ``_reattach_recorders`` looks for rows
        still "running"/"waiting_approval" and either follows the turn again or frees the
        row; marking it idle here hid the turn from it (review of AI-10)."""
        try:
            text = "".join(text_parts).strip()
            if text:
                await self._store(session_id, "assistant", "text", text[:TRANSCRIPT_MAX_CHARS * 4], None)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Recorder for {session_id[:8]}: could not save the interrupted turn — {exc}")

    async def _record_turn(self, session_id: str, *, mid_turn: bool = False) -> None:
        """Follow the bridge events of one turn and persist the transcript.
        ``mid_turn``: attached to a turn that is already running (re-attach)."""
        text_parts: list[str] = []
        running = mid_turn    # a turn ends with `result`, or with `status idle` after `running`
        try:
            async for ev in self.bridge().iter_events(session_id, after=self._last_seq(session_id)):
                kind, data = ev.get("type"), ev.get("data") or {}
                self._remember_seq(session_id, int(ev.get("seq") or 0))
                if kind == "status":
                    state = data.get("state")
                    if state == "running":
                        running = True
                    elif state == "idle" and running:
                        await self._finish(session_id, text_parts, None)
                        return
                elif kind == "assistant_text":
                    if data.get("delta"):
                        text_parts.append(str(data.get("text") or ""))
                    else:
                        text_parts = [str(data.get("text") or "")]
                elif kind == "tool_use":
                    if "".join(text_parts).strip():      # keep text and tool cards in order
                        await self._store(session_id, "assistant", "text", "".join(text_parts).strip()[:TRANSCRIPT_MAX_CHARS * 4], None)
                        text_parts = []
                    await self._store(session_id, "assistant", "tool_use", None,
                                      {"name": data.get("name"), "input": data.get("input"), "tool_use_id": data.get("tool_use_id")})
                elif kind == "tool_result":
                    await self._store(session_id, "tool", "tool_result", str(data.get("output") or "")[:TRANSCRIPT_MAX_CHARS],
                                      {"name": data.get("name"), "is_error": data.get("is_error"), "tool_use_id": data.get("tool_use_id")})
                elif kind == "permission_request":
                    await self._set_status(session_id, "waiting_approval")
                elif kind == "permission_resolved":
                    await self._store(session_id, "system", "approval", None,
                                      {"approval_id": data.get("approval_id"), "decision": data.get("decision")})
                    await self._set_status(session_id, "running")
                elif kind == "error":
                    # Not the end: the bridge still sends `result` (or `status idle`) afterwards.
                    await self._store(session_id, "system", "error", str(data.get("message") or "")[:TRANSCRIPT_MAX_CHARS], None)
                elif kind == "result":
                    await self._finish(session_id, text_parts, data)
                    return
            # stream closed by the bridge (session closed / restart) — close the turn
            await self._finish(session_id, text_parts, None)
        except asyncio.CancelledError:
            # dispose() on reload/disable cancels this task; CancelledError is no Exception
            await asyncio.shield(self._abandon(session_id, text_parts))
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Recorder for {session_id[:8]} stopped: {exc}")
            await self._set_status(session_id, "idle")

    def _last_seq(self, session_id: str) -> int:
        return self._seqs.get(session_id, 0)

    def _remember_seq(self, session_id: str, seq: int) -> None:
        if seq > self._seqs.get(session_id, 0):
            self._seqs[session_id] = seq

    async def _store(self, session_id: str, role: str, kind: str, content: Optional[str], meta: Optional[dict]) -> None:
        if not self.is_ready:
            return
        now = _utcnow()
        # Token-shaped strings never reach the table (AI-12): tool output of `env`,
        # `cat .env`, a pasted key … would otherwise stay readable for every admin.
        meta_json = redact_obj(json.loads(json.dumps(meta, default=str))) if meta else None
        content = redact(content)

        def _tx():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is None:
                    return                       # purged meanwhile: no orphan transcript rows
                s.add(AiMessage(session_id=session_id, role=role, kind=kind, content=content, meta=meta_json, created_at=now))
                row.last_activity = now
                s.commit()

        await asyncio.to_thread(retry_write, _tx)

    async def _set_status(self, session_id: str, status: str) -> None:
        if not self.is_ready:
            return

        def _tx():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is not None:
                    row.status = status
                    row.last_activity = _utcnow()
                    s.commit()

        await asyncio.to_thread(retry_write, _tx)

    async def _finish(self, session_id: str, text_parts: list[str], result: Optional[dict]) -> None:
        text = "".join(text_parts).strip()
        if text:
            await self._store(session_id, "assistant", "text", text[:TRANSCRIPT_MAX_CHARS * 4], None)
        if not self.is_ready:
            return
        now = _utcnow()

        def _tx():
            with get_session() as s:
                row = s.get(AiSession, session_id)
                if row is None:
                    return                       # purged meanwhile: no orphan transcript rows
                row.status = "idle"
                row.turns = (row.turns or 0) + 1
                row.last_activity = now
                if result:
                    row.total_cost_usd = float(row.total_cost_usd or 0) + float(result.get("total_cost_usd") or 0)
                    if result.get("claude_session_id"):
                        row.claude_session_id = str(result["claude_session_id"])
                if result:
                    meta = {k: result.get(k) for k in ("subtype", "duration_ms", "total_cost_usd", "num_turns",
                                                       "is_error", "terminal_reason", "stop_reason")}
                    if result.get("result"):            # the CLI's final text (error description on is_error)
                        meta["result"] = redact(str(result["result"])[:2000])
                    s.add(AiMessage(session_id=session_id, role="system", kind="result", content=None,
                                    meta=meta, created_at=now))
                s.commit()

        await asyncio.to_thread(retry_write, _tx)


ai_service = AiAssistantService()
