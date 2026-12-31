# src/ccx/

The root holds what every package shares: errors, files, processes, settings, project identity, and the
adapter API. It has no features of its own. New code goes into a package, not into the root.

## Root modules

- `errors.py`: `CcxError`, for failures that the user can act on. The CLI prints it as one line.
- `io.py`: atomic writes (mode 0600), JSON, and `safe_child`, which rejects traversal and symlinks. Use it
  for every path in the repository that comes from a setting.
- `process.py`: the `Runner` protocol. Errors must never contain the arguments or the environment, because
  these can hold secrets.
- `project.py`: `Project`, `ProjectStore`, and `TOOL_CHOICES`. The slug and the resource names come from the
  resolved path. `collection_name` copies the algorithm of the pinned Claude Context. Give a new field of
  `project.json` a default in `ProjectStore.resolve`, because older records do not have it.
- `config.py`: `Settings`: environment, then `.env`, then shipped defaults. Also installs the templates.
- `agents.py`: the API for other coding agents, and the built-in `OpenCode`. Unlike the other root modules,
  it imports from `network/` and `opencode/`.

## Packages

| Package | Imports from these packages |
| --- | --- |
| `cli/` | All host packages. Only `__main__.py` and the `ccx` script use it |
| `app/` | `opencode/`, `network/`, `containers/`, `context/` |
| `opencode/` | `network/`, `containers/openchamber.py`, `context/` (`watch.py`, `graph/serve.py`) |
| `containers/` | `network/`, `opencode/agent_files.py` |
| `context/` | `containers/docker.py`, `opencode/egm.py` |
| `network/` | `containers/openchamber.py` |
| `runtime/` | `context/` (`mcp_client.py`, `transfer.py`, `graph/output.py`, `graph/status.py`) |

Some host modules also take constants from `runtime/merge_request.py`.

- **No module cycles.** Packages import each other, but modules do not. The one exception is `agents.py` and
  `opencode/generated.py`; `OpenCode.configure` therefore imports the latter inside the function. To keep it
  so, `containers/openchamber.py` imports only root modules, `network/` imports nothing from `opencode/` or
  `context/`, and no package below `app/` imports `app/` at module level.
- **An `__init__.py` holds only a docstring** (and the version, in the root). An import there would run for
  every module of the package, which can close a cycle or bring host packages into the container.
- **Container code.** At import, `runtime/` and everything it imports may load only the standard library and
  `filelock`, because an image without a context tool has nothing else. Only `runtime/mcp_server.py` needs more:
  it uses `mcp`. Other packages are imported in the function that uses them.
  So `errors.py`, `io.py`, `process.py` and `project.py` must not import `config.py`, which needs `dotenv`.
  `test_container_modules_do_not_import_host_packages` in `tests/test_tools.py` checks the modules in its list.

## Paths that must not move

- `ccx.agents`, `ccx.config`, `ccx.errors`, `ccx.io` and `ccx.project`: `docs/agents.md` tells authors of
  third-party adapters to use them.
- `ccx.runtime.*`: `docker exec` names them. The Dockerfile names `merge_request`, and users may have edited
  their copy of it.
- `config.py`: `Settings.initialize` copies its own parent folder as the image's build context.

## Checks

```bash
uv run --no-sync pytest tests/test_config_project.py  # config, io, project
uv run --no-sync pytest tests/test_agents.py          # adapter API
uv run --no-sync pytest tests/test_tools.py           # context tools, imports of container code
```

After you move a module or add an import between packages, import the changed module alone in a new process,
such as `uv run --no-sync python -c "import ccx.opencode.generated"`. A test run can hide a cycle.

See "Boundaries" and "Context tools" in `docs/architecture.md`, and `.opencode/skills/ccx-codebase/SKILL.md`.
