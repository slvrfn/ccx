"""Notes about OpenCode config that does not work in the container."""

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ccx.app.service import Application
from ccx.cli.commands import cli
from ccx.config import Settings
from ccx.io import read_json
from ccx.network.models import Catalog, Model
from ccx.network.policy import HttpRule, Policy
from ccx.opencode.compatibility import notes, replaced_model
from ccx.project import Project
from tests.test_overrides import write
from tests.test_service_network import GOOD, ScriptedRunner, app_for
from tests.test_updates import snapshot

CATALOG = Catalog((Model("a"), Model("b/c")))
REMOTE = {"type": "remote", "url": "https://mcp.example.com/sse"}
NPX = {"type": "local", "command": ["npx", "-y", "server"]}
UNREACHABLE = "which the container cannot reach"


def allowing(*hosts: str, source: str = "user") -> Policy:
    return Policy(http=[HttpRule(host, 443, source, "test") for host in hosts])


def check(project: Project, config: Any, policy: Policy | None = None, **options: Any) -> list[str]:
    write(project.path, "opencode.json", config)
    return notes(project, policy or Policy(), CATALOG, options.pop("fallback", "a"), **options)


def test_config_that_works_has_no_notes(project: Project) -> None:
    assert notes(project, Policy(), CATALOG, "a") == []
    config = {
        "model": "ccx/b/c",
        "agent": {"build": {"model": "ccx/a#high"}, "plan": {"model": "{env:MODEL}"}},
        "plugin": ["./own.js", "-opencode.config.agent", "opencode.tool.shell"],
        "mcp": {
            "own": {"type": "local", "command": ["python", "server.py"]},
            "here": {"type": "remote", "url": "http://localhost:9000"},
            "off": {**REMOTE, "enabled": False},
            "ignored": {"url": "https://mcp.example.com"},
        },
    }
    assert check(project, config) == []


@pytest.mark.parametrize("config", ["{", "[]", '{"mcp": 1, "agent": [], "model": 3, "plugin": {}}'])
def test_config_that_cannot_be_read_has_no_notes(project: Project, config: str) -> None:
    assert check(project, config) == []


@pytest.mark.parametrize(
    ("model", "policy", "available"),
    [
        ("anthropic/claude-x", None, False),
        # ccx switches this provider off, so an allowed host does not help.
        ("anthropic/claude-x", allowing("api.anthropic.com"), False),
        ("ccx/a", None, True),
        ("ccx/missing", None, False),
        ("mistral/large", None, False),
        ("mistral/large", allowing("inference.example.com", source="settings"), False),
        ("mistral/large", allowing("api.mistral.ai"), True),  # It may be the right host.
        ("own/model", allowing("other.example.com"), False),
        ("own/model", allowing("llm.example.com"), True),
        ("no-provider", None, True),  # OpenCode ignores it.
    ],
)
def test_default_model(
    project: Project, model: str, policy: Policy | None, available: bool
) -> None:
    provider = {"own": {"options": {"baseURL": "https://llm.example.com/v1"}}}
    found = check(project, {"model": model, "provider": provider}, policy)
    assert found == (
        [] if available else [f'opencode.json: model "{model}" is not available; ccx uses a']
    )
    assert replaced_model(project.path, CATALOG, policy) is not available


def test_the_last_default_model_counts(project: Project) -> None:
    write(project.path, ".opencode/opencode.jsonc", '{"model": "ccx/a",} // last')
    assert check(project, {"model": "openai/x"}) == []
    write(project.path, ".opencode/opencode.jsonc", {"model": "openai/y"})
    (note,) = check(project, {"model": "ccx/a"}, fallback="")
    assert note.startswith('.opencode/opencode.jsonc: model "openai/y"')
    assert note.endswith("OpenCode picks another one")


def test_models_of_agents_and_commands(project: Project) -> None:
    header = "---\nmodel: openai/x\n---\nText"
    write(project.path, ".opencode/agents/team/a.md", header)
    write(project.path, ".opencode/commands/c.md", header)
    write(project.path, ".opencode/commands/plain.md", "model: openai/x")
    config = {"agent": {"d": {"model": "openai/x"}}, "command": {"e": {"model": "openai/x"}}}
    missing = 'model "openai/x" is not available'
    assert check(project, config) == [
        f"opencode.json (agent d): {missing}; it fails as a subagent",
        f".opencode/agents/team/a.md: {missing}; it fails as a subagent",
        f"opencode.json (command e): {missing}; the command fails",
        f".opencode/commands/c.md: {missing}; the command fails",
    ]


def test_models_that_the_user_replaced_have_no_notes(project: Project) -> None:
    header = "---\nmodel: openai/x\n---\nText"
    write(project.path, ".opencode/agents/team/a.md", header)
    write(project.path, ".opencode/agents/b.md", header.replace("---\nT", "name: c\n---\nT"))
    config = {"agent": {"d": {"model": "openai/x"}, "e": {"model": "openai/x"}}}
    (note,) = check(project, config, replaced=["team/a", "c", "d"])
    assert note.startswith("opencode.json (agent e)")


def test_servers_and_plugins(project: Project) -> None:
    config = {
        "mcp": {
            "docs": REMOTE,
            "npm": NPX,
            "servers": {"box": {"type": "local", "command": ["docker"]}},
        },
        "plugin": ["opencode-helper@1.0", ["with-options", {}]],
    }
    npm = f"needs registry.npmjs.org, {UNREACHABLE}"
    assert check(project, config) == [
        f'opencode.json: MCP server "docs" needs mcp.example.com, {UNREACHABLE}',
        f'opencode.json: MCP server "npm" {npm}',
        'opencode.json: MCP server "box" needs docker, which the container does not have',
        f'opencode.json: plugin "opencode-helper@1.0" {npm}',
        f'opencode.json: plugin "with-options" {npm}',
    ]
    assert len(check(project, config, allowing("*.example.com", "registry.npmjs.org"))) == 1


@pytest.mark.parametrize(
    ("nested", "switch", "off"),
    [
        (False, {"enabled": False}, True),
        (False, {"disabled": True}, False),
        (True, {"enabled": False}, False),
        (True, {"disabled": True}, True),
    ],
)
def test_each_format_has_its_own_switch(
    project: Project, nested: bool, switch: dict[str, bool], off: bool
) -> None:
    entry = {"graphify": {"type": "local", "command": ["own"], **switch}}
    found = check(project, {"mcp": {"servers": entry} if nested else entry}, tools=["graphify"])
    assert [("switches off ccx's graphify" in note) for note in found] == [True] * off


def test_variables_are_named_but_not_shown(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCS_TOKEN", "SENTINEL")
    headers = {"Authorization": "Bearer {env:DOCS_TOKEN}", "X": "{env:KNOWN}"}
    config = {"mcp": {"docs": {**REMOTE, "headers": headers}}}
    (note,) = check(project, config, allowing("mcp.example.com"), known={"KNOWN"})
    assert "DOCS_TOKEN" in note and "KNOWN" not in note and "SENTINEL" not in note


def test_config_above_the_project(tmp_path: Path) -> None:
    write(tmp_path, "opencode.json", {})  # Above the repository.
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    write(root, "opencode.json", {})
    package = root / "packages/app"
    package.mkdir(parents=True)
    (note,) = notes(Project.from_path(package), Policy(), CATALOG, "a")
    assert str(root) in note and "opencode.json" in note
    assert notes(Project.from_path(root), Policy(), CATALOG, "a") == []


def test_files_outside_the_repository_are_not_read(project: Project, tmp_path: Path) -> None:
    outside = write(tmp_path, "outside.json", {"model": "openai/x"})
    (project.path / "opencode.json").symlink_to(outside)
    assert notes(project, Policy(), CATALOG, "a") == []


def test_repository_text_cannot_control_the_terminal(project: Project) -> None:
    evil = "x\u001b[2J\ny"
    config = {
        "model": f"openai/{evil}",
        "agent": {evil: {"model": f"openai/{evil}"}},
        "mcp": {evil: {**REMOTE, "headers": {"A": f"{{env:{evil}}}"}}},
        "plugin": [evil],
    }
    found = check(project, config)
    assert len(found) == 5
    assert all(line.isprintable() for line in found)


def open_project(app: Application, project: Project, **options: Any) -> dict[str, Any]:
    app.open(project.path, prepare_only=True, tools="none", **options)
    return read_json(app.store.location(project) / "agent/managed/opencode.json")


@pytest.mark.parametrize(
    ("model", "default", "managed"),
    [("openai/x", "b", "ccx/b"), ("openai/x", "", None), ("ccx/a", "b", None), (None, "b", None)],
)
def test_open_replaces_an_unavailable_model(
    settings: Settings,
    project: Project,
    listed_models: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    model: str | None,
    default: str,
    managed: str | None,
) -> None:
    listed_models[:] = ["a", "b"]
    monkeypatch.setenv("INFERENCE_MODEL", default)
    write(project.path, "opencode.json", {"model": model} if model else {})
    before = snapshot(project.path)
    config = open_project(app_for(settings, ScriptedRunner(GOOD)), project)
    assert config.get("model") == managed
    assert config["policies"][0] == {
        "action": "provider.use",
        "resource": "ccx",
        "effect": "allow",
    }
    assert ("do not work with ccx" in capsys.readouterr().err) is (model == "openai/x")
    after = snapshot(project.path)
    assert {name: after[name] for name in before} == before


def test_config_show_lists_the_files(settings: Settings, project: Project) -> None:
    write(project.path, ".opencode/opencode.json", {})
    args = ["--home", str(settings.home), "config", "show", str(project.path), "--json"]
    report = json.loads(CliRunner().invoke(cli, args).stdout)
    assert str(project.path / ".opencode/opencode.json") in json.dumps(report)
