# tests/

Unit and contract tests for all of `src/ccx/`, one flat folder. The default suite needs no Docker, network or
model service. `.opencode/skills/ccx-testing/SKILL.md` says what each file covers, and
`docs/verification.md` lists the variables of the opt-in tests.

## Shared helpers

- `conftest.py` has the fixtures `settings`, `project`, `runner` and `container_env`, and the helpers
  `FakeRunner`, `StubAgent`, `configured` and `write_bundle`.
- Some helpers live in test files and are imported from there: `ScriptedRunner`, `app_for` and `GOOD` in
  `test_service_network.py`, `snapshot` in `test_updates.py`, `write` in `test_overrides.py`.
- `fixtures/` holds a small GitLab, stub MCP servers and a scripted model.

## Rules

- Patch a name where it is used, not where it is defined: `ccx.app.service.SubprocessRunner`, not
  `ccx.process.SubprocessRunner`. If you move a module, update these strings too. mypy and ty do not see them.
- A fixture in `conftest.py` replaces `ccx.network.models.fetch_models` and turns menus off, so commands ask
  typed questions. Only `test_tui.py` presses real keys.
- Do not start Docker or use the network in a unit test. Give the adapter a `FakeRunner` and check the
  arguments. A few files run real local tools, such as Git in `test_gitlab.py`.
- A new command goes into `test_cli_help_all_required_commands` in `test_service_cli.py`.
- `test_guides.py` runs the commands and resolves the links in `docs/guides/`. Change both together.
- Tests that need Docker, Graphify or Milvus must skip unless their variable is set.

## Running

The suite takes minutes in one process. For a quick answer, run the files of the package that you changed;
its `CLAUDE.md` names them. Run `./scripts/test.sh` before you finish.
