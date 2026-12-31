# src/ccx/app/

`Application` puts the other packages together into what a user does with a project: open, refresh, close,
verify. How Docker, OpenCode, the network or the context tools work belongs in their packages.

## Modules

- `service.py`: `Application`, which opens, refreshes and closes projects. Work that needs the operation lock
  or combines the adapters belongs here.
- `decisions.py`: whether an option, a remembered choice or an answer decides about permissions and the
  repository's OpenCode config. Only `remember_config` writes, and its caller holds
  `operation.lock`.
- `model_limits.py`: compares context and output limits with the inference server, after the containers run.
- `verification.py`: the checks of `ccx verify`. `docs/verification.md` lists them.
- `updates.py`: finds what an older ccx generated. Only `record` writes, and `generated.json` holds shipped
  defaults only, never the user's values.
- `inspection.py`: the report of `ccx config show`. `display` hides every value that it does not know.
- `dependencies.py`: the report of `ccx deps status`, and the checks of the user's Dockerfile before a build.

`decisions.py`, `model_limits.py` and `verification.py` are functions that get what they need as arguments, and
do not import `service.py`. Pass `Application.settings`, not `Docker.settings`: only the first has the resolved
model.

The two reports must not create `Docker`, contact a service or write to the home.

## `Application` never prompts

It takes `on_*` callbacks from the CLI and gets `None` if nobody can answer. Then it uses a safe default and
prints a note, or raises an error that names the option to use. Data is never deleted without an answer.
Print notes to stderr, because many commands print JSON to stdout.

## What `open` does, in order

1. Resolves the project, its tools and its interface, and checks what can fail early.
2. Asks: update, data of removed tools, repository config, permissions, looser repository rules. Nothing is
   written before these answers, because "cancel" promises that nothing was changed.
3. Installs the templates, and takes `operation.lock`.
4. Saves the answers, so that a later error does not cause the same questions. Loads the policy and the models.
5. Writes the agent's files. With Claude Context, starts Milvus and creates the credentials. Then writes the
   proxy files and calls `Docker.ensure`.
6. Saves `project.json`, and only then deletes the data of removed tools.
7. Releases the lock, checks the model limits and the embedding model, and refreshes.

- An existing `project.json` is saved only after the containers run, because it must describe what is running.
  A new project is saved earlier, so that `ccx close` works after a failed first open.
- An invalid policy must stop the open before any container changes.
- `_use` replaces the settings of `Application`, `Docker` and `ClaudeContext` together. Use it for changed
  settings; otherwise the stack hash can miss a new rule. Only the resolved model is set on `Application` alone.

## Locks

- `operation.lock` in the project's state covers open, refresh, deleting the data of removed tools, and changes
  with `ccx agents` and `ccx plugin` (`editing()` in `opencode/plugins.py`).
  `refresh` and `clear_removed` take it themselves, so do not call them while you hold it. `clear` expects its
  caller to hold it.
- `open` and `close` refuse to run while the watcher does. For a GUI project, `close` stops the watcher.
- `end_session` stops the watcher before it removes the containers. If an index update is active, it keeps
  them: an interrupted update can force a full reindex.
- `index-dropped.json` marks a deletion that did not finish. Until it is gone, every refresh is a full build.

## Checks

```bash
uv run --no-sync pytest tests/test_service_cli.py tests/test_service_network.py  # open, refresh, verify
uv run --no-sync pytest tests/test_tools.py         # choice and removal of context tools
uv run --no-sync pytest tests/test_updates.py       # projects from an older ccx
uv run --no-sync pytest tests/test_dependencies.py  # deps status and build checks
```

See "Context tools", "Synchronization" and "Projects from an older ccx" in `docs/architecture.md`, and
`.opencode/skills/ccx-service-cli/SKILL.md` for the methods of `Application`.
