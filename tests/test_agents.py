import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from ccx import agents, policy
from ccx.agents import Pi
from ccx.cli import cli
from ccx.config import Settings
from ccx.docker import Docker
from ccx.generated import write_project_files
from ccx.graph import Graphify
from ccx.project import Project
from ccx.semantic import ClaudeContext
from tests.conftest import FakeRunner


@pytest.mark.parametrize("enabled", [False, True])
def test_pi_config(settings: Settings, project: Project, tmp_path: Path, enabled: bool) -> None:
    settings.values["INFERENCE_MODEL"] = "fixture"
    project = Project(project.path, project.slug, enabled)
    state = tmp_path / "state"
    semantic = ClaudeContext(settings).mcp_config(project)
    graph = Graphify(Docker(settings, FakeRunner())).mcp_config(project)
    write_project_files(settings, project, state, semantic, graph, Pi())
    servers = json.loads((state / "agent/pi-servers.json").read_text())
    assert ("graphify" in servers) == enabled
    # The baseline policy does not allow mcp.exa.ai, so web search is not registered.
    assert "web" not in servers
    assert servers["claude-context"]["exposure"] == "hidden"
    assert set(servers["claude-context"]["toolExposure"]) == {"search_code", "get_indexing_status"}
    assert servers["claude-context"]["timeout"] == semantic["timeout"] / 1000
    assert servers["claude-context"]["env"]["OPENAI_API_KEY"] == "${OPENAI_API_KEY}"
    assert "SAME_EMBEDDING_COSINE" in servers["claude-context"]["env"]
    assert not (project.path / ".opencode").exists()
    assert not (state / "agent/opencode.json").exists()


def test_pi_web_search_needs_overlay(settings: Settings, project: Project, tmp_path: Path) -> None:
    settings.values["INFERENCE_MODEL"] = "fixture"
    overlay = settings.home / "policy.d"
    overlay.mkdir(parents=True)
    (overlay / "web.yaml").write_text("version: 1\nhttp_hosts:\n  - host: mcp.exa.ai\n")
    state = tmp_path / "state"
    semantic = ClaudeContext(settings).mcp_config(project)
    graph = Graphify(Docker(settings, FakeRunner())).mcp_config(project)
    write_project_files(
        settings, project, state, semantic, graph, Pi(), policy.load(settings, project.slug)
    )
    servers = json.loads((state / "agent/pi-servers.json").read_text())
    assert servers["web"]["toolExposure"] == {"web_search_exa": "direct"}


@pytest.mark.parametrize("name,flags", [("opencode", []), ("pi", ["--agent", "pi"])])
def test_cli_agent_launch(
    name: str, flags: list[str], settings: Settings, project: Project
) -> None:
    with patch("ccx.cli.Application") as ctor:
        app = ctor.return_value
        app.settings = settings
        app.open.return_value = project
        args = ["open", str(project.path), *flags]
        assert CliRunner().invoke(cli, args).exit_code == 0
        assert isinstance(app.open.call_args.kwargs["agent"], agents.BUILTINS[name])
        assert app.docker.interactive.call_args.args[1][0] == name
        app.docker.interactive.reset_mock()
        assert CliRunner().invoke(cli, [*args, "--no-interactive"]).exit_code == 0
        app.docker.interactive.assert_not_called()
        assert (
            CliRunner().invoke(cli, ["open", str(project.path), "--agent", "unknown"]).exit_code
            == 2
        )


def test_external_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = Mock()
    ep.name = "other"
    monkeypatch.setattr(agents, "entry_points", lambda **kwargs: [ep])
    assert "other" in agents.agent_names()
    assert agents.get_agent("other") is ep.load.return_value.return_value
