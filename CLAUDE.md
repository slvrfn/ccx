# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

`AGENTS.md` holds the shared rules: environment, verification commands, conventions, packages, safety. Put
rules that apply to every agent there. Each package in `src/ccx/`, and `tests/`, has its own `CLAUDE.md`,
which loads when you work on files there. Put a rule about one package in that file, not here.

## Running single checks

```bash
uv run --no-sync pytest tests/test_gitlab.py                  # one file
uv run --no-sync pytest tests/test_gitlab.py::test_allowlist  # one test
uv run --no-sync pytest -k "gateway and not real"             # by name
uv run --no-sync ruff check --fix src tests && uv run --no-sync ruff format src tests
uv run --no-sync mypy src/ccx && uv run --no-sync ty check
```

`./scripts/test.sh` passes its arguments on to pytest. Tests that need Docker, Graphify or Milvus skip
unless their variable is set; `docs/verification.md` lists the variables.

To try a change by hand, use `uv run --no-sync ccx ...`. The `ccx` on `PATH` is an installed copy that
changes only with `./scripts/install.sh`.

## Skills

The skills in `.opencode/skills/` are not loaded automatically in Claude Code. Read the matching
`.opencode/skills/<name>/SKILL.md` before working in its area; `AGENTS.md` says which is which.

## Architecture

`docs/architecture.md` is the authority and explains why things are as they are. In short:

**Two sides, one package.** Most of `src/ccx/` runs on the host. `src/ccx/runtime/` runs inside the agent
container, because every image contains ccx's own source. The host starts work there with `docker exec`. The
image tag hashes the package's code, so changing almost any code file in `src/ccx/` means a new image at the
next `ccx open`. `CLAUDE.md` files are not part of the hash or of the wheel.

**Layers on the host.** `cli/` parses, asks and prints. `Application` in `app/` orchestrates and never prompts.
The adapters `Docker` and `Graphify` run commands only through the `Runner` protocol in `process.py`, which
tests replace with `FakeRunner`; `ClaudeContext` speaks MCP over `docker exec`. Failures meant for the user are `CcxError`.

**Isolation.** Each project has an internal Docker network. The agent container is only on that network and
holds placeholder credentials. Its two ways out are Squid (HTTPS to hosts in the policy) and the nginx gateway
(models, Milvus, GitLab), which adds the real keys. `network/` writes both configurations. `ccx verify` checks
the result in the running containers.

**OpenCode permissions.** A repository's own OpenCode config loads after ccx's, so it can loosen it. Whatever
must hold goes into the managed settings, which load last. `opencode/` writes them.

**Optional parts.** A project can leave out Claude Context or Graphify. Code that needs one calls
`project.require(...)`, and generated text mentions only the included tools.

**Locks.** On the host, `operation.lock` covers open and refresh for a project. In the container, a lock in
HOME covers MCP calls, graph builds, clears and transfers.

## Things that are easy to miss

- Some files in `src/ccx/assets/`, such as the Dockerfile and `compose.yaml`, are templates that ccx copies to
  `CCX_HOME`. Your edit has no effect until you run `ccx init` again; see `src/ccx/assets/CLAUDE.md`.
- After changing dependencies in `pyproject.toml`, run `scripts/lock.sh`, not only `uv lock`: the image
  installs from exported requirements files, and `scripts/check-pins.py` fails if they differ.
- Import paths in `ccx.runtime` and those that `docs/agents.md` shows are used outside this repository.
  Do not move those modules.
