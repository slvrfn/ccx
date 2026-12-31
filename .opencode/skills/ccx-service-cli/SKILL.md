---
name: ccx-service-cli
description: Load when working with ccx's CLI commands or Application orchestration: command routing, project lifecycle, locks, or destructive-operation approvals.
---
# ccx-service-cli skill

Guidance for working with ccx's CLI layer (`src/ccx/cli/`) and orchestration layer (`src/ccx/app/`).

## CLI commands (`src/ccx/cli/commands.py`)

The questions of `open` are in `cli/questions.py`, and the table of `agents` is in `cli/agent_editor.py`.

| Command | Purpose | Key options |
|---|---|---|
| `init [--force]` | Install templates, create `.env` | `--force` |
| `env check` | Report missing/stale `.env` keys | — |
| `config show [TARGET]` | Settings, sources, and paths (read-only) | `--json` |
| `deps status` | Local pins and templates vs installed release (read-only) | `--json`, `--check` |
| `plugin list` / `add FILE` / `remove NAME` | CCX-managed OpenCode plugins | `--project`, `--json`, `--replace` |
| `agents` | A table for models and roles (`ask_agents`; `Draft` holds unsaved changes) and saves them with `assignments.assign`, as `set` and `model` do; without a terminal, prints the help | `--project` |
| `agents list` / `set NAME ROLE` / `model NAME [MODEL]` / `tests PATTERN...` / `customize NAME` | Permission level, agent roles and models, test files, and own agent versions of a project. `model` asks the inference endpoint | `--project`, `--json`, `--reset` |
| `platform up [--ui]` | Start shared Milvus/etcd/MinIO (+Attu) | `--ui` |
| `platform down [--yes]` | Stop shared platform (retains volumes) | `--yes` |
| `platform status` | Compose service status | — |
| `open PATH` | Register/start project, refresh, launch the agent; stop watcher and remove containers on normal exit, or start the GUI and return | `--tools`, `--ui`, `--agent`, `--watch`, `--interval`, `--no-interactive`, `--prepare-only`, `--rebuild`, `--keep-alive`, `--reindex-on-change`, `--update`, `--permissions`, `--repo-permissions`, `--agent-scripts/--no-agent-scripts` |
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

## `Application` (`src/ccx/app/service.py`)

- `initialize(force, update)` — installs home files, reloads settings, rewrites docker/semantic settings. `update` replaces old templates the user did not edit; `force` replaces all.
- `require_running(project)` — raises `CcxError` if container not running.
- `choose_tools(path, option, ask)` — the project's context tools: `--tools`, then the stored record, then the question; otherwise an error.
- `choose_ui(previous, option, agent)` — `--ui`, then the stored record, then `CCX_UI`; only OpenCode has a GUI. `start_ui` starts it in the container, `verify_gui` in `app/verification.py` checks its access. ccx never sees the end of a GUI session, so shared agents and containers stay until `close`.
- `removal` / `delete_data` / `clear` — what removed tools leave behind, and its deletion after the new containers run. A failure prints the retry command. `clear_removed` is the version for commands: it takes `operation.lock` and reads the choice again. `clear` builds the cleanup image before it deletes, and keeps `index-dropped.json` until it is done; `refresh` then rebuilds fully.
- `open(path, tools, rebuild, prepare_only, agent)` — starts Milvus and provisions only with claude-context; validates graph dir ownership, asks `on_update` if an older ccx generated the project (before any write; without a callback it raises), asks what to use if the repository's OpenCode config conflicts with ccx's (`on_conflicts`, `check_conflicts` in `app/decisions.py`; without a callback it uses both and prints a note), confirms the level, agent roles and test files (`on_permissions`; without a callback it uses suggestions and prints a note), asks about looser repository rules and MCP servers that pass as ccx's or switch one off (`on_repo_permissions`), saves a new project (an existing one only after `ensure`, so the record matches the running containers), loads the policy, resolves the inference models (`network/models.py`; may update `self.settings`), leaves out agent models that are not listed, or without a list uses them unchecked (`assignments.available`), writes generated agent files and `runtime.env`, prints notes about repository config that cannot work (`compatibility.report`), `platform_up` (local mode), provisions Milvus access, renders proxy/gateway configs, `ensure`, then `refresh` unless `prepare_only`.
- `_use(settings, changes)` — replaces the settings of `Application`, `docker` and `semantic` together, so that all three have the project's level and the choice for `--agent-scripts`. Reloading settings without it would reuse a container with other rules. `open` later adds the resolved model to `Application.settings` only.
- `release_shared_agents` — called by the CLI after an interactive session, so that the next unattended open has no shared agents and no rules for them.
- `refresh_on_open(project, decide)` — called by `open` unless `prepare_only`: runs the embedding check, then refreshes. On a mismatch `decide(reason)` returns `rebuild`, `skip`, or `cancel`; without a callback it raises. Prompts stay in `cli/questions.py`.
- `end_session(project)` — called by the CLI after a normal interactive exit without `--keep-alive`: stops the watcher, then `docker.remove`; returns `False` and keeps the containers if the watcher is still indexing after 10 s.
- `close(project)` — refuses while a watcher runs, but stops it for a GUI project; `docker.remove` plus rendered proxy files. It keeps their directories: Docker Desktop does not find a mounted directory again if it was recreated.
- `verify(project)` / `denied(project)` — isolation report (the checks are in `app/verification.py`); denied hosts from the proxy log.
- `check_context_size` in `app/model_limits.py` — called by `open` after the containers run, for the default model and those of agents. Without a callback it only warns.
- `refresh(project, full, graph_only)` — holds per-project operation lock; runs semantic build and/or graph build; writes `last-refresh.json`; raises on any failure.
- `status(project)` — container running, collection, watcher, graph status, semantic status (if running).

## Synchronization & locks

- `open` and `refresh` hold the per-project `operation.lock` (30s timeout for `open`, `INDEX_TIMEOUT_SECONDS` for refresh); plugin changes take it without waiting.
- Inside container, all MCP calls, graph builds, clears, and transfers hold the same per-project HOME lock (`runtime/state.py:lock()`).
- Serializes separate CLI and agent MCP processes; not a distributed lock across hostile containers/users.
- Watcher uses separate `watch.lock` to prevent duplicates; stop-file token avoids killing reused PIDs. The watcher exits by itself when `Docker.gone` confirms its container is stopped or missing.

## Destructive operations & approvals

- `platform down`, `clear-index`, `clear-graph`, `import` require confirmation unless `--yes`.
- `reindex --full` requires confirmation unless `--yes`.
- Graphify MCP mutation tools require approval in the generated OpenCode config; read tools are auto-approved.
- `clear_index` gated behind confirmation/`--yes`; watcher must be stopped first.
- Repository code is never removed by a ccx command.

## Review checklist for CLI/service changes

- [ ] New command registered in `cli/commands.py` and added to the list in `test_cli_help_all_required_commands`; commands that need the container also to the `Host` tests.
- [ ] Questions of `open` and `agents` use `tui.choose` or `tui.text`, and work both as a menu and typed. Leave out the default if Enter must not decide. Esc raises `tui.Back`, a kind of `click.Abort`.
- [ ] Destructive ops use `click.confirm` unless `--yes`.
- [ ] `project.require(SEMANTIC)` or `project.require(GRAPH)` called before an operation that needs a tool, and `require_running` before container-dependent ones.
- [ ] Operation lock wraps refresh; failures recorded in `last-refresh.json`.
- [ ] Graph-only path skips semantic.
- [ ] `--prepare-only` skips refresh but still configures/starts container.
