import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from ccx import agents
from ccx.agents import AgentContext, OpenCode
from ccx.cli.commands import cli
from ccx.config import Settings
from ccx.containers.docker import Docker
from ccx.context.graph.backend import Graphify
from ccx.context.semantic import ClaudeContext
from ccx.network import policy
from ccx.opencode.generated import write_project_files
from ccx.project import Project
from tests.conftest import FakeRunner, StubAgent


@pytest.mark.parametrize("enabled", [False, True])
def test_adapter_configuration(
    settings: Settings, project: Project, tmp_path: Path, enabled: bool
) -> None:
    project = Project(project.path, project.slug, enabled)
    state = tmp_path / "state"
    semantic = ClaudeContext(settings).mcp_config(project)
    graph = Graphify(Docker(settings, FakeRunner())).mcp_config(project)
    agent = StubAgent()
    write_project_files(settings, project, state, semantic, graph, agent)
    assert agent.context is not None and agent.context.state == state / "agent"
    servers = json.loads((state / "agent/stub.json").read_text())["mcpServers"]
    assert servers == {"claude-context": semantic, **({"graphify": graph} if enabled else {})}
    assert (state / "agent/CONTEXT.md").exists()
    assert not (project.path / ".opencode").exists()
    assert not (state / "agent/opencode.json").exists()


def test_adapter_sees_egress_policy(settings: Settings, project: Project, tmp_path: Path) -> None:
    def allowed(rules: policy.Policy | None) -> bool:
        return AgentContext(settings, project, tmp_path, {}, rules).allows("search.example.com")

    assert not allowed(None)
    assert not allowed(policy.load(settings, project.slug))
    overlay = settings.home / "policy.d"
    overlay.mkdir(parents=True)
    (overlay / "web.yaml").write_text("version: 1\nhttp_hosts:\n  - host: search.example.com\n")
    assert allowed(policy.load(settings, project.slug))


@pytest.mark.parametrize("flags", [[], ["--agent", "opencode"]])
def test_cli_agent_launch(flags: list[str], settings: Settings, project: Project) -> None:
    with patch("ccx.cli.commands.Application") as ctor:
        app = ctor.return_value
        app.settings = settings
        app.open.return_value = project
        app.choose_tools.return_value = "both"
        args = ["open", str(project.path), *flags]
        assert CliRunner().invoke(cli, args).exit_code == 0
        assert isinstance(app.open.call_args.kwargs["agent"], OpenCode)
        assert app.docker.interactive.call_args.args[1][0] == "opencode"
        app.docker.interactive.reset_mock()
        assert CliRunner().invoke(cli, [*args, "--no-interactive"]).exit_code == 0
        app.docker.interactive.assert_not_called()


@pytest.mark.parametrize("name", ["pi", "unknown"])
def test_cli_rejects_unknown_agent(name: str, project: Project) -> None:
    with patch("ccx.cli.commands.Application") as ctor:
        result = CliRunner().invoke(cli, ["open", str(project.path), "--agent", name])
        assert result.exit_code == 2 and "--agent" in result.output
        ctor.return_value.open.assert_not_called()


def test_external_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = Mock()
    ep.name = "other"
    monkeypatch.setattr(agents, "entry_points", lambda **kwargs: [ep])
    assert "other" in agents.agent_names()
    assert agents.get_agent("other") is ep.load.return_value.return_value
