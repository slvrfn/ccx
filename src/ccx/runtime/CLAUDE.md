# src/ccx/runtime/

Code that runs inside the agent container. The host starts it with `docker exec`, as `python -m ccx.runtime.NAME` or
`node`. Host operations do not belong here. The host imports only constants from here: `SCRATCH` and `PROJECT` of
`merge_request.py`.

## Modules

- `mcp_server.py`: the MCP server for Claude Context. OpenCode and the host's `ClaudeContext` both use it.
- `upstream.mjs`, `incremental.mjs`, `common.mjs`: the adapter to Claude Context's internal modules. `upstream.mjs`
  serves its handlers without the sync timer, `incremental.mjs` refreshes once, `common.mjs` holds the checks.
- `state.py`: project root, the lock, and the embedding probe that detects another model.
- `graph_build.py`, `clear_graph.py`: build and delete the graph. Only an import also writes one.
- `transfer.py`: export and import of vectors and graph. The ZIP format is in `context/transfer.py`.
- `embedding_check.py`: `ccx open` runs it before a refresh. It is not an MCP tool on purpose.
- `forget_index.py`: runs in a container of its own without network, after the index of a removed tool was dropped.
- `prepare_home.py`: pins OpenCode's plugin package, so that OpenCode downloads nothing when it starts.
- `netcheck.py`: the isolation checks of `ccx verify`. It prints one JSON object and never a credential.
- `openchamber.py`: starts and supervises OpenCode's server and the GUI.
- `merge_request.py`: the command `ccx-mr` for the agent `mr-reviewer`.
- `context-sizes/`: an OpenCode plugin. `ccx open` also runs `sizes.mjs` as a command.

## Imports

- Import only the standard library, `filelock`, `ccx.errors`, `ccx.io`, `ccx.process`, `ccx.project` and the
  container-safe parts of `context/`. The image without context tools has no other package. `mcp_server.py` may use
  `anyio` and `mcp`, because it runs only with Claude Context.
- Import `pymilvus` and `grpc` inside the function that needs them, as `transfer.py` and `netcheck.py` do.
- `merge_request.py` must not import `ccx.config`, not even indirectly: that needs `dotenv`.
- Add a new module to the list in `test_container_modules_do_not_import_host_packages` in `tests/test_tools.py`.
- The top-level `.mjs` files stay next to `mcp_server.py`, which finds them by its own path. The path of
  `context-sizes/` in the image is also in `app/model_limits.py` and `opencode/generated.py`.

## Rules

- **Event loop.** MCP tool functions are async, but give the whole operation to `to_thread.run_sync` with
  `abandon_on_cancel=False`; a cancelled call would otherwise leave a thread that still holds the lock. Never call
  `asyncio.run()` in the server's event loop thread. `run_upstream` does, so it needs the worker thread.
- **Lock.** MCP calls, graph builds, clears and transfers hold `state.lock()`, one file in HOME for all processes of
  the project. It is not reentrant: a locked function that calls another one waits for itself until the timeout.
- Call `validate_path` first in each MCP tool. It limits the server to its own project.
- `clear_index` needs a person's approval, and deleting a graph is no MCP tool at all. Keep it so.
- Nothing but MCP messages may go to stdout in `mcp_server.py` and `upstream.mjs`.
- The adapter imports internal modules of a pinned Claude Context. Keep such imports in the `.mjs` files, and list
  what you use in `scripts/check-upstream.mjs`. After an upgrade, run that script and the integration tests.
- Wait for the task with `ccx_wait_index`, not for the snapshot file: upstream can leave that unfinished.
- An incremental refresh keeps the first probe, so slow drift is noticed. An endpoint failure is an error, never "the
  model changed".
- An import that fails drops the collection and the graph that it created. It never overwrites existing ones.
- **GitLab.** The token stays in the gateway, and `merge_request.py` must never need it. A new request also needs an
  entry in `gitlab_requests()` in `network/render.py`, and its near misses in `test_allowlist`. Text and Git config
  from the repository are untrusted: keep `git()`'s options and the check for quick actions.
- OpenChamber must never start or configure an OpenCode of its own, which would lack ccx's rules.
- `FIELDS` in `sizes.mjs` has the same names and order as the list in `network/models.py`. Change both.

## Checks

```bash
uv run --no-sync pytest tests/test_runtime.py tests/test_mcp_dispatch.py  # server, lock, probe, graph build
uv run --no-sync pytest tests/test_transfer_runtime.py tests/test_context_sizes.py
uv run --no-sync pytest tests/test_tools.py                               # imports, forget_index
uv run --no-sync pytest tests/test_gitlab.py tests/test_openchamber.py    # ccx-mr, GUI
uv run --no-sync pytest tests/test_service_network.py                     # netcheck
./scripts/test-integrations.sh                                            # opt-in: real tools; needs npm
# After an upgrade of glab, OpenCode or OpenChamber. Needs Docker and network access:
CCX_RUN_DOCKER_TESTS=1 uv run --no-sync pytest tests/test_gitlab.py tests/test_openchamber.py
```

`docs/architecture.md`: "Synchronization", "Claude Context compatibility seam", "GitLab merge requests", "GUI",
"Context sizes". Skill: `.opencode/skills/ccx-runtime/SKILL.md`.
