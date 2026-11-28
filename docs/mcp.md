# MCP server

The plugin can serve Lyndrix as an [MCP](https://modelcontextprotocol.io) server, so an external AI
agent (Claude Code, Hermes, an MCP gateway, …) can inspect and operate the platform through tools
instead of hand-written REST calls.

- **Endpoint:** `POST /api/plugins/lyndrix.plugin.ai_assistant/mcp`
- **Transport:** Streamable HTTP, MCP specification 2025-06-18 (2025-03-26 is accepted as well)
- **Capabilities:** `tools` only — no resources, prompts, sampling or server-initiated messages
- **Off by default.** Nothing is served until an operator switches it on.

## Switching it on

Plugin settings (gear on the Plugins page → category *MCP server*):

| Setting | Default | Meaning |
|---|---|---|
| `mcp_enabled` | off | Serve the endpoint. Off → every request answers `404`. |
| `mcp_tool_groups` | `read` | `read` = read tools only. `read,write` additionally offers the write tools to callers who hold `mcp_write`. |

Then give the account whose API key the agent will use one of the plugin's MCP roles:

| Role | Permissions | For |
|---|---|---|
| AI Assistant MCP Client (`mcp_client`) | `api:read`, `mcp` | read tools |
| AI Assistant MCP Operator (`mcp_operator`) | `api:read`, `mcp`, `mcp_write` | read and write tools |

The plugin administrator role contains `mcp`; `mcp_write` is in no other role than `mcp_operator`.
Both are custom permissions: the `api:read` / `api:write` baseline that every `INT_USER` holds on
every plugin does **not** open the endpoint.

Recommended: a dedicated bot user with its own API key, the MCP role and exactly the roles of the
plugins it should reach (for example IaC Orchestrator viewer, monitoring viewer). A key with scopes
narrows it further — the scopes are honoured like everywhere else in the API.

## Authorization model

A request passes these checks, in this order:

1. **Authentication** by the core's plugin gate. No credential → `401`.
2. **API keys only.** `Authorization: Bearer <key>` or `X-API-Key: <key>` (a user API key or the
   system key). HTTP Basic and browser sessions are refused with `401` — a password must not be
   verified on every tool call, and a cookie-carried session would make the endpoint a CSRF / DNS
   rebinding target.
3. **Permission `plugin:lyndrix.plugin.ai_assistant:mcp`.** Missing → `403`.
4. **Setting `mcp_enabled`.** Off → `404`.
5. **Per tool**, for `tools/list` (a tool the caller cannot use is not listed) and again for
   `tools/call`:
   - the tool's group (`read` / `write`) is enabled in `mcp_tool_groups`;
   - write tools: permission `plugin:lyndrix.plugin.ai_assistant:mcp_write`;
   - the permissions of the API route behind the tool (see the table below);
   - the plugin that serves the route is installed and active.
6. **The route itself.** A tool does not reach into services or the database. It sends an ordinary
   API request to the core, in process, **with the caller's own credential**; the route
   authenticates and authorizes it as if the client had called it directly.

The consequence of 6: *the MCP server can never do more than the presented API key can already do
over REST.* The MCP permissions only decide who may use this more convenient door. The system API
key and `superadmin` bypass permission checks here as everywhere (the setting and the tool group
still apply).

Every tool call is logged (`Plugin:AI:MCP`): user, tool, group and outcome; for write tools also the
arguments (names of services, limits, plugins, versions — never secrets).

## Tools

Read tools (group `read`):

| Tool | Route | Needs |
|---|---|---|
| `lyndrix_ready` | `GET /api/ready` | — |
| `lyndrix_health` | `GET /api/health` | `api:read` |
| `lyndrix_cluster` | `GET /api/cluster` | `admin:read` |
| `lyndrix_plugins` | `GET /api/plugins` (without UI payload) | `api:read` |
| `lyndrix_plugin_operations` | `GET /api/plugins/operations[/{id}]` | `admin:read` |
| `lyndrix_ai_plugins` | `GET /api/ai/plugins` | `api:read` |
| `lyndrix_plugin_guide` | index → the plugin's `instructions_url` | `api:read` + whatever the plugin's guide route asks |
| `iac_jobs` | orchestrator `GET /jobs` | orchestrator `api:read` |
| `iac_job_logs` | orchestrator `GET /jobs/{id}/logs` | orchestrator `api:read` + `iac:logs_read` |
| `iac_service_status` | orchestrator `GET /deploy/service/{service}/status` | orchestrator `api:read` |
| `monitoring_status` | monitoring `GET /dashboard` (filtered, compact) | monitoring `api:read` |
| `monitoring_outages` | monitoring `GET /outages` | monitoring `api:read` |
| `registry_resolve` | entity registry `GET /resolve` | entity registry `api:read` |
| `registry_entities` | entity registry `GET /entities` | entity registry `api:read` |
| `registry_entity` | entity registry `GET /entities/{uuid}` | entity registry `api:read` |
| `itsm_records` | ITSM `GET /records` | ITSM `api:read` |
| `itsm_record` | ITSM `GET /records/{ref}` | ITSM `api:read` |

Write tools (group `write`, permission `mcp_write`):

| Tool | Route | Needs | `dry_run: true` means |
|---|---|---|---|
| `iac_deploy_service` | orchestrator `POST /deploy/service/{service}` | orchestrator `api:write` | **check** — the job runs with `ansible --check` |
| `iac_rollout` | orchestrator `POST /pipeline` (`pipeline_type: rollout`) | orchestrator `api:write` | **check** — every playbook in check mode |
| `lyndrix_plugin_upgrade` | `POST /api/plugins/{id}/upgrade` | `api:read`, `admin:write` | **preview** — nothing is sent |

### Dry run

Every write tool has the argument `dry_run`, and it **defaults to `true`**. Changing something
takes an explicit `"dry_run": false`. An unknown argument (a misspelt `dryrun`) is an error, never a
silent fallback. The result always states what happened:

```json
{"dry_run": true, "dry_run_kind": "check", "result": {"status": "accepted", "job_id": 4711, "…": "…"}}
```

- `check` — the orchestrator queues a real job in check mode. Nothing changes on the targets, but
  the job exists, takes the target's queue slot and shows up in `iac_jobs`; read its output with
  `iac_job_logs`.
- `preview` — the core has no dry run for plugin upgrades, so the tool only reads the plugin and
  answers with the installed, latest and target version and the request it would send.

`iac_deploy_service` with `dry_run: false` deploys immediately, like the button in the UI — also
outside the service's maintenance window. The trigger answer says whether a job was queued
(`status`, `outcome`, `job_id`, `duplicate_of`); an agent must not re-trigger to get past a refusal.

### Result size

Results are text (JSON, or Markdown for a guide) and cut at 40 000 characters with a note. Job logs
return at most 500 lines (`tail`, default 100), lines longer than 2 000 characters are cut, colour
codes removed and credential-shaped strings (API keys, tokens, `Bearer …`, private keys) replaced by
`[redacted]`. That redaction only knows token *formats* — a job that prints a plain password still
shows it, exactly as the orchestrator's own log view does for holders of `iac:logs_read`.

## Protocol notes

- One JSON-RPC message per `POST`. Requests are answered with `Content-Type: application/json`;
  notifications and client responses with `202` and no body. JSON-RPC batches are refused.
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`; notifications such as
  `notifications/initialized` are accepted. Anything else answers `-32601`.
- **Stateless:** no `Mcp-Session-Id` is issued, no state is kept between requests. `GET` (SSE stream)
  and `DELETE` (end session) answer `405`.
- A request with an unsupported `MCP-Protocol-Version` header answers `400`. `initialize` with a
  version the server does not speak is answered with the newest one it does.
- An unknown tool is a protocol error (`-32602`). Everything else that goes wrong in a call — tool
  not available to the caller, invalid arguments, the API answered 4xx/5xx — is a normal result with
  `isError: true` and a message the model can act on.

## Connecting a client

`<base>` is the URL of the load balancer / instance; `$LYNDRIX_API_KEY` the bot account's key.

```bash
curl -s "<base>/api/plugins/lyndrix.plugin.ai_assistant/mcp" \
  -H "Authorization: Bearer $LYNDRIX_API_KEY" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Claude Code:

```bash
claude mcp add --transport http lyndrix "<base>/api/plugins/lyndrix.plugin.ai_assistant/mcp" \
  --header "Authorization: Bearer $LYNDRIX_API_KEY"
```

An MCP gateway registers it as a remote server with transport `streamable-http`, that URL and the
bearer header taken from its secret store.

### Cluster

The plugin is `pinned:runner`. On instances without the `runner` role the endpoint answers
`503` with `X-Plugin-Runtime: {"phase": "remote", …}` like every other route of this plugin, so the
load balancer must send `/api/plugins/lyndrix.plugin.ai_assistant/` to the runner instance (the
route the chat already needs). Tools whose plugin is pinned to a role that the runner instance
lacks answer with that plugin's `503` as a tool error.

## Limits of this first version

- No rate limit of its own; a client can call tools as fast as the API allows.
- No per-tool allowlist in the settings — the unit of control is the tool group plus Lyndrix
  permissions.
- Not all plugins are covered (Docker manager, server manager, external services have no tools yet).
- Write tools are limited to service deploy, rollout and plugin upgrade. Infra plan/apply, adopt,
  maintenance overrides and ITSM writes are deliberately not exposed.
