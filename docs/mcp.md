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

## The assistant's own agent (`runner_use_lyndrix_mcp`)

By default the Claude Code process behind the chat knows nothing of this server: it is started with
`--strict-mcp-config` and no `--mcp-config`, and uses the REST API with the key of the bot account
`ai-assistant`. With the setting **Assistant uses the MCP server** (`runner_use_lyndrix_mcp`, category *MCP
server*, default **off**, effective only together with `mcp_enabled`) every chat session gets this server as
its one and only MCP server, named `lyndrix` (tools `mcp__lyndrix__<tool>`). The instructions the agent gets
then tell it to prefer these tools and to use REST only for routes without a tool; with the setting off they do
not mention MCP at all. A running session picks a change up with its next message.

| | External agent (`/mcp`) | The assistant's own agent (`/mcp/session`) |
|---|---|---|
| Credential | Lyndrix API key | session token `lxmcp_…` |
| Acts as | the key's account | the owner of the chat session |
| Read tools need | `mcp` + the route's permissions | `chat` + the route's permissions |
| Write tools need | group `write`, `mcp_write`, the route's permissions | the same, **plus** an approval in the chat for every call with `dry_run: false` |
| Valid | until the key is revoked | 2 h, only while a turn of that session runs |

### Identity: the chatting user, without the user's key

The agent must not get an API key of the user — it would work on the whole API, from anywhere, for as long as it
exists — and it must not reach the tools through a service or admin account. Instead:

1. When a chat session is opened (or re-opened after a runner restart) the plugin mints a **session token**:
   `lxmcp_<session id>.<expiry>.<HMAC-SHA256>`, signed with a key derived from the plugin↔bridge secret. It names
   a chat session, not a user, and is stored nowhere.
2. The bridge hands it to that session's CLI process as an environment variable; the `--mcp-config` entry refers
   to it as `${LYNDRIX_MCP_SESSION_TOKEN}`. It is in no command line, file, log, transcript or prompt.
3. `POST /api/plugins/lyndrix.plugin.ai_assistant/mcp/session` is mounted without the core's API-key gate and
   authenticates the token itself. It answers `404` unless both settings are on, and `401` unless **all** of this
   holds: signature and expiry are valid; the session exists, is not archived and belongs to a human account; and
   the runner reports a turn of exactly that session as running (`running` / `waiting_approval`). Between turns
   the token is dead. With less than 30 minutes left the plugin replaces it with the next message.
   An owner who no longer holds `chat` gets `403`.
4. For `tools/list` and `tools/call` the endpoint needs the owner's permissions. The core authorizes every route
   from the request's credential and offers no "in-process call on behalf of user X", so the plugin creates an
   API key of the owner (label `ai-assistant-mcp-delegation`) **for that single request**: it is used only inside
   the core process — to resolve the identity and for the in-process route call — and its row is deleted before
   the response is sent. Rows a crash left behind are removed at the next start (older than 5 minutes) and when
   the plugin is disabled. `core.api` should grow a delegated identity for this; then no row is written at all.

The consequence is the same as for external agents: a tool can never do more than its user can do over REST,
and the user's roles, groups and grants are evaluated by the core's own code path.

### Write tools: dry run by default, approval for the real thing

- A read tool call runs without an approval card (it is a view with the user's own permissions). An operator
  can still force a card or forbid a tool with the guardrail rules, e.g. `guardrails_ask`:
  `mcp__lyndrix__iac_job_logs`.
- A write tool as a dry run follows the session's approval mode like any other tool call.
- A write tool with `dry_run: false` **always** opens an approval card — in `auto` and `bypassPermissions` as
  well, regardless of allow rules; "allow always" counts once. Only a deny rule comes first.
- That is not left to the client: when the user approves, the runner bridge records the approval (tool and
  exact arguments, 120 seconds, one use) in its own memory, which the agent cannot read or write. Before a write
  tool changes anything for a session token, the plugin redeems that record. A `dry_run: false` call that nobody
  approved — sent over HTTP with a token read out of the CLI, or after a forged approval answer inside the
  container — is refused with a tool error and changes nothing.

### What a session token is worth inside the runner — read before switching it on

All chat sessions share one runner container and one uid (see `documentation.md`, "Agent access to Lyndrix").
The built-in deny rules keep an agent from printing the token variable or reading `/proc/*/environ`, but they are
seatbelts, not a boundary. Assume that a chat user who wants to can obtain the token of another session whose
turn is running, or steer that session through its CLI process. With such a token they can

- **read** through the read tools whatever the other session's owner may read, while that turn runs;
- start **dry runs** of the write tools as that owner (check-mode jobs take a queue slot);
- **not** make a real change: that needs the owner's approval on record in the bridge.

So with this setting on, a chat user can reach the read permissions of every other user who is chatting at the
same time. Without it, all chat users already share the bot account's permissions — the setting raises the stake
from "what the bot may read" to "what the most privileged chatting user may read". Switch it on when all holders
of `chat` may see what the others may see (a single operator, a team of admins), and leave it off otherwise
until the runner isolates users from each other (own uid and Claude home per user — open).

### Network path

The CLI connects to `<agent_api_url>/api/plugins/lyndrix.plugin.ai_assistant/mcp/session`. `agent_api_url` is the
setting the agent's REST access already uses; empty means `http://<core container>:8081` on the Docker network the
runner shares with the runner-role core instance. The plugin is `pinned:runner`, so that instance serves the route
itself — no load balancer in between. Check from the runner host:

```bash
docker exec lyndrix-ai-runner sh -c 'curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  "$LYNDRIX_API_URL/api/plugins/lyndrix.plugin.ai_assistant/mcp/session"'
# 401 = reachable and switched on, 404 = reachable but a switch is off, 000 = no route to the core
```

The connection is plain HTTP inside that Docker network, like the agent's REST calls.

### Requirements

Runner image **0.3.0** (the plugin pins it; an older bridge is refused, chat answers `503` until it runs) and a
Claude Code CLI that expands `${VAR}` in `--mcp-config` headers (verified with 2.1.332). If a CLI did not expand
it, the endpoint would answer `401` and the agent would simply have no Lyndrix tools.

## Limits of this first version

- No rate limit of its own; a client can call tools as fast as the API allows.
- The assistant's own agent: no isolation between chat users in the runner (see above), and one API-key row is
  written and deleted per tool call until the core offers a delegated identity.
- No per-tool allowlist in the settings — the unit of control is the tool group plus Lyndrix
  permissions.
- Not all plugins are covered (Docker manager, server manager, external services have no tools yet).
- Write tools are limited to service deploy, rollout and plugin upgrade. Infra plan/apply, adopt,
  maintenance overrides and ITSM writes are deliberately not exposed.
