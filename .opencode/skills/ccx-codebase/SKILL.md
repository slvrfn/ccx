---
name: ccx-codebase
description: Load when you need to understand the ccx codebase: its source layout, module responsibilities, coding conventions, or safety rules.
---
# ccx codebase overview

`ccx` (`code-context-cli`, version 0.1.0) is a Python 3.12 Click CLI that combines a coding agent (OpenCode, or an installed adapter), Claude Context semantic search, and Graphify code graphs into one local development tool. It is installed as an isolated `uv` tool and exposes the `ccx = "ccx.cli.commands:main"` console script.

## Source layout (`src/ccx/`)

Each package has a `CLAUDE.md` with its rules and tests. Read it before you change the package.

- `cli/commands.py` — Click command parsing and presentation. Commands delegate to `Application`. `cli/questions.py` has the questions of `ccx open`, `cli/agent_editor.py` the table of `ccx agents`.
- `cli/tui.py` — how questions look: `choose` (menu), `table`, and `text` (field), with prompt_toolkit, or typed if `available()` is false. Knows nothing about ccx; imports prompt_toolkit only when it asks.
- `app/service.py` — `Application` orchestrates project lifecycle: `open`, `refresh`, `status`, `end_session`, `close`, `verify`, `denied`. Beside it, `app/decisions.py` (permissions and repository config), `app/model_limits.py` and `app/verification.py` hold functions that it calls.
- `config.py` — `Settings` with precedence: environment > `.env` > shipped defaults. Validation for booleans, numbers, ports, uv paths, version strings.
- `project.py` — `Project` (path-derived slug, container/network names, Milvus name, collection hash) and `ProjectStore` (persisted project identity, collision detection). `TOOL_CHOICES`: the context tools that a project includes.
- `process.py` — `Runner` protocol + `SubprocessRunner`. Boundary for launching external commands; never `shell=True`. (`context/watch.py` starts its own detached process.)
- `containers/docker.py` — `Docker` adapter: compose platform, image build/tag, networks, proxy/gateway/agent containers, stack reuse (`stack.json`), `remove`, `exec`, interactive launch.
- `agents.py` — `Agent` protocol, `AgentContext`, built-in `OpenCode`, and the `ccx.agents` entry point group.
- `opencode/generated.py` — generated agent files, `runtime.env`, managed OpenCode settings (`managed_config`: role limits, delegation, agent scripts), `guidance()` for the included context tools, the link that gives OpenCode the shared agents.
- `opencode/agent_files.py` — renders the user's agents for a project: sections for context tools, versions for one project (`ccx agents customize`), and other names if the repository has the same agent. `Setup` holds which agents and config a session gets.
- `network/policy.py` — egress policy loading, validation, and merging; adds the `INFERENCE_API_BASE_URL` host. `network/render.py` — Squid and nginx configuration from the policy.
- `network/models.py` — loads the inference model list on the host, keeps only chat models (`_is_chat`), and resolves the default model; reads Bifrost's model details (`Catalog`, `Model`).
- `network/provision.py` — per-project Milvus database, role, user, and stored credential.
- `opencode/plugins.py` — imported OpenCode plugin snapshots, digests, and rendering.
- `app/inspection.py` — `config show` report. `app/dependencies.py` — `deps status` report and build pin guard.
- `app/updates.py` — records which ccx build generated a project (`generated.json`) and lists what an older one left out of date.
- `opencode/permissions.py` — permission levels (one table) and agent roles, turned into OpenCode rules. `opencode/assignments.py` — which agents a project has, their roles and models, its level and test files; what `ccx open` asks and remembers.
- `opencode/overrides.py` — reads the repository's OpenCode config, finds rules that loosen ccx's questions and MCP servers that can pass as ccx's (`poses_as`) or switch one off, and turns rules into managed policies. Follows OpenCode's own matching; recheck all three on an OpenCode upgrade.
- `opencode/compatibility.py` — notes about repository OpenCode config that cannot work in the container (models, MCP servers, npm plugins, variables, parent folders). Reads only; `replaced_model` decides whether ccx's default model goes into the managed settings.
- `opencode/conflicts.py` — agents, default agent, and folders of the repository that conflict with ccx's; the user's choice (`repo-config.json`) and the `Setup` that follows from it.
- `opencode/egm.py` — the Elephant-Goldfish Model: design documents, and reviewers that do not see the conversation. `assets/egm/` is upstream's unmodified OpenCode adapter; regenerate it with `scripts/update-egm.sh`.
- `network/gitlab.py` — which GitLab projects the repository's remotes name, or why there is no access. The gateway's route is in `network/render.py`, `ccx-mr` in `runtime/merge_request.py`.
- `containers/openchamber.py` — the optional GUI for OpenCode (`Project.ui`): administrator policy, password, and port. The relay container is in `containers/docker.py` (`start_relay`), the processes in `runtime/openchamber.py`.
- `context/semantic.py` — `ClaudeContext` host adapter: invoke MCP tools inside the container via `docker exec` + stdio MCP client.
- `context/graph/` — Graphify adapter: `backend.py` (build/status/query), `output.py` (ownership marker guard), `serve.py` (read-only MCP allowlist), `status.py`.
- `runtime/` — Container-side entry points: `mcp_server.py` (FastMCP facade), `graph_build.py`, `clear_graph.py`, `forget_index.py`, `transfer.py` (Milvus export/import), `state.py` (locks, paths, embedding identity), `prepare_home.py` (OpenCode config seeding), `netcheck.py` (`ccx verify` checks), `openchamber.py` (GUI processes), `merge_request.py` (`ccx-mr`), `*.mjs` (Claude Context adapter), `context-sizes/` (OpenCode plugin and store for model context sizes).
- `context/watch.py` — Native file watcher: observer queue + debounce foreground loop, one watcher per project; exits when the project container is gone.
- `context/transfer.py` — Host-side ZIP bundle creation/validation for export/import.
- `context/mcp_client.py` — stdio MCP client session and error wrapping.
- `assets/` — Dockerfile, Compose, `.env.example`, proxy/gateway templates, baseline policy, shared agents, dependency locks, `openchamber/` (npm lock, relay template), EGM bundle.
- `io.py` — Atomic writes, JSON read/write, `safe_child` path traversal guard.
- `errors.py` — `CcxError` (user-facing failures).
- `__main__.py`, `__init__.py` — package entry.

## Conventions

- Ruff: `line-length = 100`, `target-version = "py312"`, select `["E", "F", "I", "UP", "B", "ANN"]`, ignore `["ANN401", "E501"]`.
- MyPy: `strict = true`, `python_version = "3.12"`, excludes `tests`; `pymilvus.*`, `graphify.*`, and `grpc.*` ignore missing imports.
- Tests live in `tests/`; run with `uv run pytest`.
- Verification: `./scripts/test.sh` (lint + format + mypy strict + ty + pytest + coverage + bash syntax).
- `graphify-out/` is local generated output (gitignored); may be stale — cross-check graph results against source files.
- Semantic index and graph may be stale; cross-check against source before acting on either.

## Safety rules

- Use graphify for dependency, relationship, community, and impact questions; use claude-context semantic search for natural-language implementation discovery.
- Graph mutation and `clear_index` require explicit human approval.
- Do not launch graphify watch: ccx owns the one combined file watcher.
- Do not run `ccx` as root (`sudo ccx` is unsupported).
- Destructive operations (`platform down`, `clear-index`, `clear-graph`, `import`) require confirmation unless `--yes` is supplied.
- Repository code is never removed by a ccx command; do not set `GRAPHIFY_OUT_DIR` to a directory containing hand-maintained assets.
- `GRAPHIFY_OUT_DIR` must stay inside the repository and cannot be the root, a traversal path, `.git`, `.opencode`, or a symlink path.

## Generated files (do not hand-edit; regenerated by `ccx open`)

`opencode.json`, `runtime.env`, `CONTEXT.md`, `proxy/`, the `ccx-context` skill and plugin, and `graphify-out/`. All except `graphify-out/` are in the ccx app home, not the repository.
