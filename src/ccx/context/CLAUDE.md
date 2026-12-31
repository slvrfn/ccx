# src/ccx/context/

The host side of the context tools: Claude Context (semantic search), Graphify (`graph/`), the file watcher, and
export and import. The work itself happens in the container, in `src/ccx/runtime/`. When to refresh, what to ask
and `operation.lock` belong to `app/service.py`, and questions to `cli/`.

## Modules

- `semantic.py`: `ClaudeContext` calls the MCP server in the container through `docker exec -i`, one
  session a call. It does not use the `Runner`: tests replace `ccx.context.semantic.call`.
- `mcp_client.py`: MCP over stdio. The host uses it to reach the container, and the container's server uses it to
  reach the Node adapter.
- `transfer.py`: the ZIP format (`create_bundle`, `extract_bundle`), which both sides use, and `Transfers`, the
  host's part with `docker cp`.
- `watch.py`: the only file watcher, for both tools. `ccx watch` starts it as a process of its own.
- `graph/backend.py`: `Graphify`. It streams a build, then reads the counts from the mounted `graph.json`.
- `graph/output.py`: the marker file that shows that ccx made a graph directory.
- `graph/serve.py`: `READ_TOOLS`, the graph tools that agents may call without a question.
- `graph/status.py`: counts nodes and edges without starting Graphify or a container.

## Imports

- `graph/` never imports `semantic.py`, and the reverse. A project can leave out either tool.
- The container imports `mcp_client.py`, `transfer.py`, `graph/output.py` and `graph/status.py`, and with them both
  `__init__.py` files. Keep those two free of imports. In `transfer.py` and `graph/`, use only the standard library,
  `ccx.errors`, `ccx.io` and `ccx.project`; `transfer.py` imports `Docker` only for type checks. The smallest image
  has no package but `filelock`, so an import of `ccx.config` (`dotenv`) breaks it. `graph/backend.py` is host only.
- `watch.py` takes only the names of scratch folders from `opencode/egm.py` and `runtime/merge_request.py`.
  `opencode/plugins.py` imports `watch.py`, so another import from `opencode/` can create a cycle.
- Nothing here imports `app/` or `cli/`.

## Rules

- **One watcher.** Never start `graphify watch` or install Graphify's Git hooks. A second writer would build
  outside ccx's locks.
- The watcher's observer thread only queues events. Refreshes run in the main loop, so no change is lost during one.
- `watch.lock` says whether a watcher runs, not the PID in `watch.json`. `stop` creates a file with the launch's
  token and never signals a PID, because the system can reuse it.
- `relevant` must ignore what ccx and its agents write, such as the graph and scratch folders. Otherwise a refresh
  triggers the next one.
- **Approval.** Graph mutation and `clear_index` need a person's yes. Add a tool to `READ_TOOLS` only if it cannot
  change the graph: `opencode/permissions.py` allows those names and asks for every other `graphify_*` tool.
- Call `require_owned` before you delete or export a graph, and `claim_output` before you write one.
  `GRAPHIFY_OUT_DIR` can name a folder with the user's own files.
- Resolve the graph directory with `safe_child`. It refuses symlinks and paths outside the repository.
- `extract_bundle` treats a bundle as hostile: keep the limits, and the checks of paths, symlinks and checksums. The
  host runs it before it copies anything into the container. A changed format needs a new `format_version`.
- Copy bundles through `STAGING`, not `/tmp`: `docker cp` does not see tmpfs mounts.

## Checks

```bash
uv run --no-sync pytest tests/test_watch_transfer.py    # watcher, graph ownership and counts, bundles
uv run --no-sync pytest tests/test_transfer_runtime.py  # export and import, on both sides
uv run --no-sync pytest tests/test_mcp_dispatch.py      # MCP sessions over stdio
uv run --no-sync pytest tests/test_runtime.py tests/test_service_cli.py tests/test_generated_docker.py
uv run --no-sync pytest tests/test_tools.py             # imports in the container, projects without a tool
./scripts/test-integrations.sh                          # opt-in: real Graphify and Claude Context; needs npm
```

`tests/test_egm.py` and `tests/test_gitlab.py` check that `relevant` ignores the scratch folders.

## More

- `docs/architecture.md`: "Context tools", "Synchronization", "Graphify compatibility seam", "Portable snapshots
  and failure semantics".
- `.opencode/skills/ccx-semantic/SKILL.md` and `.opencode/skills/ccx-graph/SKILL.md`.
