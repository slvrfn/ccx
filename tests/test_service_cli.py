import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch

import click
import pytest
from click.testing import CliRunner
from filelock import FileLock

from ccx.app.model_limits import ContextSize, OutputLimit, check_context_size
from ccx.app.service import Application
from ccx.cli.commands import cli, main
from ccx.cli.questions import ask_context_size, ask_output_limit
from ccx.config import Settings
from ccx.context.watch import is_running
from ccx.errors import CcxError
from ccx.network.models import Catalog, Model
from ccx.network.provision import Credentials
from ccx.process import Result
from ccx.project import Project, ProjectStore
from tests.conftest import FakeRunner, StubAgent, write_bundle


def test_baseline(settings: Settings, project: Project, runner: FakeRunner) -> None:
    from ccx.opencode.generated import write_project_files

    run = CliRunner()
    args = ["--home", str(settings.home)]
    assert "open" in run.invoke(cli, args + ["--help"]).output
    assert run.invoke(cli, args + ["init"]).exit_code == 0
    template = settings.home / "Dockerfile"
    template.write_text("# custom")
    original = (settings.home / ".env").read_bytes()
    assert run.invoke(cli, args + ["init"]).exit_code == 0
    assert template.read_text() == "# custom" and (settings.home / ".env").read_bytes() == original
    checked = run.invoke(cli, args + ["env", "check"])
    assert checked.exit_code == 0
    assert json.loads(checked.output) == {
        "missing": [],
        "unknown_or_stale": [],
        "claude_context": "ok",
    }
    with (
        patch("ccx.app.service.is_running", return_value=True),
        pytest.raises(CcxError, match="watcher"),
    ):
        Application(settings, runner).open(project.path, tools="both")
    assert not runner.calls
    native = project.path / ".opencode/plugins/own.js"
    native.parent.mkdir(parents=True)
    native.write_text("mine")
    for name, agent in [("stub", StubAgent()), ("opencode", None)]:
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
        "GRAPHIFY_COMMIT_OUTPUT": "false",
    }
    with patch("ccx.cli.commands.Application", side_effect=AssertionError):
        result = run.invoke(cli, args, env=env)
    report = json.loads(result.stdout)
    assert report["home"] == str(home) and not home.exists() and not runner.calls
    assert report["settings"]["GRAPHIFY_COMMIT_OUTPUT"]["source"] == "environment"
    assert env["CCX_POLICY_DIR"] in result.output
    home.mkdir()
    (home / ".env").write_text(
        "GRAPHIFY_COMMIT_OUTPUT=true\nUNKNOWN=SENTINEL\nGRAPHIFY_OUT_DIR=../SENTINEL\nINFERENCE_API_BASE_URL=https://host/?key=SENTINEL"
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
    with pytest.raises(CcxError, match="does not include graphify"):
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


def test_cli_help_all_required_commands(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["--home", str(tmp_path), "--help"])
    assert result.exit_code == 0
    listed = re.findall(r"^  ([a-z-]+)(?:  |$)", result.output.split("Commands:")[1], re.M)
    assert listed == sorted(
        "agents build-graph clear-graph clear-index close config deps env export graph-query "
        "graph-status import init open platform plugin policy reindex search status verify "
        "watch".split()
    )


class Host:
    """Real commands for a registered project. Docker and semantic calls are only recorded."""

    def __init__(
        self, settings: Settings, project: Project, runner: FakeRunner, semantic: AsyncMock
    ) -> None:
        self.settings, self.project, self.runner = settings, project, runner
        self.semantic = semantic
        self.state = ProjectStore(settings.home).directory(project)

    def run(self, command: str, *args: str, answer: str | None = None) -> Any:
        """Run a ccx command. "TARGET" in it stands for the project."""
        words = [self.project.slug if w == "TARGET" else w for w in command.split()]
        return CliRunner().invoke(
            cli, ["--home", str(self.settings.home), *words, *args], input=answer
        )

    def effects(self) -> list[list[str]]:
        """Every Docker command except the check whether the container runs."""
        return [c for c in self.runner.calls if c[:2] != ["docker", "inspect"]]

    def in_container(self, *args: str) -> list[str]:
        return ["docker", "exec", "--workdir", self.project.mount, self.project.container, *args]


@pytest.fixture
def host(
    settings: Settings, project: Project, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> Host:
    ProjectStore(settings.home).save(project)
    semantic = AsyncMock(return_value='{"found": "semantic answer"}')
    monkeypatch.setattr("ccx.context.semantic.call", semantic)
    monkeypatch.setattr("ccx.app.service.SubprocessRunner", lambda: runner)
    runner.response = Result(stdout="container answer")
    return Host(settings, project, runner, semantic)


GRAPH_BUILD = ["python", "-m", "ccx.runtime.graph_build"]


@pytest.mark.parametrize(
    ("command", "tool", "container", "shown"),
    [
        ("search TARGET where", ("search_code", {"query": "where", "limit": 20}), None, "semantic"),
        ("reindex TARGET", ("index_codebase", {"force": False}), GRAPH_BUILD, "semantic"),
        (
            "reindex TARGET --full --yes",
            ("index_codebase", {"force": True}),
            [*GRAPH_BUILD, "--full"],
            "semantic",
        ),
        ("build-graph TARGET", None, GRAPH_BUILD, "graph"),
        ("build-graph TARGET --full", None, [*GRAPH_BUILD, "--full"], "graph"),
        (
            "graph-query TARGET where",
            None,
            ["graphify", "query", "where", "--graph", "MOUNT/graphify-out/graph.json"],
            "container answer",
        ),
        ("status TARGET", ("get_indexing_status", {}), None, "semantic answer"),
        ("graph-status TARGET", None, None, '"enabled": true'),
        ("clear-index TARGET --yes", ("clear_index", {}), None, "semantic answer"),
        (
            "clear-graph TARGET --yes",
            None,
            ["python", "-m", "ccx.runtime.clear_graph"],
            "Graph output deleted",
        ),
    ],
)
def test_commands_reach_the_container(
    host: Host,
    command: str,
    tool: tuple[str, dict[str, Any]] | None,
    container: list[str] | None,
    shown: str,
) -> None:
    result = host.run(command)
    assert result.exit_code == 0, result.output
    assert shown in result.output
    mount = host.project.mount
    expected = [host.in_container(*(a.replace("MOUNT", mount) for a in container or []))]
    assert host.effects() == (expected if container else [])
    if tool is None:
        host.semantic.assert_not_awaited()
        return
    server = ["exec", "-i", host.project.container, "python", "-m", "ccx.runtime.mcp_server"]
    (sent,) = host.semantic.await_args_list
    assert sent.args[:4] == ("docker", server, tool[0], {"path": mount, **tool[1]})


@pytest.mark.parametrize(
    "command", ["clear-index TARGET", "clear-graph TARGET", "import TARGET", "platform down"]
)
def test_destructive_commands_ask_first(host: Host, tmp_path: Path, command: str) -> None:
    extra = [str(write_bundle(tmp_path))] if command.startswith("import") else []
    for answer in ("n\n", "\n"):
        result = host.run(command, *extra, answer=answer)
        assert result.exit_code == 0 and "[y/N]" in result.output
    assert host.effects() == []
    host.semantic.assert_not_awaited()
    assert host.run(command, *extra, answer="y\n").exit_code == 0
    assert host.effects() or host.semantic.await_count == 1


def test_full_reindex_asks_first(host: Host) -> None:
    result = host.run("reindex TARGET --full", answer="n\n")
    assert result.exit_code == 1 and "[y/N]" in result.output
    assert host.effects() == []
    host.semantic.assert_not_awaited()


def test_export_writes_the_bundle_and_cleans_up(host: Host, tmp_path: Path) -> None:
    destination = tmp_path / "out.zip"
    result = host.run("export TARGET", str(destination))
    assert result.exit_code == 0 and f"Exported {destination}" in result.output
    assert destination.read_text() == "bundle"
    run, copy, clean = host.effects()
    remote = run[-1]
    assert remote.startswith("/home/ccx/")  # A volume: docker cp does not see a tmpfs.
    assert run == host.in_container("python", "-m", "ccx.runtime.transfer", "export", remote)
    assert copy[:3] == ["docker", "cp", f"{host.project.container}:{remote}"]
    assert clean == host.in_container("rm", "-f", remote)


def test_import_copies_the_bundle_and_cleans_up(host: Host, tmp_path: Path) -> None:
    bundle = write_bundle(tmp_path)
    assert host.run("import TARGET --yes", str(bundle)).exit_code == 0
    copy, run, clean = host.effects()
    remote = copy[3].removeprefix(f"{host.project.container}:")
    assert remote.startswith("/home/ccx/")  # A volume: the root filesystem is read-only.
    assert copy == ["docker", "cp", str(bundle), f"{host.project.container}:{remote}"]
    assert run == host.in_container("python", "-m", "ccx.runtime.transfer", "import", remote)
    assert clean == host.in_container("rm", "-f", remote)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("platform up", ["up", "-d", "--wait", "--wait-timeout", "180"]),
        ("platform status", ["ps"]),
        # No --volumes: the data of every project must survive.
        ("platform down --yes", ["--profile", "ui", "down"]),
    ],
)
def test_platform_commands(host: Host, command: str, expected: list[str]) -> None:
    result = host.run(command)
    assert result.exit_code == 0, result.output
    home = host.settings.home
    files = ["--env-file", str(home / ".env"), "-f", str(home / "compose.yaml")]
    prefix = ["docker", "compose", "--project-name", "ccx-platform", *files]
    assert host.effects() == [[*prefix, *expected]]


@pytest.mark.parametrize(
    "command",
    ["clear-index TARGET --yes", "clear-graph TARGET --yes", "import TARGET --yes", "close TARGET"],
)
def test_running_watcher_blocks_changes(host: Host, tmp_path: Path, command: str) -> None:
    extra = [str(write_bundle(tmp_path))] if command.startswith("import") else []
    with FileLock(host.state / "watch.lock"):
        result = host.run(command, *extra)
    assert result.exit_code == 1 and "Stop the watcher" in result.stderr
    assert host.effects() == []
    host.semantic.assert_not_awaited()


@pytest.mark.parametrize(
    "command",
    [
        "search TARGET x",
        "reindex TARGET",
        "build-graph TARGET",
        "graph-query TARGET x",
        "clear-index TARGET --yes",
        "clear-graph TARGET --yes",
        "watch TARGET",
        "verify TARGET",
        "export TARGET out.zip",
        "import TARGET --yes",
    ],
)
def test_commands_need_a_running_container(host: Host, tmp_path: Path, command: str) -> None:
    host.runner.running = "false"
    extra = [str(write_bundle(tmp_path))] if command.startswith("import") else []
    result = host.run(command, *extra)
    assert result.exit_code == 1 and "container is not running" in result.stderr
    assert host.effects() == []
    host.semantic.assert_not_awaited()


def test_graph_commands_respect_a_disabled_graph(host: Host) -> None:
    ProjectStore(host.settings.home).save(replace(host.project, graph_enabled=False))
    for command in ("build-graph TARGET", "graph-query TARGET x"):
        result = host.run(command)
        assert result.exit_code == 1 and "does not include graphify" in result.stderr
    assert host.run("reindex TARGET").exit_code == 0
    assert host.effects() == []


def test_close_keeps_the_volume(host: Host) -> None:
    host.runner.response = Result()  # No container is left after the removal.
    result = host.run("close TARGET")
    assert result.exit_code == 0 and "Volumes and indexes are kept" in result.output
    assert host.effects()
    assert not any(host.project.volume in argument for c in host.effects() for argument in c)


def test_watch_starts_and_stops_one_process(host: Host) -> None:
    # A long interval, so that the real background process never starts a refresh.
    try:
        started = host.run("watch TARGET --interval 600")
        assert started.exit_code == 0, (host.state / "watch.log").read_text()
        assert is_running(host.state)
        again = host.run("watch TARGET")
        assert again.exit_code == 1 and "already running" in again.stderr
    finally:
        stopped = host.run("watch TARGET --stop")
    assert stopped.exit_code == 0 and not is_running(host.state)


def test_errors_are_one_clean_line(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    host.runner.running = "false"
    home = str(host.settings.home)
    monkeypatch.setattr("sys.argv", ["ccx", "--home", home, "search", host.project.slug, "x"])
    with pytest.raises(SystemExit) as stopped:
        main()
    output = capsys.readouterr()
    assert stopped.value.code == 1 and output.out == ""
    assert output.err.startswith("Error: Project container is not running.")
    assert output.err.count("\n") == 1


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


@pytest.mark.parametrize("keep_alive", [False, True])
@patch("ccx.cli.commands.Application")
def test_open_releases_shared_agents_after_interactive(
    mock_app_class: Mock,
    settings: Settings,
    project: Project,
    keep_alive: bool,
) -> None:
    app = Mock()
    app.open.return_value = project
    app.choose_tools.return_value = "both"
    mock_app_class.return_value = app

    result = _invoke_open(settings, project, keep_alive=keep_alive)
    assert result.exit_code == 0, result.output

    app.open.assert_called_once()
    session = [
        call.docker.interactive(project, ["opencode", project.mount]),
        call.release_shared_agents(project),
        call.end_session(project),
    ]
    made = [c for c in app.mock_calls if c in session]
    assert made == (session[:-1] if keep_alive else session)


@patch("ccx.cli.commands.Application")
def test_open_reports_busy_watcher_on_exit(
    mock_app_class: Mock, settings: Settings, project: Project
) -> None:
    app = mock_app_class.return_value
    app.open.return_value = project
    app.choose_tools.return_value = "both"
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
        patch("ccx.app.service.stop_watcher", side_effect=lambda _: steps.append("stop")),
        patch.object(app.docker, "remove", side_effect=lambda _: steps.append("remove")),
    ):
        assert app.end_session(project)
    assert steps == ["stop", "remove"]


def test_end_session_keeps_containers_while_watcher_is_busy(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = Application(settings, runner)
    with (
        patch("ccx.app.service.stop_watcher", side_effect=CcxError("busy")),
        patch.object(app.docker, "remove") as remove,
    ):
        assert not app.end_session(project)
    remove.assert_not_called()


@patch("ccx.cli.commands.Application")
def test_open_no_interactive_skips_agent_sync(
    mock_app_class: Mock, settings: Settings, project: Project
) -> None:
    app = Mock()
    app.open.return_value = project
    app.choose_tools.return_value = "both"
    mock_app_class.return_value = app

    result = _invoke_open(settings, project, no_interactive=True)
    assert result.exit_code == 0, result.output

    app.docker.interactive.assert_not_called()
    app.release_shared_agents.assert_not_called()
    app.end_session.assert_not_called()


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
    app.open(project.path, prepare_only=prepare_only, tools="both")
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
        patch("ccx.cli.commands.Application") as ctor,
        patch("ccx.cli.commands.has_terminal", return_value=terminal),
        patch("ccx.cli.commands.watch.start") as start,
    ):
        ctor.return_value.settings = settings
        ctor.return_value.open.side_effect = fake_open
        ctor.return_value.choose_tools.return_value = "both"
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
    assert "(rebuild, skip, cancel)" not in result.output


@pytest.mark.parametrize("args,terminal", [([], True), (["--no-interactive"], False)])
def test_cli_reindex_on_change_does_not_ask(
    settings: Settings, project: Project, args: list[str], terminal: bool
) -> None:
    result, decisions, _ = _open_with_change(
        settings, project, [*args, "--reindex-on-change"], terminal=terminal
    )
    assert decisions == ["rebuild"]
    assert "(rebuild, skip, cancel)" not in result.output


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
    check_context_size(app.docker, app.settings, project, decide, ask=False)
    decide.assert_called_once_with(ContextSize("org/m", 100, 200))
    assert _size_commands(app) == [["check", "org/m"], ["set", "org/m", str(chosen), "200"]]


@pytest.mark.parametrize("ask", [False, True])
def test_context_size_missing_asks_only_for_bifrost(
    settings: Settings, runner: FakeRunner, project: Project, ask: bool
) -> None:
    app = _size_app(settings, runner, "missing")
    decide = Mock(return_value=300)
    check_context_size(app.docker, app.settings, project, decide, ask=ask)
    assert decide.called is ask
    assert (["set", "org/m", "300"] in _size_commands(app)) is ask


@pytest.mark.parametrize("was_running", [False, True])
def test_context_size_cancel_removes_only_new_containers(
    settings: Settings, runner: FakeRunner, project: Project, was_running: bool
) -> None:
    app = _size_app(settings, runner, "mismatch", stored=100, server=200)
    with pytest.raises(CcxError, match="Cancelled"):
        check_context_size(
            app.docker, app.settings, project, lambda size: None, ask=False, was_running=was_running
        )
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
    check_context_size(app.docker, app.settings, project, None, ask=False)
    error = capsys.readouterr().err
    assert "100" in error and "200" in error
    assert _size_commands(app) == [["check", "org/m"]]


@pytest.mark.parametrize("default", ["org/m", ""])
def test_context_sizes_of_agent_models(
    settings: Settings,
    runner: FakeRunner,
    project: Project,
    capsys: pytest.CaptureFixture[str],
    default: str,
) -> None:
    app = _size_app(settings, runner, "missing")
    settings.values["INFERENCE_MODEL"] = default
    others = ["org/m", "small", "small"]
    check_context_size(app.docker, app.settings, project, None, ask=True, others=others)
    assert _size_commands(app) == [["check", "org/m"], ["check", "small"]]  # Each model once.
    warnings = capsys.readouterr().err.splitlines()
    assert ("OpenCode asks at startup" in warnings[0]) is bool(default)
    assert "small: the server reports no" in warnings[1] and "ccx open asks" in warnings[1]
    check_context_size(
        app.docker, app.settings, project, lambda size: len(size.model), ask=True, others=others
    )
    assert ["set", "small", "5"] in _size_commands(app)


def test_context_size_check_never_blocks_opening(
    settings: Settings, runner: FakeRunner, project: Project
) -> None:
    app = _size_app(settings, runner, "ok")
    app.docker.exec.side_effect = CcxError("failed")
    check_context_size(app.docker, app.settings, project, None, ask=True)
    settings.values["INFERENCE_MODEL"] = ""
    app.docker.exec.reset_mock()
    check_context_size(app.docker, app.settings, project, None, ask=True)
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
        patch("ccx.cli.commands.Application") as ctor,
        patch("ccx.cli.commands.has_terminal", return_value=terminal),
        patch("ccx.cli.commands.watch.start"),
    ):
        ctor.return_value.open.return_value = project
        ctor.return_value.choose_tools.return_value = "both"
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
    check_context_size(app.docker, app.settings, project, lambda size: 1000, output, ask=True)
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
    check_context_size(
        app.docker, app.settings, project, None, output if terminal else None, ask=ask
    )
    output.assert_not_called()
    assert _size_commands(app) == [["check", "org/m"]]


def test_output_limit_cancel(settings: Settings, runner: FakeRunner, project: Project) -> None:
    app = _size_app(settings, runner, "ok", **OUTPUT)
    with pytest.raises(CcxError, match="Cancelled"):
        check_context_size(app.docker, app.settings, project, None, lambda limit: None, ask=True)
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
    check_context_size(
        app.docker, app.settings, project, lambda size: 1000, lambda limit: 700, ask=True
    )
    assert "was not saved: disk full" in capsys.readouterr().err
    assert len(_size_commands(app)) == expected
    app.docker.remove.assert_not_called()


def test_gateway_config_does_not_depend_on_agent_or_detection(
    settings: Settings, runner: FakeRunner, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different config would recreate the containers and end a running session."""
    settings.values["INFERENCE_MODEL"] = "m"
    configs = set()
    for agent in (None, StubAgent()):
        for bifrost in (True, False):
            catalog = Catalog((Model("m"),), bifrost)
            monkeypatch.setattr("ccx.network.models.fetch_models", lambda settings, c=catalog: c)
            app = Application(settings, runner, Mock())
            app.provisioner.provision.return_value = Credentials("ccx_x:secret", "ccx_x")
            app.docker.ensure = Mock()
            app.open(project.path, agent=agent, prepare_only=True, tools="both")
            state = app.store.location(project)
            configs.add((state / "proxy/gateway/nginx.conf").read_text())
    assert len(configs) == 1
