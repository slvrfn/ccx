---
name: ccx-runtime
description: Load when working with ccx's container-side runtime in src/ccx/runtime/: the FastMCP server, graph build, Milvus export/import, network checks, or project state and locks.
---
# ccx-runtime skill

Guidance for working with ccx's container-side runtime in `src/ccx/runtime/`. These modules run *inside* the project's agent container, not on the host.

## Modules

- `src/ccx/runtime/mcp_server.py` — FastMCP facade over pinned Claude Context Node seam:
  - `index_codebase(path, force)` — calls upstream `index_codebase` via `upstream.mjs`, waits for real task completion (`ccx_wait_index` + `ccx_verify_index`), rejects zero-chunk completion.
  - `search_code(path, query, limit)` — upstream semantic search, limit clamped 1–50.
  - `get_indexing_status(path)` — upstream status merged with snapshot + embedding identity.
  - `clear_index(path)` — DESTRUCTIVE: deletes semantic collection + `embedding.json`.
  - All tools async but delegate sync work to AnyIO worker thread; never `asyncio.run()` inside the event loop.
  - `UPSTREAM = upstream.mjs`, `INCREMENTAL = incremental.mjs` — pinned JS seam.
- `src/ccx/runtime/graph_build.py` — `build(full=False)`:
  - `graphify extract` (when full, semantic, or no graph exists) with `--out`, `--force` (only when full; it skips Graphify's cache), `--backend openai` or `--code-only`.
  - `graphify update` (incremental, code-only, uses `GRAPHIFY_OUT` env).
  - Then `graphify cluster-only` for report + HTML when extract ran.
  - Claims output via `claim_output` (ownership marker).
- `src/ccx/runtime/transfer.py` — Milvus logical snapshots:
  - `export(destination)` — schema + rows (JSONL) + graph artifacts (`.json/.md/.html`, no symlinks) + snapshot + manifest → ZIP bundle via `create_bundle`.
  - `restore(source)` — validates manifest, embedding probe (required), and vector dimension, creates the target collection, inserts in batches, checks the row count, builds the index, copies the graph, writes snapshot + `embedding.json` + `imported.json`.
  - Refuses existing target collection/graph; drops the target collection and copied graph on failure. No staging collection: `RenameCollection` needs a cluster-level privilege that project users lack.
- `src/ccx/runtime/state.py` — `root()` (`CCX_PROJECT_PATH`), `state_dir()` (`~/.ccx`), `lock()` (`context.lock`), `validate_path()`, `embedding_identity()`, `probe_vector()`, `same_embedding()`, `embedding_change()`, `validate_embedding()`, `snapshot_status()`.
- `src/ccx/runtime/embedding_check.py` — run by `ccx open` before its refresh; prints `{"change": reason or null}`. Deliberately not an MCP tool.
- `src/ccx/runtime/clear_graph.py` — deletes the owned graph directory under the lock.
- `src/ccx/runtime/prepare_home.py` — run after each open; pins `@opencode/plugin` in `OPENCODE_CONFIG_DIR` so OpenCode skips its start-up install.
- `src/ccx/runtime/netcheck.py` — isolation checks for `ccx verify`; prints one JSON object, never a credential.
- `src/ccx/runtime/openchamber.py` — `run` (started with `docker exec -d`) holds a lock, starts `opencode serve` and OpenChamber, and ends both when one ends; a second `run` only reloads OpenCode's config. `wait` returns when both answer, or prints the log's end. Add no option that lets OpenChamber start or configure OpenCode.
- `src/ccx/runtime/merge_request.py` — `ccx-mr check|fetch|comment` for the agent `mr-reviewer`. It has no token: requests go to `gitlab-api` on the gateway, which refuses what is not on its allowlist. `fetch` writes only objects and `refs/ccx/mr/*`; `comment` checks the draft and the MR's last commit before `glab` posts. Must not import `ccx.config`, because images without context tools lack `dotenv`.
- `src/ccx/runtime/context-sizes/` — OpenCode plugin: `sizes.mjs` (store and comparison, also run by `ccx open`), `server.mjs` (applies limits), `tui.mjs` (dialogs, `/limits`), `rpc.mjs`.
- `src/ccx/context/mcp_client.py` — stdio MCP session with `result_text`, `session()`, `call()`; timeout and `ExceptionGroup`/timeout wrapping.

## Key behaviors

- All semantic, graph, and transfer operations hold the per-project HOME lock (`context.lock`) to serialize with host CLI.
- `validate_path` restricts MCP access to the registered project mount.
- A missing or different embedding probe blocks incremental/search until `reindex --full`.
- Import is not a distributed transaction; a process kill can leave a partial target collection (runbook covers inspection).
- Export/import validates Claude Context version, embedding probe, and live vector dimension before promotion.
- Import does not restore path-dependent Merkle snapshots; first refresh after import is a full rebuild.
- Graph export copies only `.json/.md/.html`; symlinks refused; graph files remapped for `source_mount`.

## Review checklist for runtime changes

- [ ] FastMCP tools delegate to `to_thread.run_sync(..., abandon_on_cancel=False)`.
- [ ] No `asyncio.run()` inside the MCP event-loop thread.
- [ ] Live probe (`probe_vector`) compared before collection creation in restore.
- [ ] Target collection + graph cleaned up on `BaseException` in restore.
- [ ] `validate_path` enforced before any operation.
- [ ] `create_bundle`/`extract_bundle` reject symlinks, traversal, duplicates, oversized archives.
