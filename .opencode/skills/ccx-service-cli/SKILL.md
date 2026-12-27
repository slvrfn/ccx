---
name: ccx-service-cli
description: Load when working with ccx's CLI commands or Application orchestration: command routing, project lifecycle, locks, or destructive-operation approvals.
---
# ccx-service-cli skill

Guidance for working with ccx's CLI layer (`cli.py`) and orchestration layer (`service.py`).

## CLI commands (`src/ccx/cli.py`)

| Command | Purpose | Key options |
|---|---|---|
| `init [--force]` | Install templates, create `.env` | `--force` |
| `env check` | Report missing/stale `.env` keys | — |
| `config show [TARGET]` | Settings, sources, and paths (read-only) | `--json` |
| `deps status` | Local pins and templates vs installed release (read-only) | `--json`, `--check` |
| `plugin list` / `add FILE` / `remove NAME` | CCX-managed OpenCode plugins | `--project`, `--json`, `--replace` |
| `agents list` / `set NAME ROLE` / `tests PATTERN...` | Permission level, agent roles, and test files of a project | `--project`, `--json` |
| `platform up [--ui]` | Start shared Milvus/etcd/MinIO (+Attu) | `--ui` |
| `platform down [--yes]` | Stop shared platform (retains volumes) | `--yes` |
| `platform status` | Compose service status | — |
| `open PATH` | Register/start project, refresh, launch the agent; stop watcher and remove containers on normal exit | `--agent`, `--graph/--no-graph`, `--watch`, `--interval`, `--no-interactive`, `--prepare-only`, `--rebuild`, `--keep-alive`, `--reindex-on-change`, `--update`, `--permissions`, `--repo-permissions`, `--agent-scripts/--no-agent-scripts` |
| `reindex TARGET [--full] [--yes]` | Refresh semantic + graph | `--full`, `--yes` |
| `build-graph TARGET [--full]` | Graph-only refresh | `--full` |
| `status TARGET` | Project/container/watcher/context status | — |
| `graph-status TARGET` | Local graph metadata | — |
| `graph-query TARGET QUERY` | Query graph via Graphify | QUERY |
| `search TARGET QUERY` | Semantic search | QUERY |
| `clear-index TARGET [--yes]` | Delete semantic index | `--yes` |
| `clear-graph TARGET [--yes]` | Delete owned graph directory | `--yes` |
| `watch TARGET [--interval] [--stop]` | Start/stop combined watcher | `--interval`, `--stop` |
| `export TARGET DESTINATION` | ZIP bundle of collection + graph | DESTINATION |
| `import TARGET SOURCE [--yes]` | Restore bundle (no overwrite) | `--yes` |
| `close TARGET` | Remove containers, network, and rendered proxy files; keep volumes | — |
| `verify TARGET` | Check isolation and credential scoping | — |
| `policy check [PATH]` / `show TARGET` / `denied TARGET` | Inspect the egress policy and denials | — |

Hidden: `_watch-run TARGET --interval SECONDS --token TOKEN` (internal watcher launcher).

## `Application` (`src/ccx/service.py`)

- `initialize(force, update)` — installs home files, reloads settings, rewrites docker/semantic settings. `update` replaces old templates the user did not edit; `force` replaces all.
- `require_running(project)` — raises `CcxError` if container not running.
- `open(path, graph, rebuild, prepare_only, agent)` — validates graph dir ownership, asks `on_update` if an older ccx generated the project (before any write; without a callback it raises), confirms the level, agent roles and test files (`on_permissions`; without a callback it uses suggestions and prints a note), asks about looser repository rules (`on_repo_permissions`), saves project, loads the policy, resolves the inference models (`models.py`; may update `self.settings`), writes generated agent files and `runtime.env`, `platform_up` (local mode), provisions Milvus access, renders proxy/gateway configs, `ensure`, then `refresh` unless `prepare_only`.
- `_use(settings, changes)` — replaces the settings of `Application`, `docker` and `semantic` together, so that all three have the project's level and the choice for `--agent-scripts`. Reloading settings without it would reuse a container with other rules. `open` later adds the resolved model to `Application.settings` only.
- `link_shared_agents` / `unlink_shared_agents` — called by the CLI around an interactive session.
- `refresh_on_open(project, decide)` — called by `open` unless `prepare_only`: runs the embedding check, then refreshes. On a mismatch `decide(reason)` returns `rebuild`, `skip`, or `cancel`; without a callback it raises. Prompts stay in `cli.py`.
- `end_session(project)` — called by the CLI after a normal interactive exit without `--keep-alive`: stops the watcher, then `docker.remove`; returns `False` and keeps the containers if the watcher is still indexing after 10 s.
- `close(project)` — refuses while a watcher runs; `docker.remove` plus rendered proxy files.
- `verify(project)` / `denied(project)` — isolation report; denied hosts from the proxy log.
- `refresh(project, full, graph_only)` — holds per-project operation lock; runs semantic build and/or graph build; writes `last-refresh.json`; raises on any failure.
- `status(project)` — container running, collection, watcher, graph status, semantic status (if running).

## Synchronization & locks

- `open` and `refresh` hold the per-project `operation.lock` (30s timeout for `open`, `INDEX_TIMEOUT_SECONDS` for refresh); plugin changes take it without waiting.
- Inside container, all MCP calls, graph builds, clears, and transfers hold the same per-project HOME lock (`state.py:lock()`).
- Serializes separate CLI and agent MCP processes; not a distributed lock across hostile containers/users.
- Watcher uses separate `watch.lock` to prevent duplicates; stop-file token avoids killing reused PIDs. The watcher exits by itself when `Docker.gone` confirms its container is stopped or missing.

## Destructive operations & approvals

- `platform down`, `clear-index`, `clear-graph`, `import` require confirmation unless `--yes`.
- `reindex --full` requires confirmation unless `--yes`.
- Graphify MCP mutation tools require approval in the generated OpenCode config; read tools are auto-approved.
- `clear_index` gated behind confirmation/`--yes`; watcher must be stopped first.
- Repository code is never removed by a ccx command.

## Review checklist for CLI/service changes

- [ ] New command registered in `cli.py` and added to the list in `test_cli_help_all_required_commands`; commands that need the container also to the `Host` tests.
- [ ] Destructive ops use `click.confirm` unless `--yes`.
- [ ] `require_running` called before container-dependent operations.
- [ ] Operation lock wraps refresh; failures recorded in `last-refresh.json`.
- [ ] Graph-only path skips semantic.
- [ ] `--prepare-only` skips refresh but still configures/starts container.
