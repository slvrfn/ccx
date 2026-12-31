---
name: ccx-graph
description: Load when working with ccx's Graphify integration: building, querying, or clearing the code graph, or its ownership guard and read-only MCP allowlist.
---
# ccx-graph skill

Guidance for working with ccx's Graphify integration. Graphify lives entirely in `src/ccx/context/graph/` and must never depend on Claude Context.

## Modules

- `src/ccx/context/graph/backend.py` — `Graphify` class:
  - `build(project, full=False)` — runs `python -m ccx.runtime.graph_build` inside the container (`graphify extract` or `graphify update`), streams its output, and returns `graph_status` (counts, not the graph).
  - `status(project)` — reads `graph.json` metadata without launching Graphify (`graph_status`).
  - `query(project, question)` — runs `graphify query` against the graph file.
  - `mcp_config(project)` — `serve_config` pointing at `graph.json`.
- `src/ccx/context/graph/output.py` — ownership guard:
  - `MARKER = ".ccx-generated.json"`, `IDENTITY = {"owner": "ccx", "format_version": 1}`.
  - `require_owned(directory)` — refuses nonempty directories without the marker (never adopts source).
  - `claim_output(directory)` — creates or validates the output directory.
- `src/ccx/context/graph/serve.py` — read-only MCP allowlist `READ_TOOLS`:
  - `query_graph`, `get_node`, `get_neighbors`, `get_community`, `god_nodes`, `graph_stats`, `shortest_path`.
  - All unknown Graphify tools require approval (`graphify_*` defaults to `"ask"` in generated config; read tools are `"allow"`).
- `src/ccx/context/graph/status.py` — `graph_status(directory)`: node/edge counts, last-built timestamp.
- `src/ccx/runtime/graph_build.py` — container entry: `graphify extract` (when full, semantic, or no graph exists) or `graphify update` (incremental, code-only), then `graphify cluster-only` for report/HTML.

## Key behaviors

- Optional per project: `ccx open --tools both|graphify` includes it, and ccx remembers that (`Project.graph_enabled`). Commands call `project.require(GRAPH)`.
- `GRAPHIFY_OUT_DIR` default `graphify-out`; must stay inside repo, cannot be root/traversal/`.git`/`.opencode`/symlink.
- Code-only extraction makes no LLM calls; semantic extraction (`GRAPHIFY_SEMANTIC_EXTRACTION=true`) uses the inference endpoint.
- Graphify MCP server reads `graph.json` on launch; rebuilds while OpenCode is running may not be visible until MCP subprocess restarts.
- The graph watcher is ccx's combined watcher (`src/ccx/context/watch.py`); do not install Graphify's own watch/git hooks.
- Export/import copies only `.json`, `.md`, `.html` graph files; refuses symlinks; remaps `source_mount` paths.

## Review checklist for graph changes

- [ ] No `claude_context`/`semantic` import in `src/ccx/context/graph/`.
- [ ] Output path validated with `safe_child` / `require_owned`.
- [ ] Read-only tools use `READ_TOOLS`; mutation tools (`extract`, `update`, `clear`) require approval.
- [ ] `graphify extract` runs for `--full`, semantic mode, or a missing graph; otherwise `graphify update`. `--force` skips Graphify's cache, so only `--full` and the first semantic build after code-only ones pass it.

## Query examples

- `ccx graph-query <path> "authentication"` — structural question answered from `graph.json`.
- `ccx graph-status <path>` — node/edge counts, last built (no container needed).
- Graph god nodes / communities via `get_node`, `get_community`, `god_nodes`, `shortest_path`.
