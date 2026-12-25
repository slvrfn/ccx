import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import click
import pytest
from click.testing import CliRunner

from ccx.agents import Pi
from ccx.cli import ask_context_size, ask_output_limit, cli
from ccx.config import Settings
from ccx.errors import CcxError
from ccx.models import Catalog, Model
from ccx.process import Result
from ccx.project import Project
from ccx.provision import Credentials
from ccx.service import Application, ContextSize, OutputLimit
from tests.conftest import FakeRunner


def test_baseline(settings: Settings, project: Project, runner: FakeRunner) -> None:
    from ccx.generated import write_project_files

    run = CliRunner()
    args = ["--home", str(settings.home)]
    assert "open" in run.invoke(cli, args + ["--help"]).output
    assert run.invoke(cli, args + ["init"]).exit_code == 0
    template = settings.home / "Dockerfile"
    template.write_text("# custom")
    original = (settings.home / ".env").read_bytes()
    assert run.invoke(cli, args + ["init"]).exit_code == 0
    assert template.read_text() == "# custom" and (settings.home / ".env").read_bytes() == original
    assert json.loads(run.invoke(cli, args + ["env", "check"]).output) == {
        "missing": [],
        "unknown_or_stale": [],
    }
    with (
        patch("ccx.service.is_running", return_value=True),
        pytest.raises(CcxError, match="watcher"),
    ):
        Application(settings, runner).open(project.path)
    assert not runner.calls
    native = project.path / ".opencode/plugins/own.js"
    native.parent.mkdir(parents=True)
    native.write_text("mine")
    settings.values["INFERENCE_MODEL"] = "fixture"
    for name, agent in [("pi", Pi()), ("opencode", None)]:
        state = settings.home / name
        server = {"command": ["demo"], "timeout": 1000}
        write_project_files(settings, project, state, server, server, agent)
        assert (state / "agent/opencode/plugins/ccx-context.js").exists() == (name == "opencode")
        assert native.read_text() == "mine"


def test_inspection(tmp_path: Path, project: Project, runner: FakeRunner) -> None:
    home = tmp_path / "new home"
    args = ["--home", str(home), "config", "show", str(project.path), "--json"]
    run = CliRunner()
    env = {
        "CCX_HOME": str(tmp_path),
        "CCX_POLICY_DIR": str(tmp_path / "extra rules"),
        "GRAPHIFY_ENABLED": "false",
    }
    with patch("ccx.cli.Application", side_effect=AssertionError):
        result = run.invoke(cli, args, env=env)
    report = json.loads(result.stdout)
    assert report["home"] == str(home) and not home.exists() and not runner.calls
    assert report["settings"]["GRAPHIFY_ENABLED"]["source"] == "environment"
    assert env["CCX_POLICY_DIR"] in result.output
    home.mkdir()
    (home / ".env").write_text(
        "GRAPHIFY_ENABLED=true\nUNKNOWN=SENTINEL\nGRAPHIFY_OUT_DIR=../SENTINEL\nINFERENCE_API_BASE_URL=https://host/?key=SENTINEL"
    )
    before = list(home.rglob("*"))
    for tail in (args, args[:-1], args[:2] + ["env", "check"]):
        result = run.invoke(cli, tail, env=env)
        assert (
            result.exit_code == 1
            and "SENTINEL" not in result.output
            and "GRAPHIFY_OUT_DIR" in result.stderr
        )
    assert run.invoke(cli, args[:2] + ["open", "--help"]).exit_code == 0
    assert before == list(home.rglob("*"))


def application(settings: Settings, runner: FakeRunner) -> Application:
    app = Application(settings, runner)
    app.docker.inspect_running = Mock(return_value=True)
    app.semantic.build = Mock(return_value={"indexed": True})
    app.graph.build = Mock(return_value={"nodes": 3})
    return app


def test_refresh_calls_both(settings: Settings, runner: FakeRunner, project: Project) -> None:
    app = application(settings, runner)
    result = app.refresh(project, full=True)
    assert set(result) == {"semantic", "graph"}
    app.semantic.build.assert_called_once_with(project, full=True)
    app.graph.build.assert_called_once_with(project, full=True)


def test_graph_failure_does_not_skip_semantic(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = application(settings, runner)
    app.graph.build.side_effect = CcxError("parser error")
    with pytest.raises(CcxError, match="graph: parser error"):
        app.refresh(project)
    app.semantic.build.assert_called_once()


def test_semantic_failure_does_not_skip_graph(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = application(settings, runner)
    app.semantic.build.side_effect = CcxError("endpoint offline")
    with pytest.raises(CcxError, match="semantic"):
        app.refresh(project)
    app.graph.build.assert_called_once()


def test_no_graph_only_updates_semantic(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = application(settings, runner)
    project = Project(project.path, project.slug, False)
    app.refresh(project)
    app.graph.build.assert_not_called()
    with pytest.raises(CcxError, match="disabled"):
        app.refresh(project, graph_only=True)


def test_graph_only_does_not_touch_semantic(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = application(settings, runner)
    app.refresh(project, graph_only=True)
    app.semantic.build.assert_not_called()
    app.graph.build.assert_called_once()


def test_stopped_container_fails_cleanly(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = application(settings, runner)
    app.docker.inspect_running.return_value = False
    with pytest.raises(CcxError, match="not running"):
        app.refresh(project)


def _docker_rm_calls(runner: FakeRunner) -> list[str]:
    """Return the args vectors of every `docker rm` the FakeRunner recorded."""
    vectors: list[list[str]] = []
    for call in runner.calls:
        if call[0:2] == ["docker", "rm"]:
            vectors.append(call)
    return vectors


class _ContainerGoneRunner(FakeRunner):
    """FakeRunner where `docker ps` lists the container for the two initial
    removal lookups and reports it gone afterwards, as a finished rm would."""

    def __init__(self, container: str) -> None:
        super().__init__()
        self.container = container
        self.ps_calls = 0

    def run(self, args: Any, **kwargs: Any) -> Result:
        self.calls.append(list(args))
        self.environments.append(kwargs.get("env"))
        if list(args[:2]) == ["docker", "ps"]:
            self.ps_calls += 1
            visible = self.ps_calls <= 2
            return Result(stdout=(self.container + "\n") if visible else "")
        return self.response


def test_interactive_exit_removes_project_container(settings: Settings, project: Project) -> None:
    """Calling docker.remove after `/exit` tears down the managed container, keeping the
    data volume intact. The lookups find the container, the rm removes it, and the
    poll confirms it is gone, so exactly one `docker rm` runs."""
    runner = _ContainerGoneRunner(project.container)
    app = application(settings, runner)
    app.docker.remove(project)

    removal_vectors = _docker_rm_calls(runner)
    assert removal_vectors == [["docker", "rm", "-f", project.container]]
    # Removal references the container, never the project data volume.
    assert project.volume not in removal_vectors[0]


def test_interactive_no_exit_never_removes_container(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    """A non-interactive run never issues a `docker rm` for the container."""
    application(settings, runner)
    # docker.remove is never called
    removal_vectors = _docker_rm_calls(runner)
    assert removal_vectors == []


def test_cli_help_all_required_commands(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["--home", str(tmp_path), "--help"])
    assert result.exit_code == 0
    for command in (
        "init",
        "open",
        "reindex",
        "build-graph",
        "graph-query",
        "graph-status",
        "status",
        "watch",
        "clear-index",
        "clear-graph",
        "import",
        "export",
        "env",
        "platform",
        "policy",
        "close",
        "verify",
    ):
        assert command in result.output


def test_cli_init_and_env_check(tmp_path: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(cli, ["--home", str(tmp_path), "init"]).exit_code == 0
    result = runner.invoke(cli, ["--home", str(tmp_path), "env", "check"])
    assert result.exit_code == 0
    assert '"missing": []' in result.output


def test_cli_full_reindex_requires_approval(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli, ["--home", str(tmp_path), "reindex", ".", "--full"], input="n\n"
    )
    assert result.exit_code == 1
    assert "Aborted" in result.output


def test_link_shared_agents_delegates_to_generated(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = Application(settings, runner)
    expected_state = app.store.directory(project)
    with patch("ccx.service.link_shared_agents") as mock_link:
        app.link_shared_agents(project)
    mock_link.assert_called_once_with(settings, project, expected_state)


def test_unlink_shared_agents_delegates_to_generated(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = Application(settings, runner)
    expected_state = app.store.directory(project)
    with patch("ccx.service.unlink_shared_agents") as mock_unlink:
        app.unlink_shared_agents(project)
    mock_unlink.assert_called_once_with(expected_state, project)


def _invoke_open(
    settings: Settings,
    project: Project,
    *,
    no_interactive: bool = False,
    keep_alive: bool = False,
) -> Any:
    args = ["--home", str(settings.home), "open", str(project.path)]
    if no_interactive:
        args.append("--no-interactive")
    if keep_alive:
        args.append("--keep-alive")
    return CliRunner().invoke(cli, args)


@patch("ccx.cli.Application")
def test_open_links_shared_agents_before_interactive(
    mock_app_class: Mock, settings: Settings, project: Project
) -> None:
    app = Mock()
    app.open.return_value = project
    mock_app_class.return_value = app

    result = _invoke_open(settings, project)
    assert result.exit_code == 0, result.output

    app.open.assert_called_once()
    names = [call[0] for call in app.mock_calls]
    assert names.index("link_shared_agents") < names.index("docker.interactive")
    app.docker.interactive.assert_called_once_with(project, ["opencode", project.mount])
    app.unlink_shared_agents.assert_called_once_with(project)
    app.end_session.assert_called_once_with(project)


@pytest.mark.parametrize("keep_alive", [False, True])
@patch("ccx.cli.Application")
def test_open_unlinks_shared_agents_after_interactive(
    mock_app_class: Mock,
    settings: Settings,
    project: Project,
    keep_alive: bool,
) -> None:
    app = Mock()
    app.open.return_value = project
    mock_app_class.return_value = app

    result = _invoke_open(settings, project, keep_alive=keep_alive)
    assert result.exit_code == 0, result.output

    app.link_shared_agents.assert_called_once_with(project)
    app.docker.interactive.assert_called_once_with(project, ["opencode", project.mount])
    app.unlink_shared_agents.assert_called_once_with(project)
    if keep_alive:
        app.end_session.assert_not_called()
    else:
        app.end_session.assert_called_once_with(project)


@patch("ccx.cli.Application")
def test_open_reports_busy_watcher_on_exit(
    mock_app_class: Mock, settings: Settings, project: Project
) -> None:
    app = mock_app_class.return_value
    app.open.return_value = project
    app.end_session.return_value = False

    result = _invoke_open(settings, project)
    assert result.exit_code == 0, result.output
    assert f"ccx close {project.slug}" in result.stderr


def test_end_session_stops_watcher_before_containers(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = Application(settings, runner)
    steps: list[str] = []
    with (
        patch("ccx.service.stop_watcher", side_effect=lambda _: steps.append("stop")),
        patch.object(app.docker, "remove", side_effect=lambda _: steps.append("remove")),
    ):
        assert app.end_session(project)
    assert steps == ["stop", "remove"]


def test_end_session_keeps_containers_while_watcher_is_busy(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = Application(settings, runner)
    with (
        patch("ccx.service.stop_watcher", side_effect=CcxError("busy")),
        patch.object(app.docker, "remove") as remove,
    ):
        assert not app.end_session(project)
    remove.assert_not_called()


@patch("ccx.cli.Application")
def test_open_no_interactive_skips_agent_sync(
    mock_app_class: Mock, settings: Settings, project: Project
) -> None:
    app = Mock()
    app.open.return_value = project
    mock_app_class.return_value = app

    result = _invoke_open(settings, project, no_interactive=True)
    assert result.exit_code == 0, result.output

    app.link_shared_agents.assert_not_called()
    app.docker.interactive.assert_not_called()
    app.unlink_shared_agents.assert_not_called()


REASON = "The embedding endpoint now returns different vectors."


@pytest.fixture
def changed(settings: Settings, runner: FakeRunner) -> Application:
    app = application(settings, runner)
    app.docker.exec = Mock(return_value=Result(stdout=json.dumps({"change": REASON})))
    app.docker.remove = Mock()
    app.graph.build = Mock(return_value={"exists": True})
    return app


def test_open_refreshes_normally_when_embedding_matches(
    changed: Application, project: Project
) -> None:
    changed.docker.exec.return_value = Result(stdout=json.dumps({"change": None}))
    decide = Mock()
    changed.refresh_on_open(project, decide)
    decide.assert_not_called()
    changed.semantic.build.assert_called_once_with(project, full=False)


def test_open_leaves_endpoint_errors_to_the_refresh(changed: Application, project: Project) -> None:
    changed.docker.exec.side_effect = CcxError("Cannot reach the embedding endpoint")
    changed.refresh_on_open(project, None)
    changed.semantic.build.assert_called_once_with(project, full=False)


def test_open_without_a_decision_fails(changed: Application, project: Project) -> None:
    with pytest.raises(CcxError, match="--reindex-on-change") as caught:
        changed.refresh_on_open(project, None)
    assert REASON in str(caught.value)
    changed.semantic.build.assert_not_called()


def test_open_rebuild_forces_only_the_semantic_index(
    changed: Application, project: Project
) -> None:
    changed.refresh_on_open(project, lambda reason: "rebuild")
    changed.semantic.build.assert_called_once_with(project, full=True)
    changed.graph.build.assert_called_once_with(project, full=False)


def test_open_skip_refreshes_only_the_graph(changed: Application, project: Project) -> None:
    changed.refresh_on_open(project, lambda reason: "skip")
    changed.semantic.build.assert_not_called()
    changed.graph.build.assert_called_once_with(project, full=False)


def test_open_skip_without_graph_refreshes_nothing(changed: Application, project: Project) -> None:
    changed.refresh_on_open(replace(project, graph_enabled=False), lambda reason: "skip")
    changed.semantic.build.assert_not_called()
    changed.graph.build.assert_not_called()


@pytest.mark.parametrize("was_running", [False, True])
def test_open_cancel_keeps_index_and_removes_only_new_containers(
    changed: Application, project: Project, was_running: bool
) -> None:
    with pytest.raises(CcxError, match="unchanged"):
        changed.refresh_on_open(project, lambda reason: "cancel", was_running=was_running)
    assert changed.docker.remove.called is not was_running
    changed.semantic.build.assert_not_called()


@pytest.mark.parametrize("prepare_only", [False, True])
def test_prepare_only_skips_the_embedding_check(
    settings: Settings, runner: FakeRunner, project: Project, prepare_only: bool
) -> None:
    app = Application(settings, runner, Mock())
    app.provisioner.provision.return_value = Credentials("ccx_x:secret", "ccx_x")
    app.docker.ensure = Mock()
    app.refresh_on_open = Mock()
    app.open(project.path, prepare_only=prepare_only)
    assert app.refresh_on_open.called is not prepare_only


def _open_with_change(
    settings: Settings, project: Project, args: list[str], *, terminal: bool, answer: str = ""
) -> tuple[Any, list[str], Mock]:
    """Run ccx open against an app that reports a change if it was given a callback."""
    decisions: list[str] = []

    def fake_open(path: Path, **kwargs: Any) -> Project:
        decide = kwargs["on_embedding_change"]
        decisions.append(decide(REASON) if decide else "none")
        return project

    with (
        patch("ccx.cli.Application") as ctor,
        patch("ccx.cli.has_terminal", return_value=terminal),
        patch("ccx.cli.watch.start") as start,
    ):
        ctor.return_value.settings = settings
        ctor.return_value.open.side_effect = fake_open
        command = ["--home", str(settings.home), "open", str(project.path), *args]
        result = CliRunner().invoke(cli, command, input=answer)
    return result, decisions, start


@pytest.mark.parametrize("answer", ["rebuild", "skip", "cancel"])
def test_cli_prompts_in_a_terminal(settings: Settings, project: Project, answer: str) -> None:
    # A bare Enter asks again rather than choosing for the user.
    result, decisions, _ = _open_with_change(
        settings, project, [], terminal=True, answer=f"\n{answer}\n"
    )
    assert decisions == [answer]
    assert REASON in result.output


def test_cli_end_of_input_cancels(settings: Settings, project: Project) -> None:
    _, decisions, _ = _open_with_change(settings, project, [], terminal=True, answer="\n")
    assert decisions == ["cancel"]


@pytest.mark.parametrize("args,terminal", [([], False), (["--no-interactive"], True)])
def test_cli_never_prompts_unattended(
    settings: Settings, project: Project, args: list[str], terminal: bool
) -> None:
    result, decisions, _ = _open_with_change(settings, project, args, terminal=terminal)
    assert decisions == ["none"]
    assert "Choose" not in result.output


@pytest.mark.parametrize("args,terminal", [([], True), (["--no-interactive"], False)])
def test_cli_reindex_on_change_does_not_ask(
    settings: Settings, project: Project, args: list[str], terminal: bool
) -> None:
    result, decisions, _ = _open_with_change(
        settings, project, [*args, "--reindex-on-change"], terminal=terminal
    )
    assert decisions == ["rebuild"]
    assert "Choose" not in result.output


@pytest.mark.parametrize("answer,starts", [("rebuild", True), ("skip", False)])
def test_cli_skip_does_not_start_a_watcher(
    settings: Settings, project: Project, answer: str, starts: bool
) -> None:
    result, _, start = _open_with_change(
        settings, project, ["--watch"], terminal=True, answer=f"{answer}\n"
    )
    assert start.called is starts
    assert ("Watcher not started" in result.output) is not starts


def _size_app(settings: Settings, runner: FakeRunner, state: str, **sizes: Any) -> Application:
    settings.values["INFERENCE_MODEL"] = "org/m"
    app = Application(settings, runner, Mock())
    app.docker = Mock()
    result = {"state": state, "model": "org/m", "stored": None, "server": None, **sizes}
    app.docker.exec.return_value = Result(json.dumps(result))
    return app


def _size_commands(app: Application) -> list[list[str]]:
    return [call.args[1][2:] for call in app.docker.exec.call_args_list]


@pytest.mark.parametrize("chosen", [100, 200])
def test_context_size_mismatch_stores_the_choice(
    settings: Settings, runner: FakeRunner, project: Project, chosen: int
) -> None:
    app = _size_app(settings, runner, "mismatch", stored=100, server=200)
    decide = Mock(return_value=chosen)
    app.check_context_size(project, decide, ask=False)
    decide.assert_called_once_with(ContextSize("org/m", 100, 200))
    assert _size_commands(app) == [["check", "org/m"], ["set", "org/m", str(chosen), "200"]]


@pytest.mark.parametrize("ask", [False, True])
def test_context_size_missing_asks_only_for_bifrost(
    settings: Settings, runner: FakeRunner, project: Project, ask: bool
) -> None:
    app = _size_app(settings, runner, "missing")
    decide = Mock(return_value=300)
    app.check_context_size(project, decide, ask=ask)
    assert decide.called is ask
    assert (["set", "org/m", "300"] in _size_commands(app)) is ask


@pytest.mark.parametrize("was_running", [False, True])
def test_context_size_cancel_removes_only_new_containers(
    settings: Settings, runner: FakeRunner, project: Project, was_running: bool
) -> None:
    app = _size_app(settings, runner, "mismatch", stored=100, server=200)
    with pytest.raises(CcxError, match="Cancelled"):
        app.check_context_size(project, lambda size: None, ask=False, was_running=was_running)
    assert app.docker.remove.called is not was_running
    assert _size_commands(app) == [["check", "org/m"]]


@pytest.mark.parametrize("state", ["mismatch", "kept"])
def test_context_size_unattended_only_notifies(
    settings: Settings,
    runner: FakeRunner,
    project: Project,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    app = _size_app(settings, runner, state, stored=100, server=200)
    app.check_context_size(project, None, ask=False)
    error = capsys.readouterr().err
    assert "100" in error and "200" in error
    assert _size_commands(app) == [["check", "org/m"]]


def test_context_size_check_never_blocks_opening(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = _size_app(settings, runner, "ok")
    app.docker.exec.side_effect = CcxError("failed")
    app.check_context_size(project, None, ask=True)
    settings.values["INFERENCE_MODEL"] = ""
    app.docker.exec.reset_mock()
    app.check_context_size(project, None, ask=True)
    app.docker.exec.assert_not_called()


@pytest.mark.parametrize(
    "size,answer,expected",
    [
        (ContextSize("m", 200, 100), "\nserver\n", 100),
        (ContextSize("m", 200, 100), "stored\n", 200),
        (ContextSize("m", 200, 100), "cancel\n", None),
        (ContextSize("m", 200, 100), "", None),
        (ContextSize("m", None, None), "0\nabc\n5000\n", 5000),
        (ContextSize("m", None, None), "", None),
    ],
)
def test_cli_context_size_prompt(size: ContextSize, answer: str, expected: int | None) -> None:
    results: list[int | None] = []
    command = click.command()(lambda: results.append(ask_context_size(size)))
    CliRunner().invoke(command, input=answer)
    assert results == [expected]


@pytest.mark.parametrize("args,terminal", [([], True), (["--no-interactive"], True), ([], False)])
def test_cli_context_size_callback_needs_a_terminal(
    settings: Settings, project: Project, args: list[str], terminal: bool
) -> None:
    with (
        patch("ccx.cli.Application") as ctor,
        patch("ccx.cli.has_terminal", return_value=terminal),
        patch("ccx.cli.watch.start"),
    ):
        ctor.return_value.open.return_value = project
        CliRunner().invoke(cli, ["--home", str(settings.home), "open", str(project.path), *args])
        kwargs = ctor.return_value.open.call_args.kwargs
    expected = terminal and not args
    assert (kwargs["on_context_size"] is ask_context_size) is expected
    assert (kwargs["on_output_limit"] is ask_output_limit) is expected


OUTPUT = {"stored": 1000, "outputDefault": 500, "askOutput": True}


def test_output_limit_is_asked_after_the_context_size(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = _size_app(settings, runner, "missing")
    first = app.docker.exec.return_value
    second = Result(json.dumps({"state": "ok", "server": None, **OUTPUT}))
    app.docker.exec.side_effect = [first, Result(), second, Result()]
    output = Mock(return_value=700)
    app.check_context_size(project, lambda size: 1000, output, ask=True)
    output.assert_called_once_with(OutputLimit("org/m", 1000, 500))
    assert [command[0] for command in _size_commands(app)] == [
        "check",
        "set",
        "check",
        "set-output",
    ]
    assert _size_commands(app)[-1] == ["set-output", "org/m", "700"]


@pytest.mark.parametrize("ask,terminal", [(False, True), (True, False)])
def test_output_limit_not_asked(
    settings: Settings, runner: FakeRunner, project: Project, ask: bool, terminal: bool
) -> None:
    app = _size_app(settings, runner, "ok", **OUTPUT)
    output = Mock()
    app.check_context_size(project, None, output if terminal else None, ask=ask)
    output.assert_not_called()
    assert _size_commands(app) == [["check", "org/m"]]


def test_output_limit_cancel(settings: Settings, runner: FakeRunner, project: Project) -> None:
    app = _size_app(settings, runner, "ok", **OUTPUT)
    with pytest.raises(CcxError, match="Cancelled"):
        app.check_context_size(project, None, lambda limit: None, ask=True)
    app.docker.remove.assert_called_once_with(project)
    assert _size_commands(app) == [["check", "org/m"]]


@pytest.mark.parametrize("answer,expected", [("\n", 500), ("1000\n0\nx\n999\n", 999), ("", None)])
def test_cli_output_limit_prompt(answer: str, expected: int | None) -> None:
    results: list[int | None] = []
    limit = OutputLimit("m", 1000, 500)
    command = click.command()(lambda: results.append(ask_output_limit(limit)))
    CliRunner().invoke(command, input=answer)
    assert results == [expected]


@pytest.mark.parametrize("failing,expected", [("set", 2), ("set-output", 4)])
def test_failed_save_does_not_block_opening(
    settings: Settings,
    runner: FakeRunner,
    project: Project,
    capsys: pytest.CaptureFixture[str],
    failing: str,
    expected: int,
) -> None:
    app = _size_app(settings, runner, "missing")
    first = app.docker.exec.return_value
    second = Result(json.dumps({"state": "ok", "server": None, **OUTPUT}))
    results = iter([first, second])

    def execute(project: Project, args: list[str]) -> Result:
        if args[2] == failing:
            raise CcxError("disk full")
        return next(results) if args[2] == "check" else Result()

    app.docker.exec.side_effect = execute
    app.check_context_size(project, lambda size: 1000, lambda limit: 700, ask=True)
    assert "was not saved: disk full" in capsys.readouterr().err
    assert len(_size_commands(app)) == expected
    app.docker.remove.assert_not_called()


def test_gateway_config_does_not_depend_on_agent_or_detection(
    settings: Settings, runner: FakeRunner, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different config would recreate the containers and end a running session."""
    settings.values["INFERENCE_MODEL"] = "m"
    configs = set()
    for agent in (None, Pi()):
        for bifrost in (True, False):
            catalog = Catalog((Model("m"),), bifrost)
            monkeypatch.setattr("ccx.models.fetch_models", lambda settings, c=catalog: c)
            app = Application(settings, runner, Mock())
            app.provisioner.provision.return_value = Credentials("ccx_x:secret", "ccx_x")
            app.docker.ensure = Mock()
            app.open(project.path, agent=agent, prepare_only=True)
            gateway = app.docker.ensure.call_args.kwargs["gateway"]
            configs.add((gateway / "nginx.conf").read_text())
    assert len(configs) == 1
