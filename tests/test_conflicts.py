"""A repository whose OpenCode config conflicts with ccx's, and what the user can choose."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import click
import pytest
from click.testing import CliRunner

from ccx.app.service import Application
from ccx.cli.commands import cli
from ccx.cli.questions import ask_conflicts
from ccx.config import Settings
from ccx.errors import CcxError
from ccx.io import read_json
from ccx.opencode.agent_files import Setup
from ccx.opencode.conflicts import RECORD, Choice, Conflicts, find, next_setup
from ccx.project import Project
from tests.conftest import StubAgent
from tests.test_overrides import write
from tests.test_service_network import GOOD, ScriptedRunner, app_for
from tests.test_updates import snapshot

REVIEWER = {".opencode/agents/code-reviewer.md": "---\nmode: subagent\n---\nTheirs."}
OWN_START = {"opencode.json": {"default_agent": "own"}}


def check(settings: Settings, project: Project, files: dict[str, Any]) -> Conflicts:
    for name, content in files.items():
        write(project.path, name, content)
    return find(settings.home, project, "orchestrator")


# --- Finding conflicts ---


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"opencode.json": {"model": "x", "default_agent": "orchestrator"}},
        # These change ccx's agent. They do not define another one.
        {"opencode.json": {"agent": {"code-reviewer": {"model": "x", "mode": "all"}}}},
        {".opencode/agents/code-reviewer.md": "---\ndisable: true\n---\n"},
        {".opencode/agents/team/code-reviewer.md": "---\nmode: subagent\n---\nx"},
        {".opencode/agents/other.md": "x"},
        {"opencode.json": "{"},
    ],
)
def test_no_conflict(settings: Settings, project: Project, files: dict[str, Any]) -> None:
    found = check(settings, project, files)
    assert found.lines == () and found.digest == "" and not found.about_agents


@pytest.mark.parametrize(
    "files",
    [
        REVIEWER,
        {".opencode/agent/code-reviewer.md": "No header"},
        {".opencode/agents/x.md": "---\nname: code-reviewer\n---\nx"},
        {"opencode.json": {"agent": {"code-reviewer": {"prompt": "x"}}}},
        {"opencode.json": {"agents": {"code-reviewer": {"system": "x"}}}},
    ],
)
def test_an_agent_with_the_same_name(
    settings: Settings, project: Project, files: dict[str, Any]
) -> None:
    found = check(settings, project, files)
    (line,) = found.lines
    assert line.startswith(next(iter(files))) and line.endswith("shared agent code-reviewer")
    assert found.renames == (("code-reviewer", "ccx-code-reviewer"),)
    both = found.setup(Choice("both", "ccx"), True)
    assert both.renamed == {"code-reviewer": "ccx-code-reviewer"} and both.own
    assert both.start == "orchestrator"
    assert not found.setup(Choice("both", "repository"), True).own
    assert found.setup(Choice(), True).left_out == {"code-reviewer"}
    assert found.setup(Choice("repository"), True) == Setup()
    assert found.setup(Choice("ccx"), True) == Setup(True, repository=False)
    assert not found.setup(Choice("both", "ccx"), False).renamed  # Not a session.


def test_a_name_that_is_taken(settings: Settings, project: Project) -> None:
    taken = {".opencode/agents/ccx-orchestrator.md": "x", ".opencode/agents/orchestrator.md": "x"}
    found = check(settings, project, taken)
    assert found.renames == (("orchestrator", "ccx-ccx-orchestrator"),)
    assert found.setup(Choice("both", "ccx"), True).start == "ccx-ccx-orchestrator"


def test_another_default_agent(settings: Settings, project: Project) -> None:
    found = check(settings, project, OWN_START)
    assert found.lines == ("It starts with the agent own, ccx with orchestrator",)
    assert found.about_agents and not found.renames
    assert found.setup(Choice("both", "ccx"), True).start == "orchestrator"
    assert found.setup(Choice("both", "repository"), True).start == ""
    assert not find(settings.home, project, "").lines  # ccx has no default agent.


@pytest.mark.parametrize("name", [".opencode", ".opencode/agents"])
def test_links(settings: Settings, project: Project, tmp_path: Path, name: str) -> None:
    path = project.path / name
    path.parent.mkdir(exist_ok=True)
    (project.path / "team").mkdir()
    for target, readable in (("../" * name.count("/") + "team", True), (str(tmp_path), False)):
        path.symlink_to(target)
        (line,) = find(settings.home, project, "").lines
        assert line.startswith(f"{name} is a symbolic link to {target[:40]}")
        assert ("cannot read" in line) is not readable
        path.unlink()
    path.write_text("")
    assert find(settings.home, project, "").lines == (f"{name} is not a folder",)


def test_repository_text_cannot_control_the_terminal(settings: Settings, project: Project) -> None:
    found = check(settings, project, {"opencode.json": {"default_agent": "x\u001b[2J\ny"}})
    assert found.lines[0].isprintable()


# --- Opening a project ---


@pytest.fixture
def app(settings: Settings, project: Project) -> Application:
    for name, content in {**REVIEWER, **OWN_START, "AGENTS.md": "Guide"}.items():
        write(project.path, name, content)
    return app_for(settings, ScriptedRunner(GOOD))


def open_project(app: Application, project: Project, **options: Any) -> dict[str, Any]:
    options = {"shared_agents": True, **options}
    app.open(project.path, prepare_only=True, tools="none", **options)
    state = app.store.location(project)
    config = read_json(state / "agent/opencode.json")
    return {
        "managed": read_json(state / "agent/managed/opencode.json"),
        "ignored": "OPENCODE_CONFIG_PROJECT_DISABLE=1" in (state / "runtime.env").read_text(),
        "guide": f"{project.mount}/AGENTS.md" in config["instructions"],
        "files": {path.name for path in (state / "agent/opencode/agents").glob("*.md")},
    }


@pytest.mark.parametrize(
    ("choice", "own", "theirs", "start"),
    [
        (Choice("both", "ccx"), "ccx-code-reviewer", True, "orchestrator"),
        (Choice("both", "repository"), "ccx-code-reviewer", True, None),
        (Choice(), None, True, None),
        (Choice("ccx"), "code-reviewer", False, None),
        (Choice("repository"), None, True, None),
    ],
)
def test_open_uses_and_remembers_the_answer(
    app: Application,
    project: Project,
    capsys: pytest.CaptureFixture[str],
    choice: Choice,
    own: str | None,
    theirs: bool,
    start: str | None,
) -> None:
    before = snapshot(project.path)
    ask = Mock(return_value=choice)
    for _ in range(2):  # The second open uses the first answer.
        result = open_project(app, project, on_conflicts=ask)
        assert result["managed"].get("default_agent") == start
        assert result["ignored"] is result["guide"] is not theirs
        reviewers = {name for name in result["files"] if "code-reviewer" in name}
        assert reviewers == ({f"{own}.md"} if own else set())
        assert ("orchestrator.md" in result["files"]) is (choice.use != "repository")
        agents = result["managed"]["agents"]
        assert ("ccx-code-reviewer" in agents) is (own == "ccx-code-reviewer")
        assert "code-reviewer" in agents
    ask.assert_called_once()
    assert ask.call_args.args[1] is None
    assert choice.describe() in capsys.readouterr().err
    after = snapshot(project.path)
    assert {name: after[name] for name in before} == before
    assert not {name for name in after.keys() - before.keys() if ".opencode" in str(name)}


def test_a_new_conflict_is_asked_again(app: Application, project: Project) -> None:
    ask = Mock(return_value=Choice("both", "ccx"))
    open_project(app, project, on_conflicts=ask)
    write(project.path, ".opencode/agents/unrelated.md", "x")
    open_project(app, project, on_conflicts=ask)
    assert ask.call_count == 1
    write(project.path, ".opencode/agents/test-writer.md", "x")
    result = open_project(app, project, on_conflicts=ask)
    assert ask.call_count == 2 and "ccx-test-writer.md" in result["files"]


def test_a_conflict_after_an_update_is_asked_at_the_next_open(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(project.path, ".opencode/agents/added.md", "Theirs.")
    initialize = Application.initialize

    def update(self: Application, *args: Any, **kwargs: Any) -> None:
        initialize(self, *args, **kwargs)
        write(self.settings.home, "agents/added.md", "---\nmode: subagent\n---\nMine.")

    monkeypatch.setattr(Application, "initialize", update)
    ask = Mock(return_value=Choice("both", "ccx"))
    assert "ccx-added.md" in open_project(app, project, on_conflicts=ask)["files"]
    open_project(app, project, on_conflicts=ask)
    assert ask.call_count == 2 and "added" in ask.call_args.args[0].describe()
    open_project(app, project, on_conflicts=ask)
    assert ask.call_count == 2


def test_enforce_still_applies_without_the_repository(app: Application, project: Project) -> None:
    def policies(**options: Any) -> list[Any]:
        managed = open_project(app, project, repo_config="ccx", **options)["managed"]
        return managed["policies"]

    assert len(policies(repo_permissions="enforce")) > len(policies())


def test_cancelling_changes_nothing(app: Application, project: Project) -> None:
    before = snapshot(project.path)
    with pytest.raises(CcxError, match="nothing was changed"):
        open_project(app, project, on_conflicts=Mock(return_value=None))
    assert snapshot(project.path) == before
    assert not (app.store.location(project) / RECORD).exists()
    assert not (app.settings.home / "projects" / project.slug / "agent").exists()


def test_unattended_open_keeps_both(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    result = open_project(app, project)
    assert "code-reviewer.md" not in result["files"] and "orchestrator.md" in result["files"]
    assert "--repo-config" in capsys.readouterr().err
    record = app.store.location(project) / RECORD
    assert not record.exists()  # So that the next interactive open asks.
    open_project(app, project, on_conflicts=Mock(return_value=Choice("ccx")))
    assert open_project(app, project, shared_agents=False)["ignored"]
    assert read_json(record)["use"] == "ccx"


def test_options(app: Application, project: Project) -> None:
    ask = Mock(return_value=Choice("both", "repository"))
    result = open_project(app, project, repo_config="ccx", on_conflicts=ask)
    assert result["ignored"]
    result = open_project(app, project, agent_conflicts="ccx", on_conflicts=ask)
    assert "ccx-code-reviewer.md" in result["files"] and not result["ignored"]
    ask.assert_not_called()
    open_project(app, project, repo_config="both", on_conflicts=ask)  # Only the rest is a question.
    assert ask.call_args.args[1] == Choice("both")
    with pytest.raises(CcxError, match="needs --repo-config both"):
        open_project(app, project, repo_config="ccx", agent_conflicts="ccx")
    with pytest.raises(CcxError, match="OpenCode only"):
        open_project(app, project, repo_config="ccx", agent=StubAgent())


def test_the_repository_can_be_ignored_without_a_conflict(
    settings: Settings, project: Project
) -> None:
    write(project.path, "opencode.json", {"permission": {"bash": "allow"}, "model": "openai/x"})
    app = app_for(settings, ScriptedRunner(GOOD))
    for options in ({"repo_config": "ccx"}, {}):  # Its looser rules do not matter then.
        result = open_project(app, project, **options)
        assert result["ignored"] and "model" not in result["managed"]
    result = open_project(app, project, repo_config="both", repo_permissions="allow")
    assert not result["ignored"] and not (app.store.location(project) / RECORD).exists()


def test_other_commands_use_the_answer(app: Application, project: Project) -> None:
    open_project(app, project, repo_config="both", agent_conflicts="ccx")
    home = app.settings.home
    assert next_setup(home, project).own
    run = ["--home", str(home)]
    args = [*run, "agents", "list", "--project", str(project.path), "--json"]
    listed = CliRunner().invoke(cli, args)
    roles = {agent["name"]: agent["role"] for agent in json.loads(listed.stdout)["agents"]}
    assert roles["ccx-code-reviewer"] == "reviewer" and "code-reviewer" in roles
    shown = CliRunner().invoke(cli, [*run, "config", "show", str(project.path)]).output
    assert "both, agents: ccx" in shown


# --- The questions ---

RENAMES = (("code-reviewer", "ccx-code-reviewer"),)


@pytest.mark.parametrize(
    ("found", "given", "answers", "expected"),
    [
        (Conflicts(("x",), RENAMES), None, ["both", "ccx"], Choice("both", "ccx")),
        (Conflicts(("x",), RENAMES), None, ["both", "skip"], Choice()),
        (Conflicts(("x",), RENAMES), None, ["ccx"], Choice("ccx")),
        (Conflicts(("x",), RENAMES), None, ["repository"], Choice("repository")),
        (Conflicts(("x",), RENAMES), None, ["cancel"], None),
        (Conflicts(("x",), RENAMES), None, ["both", click.Abort()], None),
        (Conflicts(("x",), RENAMES), Choice(), ["repository"], Choice("both", "repository")),
        (Conflicts(("x",)), None, ["both"], Choice()),  # Only a link: no second question.
        (Conflicts(("x",), (), "a", "b"), None, ["both", "ccx"], Choice("both", "ccx")),
    ],
)
def test_questions(
    found: Conflicts, given: Choice | None, answers: list[Any], expected: Choice | None
) -> None:
    with patch("click.prompt", side_effect=answers) as prompt:
        assert ask_conflicts(found, given) == expected
    assert prompt.call_count == len(answers)
    assert not any("default" in call.kwargs for call in prompt.call_args_list)


def test_command_line(app: Application, project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = Mock(return_value=project)
    monkeypatch.setattr(Application, "open", opened)
    args = ["--home", str(app.settings.home), "open", str(project.path), "--no-interactive"]
    args += ["--tools", "none", "--repo-config"]
    assert CliRunner().invoke(cli, [*args, "both", "--agent-conflicts", "skip"]).exit_code == 0
    options = opened.call_args.kwargs
    assert (options["repo_config"], options["agent_conflicts"]) == ("both", "skip")
    assert options["on_conflicts"] is None
    assert CliRunner().invoke(cli, [*args, "cancel"]).exit_code == 2
