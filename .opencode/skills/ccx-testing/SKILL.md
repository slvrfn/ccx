---
name: ccx-testing
description: Load when testing or verifying ccx changes: verification commands, the uv Python environment, test conventions, or running integration tests.
---
# ccx-testing skill

Guidance for testing `ccx` (`code-context-cli`).

## Verification commands

- Full check (lint + format + mypy strict + ty + pytest + coverage + bash syntax): `./scripts/test.sh`
- Build wheel + sdist: `./scripts/build.sh`
- Version pin consistency: `uv run --no-sync python scripts/check-pins.py` (also run by the default suite)
- Upstream npm adapter contract check: `scripts/check-upstream.mjs`
- Integration tests (Graphify + Node + Milvus Lite, local embedding stub): `./scripts/test-integrations.sh` (syncs the `integration` group and runs `npm ci` in a temporary directory)
- Docker/model-endpoint smoke test (disposable repo, opt-in): `CCX_RUN_DOCKER_TESTS=1 ./scripts/smoke.sh /path/to/disposable/repository`

## Python environment

- Dependencies belong to `UV_PROJECT_ENVIRONMENT`, not `/opt/venv` and not the host repository's `.venv`.
- Do **not** use `uv pip --system` or install packages into `/opt/venv` or `tests/`-adjacent `.venv` directories.
- Initial setup: `uv sync --locked --group dev` (and `--group integration` only when integration tests are explicitly needed).
- Repeated commands while dependencies unchanged: `uv run --no-sync <cmd>`.
- Never clean the uv cache as a routine response to an interrupted sync.
- Do not repeat a failing large sync without inspecting whether the HTTP read timeout ended it. The shell tool moves a command that is still running after its timeout (default 2 minutes, at most 10) to the background; wait for its report instead of starting it again.

## Test conventions (`tests/`)

- `conftest.py`: `FakeRunner` (captures argv + env); fixtures `settings`, `project`, `runner`, and `container_env` (variables of the agent container); helpers `configured` (changed settings) and `write_bundle`.
- Unit tests mock `Application` adapters (`semantic.build`, `graph.build`, `docker.inspect_running`) to avoid Docker/endpoints.
- `test_service_cli.py` — CLI command registration/help, every container command through the real CLI (`Host`), confirmations, refresh orchestration, failure isolation (semantic failure doesn't skip graph).
- `test_graphify_integration.py` — real Graphify extract/update/query (`CCX_TEST_GRAPHIFY=1`).
- `test_semantic_integration.py` — real Claude Context adapter on Milvus Lite (`CCX_TEST_SEMANTIC=1`).
- `test_generated_docker.py` — generated config, Docker argv, stack reuse, shared agents.
- `test_permissions.py` — what each level and role decides, computed from the generated files as OpenCode does; assignment, the open flow, and `ccx agents`. `test_overrides.py` — looser repository rules and policies. `test_compatibility.py` — notes about repository config that does not work in the container. `test_conflicts.py` — which conflicts ccx finds, the questions, and what each answer generates.
- `test_opencode_permissions.py` — the same rules in the real OpenCode, also for agents that scripts start, EGM's guard, and the scripts in the `ultracode` prompt, with a scripted model and no network (`CCX_RUN_DOCKER_TESTS=1`; needs the pinned OpenCode image). `test_egm.py` — the EGM bundle and how ccx connects it.
- `test_openchamber.py` — the GUI: choice, image, policy, ports, relay, lifetime. Its `test_real_*` tests use real containers and a scripted model (`CCX_RUN_DOCKER_TESTS=1`; needs network for the image build).
- `test_gitlab.py` — GitLab access, the gateway's allowlist, and `ccx-mr` with real Git repositories. `fixtures/fake_gitlab.py` is a small GitLab; `test_with_the_real_gateway` runs it behind the real gateway (`CCX_RUN_DOCKER_TESTS=1`; needs network for the image build).
- `test_policy.py`, `test_service_network.py` — egress policy, rendering, provisioning, `verify`, `close`. Squid/nginx parse tests skip without the binaries.
- `test_agents.py`, `test_plugins.py`, `test_dependencies.py`, `test_check_pins.py`, `test_config_project.py` — adapters, plugins, reports, pins, settings.
- `test_tui.py` — menus, fields and the `ccx agents` table with real key presses. In all other tests, a fixture in `conftest.py` makes ccx ask typed questions.
- `test_guides.py` — commands and links in `docs/guides/`; update it when guides change.
- `test_runtime.py`, `test_mcp_dispatch.py`, `test_transfer_runtime.py`, `test_watch_transfer.py` — container runtime, MCP threading, transfer, watcher.
- `test_gitlab_ci.py` — checks asset paths in `.gitlab-ci.yml`; skips when that file is absent.
- Integration marker: `pytest.mark.integration` (explicit opt-in through the environment variables above).
- Run default suite (no Docker/model services): `uv run pytest`.

## Lint / type / format

- Ruff: `line-length = 100`, `target-version = "py312"`, select `["E", "F", "I", "UP", "B", "ANN"]`, ignore `["ANN401", "E501"]`.
- MyPy: `strict = true`, `python_version = "3.12"`, excludes `tests`; `pymilvus.*`, `graphify.*`, and `grpc.*` ignore missing imports.
- Coverage: default pytest suite reports statement coverage (integration coverage not combined).

## Bash syntax

- `./scripts/test.sh` syntax-checks `scripts/*.sh` with `bash -n`. It does not check `scripts/check-upstream.mjs`.

## Integration test requirements

- Graphify integration: install `graphifyy[all]==0.9.83` and set `CCX_TEST_GRAPHIFY=1`.
- Semantic integration: local Milvus Lite + embedding stub (Node/npm required).
- Integration group: `uv sync --locked --group integration`.
