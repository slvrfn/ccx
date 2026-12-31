# src/ccx/opencode/

Everything that ccx generates for OpenCode, and how it treats a repository's own OpenCode config: permission
levels, agent roles, shared agents, imported plugins and EGM. Questions and printed answers belong in `cli/`, the
order of the steps of `ccx open` in `app/service.py`, and what the network allows in `network/`.

## Modules

- `overrides.py`: parses the repository's config into layers and finds where it loosens ccx's rules. `permissions.py`
  and `assignments.py` use its copy of OpenCode's rule matching.
- `egm.py`: connects the bundled Elephant-Goldfish Model. Its files are in `assets/egm/`.
- `permissions.py`: the table of levels, the roles, and the rules that follow from them.
- `plugins.py`: plugins that the user imports, with digests and a journal. Its `editing()` is the lock for every
  change to a project between sessions, also in `agent_files.py` and `assignments.py`.
- `agent_files.py`: renders the user's agents for one project. `Setup` says which agents and config a session gets.
- `compatibility.py`: notes about repository config that cannot work in the container. They never stop an open.
- `conflicts.py`: agents, default agent and folders that both sides have; the user's `Choice` becomes a `Setup`.
- `assignments.py`: which agents exist, and their level, roles, models and test files; what ccx remembers of them.
- `generated.py`: writes the OpenCode config, `runtime.env`, `CONTEXT.md`, and the skill and plugin `ccx-context`.

## Rules

**What wins.** OpenCode loads ccx's `opencode.json`, then the repository's config, then ccx's managed settings
(`agent/managed/`, read-only at `/etc/opencode`), and the last matching rule counts. So a default goes into
`opencode_config()`, and whatever a repository must not change into `managed_config()`. Managed role rules would
also undo stricter rules of the repository or the agent, so pass each exception through `_hold()`.

- Levels live in the one `TABLE`. A row may never be looser in a stricter level.
- Give managed rules only to agents that `inventory()` finds. OpenCode creates an agent from its rules, so EGM's
  reviewers get none: they would then exist without their guard.
- OpenCode replaces `{env:}` and `{file:}` in managed settings. Check names, patterns and models first
  (`PLAIN_NAME`, `check_pattern`, `_valid_model`).
- `overrides.py`, `compatibility.py` and `conflicts.py` only read, and nothing here runs code from the repository.
  So call `git` with `core.fsmonitor=false`. Print repository text through `quote()`, which escapes it.
- `runtime.env` and the managed settings are part of the stack hash. A value there that changes between opens
  recreates the containers and ends running sessions. `runtime.env` gets `DUMMY_KEY`, never a real key.

**Generated text.** `guidance()` goes into every user's project: put nothing about this repository there. The
skill and the plugin `ccx-context` repeat it. They are written to `<ccx home>/projects/<slug>/agent/opencode/`,
not to the repository, and hand edits do not survive the next open. Projects can leave out Claude Context or
Graphify, so generated text and servers follow `TOOL_CHOICES[project.tools]`. A command that needs a tool calls
`project.require(...)` first.

**Shared agents** are the user's copies of `assets/agents/*.md`; `assets/CLAUDE.md` has the rules for their text.
Each open renders them into the project's state. OpenCode finds them through a link in its global config folder,
which exists only for sessions (`Setup.shared`). A new agent needs a role in `AGENT_ROLES`.

**Imports.** `network/` must not import this package, because this package imports it. `egm.py` may import only
root modules: `plugins.py` needs `context/watch.py`, which needs `egm.py`. `ccx/agents.py` imports `generated.py`
inside a function, because `generated.py` imports `agents.py`.

**Pinned upstream.** The code here follows how OpenCode 2.6.7 behaves. After an upgrade of OpenCode or EGM, run
the Docker test below and update the version in the docstrings. OpenChamber must be upgraded with OpenCode, and
`assets/egm/` is generated: see `assets/CLAUDE.md`.

## Checks

```bash
uv run --no-sync pytest tests/test_permissions.py  # levels, roles, assignments
uv run --no-sync pytest tests/test_overrides.py tests/test_compatibility.py tests/test_conflicts.py
uv run --no-sync pytest tests/test_agent_files.py tests/test_plugins.py tests/test_egm.py
uv run --no-sync pytest tests/test_generated_docker.py tests/test_tools.py  # generated files; left-out tools
# Real OpenCode; needs Docker and the pinned OpenCode image, but no network:
CCX_RUN_DOCKER_TESTS=1 uv run --no-sync pytest tests/test_opencode_permissions.py
```

See `docs/architecture.md`, "OpenCode permissions" and "Elephant-Goldfish Model", and "OpenCode permissions" in
`.opencode/skills/ccx-review/SKILL.md`. `.opencode/skills/ccx-service-cli/SKILL.md` has the order of `ccx open`.
