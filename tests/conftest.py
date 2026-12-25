import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from dotenv import dotenv_values

# The container runtime exports PYTHONPATH=/opt/ccx, a stale installed copy of
# ccx that would shadow the working-tree source. Prefer the repository's own
# src/ so tests import the code under change, not a stale install.
_SRC_ROOT = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_ROOT in sys.path:
    sys.path.remove(_SRC_ROOT)
sys.path.insert(0, _SRC_ROOT)

from ccx.agents import AgentContext  # noqa: E402
from ccx.config import Settings, asset_root  # noqa: E402
from ccx.io import write_json  # noqa: E402
from ccx.models import Catalog, Model  # noqa: E402
from ccx.process import Result  # noqa: E402
from ccx.project import Project  # noqa: E402


@pytest.fixture(autouse=True)
def working_tree_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mirror the in-process sys.path fix above for subprocess-spawned tests:
    # the container exports PYTHONPATH=/opt/ccx (a stale install), so prepend
    # the working-tree src/ to any inherited PYTHONPATH. Subprocesses inherit
    # os.environ, making them import the code under change too.
    existing = os.environ.get("PYTHONPATH", "")
    sep = os.pathsep if existing else ""
    monkeypatch.setenv("PYTHONPATH", _SRC_ROOT + sep + existing)


@pytest.fixture(autouse=True)
def non_root_host_user(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI runners execute as root, but Docker.build refuses uid/gid 0, so the
    # baked image never leaves root-owned files in the repository. Unit tests
    # drive Docker through FakeRunner and must not depend on the host user.
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "getgid", lambda: 1000)


@pytest.fixture(autouse=True)
def hermetic_ccx_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Unit tests must not depend on the host's environment: CI relocates
    # CCX_SAFE_HOME (GitLab sets /home/runner) and dev machines may export
    # unrelated values for any setting, which would flip the shipped defaults
    # that tests assert. Strip every setting key so all Settings.load-based
    # tests see the shipped defaults; tests needing a value set it themselves.
    # Integration tests run against the real container environment and spawn
    # real tools, so leave them untouched.
    if request.node.get_closest_marker("integration"):
        return
    for key in dotenv_values(asset_root() / ".env.example", interpolate=False):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("CCX_SAFE_HOME", raising=False)
    # CCX_HOME is not a setting key, so the loop above does not cover it, but
    # test_cli_agent_launch (tests/test_agents.py) invokes the CLI without
    # --home: default_home() must not resolve the host's ~/.code-context-cli,
    # so pin it to a per-test directory instead of leaving it unset.
    monkeypatch.setenv("CCX_HOME", str(tmp_path / "ccx-home"))


@pytest.fixture(autouse=True)
def listed_models(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # Opening a project queries the inference endpoint. Tests must never contact it;
    # they change this list instead. test_models.py imports the real function.
    models = ["listed-model"]
    monkeypatch.setattr(
        "ccx.models.fetch_models", lambda settings: Catalog(tuple(map(Model, models)))
    )
    return models


class StubAgent:
    """A third-party adapter, as docs/agents.md describes. OpenCode is the only built-in."""

    context: AgentContext | None = None

    def configure(self, context: AgentContext) -> None:
        self.context = context
        write_json(context.state / "stub.json", {"mcpServers": context.servers})

    def command(self, settings: Settings, project: Project) -> list[str]:
        return ["stub"]


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.environments: list[Mapping[str, str] | None] = []
        self.response = Result()
        self.running = "true"

    def run(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        capture: bool = True,
        timeout: float | None = 120,
        stream: bool = False,
    ) -> Result:
        self.calls.append(list(args))
        self.environments.append(env)
        if list(args[:2]) == ["docker", "inspect"] and "{{json .State.Running}}" in args:
            return Result(stdout=self.running)
        return self.response


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.load(tmp_path / "home")


@pytest.fixture
def project(tmp_path: Path) -> Project:
    repo = tmp_path / "sample repo"
    repo.mkdir()
    return Project.from_path(repo)


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()
