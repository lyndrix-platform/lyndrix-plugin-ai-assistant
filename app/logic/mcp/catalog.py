"""The tools of the Lyndrix MCP server.

Each tool mirrors an existing route of the core or of a plugin — the same routes
the AI index (``GET /api/ai/plugins``) and the plugins' guides describe. Add a
tool by adding an entry to :func:`build_catalog`; anything that needs more than
one ``GET`` gets its own small :class:`Tool` subclass below.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from ..redact import redact
from .backend import LyndrixApi, ToolError, api_path
from .tools import ApiGetTool, Tool, WriteTool

PLUGINS_API = "/api/plugins"

ORCHESTRATOR = "lyndrix.plugin.iac_orchestrator"
MONITORING = "lyndrix.plugin.state_monitoring"
ENTITY_REGISTRY = "lyndrix.plugin.entity_registry"
ITSM = "lyndrix.plugin.itsm"


def plugin_perm(plugin_id: str, permission: str) -> str:
    return f"plugin:{plugin_id}:{permission}"


# Tokens that end up in a URL path or an Ansible limit: no slash, no whitespace,
# no leading dash or dot.
TOKEN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
PLUGIN_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
VERSION = r"^[A-Za-z0-9][A-Za-z0-9._+-]*$"
REFERENCE = r"^[^/\\\s][^/\\]*$"

LOG_LINE_MAX_CHARS = 2000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _string(description: str, *, pattern: str | None = None, max_length: int = 200, **extra: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"type": "string", "description": description, "minLength": 1, "maxLength": max_length}
    if pattern:
        spec["pattern"] = pattern
    return {**spec, **extra}


def _integer(description: str, *, default: int, minimum: int, maximum: int) -> dict[str, Any]:
    return {"type": "integer", "description": description, "default": default, "minimum": minimum, "maximum": maximum}


def _boolean(description: str, *, default: bool) -> dict[str, Any]:
    return {"type": "boolean", "description": description, "default": default}


# ───────────────────────────── result shaping ─────────────────────────────

_PLUGIN_FIELDS = ("id", "name", "version", "type", "status", "is_active", "placement", "latest_version",
                  "update_available", "error_message", "runtime", "description")


def _shape_plugins(data: Any, _args: dict[str, Any]) -> Any:
    """The plugin list without UI payload (settings schemas, routes, panels)."""
    plugins = [{key: p.get(key) for key in _PLUGIN_FIELDS} for p in (data or {}).get("plugins", [])]
    return {"count": len(plugins), "plugins": plugins}


def _shape_jobs(data: Any, _args: dict[str, Any]) -> Any:
    """Jobs without embedded log text — logs are read with ``iac_job_logs``."""
    jobs = data if isinstance(data, list) else (data or {}).get("jobs", [])
    return {"count": len(jobs), "jobs": [{k: v for k, v in job.items() if k not in ("logs", "log")} for job in jobs]}


def _shape_job_logs(data: Any, args: dict[str, Any]) -> Any:
    """The last ``tail`` lines, without colour codes, with credential-shaped
    strings replaced and over-long lines cut."""
    lines = [str(line) for line in (data or {}).get("lines") or []]
    tail = int(args["tail"])
    kept = lines[-tail:]
    cleaned = []
    for line in kept:
        line = redact(_ANSI.sub("", line))
        cleaned.append(line if len(line) <= LOG_LINE_MAX_CHARS else line[:LOG_LINE_MAX_CHARS] + " …[line cut]")
    return {
        "job_id": args["job_id"],
        "grep": args.get("grep"),
        "lines_returned": len(cleaned),
        "lines_omitted": len(lines) - len(kept),
        "log_size_bytes": (data or {}).get("size"),
        "log": "\n".join(cleaned),
    }


_MONITOR_FIELDS = ("monitor_id", "name", "monitor_type", "host_name", "service_name", "logical_group",
                   "latest_state", "latest_error", "latest_latency_ms", "last_checked_at", "uptime_24h", "ci_id")
_MONITOR_STATES = ("UP", "DOWN", "MAINTENANCE", "PAUSED", "UNKNOWN")


def _shape_monitors(data: Any, args: dict[str, Any]) -> Any:
    """Counters plus the monitors in the requested state (default: the ones that
    need attention), compact."""
    wanted = args["state"]
    needle = str(args.get("q") or "").lower()
    monitors = []
    for monitor in (data or {}).get("monitors", []):
        state = str(monitor.get("latest_state") or "UNKNOWN").upper()
        if wanted == "problems":
            if state in ("UP", "PAUSED"):
                continue
        elif wanted != "all" and state != wanted:
            continue
        if needle and not any(needle in str(monitor.get(key) or "").lower()
                              for key in ("name", "host_name", "service_name", "logical_group")):
            continue
        monitors.append({key: monitor.get(key) for key in _MONITOR_FIELDS})
    limit = int(args["limit"])
    return {"stats": (data or {}).get("stats"), "matching": len(monitors), "monitors": monitors[:limit]}


# ───────────────────────────── read tools with more than one GET ─────────────────────────────

class PluginOperationsTool(Tool):
    """Cluster-wide plugin operations — the list, or one operation with the
    outcome of every instance."""

    async def run(self, args: dict[str, Any], api: LyndrixApi) -> Any:
        if args.get("operation_id") is not None:
            return await api.call("GET", api_path(f"{PLUGINS_API}/operations/{{id}}", id=args["operation_id"]))
        return await api.call("GET", f"{PLUGINS_API}/operations",
                              params={"active": args["active"], "limit": args["limit"]})


class PluginGuideTool(Tool):
    """A plugin's own operating guide, fetched live from the plugin (core API
    1.12 contract): index entry → ``instructions_url`` → Markdown."""

    INDEX_PATH = "/api/ai/plugins"

    async def run(self, args: dict[str, Any], api: LyndrixApi) -> Any:
        index = await api.call("GET", self.INDEX_PATH)
        entries = {str(p.get("id")): p for p in (index or {}).get("plugins", [])}
        entry = entries.get(args["plugin_id"])
        if entry is None:
            raise ToolError(f"No plugin '{args['plugin_id']}' in the AI index. Known: {', '.join(sorted(entries)) or 'none'}")
        out = {"plugin_id": entry.get("id"), "version": entry.get("version"), "status": entry.get("status"),
               "purpose": entry.get("purpose"), "markdown": None}
        url = str(entry.get("instructions_url") or "")
        if not url:
            return {**out, "note": "This plugin publishes no operating guide — the purpose is all it says about itself."}
        # The URL comes from a plugin manifest: only follow it inside the plugin API.
        if not url.startswith(f"{PLUGINS_API}/") or ".." in url.split("/"):
            raise ToolError(f"Refusing the guide URL of '{args['plugin_id']}': not below {PLUGINS_API}/")
        guide = await api.call("GET", url)
        return {**out, "version": (guide or {}).get("version") or out["version"], "markdown": (guide or {}).get("markdown")}


# ───────────────────────────── write tools ─────────────────────────────

class DeployServiceTool(WriteTool):
    """Single-service rollout through the IaC Orchestrator."""

    dry_run_kind = "check"

    async def perform(self, args: dict[str, Any], api: LyndrixApi, *, dry_run: bool) -> Any:
        path = api_path(f"{PLUGINS_API}/{ORCHESTRATOR}/deploy/service/{{service}}", service=args["service"])
        return await api.call("POST", path, body={"branch": args["branch"], "dry_run": dry_run})


class RolloutTool(WriteTool):
    """Rollout pipeline (every service of a host, a site or the fleet)."""

    dry_run_kind = "check"

    async def perform(self, args: dict[str, Any], api: LyndrixApi, *, dry_run: bool) -> Any:
        body = {"pipeline_type": "rollout", "limit": args["limit"], "dry_run": dry_run}
        return await api.call("POST", f"{PLUGINS_API}/{ORCHESTRATOR}/pipeline", body=body)


class PluginUpgradeTool(WriteTool):
    """Cluster-wide plugin upgrade. The core has no dry run for it, so the dry
    run is a preview: installed vs. target version and the request it would send."""

    dry_run_kind = "preview"

    async def perform(self, args: dict[str, Any], api: LyndrixApi, *, dry_run: bool) -> Any:
        base = api_path(f"{PLUGINS_API}/{{plugin_id}}", plugin_id=args["plugin_id"])
        plugin: Mapping[str, Any] = (await api.call("GET", base) or {}).get("plugin") or {}
        body = {"version": args["version"]}
        plan = {
            "plugin_id": args["plugin_id"],
            "installed_version": plugin.get("version"),
            "latest_version": plugin.get("latest_version"),
            "update_available": plugin.get("update_available"),
            "target_version": args["version"],
            "status": plugin.get("status"),
            "placement": plugin.get("placement"),
            "request": {"method": "POST", "path": f"{base}/upgrade", "body": body},
        }
        if dry_run:
            return {**plan, "note": "Nothing was sent. Call again with dry_run=false to start the upgrade on every instance."}
        return {**plan, "started": await api.call("POST", f"{base}/upgrade", body=body)}


# ───────────────────────────── the catalog ─────────────────────────────

def build_catalog() -> list[Tool]:
    orch_read = plugin_perm(ORCHESTRATOR, "api:read")
    orch_write = plugin_perm(ORCHESTRATOR, "api:write")
    orch_api = f"{PLUGINS_API}/{ORCHESTRATOR}"
    mon_api = f"{PLUGINS_API}/{MONITORING}"
    reg_api = f"{PLUGINS_API}/{ENTITY_REGISTRY}"
    itsm_api = f"{PLUGINS_API}/{ITSM}"
    reg_read = plugin_perm(ENTITY_REGISTRY, "api:read")
    itsm_read = plugin_perm(ITSM, "api:read")
    page = {
        "limit": _integer("Maximum number of items.", default=50, minimum=1, maximum=200),
        "offset": _integer("Items to skip (paging).", default=0, minimum=0, maximum=1_000_000),
    }

    return [
        # ── platform ──
        ApiGetTool(
            "lyndrix_ready", "Readiness",
            "Whether this Lyndrix instance may receive traffic (boot finished, database and Vault connected, not "
            "draining) and why not. Cheap; use it before anything else when the platform seems down.",
            path="/api/ready", ok=(200, 503),
        ),
        ApiGetTool(
            "lyndrix_health", "Platform health",
            "Aggregated health of the core and every plugin (status ok / degraded / error per plugin with its "
            "details), core and API version.",
            path="/api/health", permissions=("api:read",),
        ),
        ApiGetTool(
            "lyndrix_cluster", "Cluster status",
            "Instances, their roles, the leader, leases, plugin placements and the HA preflight result.",
            path="/api/cluster", permissions=("admin:read",),
        ),
        ApiGetTool(
            "lyndrix_plugins", "Installed plugins",
            "Every loaded plugin and core module: version, status, placement, runtime phase and whether a newer "
            "release exists (latest_version, update_available).",
            path=PLUGINS_API, permissions=("api:read",), shape=_shape_plugins,
        ),
        PluginOperationsTool(
            "lyndrix_plugin_operations", "Plugin operations",
            "Install / upgrade / rollback operations across the cluster with the outcome of every instance. Pass "
            "operation_id for one operation (e.g. the one lyndrix_plugin_upgrade started).",
            permissions=("admin:read",),
            properties={
                "active": _boolean("Only operations still running.", default=False),
                "limit": _integer("Maximum number of operations.", default=20, minimum=1, maximum=50),
                "operation_id": {"type": "integer", "description": "One operation by id.", "minimum": 1,
                                 "maximum": 2_000_000_000},
            },
        ),
        ApiGetTool(
            "lyndrix_ai_plugins", "AI plugin index",
            "Which plugins describe themselves for an AI agent: id, version, status and a one-line purpose. Start "
            "here to find out what this Lyndrix can do, then read a guide with lyndrix_plugin_guide.",
            path=PluginGuideTool.INDEX_PATH, permissions=("api:read",),
        ),
        PluginGuideTool(
            "lyndrix_plugin_guide", "Plugin operating guide",
            "The full operating guide (Markdown) a plugin publishes for AI agents: concepts, API, guardrails. Read "
            "it before operating that plugin — always before using a write tool on it.",
            permissions=("api:read",),
            properties={"plugin_id": _string("Plugin id from lyndrix_ai_plugins, e.g. lyndrix.plugin.iac_orchestrator.",
                                             pattern=PLUGIN_ID)},
            required=("plugin_id",),
        ),

        # ── IaC Orchestrator ──
        ApiGetTool(
            "iac_jobs", "IaC jobs",
            "Recent and running IaC Orchestrator jobs (infra plan/apply, rollouts, single-service deploys) with "
            "status, progress and current step, newest first.",
            path=f"{orch_api}/jobs", query=("limit",), permissions=(orch_read,), plugin_id=ORCHESTRATOR,
            shape=_shape_jobs,
            properties={"limit": _integer("Maximum number of jobs.", default=20, minimum=1, maximum=100)},
        ),
        ApiGetTool(
            "iac_job_logs", "IaC job log",
            "The end of one job's log, or only the lines containing `grep` (case-insensitive substring). Colour "
            "codes are removed, credential-shaped strings replaced and long lines cut. Needs the orchestrator's "
            "log permission (iac:logs_read).",
            path=f"{orch_api}/jobs/{{job_id}}/logs", query=("tail", "grep"),
            permissions=(orch_read, plugin_perm(ORCHESTRATOR, "iac:logs_read")), plugin_id=ORCHESTRATOR,
            shape=_shape_job_logs,
            properties={
                "job_id": {"type": "integer", "description": "Job id from iac_jobs.", "minimum": 1,
                           "maximum": 2_000_000_000},
                "tail": _integer("Number of lines from the end.", default=100, minimum=1, maximum=500),
                "grep": _string("Only lines containing this text, e.g. 'fatal' or 'FAILED'.", max_length=200),
            },
            required=("job_id",),
        ),
        ApiGetTool(
            "iac_service_status", "IaC service deployment status",
            "Status of the latest single-service deployment of one service: status, job id, progress, current step.",
            path=f"{orch_api}/deploy/service/{{service}}/status", permissions=(orch_read,), plugin_id=ORCHESTRATOR,
            properties={"service": _string("Service name, e.g. aac-grafana.", pattern=TOKEN)},
            required=("service",),
        ),

        # ── Monitoring ──
        ApiGetTool(
            "monitoring_status", "Monitoring status",
            "Monitor counters (up / down / maintenance / paused, uptime) and the monitors in a given state. The "
            "default state 'problems' lists everything that is not UP or PAUSED.",
            path=f"{mon_api}/dashboard", permissions=(plugin_perm(MONITORING, "api:read"),), plugin_id=MONITORING,
            shape=_shape_monitors,
            properties={
                "state": {"type": "string", "description": "Which monitors to list.", "default": "problems",
                          "enum": ["problems", "all", *_MONITOR_STATES]},
                "q": _string("Only monitors whose name, host, service or group contains this text.", max_length=100),
                "limit": _integer("Maximum number of monitors.", default=100, minimum=1, maximum=500),
            },
        ),
        ApiGetTool(
            "monitoring_outages", "Monitoring outages",
            "Open and reported outages (the monitoring side of an incident): monitor, since when, effective "
            "duration without maintenance time and the incident rule that applies.",
            path=f"{mon_api}/outages", permissions=(plugin_perm(MONITORING, "api:read"),), plugin_id=MONITORING,
        ),

        # ── Entity Registry ──
        ApiGetTool(
            "registry_resolve", "Resolve a configuration item",
            "Turn a human reference into one configuration item (CI): a UUID, 'scheme:value' (e.g. "
            "'iac.host:docker-hydra', 'fqdn:…'), an identifier value or a display name. An ambiguous reference "
            "answers entity=null plus candidates — never guess a CI id.",
            path=f"{reg_api}/resolve", query=("ref", "type"), permissions=(reg_read,), plugin_id=ENTITY_REGISTRY,
            properties={"ref": _string("The reference to resolve.", max_length=255),
                        "type": _string("Restrict to one entity type, e.g. host, hypervisor, service.", pattern=TOKEN)},
            required=("ref",),
        ),
        ApiGetTool(
            "registry_entities", "List configuration items",
            "Search the Entity Registry: hosts, hypervisors, services and other CIs with their identifiers.",
            path=f"{reg_api}/entities", query=("type", "q", "status", "in_maintenance", "limit", "offset"),
            permissions=(reg_read,), plugin_id=ENTITY_REGISTRY,
            properties={
                "type": _string("Entity type, e.g. host, hypervisor, service.", pattern=TOKEN),
                "q": _string("Free-text search.", max_length=200),
                "status": _string("Lifecycle status.", pattern=TOKEN, default="active"),
                "in_maintenance": {"type": "boolean", "description": "Only CIs in maintenance right now."},
                **page,
            },
        ),
        ApiGetTool(
            "registry_entity", "One configuration item",
            "One CI by its UUID: attributes, identifiers, relations and maintenance state.",
            path=f"{reg_api}/entities/{{uuid}}", permissions=(reg_read,), plugin_id=ENTITY_REGISTRY,
            properties={"uuid": _string("CI id (UUID) from registry_resolve or registry_entities.", pattern=TOKEN)},
            required=("uuid",),
        ),

        # ── ITSM ──
        ApiGetTool(
            "itsm_records", "List ITSM records",
            "Incidents, changes, problems, requests and tasks. Closed records are left out unless include_closed.",
            path=f"{itsm_api}/records",
            query=("type", "state", "priority", "assignee", "group", "tag", "ci", "q", "include_closed", "limit", "offset"),
            permissions=(itsm_read,), plugin_id=ITSM,
            properties={
                "type": _string("Record type: incident, change, problem, request or task.", pattern=TOKEN),
                "state": _string("Workflow state, e.g. new, in_progress.", pattern=TOKEN),
                "priority": _string("Priority, e.g. p1.", pattern=TOKEN),
                "assignee": _string("Assigned user.", max_length=150),
                "group": _string("Assignment group.", max_length=150),
                "tag": _string("Tag.", max_length=100),
                "ci": _string("Only records linked to this CI (UUID from registry_resolve).", max_length=255),
                "q": _string("Free-text search.", max_length=200),
                "include_closed": _boolean("Also closed records.", default=False),
                **page,
            },
        ),
        ApiGetTool(
            "itsm_record", "One ITSM record",
            "One record by number (e.g. INC0000042) or id, with journal, CI links and related records.",
            path=f"{itsm_api}/records/{{ref}}", permissions=(itsm_read,), plugin_id=ITSM,
            properties={"ref": _string("Record number or id.", pattern=REFERENCE, max_length=100)},
            required=("ref",),
        ),

        # ── write (tool group "write", permission mcp_write) ──
        DeployServiceTool(
            "iac_deploy_service", "Deploy one service",
            "Roll out one service to its host(s) with the IaC Orchestrator (Ansible). dry_run=true (default) "
            "queues the job in check mode: nothing changes on the host, but it is a real job (see job_id, read "
            "it with iac_jobs / iac_job_logs). dry_run=false deploys at once, also outside the service's "
            "maintenance window, and recreates its containers — get the operator's OK first. The answer says "
            "whether a job was queued (status, outcome, job_id); never re-trigger to get past a refusal.",
            permissions=(orch_write,), plugin_id=ORCHESTRATOR,
            properties={"service": _string("Service name, e.g. aac-grafana.", pattern=TOKEN),
                        "branch": _string("Branch of the service repository.", pattern=TOKEN, default="main")},
            required=("service",),
        ),
        RolloutTool(
            "iac_rollout", "Roll out a host, site or the fleet",
            "Start the orchestrator's rollout pipeline for 'all', one site or one host. dry_run=true (default) "
            "runs every playbook in check mode (a real job, nothing is changed). dry_run=false changes every "
            "service in scope — get the operator's OK first and prefer the smallest limit.",
            permissions=(orch_write,), plugin_id=ORCHESTRATOR,
            properties={"limit": _string("'all', a site name or a host name.", pattern=TOKEN)},
            required=("limit",),
        ),
        PluginUpgradeTool(
            "lyndrix_plugin_upgrade", "Upgrade a plugin",
            "Upgrade one plugin on every instance of the cluster. dry_run=true (default) only shows the "
            "installed, latest and target version and the request that would be sent. dry_run=false starts the "
            "operation; follow it with lyndrix_plugin_operations. Upgrading reloads the plugin: never upgrade "
            "the IaC Orchestrator while one of its jobs is running, and expect this MCP endpoint to drop for a "
            "moment when the AI assistant plugin itself is upgraded.",
            permissions=("api:read", "admin:write"),
            properties={"plugin_id": _string("Plugin id from lyndrix_plugins.", pattern=PLUGIN_ID),
                        "version": _string("Release tag, or 'latest'.", pattern=VERSION, max_length=64, default="latest")},
            required=("plugin_id",),
        ),
    ]
