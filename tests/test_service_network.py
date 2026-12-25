import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ccx.agents import AgentContext
from ccx.cli import cli
from ccx.config import Settings
from ccx.errors import CcxError
from ccx.process import Result
from ccx.project import Project
from ccx.provision import Credentials
from ccx.runtime import netcheck
from ccx.service import Application
from tests.conftest import FakeRunner, StubAgent


class NeedsModel(StubAgent):
    def configure(self, context: AgentContext) -> None:
        if not context.settings.get("INFERENCE_MODEL"):
            raise CcxError("Set INFERENCE_MODEL.")


class FakeProvisioner:
    def __init__(self) -> None:
        self.projects: list[str] = []

    def provision(self, project: Project) -> Credentials:
        self.projects.append(project.slug)
        return Credentials(f"{project.milvus_name}:pw-Test-1", project.milvus_name)


GOOD: dict[str, Any] = {
    "public_dns": False,
    "host_docker_internal_dns": False,
    "direct_public_ip": False,
    "direct_metadata": False,
    "direct_private": False,
    "etcd": False,
    "minio": False,
    "proxy_unlisted": 403,
    "proxy_bare_ip": 403,
    "proxy_metadata": 403,
    "proxy_private": 403,
    "proxy_host_gateway": 403,
    "proxy_listed": 200,
    "proxy_listed_other_port": 403,
    "milvus": {"own_status": 0, "own_collections": [], "other_list_status": 65535},
}


class ScriptedRunner(FakeRunner):
    def __init__(self, checks: dict[str, Any], environ: str = "PATH=/usr/bin\n") -> None:
        super().__init__()
        self.checks, self.environ, self.version = checks, environ, "27.3.1"

    def run(self, args: Any, **kwargs: Any) -> Result:
        result = super().run(args, **kwargs)
        if list(args[:2]) == ["docker", "version"]:
            return Result(stdout=self.version)
        if "ccx.runtime.netcheck" in args:
            return Result(stdout=json.dumps(self.checks))
        if "sh" in args and any("environ" in a for a in args):
            return Result(stdout=self.environ)
        if list(args[:2]) == ["docker", "inspect"]:
            return Result(stdout="true")
        return result


def app_for(settings: Settings, runner: FakeRunner) -> Application:
    app = Application(settings, runner, FakeProvisioner())
    app.docker.settle = 0
    return app


def configured(settings: Settings, **values: str) -> Settings:
    return Settings(settings.home, {**settings.values, **values})


def test_open_renders_before_containers(settings: Settings, project: Project) -> None:
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    app.open(project.path, prepare_only=True, graph=False)
    state = app.store.directory(project)
    assert (state / "proxy/squid/squid.conf").exists()
    assert (state / "proxy/gateway/nginx.conf").exists()
    assert (state / "agent/opencode.json").exists()
    assert app.provisioner is not None
    assert not (settings.home / "projects" / project.slug / "logs").exists()


def test_invalid_overlay_stops_before_docker(settings: Settings, project: Project) -> None:
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    overlay = settings.home / "policy.d/bad.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("version: 1\nhttp_hosts:\n  - host: 8.8.8.8\n")
    with pytest.raises(CcxError, match="bad.yaml:3"):
        app.open(project.path, prepare_only=True, graph=False)
    assert not any(c[:2] == ["docker", "run"] for c in runner.calls)
    assert not any(c[:3] == ["docker", "compose", "up"] for c in runner.calls)


def test_open_offers_listed_models(
    settings: Settings, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, graph=False)
    state = app.store.directory(project)
    config = json.loads((state / "agent/opencode.json").read_text())
    assert list(config["provider"]["ccx"]["models"]) == ["a", "b"]
    assert "model" not in config
    assert "CCX_INFERENCE_MODEL=\n" in (state / "runtime.env").read_text()


def test_open_uses_the_only_listed_model(settings: Settings, project: Project) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, graph=False)
    state = app.store.directory(project)
    assert "CCX_INFERENCE_MODEL=listed-model\n" in (state / "runtime.env").read_text()
    config = json.loads((state / "agent/opencode.json").read_text())
    assert config["model"] == "ccx/listed-model"
    # The CLI builds the launch command from app.settings.
    assert app.settings.get("INFERENCE_MODEL") == "listed-model"


@pytest.mark.parametrize("case", ["adapter", "graphify", "empty"])
def test_missing_model_stops_before_docker(
    settings: Settings,
    project: Project,
    listed_models: list[str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    listed_models[:] = [] if case == "empty" else ["a", "b"]
    if case == "graphify":
        monkeypatch.setenv("GRAPHIFY_SEMANTIC_EXTRACTION", "true")
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    with pytest.raises(CcxError, match="INFERENCE_MODEL"):
        app.open(
            project.path,
            prepare_only=True,
            graph=case == "graphify",
            agent=NeedsModel() if case == "adapter" else None,
        )
    assert runner.calls == []


def test_log_directory_only_when_logging(settings: Settings, project: Project) -> None:
    app = app_for(configured(settings, CCX_PROXY_LOG="on"), ScriptedRunner(GOOD))
    directory = app.log_directory(project)
    assert directory is not None and (directory.stat().st_mode & 0o777) == 0o700
    assert app_for(settings, ScriptedRunner(GOOD)).log_directory(project) is None


def test_close_removes_rendered_files(settings: Settings, project: Project) -> None:
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    app.open(project.path, prepare_only=True, graph=False)
    app.close(project)
    assert not (app.store.directory(project) / "proxy").exists()
    assert any(
        c[:3] == ["docker", "ps", "-aq"] and f"label=ccx.slug={project.slug}" in c
        for c in runner.calls
    )


def test_denied_counts(settings: Settings, project: Project) -> None:
    on = configured(settings, CCX_PROXY_LOG="on")
    app = app_for(on, ScriptedRunner(GOOD))
    assert app_for(settings, ScriptedRunner(GOOD)).denied(project) is None
    directory = on.log_directory(project.slug)
    directory.mkdir(parents=True)
    (directory / "access.log").write_text(
        "t1 deny example.com 443 default\n"
        "t2 allow pypi.org 443 baseline\n"
        "t3 deny example.com 443 default\n"
    )
    (directory / "access.log.1").write_text("t0 deny 1.1.1.1 443 hard-deny\nbroken line\n")
    assert app.denied(project) == {
        "example.com:443 (default)": 2,
        "1.1.1.1:443 (hard-deny)": 1,
    }


def test_verify_passes(settings: Settings, project: Project) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.store.save(project)
    assert app.verify(project)["ok"] is True


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("public_dns", True),
        ("direct_public_ip", True),
        ("etcd", True),
        ("proxy_unlisted", 200),
        ("proxy_bare_ip", 200),
        ("proxy_listed", 403),
        ("proxy_listed_other_port", 200),
    ],
)
def test_verify_reports_failures(
    settings: Settings, project: Project, key: str, value: object
) -> None:
    app = app_for(settings, ScriptedRunner({**GOOD, key: value}))
    result = app.verify(project)
    assert not result["ok"] and any(key in f or "pypi" in f for f in result["failures"])


def test_verify_detects_cross_project_access(settings: Settings, project: Project) -> None:
    checks = {**GOOD, "milvus": {"own_collections": ["code_other"], "other_list_status": 0}}
    result = app_for(settings, ScriptedRunner(checks)).verify(project)
    assert len(result["failures"]) == 2


def test_verify_detects_real_key_in_environment(settings: Settings, project: Project) -> None:
    real = configured(settings, INFERENCE_API_KEY="real-secret-value")
    runner = ScriptedRunner(GOOD, environ="OPENAI_API_KEY=real-secret-value\n")
    result = app_for(real, runner).verify(project)
    assert any("INFERENCE_API_KEY" in f for f in result["failures"])


def test_verify_warns_on_old_docker(settings: Settings, project: Project) -> None:
    runner = ScriptedRunner(GOOD)
    runner.version = "24.0.7"
    result = app_for(settings, runner).verify(project)
    assert any("older than 26" in f for f in result["failures"])


def test_verify_passes_other_project(settings: Settings, project: Project, tmp_path: Path) -> None:
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    other = Project.from_path(other_repo)
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    app.store.save(project)
    app.store.save(other)
    app.verify(project)
    call = next(c for c in runner.calls if "ccx.runtime.netcheck" in c)
    assert call[call.index("--other-database") + 1] == other.milvus_name
    assert call[call.index("--other-collection") + 1] == other.collection


def test_netcheck_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(netcheck, "resolves", lambda name: name in ("inference", "milvus"))
    monkeypatch.setattr(netcheck, "connects", lambda *a, **k: False)
    monkeypatch.setattr(
        netcheck, "connect_via_proxy", lambda target: 200 if target == "pypi.org:443" else 403
    )
    monkeypatch.setattr("sys.argv", ["netcheck", "--skip-milvus"])
    netcheck.main()
    checks = json.loads(capsys.readouterr().out)
    assert checks["proxy_listed"] == 200 and checks["proxy_unlisted"] == 403
    assert checks["gateway_inference"] is True and checks["public_dns"] is False


def test_cli_denied_without_logging(tmp_path: Path, project: Project) -> None:
    home = tmp_path / "home"
    runner = CliRunner()
    assert runner.invoke(cli, ["--home", str(home), "init"]).exit_code == 0
    Application(Settings.load(home)).store.save(project)
    result = runner.invoke(cli, ["--home", str(home), "policy", "denied", str(project.path)])
    assert result.exit_code == 0, result.output
    assert "CCX_PROXY_LOG=on" in result.output and "ccx open" in result.output
