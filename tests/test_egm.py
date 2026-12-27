"""The bundled Elephant-Goldfish Model. tests/test_opencode_permissions.py runs it for real."""

import hashlib
from pathlib import Path

import pytest

from ccx import egm
from ccx.agent_files import Setup
from ccx.assignments import inventory
from ccx.config import LEVELS, Settings, asset_root
from ccx.generated import managed_config, opencode_config, write_project_files
from ccx.io import read_json
from ccx.permissions import AGENT_ROLES, ROLES
from ccx.project import Project
from ccx.watch import relevant
from tests.conftest import StubAgent, configured
from tests.test_permissions import outcomes

ROOT = asset_root() / "egm"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_bundle_is_as_upstream_generated_it() -> None:
    record = read_json(ROOT / "installation.json")
    files = {
        path.relative_to(ROOT).as_posix(): digest(path)
        for path in ROOT.rglob("*")
        if path.is_file() and path.parent != ROOT
    }
    assert files == record["sha256"], "Do not edit the bundle; use scripts/update-egm.sh"
    assert digest(ROOT / "opencode.json") == record["config_sha256"]
    assert (ROOT / "bundle/LICENSE").is_file()


def test_bundle_has_the_paths_of_the_image() -> None:
    # The Dockerfile copies src/ccx to /opt/ccx/ccx.
    (guard,) = egm.config()["plugins"]
    paths = [guard["package"], guard["options"]["bundle"], *egm.config()["skills"]]
    paths += guard["options"]["reviewers"].values()
    assert guard["options"]["bundle"] == egm.BUNDLE
    for path in paths:
        assert (asset_root().parent / Path(path).relative_to("/opt/ccx/ccx")).exists(), path


def test_adapter_is_merged(settings: Settings, project: Project) -> None:
    config = opencode_config(settings, project, {}, {})
    assert config["default_agent"] == "orchestrator"
    assert config["agents"].keys() == {"egm"} and {"egm", "egm-review"} < config["commands"].keys()
    assert not any("egm" in plugin["package"] for plugin in config["plugins"])
    managed = managed_config(settings)
    assert egm.config()["plugins"][0] in managed["plugins"]  # A repository cannot turn it off.
    # OpenCode would create them from the rules, also without the guard.
    assert len(egm.reviewers()) == 8 and not managed["agents"].keys() & set(egm.reviewers())


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("level", LEVELS)
def test_elephant_only_edits_designs(
    settings: Settings, project: Project, level: str, enforce: bool
) -> None:
    outcome = outcomes(settings, project, level, enforce)
    for path in ("docs/designs/a.md", ".egm/critic_report.md"):
        assert outcome("egm", "edit", path) == "ask"  # Upstream asks before each write.
    for path in ("app.py", "docs/a.md", "tests/test_a.py", ".opencode/agents/a.md"):
        assert outcome("egm", "edit", path) == "deny"
    assert outcome("egm", "shell", "git status") == "ask"
    assert outcome("egm", "shell", "touch x") == "deny"
    # The guard answers this question. A denial would hide the tool.
    assert outcome("egm", "subagent", "egm-design") == "ask"
    # The level itself must not ask, because its policies outrank the guard.
    assert outcome("build", "subagent", "egm-design") == "allow"
    assert outcome("build", "external_directory", f"{egm.BUNDLE}/*") == "allow"


def test_agents_and_roles(settings: Settings, project: Project) -> None:
    agents = {agent.name: agent for agent in inventory(settings.home, project, Setup(True))[0]}
    assert agents["egm"].mode == "primary" and not agents["egm"].custom
    assert not agents.keys() & set(egm.reviewers())
    assert ROLES[AGENT_ROLES["egm"]].edit == egm.FILES
    assert AGENT_ROLES["design-orchestrator"] == AGENT_ROLES["orchestrator"]


def test_scratch_folder(settings: Settings, project: Project) -> None:
    settings = configured(settings, GRAPHIFY_COMMIT_OUTPUT="true")
    state = settings.home / "state"
    write_project_files(settings, project, state, {}, {}, StubAgent())
    assert not (project.path / ".gitignore").exists()  # Only OpenCode has EGM.
    write_project_files(settings, project, state, {}, {})
    assert "/.egm/" in (project.path / ".gitignore").read_text().splitlines()
    config = read_json(state / "agent/opencode.json")
    assert "/ccx-config/EGM.md" in config["instructions"]
    assert (state / "agent/EGM.md").read_text() == "EGM artifact directory: .egm\n"
    assert not relevant(project, str(project.path / ".egm/report.md"))
    assert relevant(project, str(project.path / "docs/designs/a.md"))
