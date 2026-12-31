"""Projects with both context tools, one of them, or neither."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import click
import pytest
from click.testing import CliRunner
from filelock import FileLock

from ccx.app.service import INDEX_DROPPED, Application, Removal
from ccx.cli.commands import cli
from ccx.cli.questions import ask_remove_tools, ask_tools
from ccx.config import Settings, asset_root
from ccx.containers.docker import Docker
from ccx.context.graph.output import MARKER, claim_output
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.network.policy import GATEWAY_PORTS
from ccx.network.provision import Credentials
from ccx.project import TOOL_CHOICES, Project, ProjectStore
from ccx.runtime import forget_index
from tests.conftest import FakeRunner, configured
from tests.test_agent_files import ABSENT
from tests.test_service_network import GOOD, FakeProvisioner, ScriptedRunner, app_for

CHOICES = list(TOOL_CHOICES)
WITHOUT_SEMANTIC = ["graphify", "none"]


class DroppingProvisioner(FakeProvisioner):
    def __init__(self) -> None:
        super().__init__()
        self.dropped: list[str] = []

    def drop_index(self, project: Project) -> None:
        self.dropped.append(project.slug)


def open_with(app: Application, project: Project, tools: str | None, **options: Any) -> Path:
    app.open(project.path, prepare_only=True, tools=tools, shared_agents=True, **options)
    return app.store.location(project)


def commands(app: Application) -> list[str]:
    runner = app.docker.runner
    assert isinstance(runner, FakeRunner)
    return [" ".join(map(str, call)) for call in runner.calls]


def agent_text(state: Path) -> str:
    """Everything an agent reads that ccx wrote, without the permission rules."""
    config = json.loads((state / "agent/opencode.json").read_text())
    config.pop("permission")
    paths = [
        state / "agent/CONTEXT.md",
        *(state / "agent/opencode").rglob("*.md"),
        *(state / "rendered-agents").iterdir(),
    ]
    return "\n".join([json.dumps(config), *(path.read_text() for path in paths)]).lower()


@pytest.fixture
def app(settings: Settings) -> Application:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.provisioner = DroppingProvisioner()
    return app


def env_of(state: Path) -> dict[str, str]:
    lines = (state / "runtime.env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


@pytest.mark.parametrize("tools", CHOICES)
def test_only_included_tools_reach_the_project(
    app: Application, project: Project, tools: str
) -> None:
    state = open_with(app, project, tools)
    semantic, graph = (tool in TOOL_CHOICES[tools] for tool in ("claude-context", "graphify"))
    assert app.store.resolve(project.slug).tools == tools

    config = json.loads((state / "agent/opencode.json").read_text())
    assert set(config["mcp"]) == set(TOOL_CHOICES[tools])
    text = agent_text(state)
    assert not [name for name in ABSENT[tools] if name in text]
    assert "uv_project_environment" in text
    assert (state / "agent/opencode/skills/ccx-context/SKILL.md").exists() is (tools != "none")
    plugin = (state / "agent/opencode/plugins/ccx-context.js").read_text().lower()
    assert not [name for name in set(ABSENT[tools]) - {"ccx-context"} if name in plugin]

    env = env_of(state)
    assert ("MILVUS_ADDRESS" in env) == ("OPENAI_BASE_URL" in env) == semantic
    assert ("GRAPHIFY_OUT" in env) == ("CCX_GRAPH_VERSION" in env) == graph
    gateway = (state / "proxy/gateway/nginx.conf").read_text()
    calls = commands(app)
    listens = re.findall(r"listen (\d+)", gateway)
    assert str(GATEWAY_PORTS["inference"]) in listens
    assert (str(GATEWAY_PORTS["embedding"]) in listens) == ("grpc_pass" in gateway) == semantic
    assert ("milvus" in env["NO_PROXY"]) == ("embedding" in env["NO_PROXY"]) == semantic
    assert any("context-net" in call or "compose" in call for call in calls) is semantic
    assert isinstance(app.provisioner, FakeProvisioner)
    assert bool(app.provisioner.projects) is semantic


@pytest.mark.parametrize("tools", CHOICES[1:])
def test_the_hardening_does_not_depend_on_the_tools(
    settings: Settings, project: Project, tools: str
) -> None:
    def hardening(choice: str) -> dict[str, Any]:
        app = app_for(settings, ScriptedRunner(GOOD))
        state = open_with(app, project, choice)
        run = next(
            call
            for call in app.docker.runner.calls  # type: ignore[attr-defined]
            if list(call[:3]) == ["docker", "run", "-d"] and "sleep" in call
        )
        image = app.docker.image_tag(choice)
        config = json.loads((state / "agent/opencode.json").read_text())
        gateway = (state / "proxy/gateway/nginx.conf").read_text()
        return {
            "squid": (state / "proxy/squid/squid.conf").read_text(),
            "managed": (state / "agent/managed/opencode.json").read_text(),
            "permission": config["permission"],
            "inference": re.findall(r"server \{.*?\n    \}", gateway, re.DOTALL)[0],
            "container": [str(part).replace(image, "IMAGE") for part in run],
        }

    chosen, both = hardening(tools), hardening("both")
    for tool in {*TOOL_CHOICES["both"]} - {*TOOL_CHOICES[tools]}:
        # A repository may bring a server with the free name, so its tools always ask.
        assert chosen["permission"].pop(f"{tool}_*") == "ask"
        both["permission"] = {
            name: rule for name, rule in both["permission"].items() if not name.startswith(tool)
        }
    assert chosen == both


@pytest.mark.parametrize("tools", CHOICES)
def test_embedding_settings_are_needed_only_by_claude_context(
    settings: Settings, project: Project, tools: str
) -> None:
    changed = configured(settings, EMBEDDING_API_BASE_URL="", SIDECAR_MODE="remote")
    app = app_for(changed, ScriptedRunner(GOOD))
    with (
        patch.object(Application, "initialize"),
        patch("ccx.app.service.updates.pending", return_value=None),
    ):
        if tools in WITHOUT_SEMANTIC:
            open_with(app, project, tools)
        else:
            with pytest.raises(CcxError, match="EMBEDDING_API_BASE_URL"):
                open_with(app, project, tools)
            assert commands(app) == [] and not settings.home.exists()


# --- The choice ---


def test_an_unattended_first_open_needs_a_choice(app: Application, project: Project) -> None:
    with pytest.raises(CcxError, match="--tools both, claude-context, graphify or none"):
        open_with(app, project, None)
    assert commands(app) == [] and not app.settings.home.exists()


@pytest.mark.parametrize("tools", CHOICES)
def test_the_choice_is_remembered_and_can_change(
    app: Application, project: Project, tools: str
) -> None:
    open_with(app, project, tools)
    ask = Mock()
    assert app.choose_tools(project.path, None, ask) == tools
    open_with(app, project, None)
    assert app.store.resolve(project.slug).tools == tools
    open_with(app, project, "both")
    assert app.store.resolve(project.slug).tools == "both"
    ask.assert_not_called()


@pytest.mark.parametrize(("graph", "tools"), [(True, "both"), (False, "claude-context")])
def test_projects_of_an_older_ccx_keep_their_tools(
    app: Application, project: Project, graph: bool, tools: str
) -> None:
    state = open_with(app, project, "both")
    data = read_json(state / "project.json")
    del data["semantic_enabled"]
    write_json(state / "project.json", data | {"graph_enabled": graph})
    open_with(app, project, None)
    assert app.store.resolve(project.slug).tools == tools


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("none\n", "none"), ("\nboth\n", "both"), ("x\ngraphify\n", "graphify")]
    + [("cancel\n", None), ("", None)],
)
def test_the_question_has_no_default(answer: str, expected: str | None) -> None:
    results: list[str | None] = []
    command = click.command()(lambda: results.append(ask_tools()))
    CliRunner().invoke(command, input=answer)
    assert results == [expected]


@pytest.mark.parametrize(
    ("terminal", "options", "answer", "opened"),
    [
        (True, [], "graphify\n", "graphify"),
        (True, ["--tools", "none"], "", "none"),
        (True, [], "cancel\n", None),
        (True, ["--no-interactive"], "both\n", None),
        (False, [], "both\n", None),
        (False, ["--tools", "claude-context"], "", "claude-context"),
        (True, ["--tools", "none", "--watch"], "", None),
    ],
)
def test_command_line(
    settings: Settings,
    project: Project,
    terminal: bool,
    options: list[str],
    answer: str,
    opened: str | None,
) -> None:
    settings.initialize()
    args = ["--home", str(settings.home), "open", str(project.path), "--prepare-only", *options]
    with (
        patch("ccx.cli.commands.has_terminal", return_value=terminal),
        patch("ccx.app.service.SubprocessRunner", return_value=ScriptedRunner(GOOD)),
        patch.object(Application, "open", return_value=project) as start,
    ):
        result = CliRunner().invoke(cli, args, input=answer)
    if opened is None:
        assert result.exit_code == 1 and not start.called
    else:
        assert result.exit_code == 0, result.output
        assert start.call_args.kwargs["tools"] == opened


# --- Removing a tool ---


def with_data(app: Application, project: Project) -> tuple[Path, Path]:
    """A project with an index and a graph. Returns its state and its graph."""
    state = open_with(app, project, "both")
    write_json(state / "credentials.json", {})
    graph = project.path / "graphify-out"
    claim_output(graph)
    (graph / "graph.json").write_text("{}")
    app.docker.runner.calls.clear()  # type: ignore[attr-defined]
    return state, graph


def test_removed_tools_can_be_deleted(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    _, graph = with_data(app, project)
    seen: list[Removal] = []

    def decide(removal: Removal) -> Any:
        assert commands(app) == []  # Asked before any change.
        seen.append(removal)
        return "delete"

    open_with(app, project, "none", on_remove_tools=decide)
    (removal,) = seen
    assert set(removal.data) == {"claude-context", "graphify"}
    assert str(graph) in removal.data["graphify"]
    assert project.collection in removal.data["claude-context"]
    assert not graph.exists()
    assert isinstance(app.provisioner, DroppingProvisioner)
    assert app.provisioner.dropped == [project.slug]
    calls = commands(app)
    cleanup = next(i for i, call in enumerate(calls) if "ccx.runtime.forget_index" in call)
    started = next(i for i, call in enumerate(calls) if call.startswith("docker run -d"))
    assert started < cleanup, "the old containers must be gone first"
    assert "--network none" in calls[cleanup] and app.docker.image_tag("none") in calls[cleanup]
    assert calls[cleanup].count("--mount") == 1 and f"src={project.volume}" in calls[cleanup]
    output = capsys.readouterr().err
    assert output.count("Deleted ") == 2 and "ccx platform down" in output


def test_removed_tools_keep_their_data_by_default(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    app.settings.values["GRAPHIFY_OUT_DIR"] = "graphify-out"
    state, graph = with_data(app, project)
    open_with(app, project, "claude-context")
    assert graph.exists()
    assert f"ccx clear-graph {project.slug}" in capsys.readouterr().err
    # The semantic index must still leave it out.
    assert env_of(state)["CCX_GRAPH_OUT"] == "graphify-out"
    assert "GRAPHIFY_OUT" not in env_of(state)
    open_with(app, project, "none", on_remove_tools=lambda removal: "keep")
    assert isinstance(app.provisioner, DroppingProvisioner) and not app.provisioner.dropped
    assert f"ccx clear-index {project.slug}" in capsys.readouterr().err
    ask = Mock()
    open_with(app, project, None, on_remove_tools=ask)
    open_with(app, project, "both", on_remove_tools=ask)
    ask.assert_not_called()


def test_cancelling_a_removal_changes_nothing(app: Application, project: Project) -> None:
    state, graph = with_data(app, project)
    before = {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
    with pytest.raises(CcxError, match="nothing was changed"):
        open_with(app, project, "none", on_remove_tools=lambda removal: "cancel")
    assert before == {path: path.read_bytes() for path in state.rglob("*") if path.is_file()}
    assert graph.exists() and commands(app) == []


def test_a_tool_without_data_is_removed_without_a_question(
    app: Application, project: Project
) -> None:
    open_with(app, project, "graphify")
    ask = Mock()
    open_with(app, project, "none", on_remove_tools=ask)
    ask.assert_not_called()


def test_a_failed_deletion_does_not_stop_the_open(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    _, graph = with_data(app, project)
    (graph / MARKER).unlink()  # No longer recognizable as ccx's.
    app.provisioner = FakeProvisioner()  # A remote owner without drop_index.
    open_with(app, project, "none", on_remove_tools=lambda removal: "delete")
    assert (graph / "graph.json").exists()
    assert app.store.resolve(project.slug).tools == "none"
    output = capsys.readouterr().err
    assert "Ask the owner" in output and "Deleted" not in output
    assert f"ccx clear-index {project.slug}" in output
    assert f"ccx clear-graph {project.slug}" in output


def test_a_failed_open_keeps_the_tools_of_the_running_containers(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, graph = with_data(app, project)
    decide = Mock(return_value="delete")
    with (
        patch.object(Docker, "build", side_effect=CcxError("no space")),
        pytest.raises(CcxError, match="no space"),
    ):
        open_with(app, project, "none", on_remove_tools=decide)
    assert not [call for call in commands(app) if call.startswith("docker rm")]
    assert app.store.resolve(project.slug).tools == "both" and graph.exists()
    assert isinstance(app.provisioner, DroppingProvisioner) and not app.provisioner.dropped
    # The old containers can still write, so the command goes through them and their lock.
    runner = ScriptedRunner(GOOD)
    monkeypatch.setattr("ccx.app.service.SubprocessRunner", lambda: runner)
    args = ["--home", str(app.settings.home), "clear-graph", project.slug, "--yes"]
    assert CliRunner().invoke(cli, args).exit_code == 0
    assert "ccx.runtime.clear_graph" in runner.calls[-1] and graph.exists()
    open_with(app, project, "none", on_remove_tools=decide)
    assert decide.call_count == 2 and not graph.exists()


def test_a_failed_first_open_can_be_closed(app: Application, project: Project) -> None:
    with (
        patch.object(Docker, "ensure", side_effect=CcxError("no space")),
        pytest.raises(CcxError, match="no space"),
    ):
        open_with(app, project, "graphify")
    assert app.store.resolve(project.slug).tools == "graphify"
    app.close(app.store.resolve(project.slug))


def test_an_interrupted_deletion_says_how_to_finish(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    with_data(app, project)
    with (
        patch.object(Application, "clear", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        open_with(app, project, "none", on_remove_tools=lambda removal: "delete")
    assert app.store.resolve(project.slug).tools == "none"
    output = capsys.readouterr().err
    assert all(f"ccx {name} {project.slug}" in output for name in ("clear-index", "clear-graph"))


def test_clearing_waits_for_an_open_that_adds_the_tool(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, graph = with_data(app, project)
    open_with(app, project, "none", on_remove_tools=lambda removal: "keep")
    outdated = app.store.resolve(project.slug)
    real = FileLock
    monkeypatch.setattr("ccx.app.service.FileLock", lambda path, timeout: real(path, timeout=0))
    with real(state / "operation.lock"), pytest.raises(CcxError, match="Another ccx command"):
        app.clear_removed(outdated, "graphify")
    open_with(app, project, "graphify")
    with pytest.raises(CcxError, match="includes graphify again"):
        app.clear_removed(outdated, "graphify")
    assert graph.exists()


@pytest.mark.parametrize("answer", ["keep", "delete"])
def test_a_deleted_graph_does_not_recreate_the_containers(
    app: Application, project: Project, answer: str
) -> None:
    state, graph = with_data(app, project)
    open_with(app, project, "claude-context", on_remove_tools=lambda removal: answer)
    assert graph.exists() is (answer == "keep")
    if answer == "keep":
        app.clear_removed(app.store.resolve(project.slug), "graphify")
    before = (state / "stack.json").read_bytes(), env_of(state)
    app.docker.runner.calls.clear()  # type: ignore[attr-defined]
    open_with(app, project, None)
    assert before == ((state / "stack.json").read_bytes(), env_of(state))
    # Another session may be running in them.
    assert not [call for call in commands(app) if call.startswith(("docker rm", "docker run"))]


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("old_record", [True, False])
def test_only_a_known_graph_is_left_out_of_the_index(
    app: Application, project: Project, existing: bool, old_record: bool
) -> None:
    graph = project.path / "graphify-out"
    if existing:
        graph.mkdir()
    if old_record:  # From a ccx that did not remember it.
        state = open_with(app, project, "none")
        record = read_json(state / "project.json")
        del record["graph_kept"]
        write_json(state / "project.json", record)
    state = open_with(app, project, "claude-context")
    assert ("CCX_GRAPH_OUT" in env_of(state)) is existing
    graph.mkdir(exist_ok=True)
    open_with(app, project, None)
    assert ("CCX_GRAPH_OUT" in env_of(state)) is existing  # Decided once.


def test_nothing_is_dropped_without_the_image_for_the_cleanup(
    app: Application, project: Project
) -> None:
    state, _ = with_data(app, project)
    open_with(app, project, "none")
    with (
        patch.object(Docker, "build", side_effect=CcxError("no network")),
        pytest.raises(CcxError, match="no network"),
    ):
        app.clear_removed(project, "claude-context")
    assert isinstance(app.provisioner, DroppingProvisioner) and not app.provisioner.dropped
    assert not (state / INDEX_DROPPED).exists()


@pytest.mark.parametrize("failing", ["drop_index", "forget_index"])
def test_an_unfinished_deletion_can_be_repeated(
    app: Application, project: Project, failing: str
) -> None:
    state, _ = with_data(app, project)
    open_with(app, project, "none")
    target = DroppingProvisioner if failing == "drop_index" else Docker
    with (
        patch.object(target, failing, side_effect=CcxError("stopped")),
        pytest.raises(CcxError, match="stopped"),
    ):
        app.clear_removed(project, "claude-context")
    assert (state / INDEX_DROPPED).exists()
    app.clear_removed(project, "claude-context")
    assert not (state / INDEX_DROPPED).exists()


def test_an_index_whose_deletion_did_not_finish_is_rebuilt(
    app: Application, project: Project
) -> None:
    state, _ = with_data(app, project)
    open_with(app, project, "none")
    write_json(state / INDEX_DROPPED, {})
    open_with(app, project, "claude-context")
    current = app.store.resolve(project.slug)
    app.semantic = Mock()
    app.semantic.build.side_effect = CcxError("endpoint down")
    with (
        patch.object(Application, "embedding_change", return_value="another model") as change,
        pytest.raises(CcxError, match="endpoint down"),
    ):
        app.refresh_on_open(current, None)
    change.assert_not_called()  # It would compare with the index that is gone.
    app.semantic.build.side_effect, app.semantic.build.return_value = None, {}
    app.refresh(current)
    app.refresh(current)
    assert [call.kwargs["full"] for call in app.semantic.build.call_args_list] == [
        True,  # Failed, so the next one is a full build again.
        True,
        False,
    ]


@pytest.mark.parametrize("answer", ["keep", "delete", "cancel"])
def test_the_removal_question_has_no_default(project: Project, answer: str) -> None:
    results: list[str] = []
    removal = Removal(project, {"graphify": "the code graph in /x"})
    command = click.command()(lambda: results.append(ask_remove_tools(removal)))
    output = CliRunner().invoke(command, input=f"\n{answer}\n").output
    CliRunner().invoke(command, input="")
    assert results == [answer, "cancel"] and "the code graph in /x" in output


def test_forget_index_keeps_everything_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    gone = [".context/merkle/a.json", ".context/mcp-codebase-snapshot.json"]
    gone += [".ccx/embedding.json", ".ccx/imported.json"]
    kept = [".ccx/other.json", ".local/share/opencode/opencode.db", ".context/notes"]
    for name in gone + kept:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    forget_index.main()
    forget_index.main()  # Nothing is left to delete.
    assert not [name for name in gone if (tmp_path / name).exists()]
    assert all((tmp_path / name).exists() for name in kept)


def test_data_of_a_removed_tool_can_be_cleared_later(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, graph = with_data(app, project)
    open_with(app, project, "none", on_remove_tools=lambda removal: "keep")
    runner = ScriptedRunner(GOOD)
    monkeypatch.setattr("ccx.app.service.SubprocessRunner", lambda: runner)
    monkeypatch.setattr("ccx.app.service.get_provisioner", lambda settings: app.provisioner)

    def run(command: str, answer: str = "") -> Any:
        args = ["--home", str(app.settings.home), command, project.slug]
        return CliRunner().invoke(cli, args, input=answer)

    for command in ("clear-graph", "clear-index"):
        assert "Delete" in run(command, "n\n").output
    assert graph.exists() and runner.calls == []
    assert "Graph output deleted." in run("clear-graph", "y\n").output and not graph.exists()
    assert runner.calls == []  # Neither the project's container nor the platform is needed.
    assert "Semantic index deleted." in run("clear-index", "y\n").output
    assert isinstance(app.provisioner, DroppingProvisioner)
    assert app.provisioner.dropped == [project.slug]
    assert any("ccx.runtime.forget_index" in call for call in runner.calls)


def test_clear_index_without_an_index_starts_nothing(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_with(app, project, "none")
    runner = ScriptedRunner(GOOD)
    monkeypatch.setattr("ccx.app.service.SubprocessRunner", lambda: runner)
    args = ["--home", str(app.settings.home), "clear-index", project.slug, "--yes"]
    assert "no semantic index" in CliRunner().invoke(cli, args).output
    assert runner.calls == []


# --- Commands for tools that are absent ---


@pytest.mark.parametrize(
    ("tools", "command", "wanted"),
    [
        *(("graphify", c, "both") for c in ("search TARGET x", "export TARGET out.zip")),
        ("none", "search TARGET x", "claude-context"),
        ("none", "import TARGET bundle.zip --yes", "claude-context"),
        ("claude-context", "build-graph TARGET", "both"),
        ("none", "graph-query TARGET x", "graphify"),
        ("none", "reindex TARGET", "both"),
        ("none", "watch TARGET", "both"),
    ],
)
def test_commands_explain_how_to_add_a_tool(
    settings: Settings, project: Project, tmp_path: Path, tools: str, command: str, wanted: str
) -> None:
    settings.initialize()
    ProjectStore(settings.home).save(Project.from_path(project.path, tools))
    (tmp_path / "bundle.zip").write_bytes(b"")
    words = command.replace("TARGET", project.slug).split()
    words = [str(tmp_path / word) if word.endswith(".zip") else word for word in words]
    runner = ScriptedRunner(GOOD)
    with patch("ccx.app.service.SubprocessRunner", return_value=runner):
        result = CliRunner().invoke(cli, ["--home", str(settings.home), *words])
    assert result.exit_code == 1, result.output
    assert f"--tools {wanted}." in result.stderr
    assert not any("exec" in call for call in runner.calls)


@pytest.mark.parametrize("tools", CHOICES)
def test_refresh_and_status_skip_absent_tools(
    settings: Settings, project: Project, tools: str
) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.semantic.build = Mock(return_value={})  # type: ignore[method-assign]
    app.graph.build = Mock(return_value={})  # type: ignore[method-assign]
    app.semantic.status = Mock(return_value={})  # type: ignore[method-assign]
    chosen = Project.from_path(project.path, tools)
    app.store.save(chosen)
    with patch.object(Application, "embedding_change", return_value=None) as check:
        app.refresh_on_open(chosen, None)
    semantic, graph = (tool in TOOL_CHOICES[tools] for tool in ("claude-context", "graphify"))
    assert (check.called, app.semantic.build.called, app.graph.build.called) == (
        semantic,
        semantic,
        graph,
    )
    status = app.status(chosen)
    assert status["tools"] == tools
    assert ("collection" in status, "graph" in status) == (semantic, graph)


@pytest.mark.parametrize("tools", WITHOUT_SEMANTIC)
def test_verify_requires_that_absent_services_are_unreachable(
    settings: Settings, project: Project, tools: str
) -> None:
    checks = {k: v for k, v in GOOD.items() if k != "milvus"}
    checks |= {"gateway_embedding": False, "gateway_milvus": False}
    runner = ScriptedRunner(checks)
    app = app_for(settings, runner)
    open_with(app, project, tools)
    chosen = app.store.resolve(project.slug)
    app.verify(chosen)
    assert any("--skip-milvus" in call for call in runner.calls)
    runner.checks = checks | {"gateway_milvus": True}
    assert "gateway_milvus" in json.dumps(app.verify(chosen)["failures"])


# --- The image ---


def test_images_differ_only_by_what_they_contain(settings: Settings) -> None:
    settings.initialize()
    runner = FakeRunner()
    docker = Docker(settings, runner)
    tags = {tools: docker.image_tag(tools) for tools in CHOICES}
    assert len(set(tags.values())) == 4
    changed = Docker(configured(settings, GRAPHIFY_VERSION="9.9.9"), runner)
    same = {tools for tools in CHOICES if changed.image_tag(tools) == tags[tools]}
    assert same == {"claude-context", "none"}
    changed.build("none", rebuild=True)  # Its version does not matter here.
    build = " ".join(map(str, runner.calls[-1]))
    assert "CCX_TOOLS=none" in build and "GRAPHIFY_VERSION" not in build
    with pytest.raises(CcxError, match="GRAPHIFY_VERSION"):
        changed.build("graphify", rebuild=True)


def test_an_edited_dockerfile_must_know_the_choice(app: Application, project: Project) -> None:
    open_with(app, project, "both")
    path = app.settings.home / "Dockerfile"
    path.write_text(path.read_text().replace("ARG CCX_TOOLS=both", "") + "# mine\n")
    open_with(app, project, "both")
    app.docker.runner.calls.clear()  # type: ignore[attr-defined]
    with pytest.raises(CcxError, match="CCX_TOOLS"):
        open_with(app, project, "none")
    assert commands(app) == [] and app.store.resolve(project.slug).tools == "both"


def test_requirements_match_the_tools() -> None:
    def names(tools: str) -> set[str]:
        suffix = "" if tools == "both" else f"-{tools}"
        text = (asset_root() / f"requirements-container{suffix}.txt").read_text()
        assert "--hash=sha256:" in text
        return set(re.findall(r"^([\w.-]+)==", text, re.M))

    assert names("none") == {"filelock"}
    assert "pymilvus" in names("claude-context") and "graphifyy" not in names("claude-context")
    assert "graphifyy" in names("graphify") and "pymilvus" not in names("graphify")
    assert names("claude-context") | names("graphify") <= names("both")


@pytest.mark.parametrize(
    "module",
    "prepare_home netcheck state forget_index graph_build clear_graph transfer".split(),
)
def test_container_modules_do_not_import_host_packages(module: str) -> None:
    code = (
        f"import sys; before = set(sys.modules); import ccx.runtime.{module}; "
        "print(sorted({m.partition('.')[0] for m in set(sys.modules) - before}"
        " - sys.stdlib_module_names - {'ccx'}))"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert set(ast.literal_eval(result.stdout)) <= {"filelock"}  # Every image has it.


def test_credentials_are_not_created_without_claude_context(
    settings: Settings, project: Project
) -> None:
    provisioner = Mock()
    provisioner.provision.return_value = Credentials("a:b", "a")
    app = Application(settings, ScriptedRunner(GOOD), provisioner)
    app.docker.settle = 0
    state = open_with(app, project, "none")
    assert provisioner.mock_calls == [] and not (state / "credentials.json").exists()
