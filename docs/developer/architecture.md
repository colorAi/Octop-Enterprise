# Architecture

> For enterprise deployment, use the [operator guide](../../docker/enterprise/README_EN.md). [Role-based execution](multi-process.md) is required for group experts. Single-process descriptions below apply to base mode and the compatibility monolith.

Octop Enterprise has a Python control plane with a React dashboard, a Go communication service and an employee desktop runtime. The Python wheel includes the CLI, API and built dashboard. Personal expert turns execute on the employee’s computer. Group mentions are handled by dedicated server workers.

> Looking for the contributor-facing navigation guide (module boundaries,
> change workflow, hard bans)? See [AGENTS.md](../../AGENTS.md) at the repo
> root. This document is the **human-readable** overview; AGENTS.md is
> the **agent-facing** handbook.

## 1. Layering

```
┌──────────────────────────────────────────────────────────────────┐
│  Surface          │  Dashboard (React)   CLI (click)   HTTP API │
├──────────────────────────────────────────────────────────────────┤
│  API layer        │  FastAPI routers       WS / SSE / JSON        │
├──────────────────────────────────────────────────────────────────┤
│  Domain layer     │  AgentManager   Gateway   GlobalProcessor     │
│                   │  CronManager    UserManager   SharedServices │
├──────────────────────────────────────────────────────────────────┤
│  Reusable libs    │  octop-harness   octop-gateway            │
├──────────────────────────────────────────────────────────────────┤
│  Storage          │  PostgreSQL control plane and expert workspaces│
└──────────────────────────────────────────────────────────────────┘
```

The whole stack is one process. There is no separate worker, no
external queue, no required external services beyond whatever LLM
provider the user configures.

## 2. Process model

`OctopServer.start()` wires the runtime tree in dependency order. The
composition root lives in `src/octop/infra/server.py`; FastAPI/uvicorn
is attached from `src/octop/launch.py` (the only module that may import
both `infra/server` and `api/app`).

```
OctopServer.start()
 ├─ PathLayout.from_env()            (root + DB + secrets dirs)
 ├─ load_config(config.json)        (env overrides on top)
 ├─ open_database()                  (PostgreSQL via PostgresPool)
 ├─ run_migrations()                 (infra/db/migrations/*.sql, versioned)
 ├─ SharedServices (repos + factories)
 ├─ WizardTokenStore                 (5-min TTL setup tokens)
 ├─ ExpertCatalog  / SubagentCatalog (bundled MD libraries)
 ├─ PluginManager.seed_bundled() then load_installed()  (~/.octop/plugins/*; bundled default off)
 ├─ AgentManager (global registry — one per process)
 │    └─ for each agent row: builds HarnessAgentRuntime on demand
 │       ├─ HarnessAgent (LangGraph)
 │       ├─ GlobalProcessor (slash dispatch + chunk projection)
 │       └─ BackendWorkspace (filesystem or remote storage adapter)
 ├─ Gateway                         (IM channels + WS hub + cron trigger source)
 │    ├─ ChannelManager (one per agent that has a channel row)
 │    └─ WebSocketHub  (dashboard + CLI channel)
 ├─ CronManager (process-wide APScheduler)
 └─ UserManager (auth + per-user lookups)
```

The `AppRuntime` dataclass holds the four live singletons that
`api/routers/*` reach via `server.app_runtime.<thing>`.

### Per-user isolation

Every request is authenticated via JWT and resolved to a `User` row.
Agent ownership is enforced at the **row** level (`agents.user_id`
matched against the caller; admin bypass allowed) — there is no longer
a separate per-user `AgentManager`. The single global registry
dispatches to whichever harness runtime matches the row, which keeps
admin tooling (`/api/admin/*`) and cross-user diagnostics simple.

The dashboard always talks to Octop over `/api` HTTP/WebSocket; the
React SPA never imports a Python module and never opens the control-plane
file directly.

## 3. Conversation surfaces

| Surface | Execution and delivery |
| --- | --- |
| Personal expert chat | The desktop runtime executes the turn in the selected project and synchronizes its status and receipts with the server. |
| Company group chat | An authorized mention invokes one group expert in the role-based deployment. Replies return to the group. |
| Fixed text reminder | The scheduler delivers the saved message to the selected conversation. The owner’s dashboard session is the default. |
| Personal scheduled expert task | The assigned desktop claims the task and executes it in its bound project. |

The web dashboard provides administration, colleague messaging and notifications. See the [employee guide](../user/enterprise-client_EN.md) for the desktop workflow.

## 4. Storage

PostgreSQL stores users, experts, provider settings, threads and audit records. Enterprise expert workspaces use the PostgreSQL workspace adapter. Personal file and code tasks run in the project folder chosen on the employee’s desktop. See [workspace content access](workspace-files.md) and [employee isolation](../user/employee-isolation.md).

Schema migrations through 036 have both SQLite and PostgreSQL files. Starting with 037, server migrations are PostgreSQL-only. SQLite remains in desktop caches and compatibility tests.

## 5. Internationalization (i18n)

Server-owned strings (slash replies, IM status, API error messages,
tool display names, CLI output) come from the bundles in
`src/octop/i18n/{en,zh}.json` and helpers under
`src/octop/i18n/domains/`. Locale resolution lives in
`infra/utils/locale.py`: stored user preference → `Accept-Language`
header → channel-type hint. The dashboard mirrors the codes under
`dashboard/src/locales/{en,zh}.json → apiErrors.*` and may hydrate
tool labels from `GET /api/i18n/tools`.

## 6. Group experts

In a role-based installation, the group expert worker handles mentions from authorized members of company groups. Each request addresses one expert. For deployment and authorization, see [group experts](../user/group-experts_EN.md).

## See also

- [AGENTS.md](../../AGENTS.md) — module boundaries, hard bans, change workflow
- [Architecture Decision Records](adr/) — single-process, no queue (ADR 001)
- [Configuration](../user/configuration.md) — `~/.octop/` layout + env vars
- [API reference](api.md) — every route, body, and error
- [CLI reference](../user/cli.md) — every subcommand
- [Agent interop](agent-interop.md) (Chinese),
  [agent call](agent-call-agent.md),
  [agent delegation](agent-delegation.md) (Chinese)
- [Agent backend file I/O](workspace-files.md) (Chinese) — content file rules
