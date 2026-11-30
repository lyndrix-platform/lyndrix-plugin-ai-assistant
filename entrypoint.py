"""Lyndrix AI Assistant — Claude Code in a sandboxed container, chat in the shell.

Manifest + lifecycle wiring only (business logic lives in ``app/logic``). The
plugin is pinned to the ``runner`` role: that instance has the Docker socket
(core socket manager) and starts the long-lived ``lyndrix-ai-runner`` container
with the shared workspace mounted. One instance drives the container (lease
``ai_assistant:runner``); every runner-role instance serves the API.
"""
from __future__ import annotations

import asyncio
import time

from core.api import ModuleManifest, PluginHealthStatus, db_instance

from .app.api.mcp import build_mcp_session_router
from .app.api.router import build_router
from .app.logic.service import ai_service
from .app.logic.socket_client import SocketBusClient

PLUGIN_ID = "lyndrix.plugin.ai_assistant"

manifest = ModuleManifest(
    id=PLUGIN_ID,
    name="KI-Assistent",
    version="0.5.0",
    description="Claude Code als Assistent in Lyndrix: Chat, Werkzeug-Freigaben, Plugin-Wissen.",
    author="Lyndrix",
    icon="smart_toy",
    type="PLUGIN",
    min_core_version="1.11.0",   # panels, ai_instructions, module_registry
    auto_enable_on_install=False,       # needs a Claude login first
    repo_url="https://github.com/lyndrix-platform/lyndrix-plugin-ai-assistant",
    placement="pinned:runner",
    react_ui=True,
    i18n_namespace="ai_assistant",
    react_routes=[
        {"path": "/ai/chat", "label": "KI-Assistent", "icon": "smart_toy", "sidebar_visible": True},
        {"path": "/ai/settings", "label": "KI-Assistent – Einstellungen", "icon": "settings", "sidebar_visible": False},
    ],
    settings_ui_route="/ai/settings",
    # Core API 1.11: floating, per-user pinnable window hosting the chat.
    panels=[{
        "id": "chat", "label": "KI-Chat", "icon": "smart_toy",
        "description": "Chat mit dem KI-Assistenten als schwebendes Fenster.",
        "default_size": {"width": 440, "height": 620},
        "permission": "plugin:lyndrix.plugin.ai_assistant:chat",
    }],
    # Short purpose for the AI index (core API 1.12); the full guide is served live
    # from ai/INSTRUCTIONS.md at /ai/instructions.
    ai_instructions=(
        "The AI assistant itself: Claude Code in a sandboxed runner container, chat sessions, "
        "tool approvals and the allowed Vault spaces. Reach for it to inspect your own access "
        "(`GET /api/me/access`), the runner status and the Vault spaces the operator opened for you."
    ),
    ai_instructions_route="/ai/instructions",
    permissions={
        "subscribe": ["db:connected", "vault:ready_for_data", "system:boot_complete",
                      "plugin:settings_changed", "plugin:state_changed", "socket:response"],
        "emit": ["socket:request", "plugin:settings_changed"],
    },
    # Custom permissions are not covered by the global api:read/api:write baseline every
    # INT_USER gets on every plugin — only they gate for real. Chatting means running
    # tools in the one shared runner container (Claude credential, the agent's Lyndrix
    # key), so it is an explicit grant (`chat`), not plugin write access (AI-01).
    custom_permissions=[
        {"id": "api:admin", "label": "Assistant administration",
         "description": "Runner, workspace, Claude login, guardrails and every user's sessions."},
        {"id": "chat", "label": "Chat with the assistant",
         "description": "Start sessions, send messages and approve the assistant's tool calls. The calls run in the "
                        "shared runner container, which also holds the Claude credential — grant only to trusted users."},
        {"id": "agent_vault", "label": "Read the agent's Vault spaces",
         "description": "Values of the Vault spaces listed in the setting vault_spaces (the assistant's own account)."},
        {"id": "auto_mode", "label": "Use the Auto approval mode",
         "description": "Sessions in Auto run every tool call the deny/ask guardrails do not stop — without a human "
                        "in the loop, so prompt injection (web pages, tool output) acts unchecked."},
        {"id": "mcp", "label": "Use the MCP server",
         "description": "Connect an MCP client (an external AI agent) to the plugin's /mcp endpoint and call its read "
                        "tools. Each tool additionally needs the permission of the API route behind it."},
        {"id": "mcp_write", "label": "Use the MCP write tools",
         "description": "Call the MCP tools that change something (service deploy, rollout, plugin upgrade) — an "
                        "unattended agent then acts on the platform. Also needs the tool group 'write' in the settings "
                        "and write access to the target (IaC Orchestrator api:write, admin:write)."},
    ],
    roles=[
        {"id": "viewer", "label": "AI Assistant Viewer",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read"],
         "auto_map_groups": [], "description": "Read own chat sessions."},
        {"id": "user", "label": "AI Assistant User",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:api:write",
                         "plugin:lyndrix.plugin.ai_assistant:chat"],
         "auto_map_groups": [], "description": "Chat with the assistant and approve its tool calls."},
        {"id": "power_user", "label": "AI Assistant Power User",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:api:write",
                         "plugin:lyndrix.plugin.ai_assistant:chat", "plugin:lyndrix.plugin.ai_assistant:auto_mode"],
         "auto_map_groups": [], "description": "Like User, plus the Auto approval mode."},
        {"id": "agent", "label": "AI Assistant Agent",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:agent_vault"],
         "auto_map_groups": [], "description": "The assistant's own account: read status and the allowed Vault spaces. "
                                               "Never plugin admin — every chat user can act through it."},
        {"id": "admin", "label": "AI Assistant Administrator",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:api:write",
                         "plugin:lyndrix.plugin.ai_assistant:api:admin", "plugin:lyndrix.plugin.ai_assistant:chat",
                         "plugin:lyndrix.plugin.ai_assistant:agent_vault", "plugin:lyndrix.plugin.ai_assistant:auto_mode",
                         "plugin:lyndrix.plugin.ai_assistant:mcp"],
         "auto_map_groups": ["INT_ADMIN"], "description": "Full control: login, runner, workspace, guardrails; MCP read tools."},
        # MCP roles are meant for the account whose API key an external agent / MCP gateway uses.
        # They only open the endpoint: what a tool may read or change is decided by that account's
        # other roles (IaC Orchestrator, monitoring, admin:read, …). mcp_write is in no other role.
        {"id": "mcp_client", "label": "AI Assistant MCP Client",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:mcp"],
         "auto_map_groups": [], "description": "Use the MCP server's read tools."},
        {"id": "mcp_operator", "label": "AI Assistant MCP Operator",
         "permissions": ["plugin:lyndrix.plugin.ai_assistant:api:read", "plugin:lyndrix.plugin.ai_assistant:mcp",
                         "plugin:lyndrix.plugin.ai_assistant:mcp_write"],
         "auto_map_groups": [], "description": "Like MCP Client, plus the write tools (deploy, rollout, plugin upgrade)."},
    ],
    settings_schema=[
        {"key": "provider", "label": "Provider", "kind": "select", "options": ["claude-code"], "default": "claude-code",
         "category": "Provider", "description": "LLM backend. Claude Code runs in the sandboxed runner container; Hermes follows later."},
        {"key": "claude_auth_mode", "label": "Claude authentication", "kind": "select",
         "options": ["oauth_token", "api_key"], "default": "oauth_token", "category": "Provider",
         "description": "oauth_token = Claude subscription (log in on the settings page, or paste a token from `claude setup-token`); api_key = Anthropic API key (billed per token)."},
        {"key": "claude_oauth_token", "label": "Claude OAuth token", "kind": "secret", "category": "Provider",
         "description": "Filled automatically by the login flow on the settings page; may also be pasted from `claude setup-token`."},
        {"key": "anthropic_api_key", "label": "Anthropic API key", "kind": "secret", "category": "Provider",
         "description": "Only when authentication is api_key. Never set together with a subscription token."},
        {"key": "model", "label": "Model", "kind": "str", "category": "Provider",
         "description": "Optional model override (e.g. claude-sonnet-4-5). Empty = Claude Code default."},
        {"key": "runner_image", "label": "Runner image", "kind": "str", "default": "",
         "category": "Runner", "description": "Container image with Claude Code + bridge. Empty = the version this plugin release was tested with (ghcr.io/lyndrix-platform/lyndrix-ai-runner:<runner version>; the old default ':latest' is treated the same). Prefer a version tag or digest over :latest. Changing it recreates the runner — the new image is pulled first, and the running container stays if the pull fails."},
        {"key": "runner_memory", "label": "Runner memory limit", "kind": "str", "default": "4g", "category": "Runner",
         "description": "Memory cap of the runner container (docker update; e.g. 4g). 0 = none."},
        {"key": "runner_cpus", "label": "Runner CPU limit", "kind": "str", "default": "2", "category": "Runner",
         "description": "CPU cap of the runner container (e.g. 2 or 1.5). 0 = none."},
        {"key": "runner_pids_limit", "label": "Runner process limit", "kind": "int", "default": "1024", "category": "Runner",
         "description": "Maximum number of processes in the runner container (stops fork bombs). 0 = none."},
        {"key": "agent_lyndrix_access", "label": "Agent gets its own Lyndrix account", "kind": "bool", "default": "true",
         "category": "Runner", "description": "Creates the user `ai-assistant` (bot) with an API key and passes LYNDRIX_API_URL/KEY into the runner. Every user with the chat permission can act through this account (tool calls in the shared runner can read the key) — grant it only roles every chat user may have. It is never plugin admin."},
        {"key": "agent_api_url", "label": "Lyndrix API URL for the agent", "kind": "str", "category": "Runner",
         "description": "How the runner reaches this instance. Empty = http://<this container>:8081 on the shared Docker network."},
        {"key": "workspace_repo_url", "label": "Workspace repository", "kind": "str", "category": "Workspace",
         "description": "Optional git remote (https) for the workspace. Empty = local repository on the shared storage."},
        {"key": "workspace_branch", "label": "Workspace branch", "kind": "str", "default": "main", "category": "Workspace"},
        {"key": "workspace_git_token", "label": "Git token", "kind": "secret", "category": "Workspace",
         "description": "Token for a private workspace remote; used per git command, never stored in the repository."},
        {"key": "extra_instructions", "label": "Additional instructions", "kind": "str", "category": "Workspace",
         "description": "Operator notes appended to the generated CLAUDE.md (Markdown; use ';' for line breaks)."},
        {"key": "permission_mode", "label": "Tool approval mode", "kind": "select",
         "options": ["default", "acceptEdits", "plan", "auto", "bypassPermissions"], "default": "default", "category": "Guardrails",
         "description": "Start mode of new sessions (switchable per session in the chat): default asks for every tool; acceptEdits allows file edits in the workspace; plan never mutates; auto allows everything the deny/ask rules do not stop (needs the auto_mode permission); bypassPermissions never asks (admins only) — deny rules still apply. A default the user may not use starts the session in default."},
        {"key": "guardrails_allow", "label": "Always allow", "kind": "str", "category": "Guardrails",
         "description": "Rules 'Tool' or 'Tool: regex' separated by ';' that run without asking, e.g. 'Read; Grep; Glob; Bash: ^git (status|diff|log --oneline)$'. The regex must match from the start of the command/path — anchor the end with $ as well, or arguments ride along (git log --output=FILE writes files). A Bash command containing ; & | ` $( < > or a line break, and a path with . or .. segments, are never covered by an allow rule."},
        {"key": "guardrails_ask", "label": "Always ask", "kind": "str", "category": "Guardrails",
         "description": "Rules that always need an approval in the chat, e.g. 'Bash: ^git push'. Checked for every tool call (a PreToolUse hook), also for calls the CLI would allow on its own and in acceptEdits; the regex matches anywhere."},
        {"key": "guardrails_deny", "label": "Always deny", "kind": "str", "category": "Guardrails",
         "description": "Rules that are refused without asking, e.g. 'Bash: rm -rf; Bash: curl .*\\| *sh'. Enforced for every tool call in every mode, bypassPermissions included; the regex matches anywhere, also with collapsed whitespace. Built in on top: environment dumps, /proc/*/environ, the Claude/bridge credential variables and edits under .git/ are always refused."},
        {"key": "vault_spaces", "label": "Vault spaces for the agent", "kind": "str", "category": "Guardrails",
         "description": "Comma-separated KV spaces below the lyndrix mount the agent may read via the plugin API, e.g. 'plugins/lyndrix.plugin.docker'. Every chat user can read these values through the agent. Empty = none."},
        {"key": "max_turns", "label": "Max agent turns per message", "kind": "int", "default": "40", "category": "Guardrails"},
        {"key": "transcript_retention_days", "label": "Keep conversations (days)", "kind": "int", "default": "0",
         "category": "Guardrails", "description": "Conversations without activity for longer are deleted with their transcript (checked every 6 h on the runner host). 0 = keep forever. Token-shaped strings (Claude/Lyndrix/Git/Vault tokens, Bearer values, private keys) are never stored in a transcript."},
        {"key": "mcp_enabled", "label": "MCP server", "kind": "bool", "default": "false", "category": "MCP server",
         "description": "Serve Lyndrix as an MCP server (Streamable HTTP) at /api/plugins/lyndrix.plugin.ai_assistant/mcp for external AI agents. Off = the endpoint answers 404. Callers authenticate with a Lyndrix API key (Bearer) and need the permission mcp (role 'AI Assistant MCP Client')."},
        {"key": "mcp_tool_groups", "label": "MCP tool groups", "kind": "select", "options": ["read", "read,write"],
         "default": "read", "category": "MCP server",
         "description": "read = status, plugins, IaC jobs and logs, monitoring, Entity Registry, ITSM. read,write adds service deploy, rollout and plugin upgrade for callers with the permission mcp_write (role 'AI Assistant MCP Operator'); every write tool defaults to a dry run."},
        {"key": "runner_use_lyndrix_mcp", "label": "Assistant uses the MCP server", "kind": "bool", "default": "false",
         "category": "MCP server",
         "description": "Link the assistant's own Claude Code (the chat) to this MCP server. Needs 'MCP server' switched on. The assistant then prefers the MCP tools over REST calls, and they act with the permissions of the user who is chatting — not of the bot account. Read tools need the right 'chat'; write tools need the tool group 'write', the right mcp_write and an approval in the chat for every call that is not a dry run. Off by default: all chat users share one runner container, so with the link a chat user can reach what another user's running session may read. Applies to a session with its next message."},
        {"key": "prune_transcripts", "label": "Apply retention now", "kind": "action", "action": "/maintenance/prune",
         "method": "POST", "confirm": True, "danger": True, "category": "Guardrails"},
        {"key": "sync_workspace", "label": "Sync workspace & instructions", "kind": "action",
         "action": "/workspace/sync", "method": "POST", "category": "Workspace"},
        {"key": "restart_runner", "label": "Restart runner", "kind": "action", "action": "/runner/restart",
         "method": "POST", "confirm": True, "danger": True, "category": "Runner"},
    ],
)

plugin_state: dict = {"ready": False}


def _spawn(ctx, coro, name: str) -> None:
    create_task = getattr(ctx, "create_task", None)
    if callable(create_task):
        create_task(coro, name=name)
    else:
        asyncio.get_running_loop().create_task(coro)


def setup(ctx):
    ctx.log.info("KI-Assistent: starting setup...")
    ai_service.bind(ctx, SocketBusClient(ctx))
    ctx.register_routes(build_router())
    # The assistant's own agent reaches the MCP server with a session token, not an API
    # key: this one router is mounted without the core's key gate and authenticates the
    # token itself (404 unless mcp_enabled and runner_use_lyndrix_mcp are both on).
    ctx.register_routes(build_mcp_session_router(), public=True)

    async def _bootstrap():
        await ai_service.bootstrap()
        plugin_state["ready"] = True

    if db_instance.is_connected:
        _spawn(ctx, _bootstrap(), "ai_assistant:bootstrap")

    @ctx.subscribe("db:connected")
    async def _on_db(payload=None):
        await _bootstrap()

    @ctx.subscribe("vault:ready_for_data")
    async def _on_vault(payload=None):
        await asyncio.to_thread(ai_service.reload_settings)

    # Exactly one runner-role instance drives the container; the others serve
    # the API against the same container by name.
    on_lease = getattr(ctx, "on_lease", None)
    if callable(on_lease):
        on_lease("ai_assistant:runner", acquired=ai_service.start_runner_role, lost=ai_service.stop_runner_role)
    else:
        _spawn(ctx, ai_service.start_runner_role(), "ai_assistant:runner")

    @ctx.subscribe("plugin:settings_changed")
    async def _on_settings(payload=None):
        if (payload or {}).get("plugin_id") != manifest.id:
            return
        await asyncio.to_thread(ai_service.reload_settings)
        await ai_service.refresh_instructions()
        if ai_service.is_runner_host:
            await ai_service.ensure_runner()   # recreated only when image/credentials changed

    @ctx.subscribe("plugin:state_changed")
    async def _on_plugins_changed(payload=None):
        # Another plugin was installed/removed/reloaded: its instructions may have changed.
        if (payload or {}).get("plugin_id") == manifest.id:
            return
        await ai_service.refresh_instructions()

    ctx.log.info("KI-Assistent: setup complete.")


async def health(ctx) -> PluginHealthStatus:
    start = time.perf_counter()
    if not plugin_state.get("ready"):
        return PluginHealthStatus(status="degraded", details={"reason": "bootstrapping"})
    runner = await ai_service.runner_health()
    latency = round((time.perf_counter() - start) * 1000, 1)
    details = {
        "runner": runner.get("status"),
        "auth": ai_service.auth_mode(),
        "runner_host": ai_service.is_runner_host,
        "sessions": runner.get("sessions"),
    }
    if ai_service.auth_mode() == "none":
        return PluginHealthStatus(status="degraded", details={**details, "reason": "claude_not_logged_in"}, latency_ms=latency)
    outdated = ai_service.runner_outdated(runner)
    if outdated:
        return PluginHealthStatus(status="degraded", details={**details, "runner": "degraded", "reason": "runner_outdated",
                                                              "message": outdated}, latency_ms=latency)
    if ai_service.is_runner_host and runner.get("status") not in ("ok", "degraded"):
        return PluginHealthStatus(status="degraded", details={**details, "reason": "runner_unavailable"}, latency_ms=latency)
    return PluginHealthStatus(status="ok", details=details, latency_ms=latency)


def _being_disabled() -> bool:
    """Core 1.11 sets the registry status to ``disabled`` before it calls teardown on
    disable; reload/upgrade/uninstall unload with the status unchanged."""
    try:
        from core.api import module_registry  # type: ignore[attr-defined]

        status_of = getattr(module_registry, "status", None)
        return callable(status_of) and status_of(PLUGIN_ID) == "disabled"
    except Exception:  # noqa: BLE001 — older cores: treat as a reload (keep the runner)
        return False


async def teardown(ctx):
    plugin_state["ready"] = False
    disabling = _being_disabled()
    await ai_service.shutdown(disabling=disabling)
    ctx.log.info("KI-Assistent: teardown complete "
                 + ("(disabled: runner removed, agent keys revoked)." if disabling else "(runner container keeps running)."))
