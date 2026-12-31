# Requirements traceability

What ccx must do, where it is implemented, and how it is checked. See
[verification](verification.md) for how to run the checks.

| Requirement | Implementation | Verification |
| --- | --- | --- |
| Shared Milvus, MinIO, etcd for projects with claude-context; optional Attu | `src/ccx/assets/compose.yaml`, `Docker.platform_up` | Compose shape tests; live smoke required |
| Stable per-project isolation | `Project`, `ProjectStore`, Docker binds/volumes | Identity and command-contract tests |
| OpenCode as the default agent | Official version stage + matching npm release | Image version assertion; Docker build required |
| Other agents | `agents.py` adapter protocol; `ccx.agents` entry points | Adapter tests |
| Optional GUI for OpenCode with the same rules and isolation | `containers/openchamber.py`, `runtime/openchamber.py`, `Docker.start_relay`, `CCX_UI` in the Dockerfile | `test_openchamber.py`, with real containers if opted in; `ccx verify` |
| Separate inference and embedding services | `Settings`, `opencode/generated.py` | Config tests |
| Required CLI commands | `cli/commands.py` | CLI registration/help tests |
| First semantic index and incremental refresh | Python MCP facade and pinned JS seam | Facade tests; live Milvus smoke required |
| Full rebuild | `reindex --full` | Argument forwarding tests |
| No mixing of vectors from different embedding models | Probe in `runtime/state.py`; prompt in `ccx open` | Runtime, CLI, and import tests; optional semantic integration |
| Graph extraction and configurable output | `context/graph/`, `runtime/graph_build.py` | Command tests and optional real extraction |
| Context tools optional per project; absent ones leave no trace | `Project.tools`, `CCX_TOOLS` in the Dockerfile, `opencode/agent_files.py` | `test_tools.py`, `test_agent_files.py`; optional `test_opencode_permissions.py`; Docker smoke |
| Read-only Graphify tools auto-approved | Explicit permission allowlist | Permission tests |
| Agents stay within their purpose | Levels and roles in `opencode/permissions.py`, held by OpenCode's managed settings | `test_permissions.py`; optional `test_opencode_permissions.py` |
| Agent has no direct network route | Internal network, egress proxy, service gateway | Command and config tests; `ccx verify` |
| Egress limited to an allowlist | `network/policy.py`, `network/render.py`, baseline plus overlays | Policy tests; optional Squid/nginx parsing; `ccx verify` |
| Agent holds no real credentials | Gateway injection; placeholder keys in `runtime.env` | Config tests; `ccx verify` |
| Per-project Milvus access | `network/provision.py`: one database, role, and user each | Provisioner tests; `ccx verify` with two projects |
| Destructive operations approval | Click confirmations and OpenCode permissions | CLI/config tests |
| No periodic reindex by default | Upstream timer deliberately omitted | JS source contract; watcher opt-in tests |
| One debounced watcher for both backends | `context/watch.py`, `Application.refresh` | Debouncer/filter/lock tests |
| Persistent snapshots/state | Named HOME volume, project state | Docker command contract |
| Reviewed OpenCode plugins | `opencode/plugins.py`: snapshots, digests, journaled rendering | Plugin and guide tests |
| Shared OpenCode agents, with versions per project | `assets/agents/`, `opencode/agent_files.py`; links created and removed around a session | Link/unlink and rendering tests |
| Offline configuration and dependency reports | `app/inspection.py`, `app/dependencies.py` | Inspection and dependency tests |
| Export/import | Versioned ZIP, schema/rows, graph, metadata | Archive validation tests; live round-trip smoke |
| Corruption/path protections | Atomic writes, traversal checks, checksums | Negative security tests |
| Modularity and future maintenance | Protocols, adapters, locks, docs | Lint/type/unit checks; `scripts/check-pins.py` |

## Design decisions and limitations

The final container is Debian rather than the upstream Alpine runtime, with the
official release version checked at build time. This avoids incompatible binary
Python dependency builds. Dense-only Milvus storage is the tested export format.
MCP incremental indexing needs a small JavaScript seam because upstream internals
are TypeScript/JavaScript, not a Python API.

Watcher events include add, modify and delete through native watchfiles events.
Generated/cache directories are excluded. A refresh failure is recorded and
retried only after another quiet period. The default debounce is five seconds.

Imports do not blindly restore path-dependent Merkle caches. Search works after
import; the first refresh intentionally rebuilds semantic snapshots. There is
no guaranteed point-in-time transaction covering simultaneous semantic and graph
versions, no overwrite import, no remote object-store backup, and no malicious
multi-tenant isolation promise.

