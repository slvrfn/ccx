---
name: ccx-review
description: Load when reviewing or evaluating a change or PR to ccx: module boundaries, safety gates, version pinning, and the async/thread boundary.
---
# ccx-review skill

Guidance for reviewing changes to `ccx` (`code-context-cli`). Use this alongside `ccx-codebase`, `ccx-graph`, `ccx-semantic`, `ccx-runtime`, and `ccx-service-cli`.

## Module-boundary discipline

- `src/ccx/context/graph/` must never import Claude Context/semantic modules (documented contract: "No Claude Context dependency is allowed in this package").
- `src/ccx/context/semantic.py` and `src/ccx/context/graph/backend.py` are independent adapters. Neither may import the other.
- External commands go through `src/ccx/process.py` (`SubprocessRunner`); never `shell=True`. The one exception is the detached watcher in `context/watch.py`.
- Persisted state uses atomic replace (`src/ccx/io.py:atomic_write` / `write_json`).
- Output paths use `safe_child` (traversal/root/`.git`/`.opencode`/symlink guards).
- Graph directories use `.ccx-generated.json` ownership marker (`require_owned`/`claim_output`).

## Safety rules (from AGENTS.md)

- Graph mutation and `clear_index` require explicit human approval (`--yes` or confirmation).
- Do not launch graphify watch: ccx owns the one combined file watcher.
- Do not run `ccx` as root.
- Destructive ops (`platform down`, `clear-index`, `clear-graph`, `import`) need confirmation unless `--yes`.
- Repository code is never removed by a ccx command.
- `GRAPHIFY_OUT_DIR` must stay inside repo, not root/traversal/`.git`/`.opencode`/symlink.

## OpenCode permissions

- Level rules go in the table in `opencode/permissions.py`, with effects that never get stricter from `strict` to `open`.
- Limits that a repository must not change belong in the managed settings, not in `opencode.json`. Role rules load last, so they must repeat stricter rules of the agent and the repository.
- Write managed rules only for agents that exist, and only with checked names and patterns: OpenCode replaces `{env:}` and `{file:}` there.
- `assets/egm/` changes only through `scripts/update-egm.sh`. Its guard plugin stays in the managed settings, and its reviewers get no managed rules.
- `CCX_AGENT_SCRIPTS` turns on an undocumented OpenCode flag (`codemode_agents`). Do not turn it on by default. The scripts in `assets/agents/ultracode.md` are tested in OpenCode's script runtime; keep their options in line with the pinned version.
- Unattended opens use remembered choices or ccx's suggestions, print what is unconfirmed, and store only an explicit `--permissions` level.

## Isolation and credentials

- The agent container joins only `ccx-<slug>-int`; no `context-net`, public DNS, or `host.docker.internal`.
- Real keys and the Milvus credential stay in the gateway config and `credentials.json` (0600). `runtime.env` holds placeholders only.
- The agent never mounts the state root, `proxy/`, or logs. Containers keep `--read-only`, `--cap-drop=ALL`, and `no-new-privileges`.
- The GitLab token stays in the gateway, too. Its route passes only requests on the allowlist (`gitlab_requests()` in `network/render.py`), for the repository's own projects. A new one needs near misses in `test_allowlist`.
- The hard deny list always precedes allow rules. The baseline policy gets no team hosts; the inference host comes from `INFERENCE_API_BASE_URL`.
- Anything new that shapes the running stack must feed `Docker.stack_hash`, or reopen will reuse stale containers.

## Version-pinning discipline

- Pinned versions in `.env.example` / config: `CLAUDE_CONTEXT_VERSION` (0.1.15), `GRAPHIFY_VERSION` (0.9.83), `OPENCODE_IMAGE`, `OPENCHAMBER_VERSION` (2.12.1), Milvus/etcd/MinIO/Attu images, and the digest-pinned proxy and gateway images. `scripts/check-pins.py` checks the first four, and that OpenChamber's OpenCode client has OpenCode's version. `glab` is pinned only in the Dockerfile, with a checksum for each architecture.
- Changing package versions alone fails the image build; update adapter, locks, image guards, contracts, and tests together.
- `scripts/check-upstream.mjs` verifies expected exports of the pinned Node adapter.
- `uv.lock` is the only source of Python versions. `scripts/lock.sh` updates it, exports one `requirements-container*.txt` for each choice of context tools from it, and regenerates the npm lock. `check-pins.py` fails if the export has a version that is not in `uv.lock`, or lacks a direct dependency.

## Async/thread boundary

- FastMCP tools in `runtime/mcp_server.py` delegate sync work to AnyIO worker thread (`to_thread.run_sync`, `abandon_on_cancel=False`).
- Never call `asyncio.run()` inside a running event loop.
- Host-side `context/semantic.py` uses `asyncio.run(call(...))` (no running loop there — correct).

## Test conventions

- `tests/conftest.py`: `FakeRunner` captures `docker` command argv + environments; `settings`, `project` and `container_env` fixtures.
- `test_service_cli.py` runs real commands on recorded Docker calls (`Host`), and mocks `app.semantic.build` / `app.graph.build` for orchestration.
- Integration tests (`test_graphify_integration.py`, `test_semantic_integration.py`) are opt-in. The proxy parser tests skip when their binaries are missing.
- Run unit suite: `uv run pytest`. Full verification: `./scripts/test.sh`.

## Review questions for each PR

- [ ] Does it respect module boundaries (graph has no semantic dep)?
- [ ] Are destructive operations gated behind confirmation/`--yes`?
- [ ] Are all shell commands via `Runner`/`SubprocessRunner` (no `shell=True`)?
- [ ] Are paths validated with `safe_child` / `require_owned`?
- [ ] Are writes atomic (`atomic_write` / `write_json`)?
- [ ] Is the async→thread boundary respected in `runtime/mcp_server.py`?
- [ ] Are pinned versions updated consistently (adapter + locks + image guards + tests)?
- [ ] Is `graphify-out/` treated as potentially stale generated output?
- [ ] Are new CLI commands covered by help/registration tests?
- [ ] Do network, mount, and credential changes keep the isolation rules, and are new stack inputs hashed?
- [ ] Are README, `docs/`, AGENTS.md, and these skills updated with the behavior?
