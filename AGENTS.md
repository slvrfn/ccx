# AGENTS.md

This file gives coding agents guidance for working on the `code-context-cli`
(`ccx`) repository. It is agent-facing documentation, not the user guide; the
introduction for users is `README.md`, the command and settings reference is `docs/reference.md`, and
operational details live in `docs/`. Keep the README short: new options go in the reference.

## Project

`ccx` is a local development tool (Python 3.12, Click, hatchling) that combines
a coding agent (OpenCode, or an installed adapter), Claude Context semantic search, and
Graphify code graphs. It is
installed as an isolated `uv` tool (`scripts/install.sh`) and exposes the
`ccx = "ccx.cli.commands:main"` console script. Version: `0.1.0`, set in
`pyproject.toml` and `src/ccx/__init__.py`; run `uv lock` after changing it. The
project is unreleased, so there are no release notes or changelog to maintain.

## Python environment (required)

Dependencies belong to `UV_PROJECT_ENVIRONMENT`, not `/opt/venv` and not the
host repository's `.venv`. Do **not** use `uv pip --system` or install packages
into `/opt/venv` or `tests/`-adjacent `.venv` directories.

1. Initial setup: `uv sync --locked --group dev` (and `--group integration` only
   when integration tests are explicitly needed).
2. Repeated commands while dependencies are unchanged: `uv run --no-sync <cmd>`.
   Do not use `--no-sync` as a substitute for finishing an incomplete install.
3. Never clean the uv cache as a routine response to an interrupted sync.
4. The container has no GPU passthrough by default; do not rewrite PyTorch/CUDA
   requirements or select a CPU-only backend without checking with the user.

## Verification commands

- Lint + format + mypy strict + ty + pytest + coverage + bash syntax:
  `./scripts/test.sh`
- Build wheel + sdist: `./scripts/build.sh`
- Version pin consistency: `uv run --no-sync python scripts/check-pins.py`
- Upstream npm adapter contract check: `scripts/check-upstream.mjs` (run from a
  directory whose `node_modules` holds the locked npm dependencies)
- Integration tests (Graphify + Node + Milvus Lite, local embedding stub):
  `./scripts/test-integrations.sh` (syncs the `integration` group itself; needs npm)
- Docker/model-endpoint smoke test (disposable repo, explicit opt-in):
  `CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh /path/to/disposable/repository`

The default pytest suite does not require Docker or model services.
`markers = ["integration: requires installed Graphify or Docker (explicit opt-in)"]`.

## Code conventions

- Ruff: `line-length = 100`, `target-version = "py312"`,
  `select = ["E", "F", "I", "UP", "B", "ANN"]`, `ignore = ["ANN401", "E501"]`.
- MyPy: `strict = true`, `python_version = "3.12"`, excludes `tests`;
  `pymilvus.*`, `graphify.*`, and `grpc.*` ignore missing imports.
- Tests live in `tests/`; run with `uv run pytest`.
- Each package in `src/ccx/` has a `CLAUDE.md` with its rules, its tests and what belongs in it. Read it
  before you change the package, and update it with the code. `tests/CLAUDE.md` does the same for tests.
- Tests check documentation: `tests/test_guides.py` runs the `ccx` commands and
  resolves the links in `docs/guides/`.

## Packages

| Path in `src/ccx/` | Responsible for |
| --- | --- |
| Root modules | Errors, files, processes, settings, project identity, and the adapter API (`agents.py`) |
| `cli/` | Parsing commands, asking questions, printing |
| `app/` | `Application`, which orchestrates a project; read-only reports |
| `opencode/` | Everything generated for OpenCode, and the checks of a repository's own OpenCode config |
| `network/` | Egress policy, proxy and gateway configuration, model list, GitLab, Milvus credentials |
| `containers/` | The Docker adapter and the host side of OpenChamber |
| `context/` | Claude Context and Graphify host adapters, watcher, export and import |
| `runtime/` | Code that runs in the agent container |
| `assets/` | Dockerfile, Compose, proxy, gateway, policy and agent templates; dependency locks; the EGM bundle |

## Skills and generated context

- Repository skills in `.opencode/skills/` describe this codebase. Load the one that
  matches the task: `ccx-codebase` (structure and conventions), `ccx-service-cli`
  (CLI, orchestration, locks), `ccx-semantic`, `ccx-graph`, `ccx-runtime` (container
  code), `ccx-testing`, `ccx-review`. Update them with the code they describe.
- `graphify-out/` is local generated output (gitignored); it may be stale —
  cross-check graph results against source files.
- Semantic index and graph may be stale; cross-check against source before
  acting on either.

## Safety rules

- The agent container must stay on its internal network and never receive real
  credentials. Do not add team hosts to `src/ccx/assets/policy/baseline.yaml`; use a
  local overlay.
- Use graphify for dependency, relationship, community, and impact questions;
  use claude-context semantic search for natural-language implementation
  discovery.
- Graph mutation and `clear_index` require explicit human approval.
- Do not launch graphify watch: ccx owns the one combined file watcher.
- Do not run `ccx` as root (`sudo ccx` is unsupported; the image maps the host
  user's non-root UID/GID).
- Destructive operations (`platform down`, `clear-index`, `clear-graph`,
  `import`) require confirmation unless `--yes` is supplied.
- Repository code is never removed by a ccx command; do not set
  `GRAPHIFY_OUT_DIR` to a directory containing hand-maintained assets.
- `GRAPHIFY_OUT_DIR` must stay inside the repository and cannot be the root,
  a traversal path, `.git`, `.opencode`, or a symlink path.

## Generated files

Do not expect hand edits to survive `ccx open` for: `opencode.json`,
`runtime.env`, `CONTEXT.md`, `proxy/`, and `graphify-out/`, or for
the `ccx-context` skill and plugin. All except `graphify-out/` are in the ccx app
home, not the repository. Review generated changes like any other
project file.
