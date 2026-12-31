# src/ccx/cli/

Parses commands, asks questions and prints. Decisions about a project, Docker calls and file formats belong in
`app/` or the package that owns them.

## Modules

- `commands.py`: all Click commands. They parse, call `Application` or another package, and print.
- `questions.py`: the questions of `ccx open`. `Application.open` gets these `ask_*` functions as callbacks.
- `agent_editor.py`: the table of `ccx agents`. `Draft` holds the changes until the user saves them.
- `tui.py`: how questions look: `choose` (menu), `table` and `text`. It knows nothing about ccx, so do not
  import other ccx modules there.

## Commands

- Add a new top-level command to `test_cli_help_all_required_commands` in `tests/test_service_cli.py`. If it
  needs the container, add it also to `test_commands_need_a_running_container`.
- `@pass_app` loads and validates the settings and creates an `Application`. Commands that only read or edit
  files, such as `config show`, `deps status`, `plugin` and `agents`, take the home with `@click.pass_obj`, so
  that they do not need valid settings.
- Call `project.require(SEMANTIC)` or `project.require(GRAPH)` before work that needs a tool, and
  `app.require_running(project)` before work in the container.
- Commands that delete or replace data ask with `click.confirm`, unless `--yes` is given. The clear commands and
  `import` also refuse to run while the watcher does.
- Raise `CcxError` for failures. `Commands.invoke` turns it into one clean line.

## Questions

- Ask through `tui.py`. A question must work as a menu and typed: `tui.available()` is false without a usable
  terminal. Only `tui.table` has no typed form, so `ask_agents` in `agent_editor.py` uses `edit_typed` instead.
- In `open_project`, ask only if `can_ask` is true. Otherwise pass `None` as the callback, and `Application`
  decides.
- Leave out the default if Enter alone must not decide, such as for a deletion, a rebuild or permissions.
- Esc raises `tui.Back`, a kind of `click.Abort`. Ctrl+C raises a plain `Abort`. Catch `Back` first if Esc
  should only go one step back.
- Callbacks for `Application.open` do not raise `Abort`. They return the answer that cancels, so that
  `Application` can say what was changed.
- Import `prompt_toolkit` only inside the functions that ask, because most commands ask nothing.
- Never parse the text of an option as markup. Names can come from a repository or a server.

## The end of `ccx open`

After a terminal session, `open_project` always releases the shared agents. Without `--keep-alive`, it also stops
the watcher and removes the containers. With the GUI it returns at once, so `ccx close` does this instead.

## Checks

```bash
uv run --no-sync pytest tests/test_service_cli.py  # commands and their questions
uv run --no-sync pytest tests/test_tui.py          # menus with real keys; other tests type the answers
uv run --no-sync pytest tests/test_guides.py       # commands in docs/guides/
```

The questions about permissions, conflicts and tools are also in `tests/test_permissions.py`,
`tests/test_overrides.py`, `tests/test_conflicts.py` and `tests/test_tools.py`.

New options go into `docs/reference.md`. See "Boundaries" in `docs/architecture.md`, and
`.opencode/skills/ccx-service-cli/SKILL.md` for the list of commands.
