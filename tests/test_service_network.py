import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ccx.agents import AgentContext
from ccx.app.service import Application
from ccx.cli.commands import cli
from ccx.config import Settings
from ccx.errors import CcxError
from ccx.network.provision import Credentials
from ccx.process import Result
from ccx.project import Project, ProjectStore
from ccx.runtime import netcheck
from tests.conftest import FakeRunner, StubAgent, configured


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
    "milvus": {
        "own_status": 0,
        "own_collections": [],
        "other_list_status": 0,
        "other_collections": [],
        "other_query_status": -1,
        "other_query_reason": "StatusCode.PERMISSION_DENIED",
        "other_describe_status": -1,
        "other_describe_reason": "StatusCode.PERMISSION_DENIED",
    },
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


def test_open_renders_before_containers(settings: Settings, project: Project) -> None:
    runner = ScriptedRunner(GOOD)
    app = app_for(settings, runner)
    app.open(project.path, prepare_only=True, tools="claude-context")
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
        app.open(project.path, prepare_only=True, tools="claude-context")
    assert runner.calls == []


def test_open_offers_listed_models(
    settings: Settings, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, tools="claude-context")
    state = app.store.directory(project)
    config = json.loads((state / "agent/opencode.json").read_text())
    assert list(config["provider"]["ccx"]["models"]) == ["a", "b"]
    assert "model" not in config
    assert "CCX_INFERENCE_MODEL=\n" in (state / "runtime.env").read_text()


def test_open_uses_the_only_listed_model(settings: Settings, project: Project) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.open(project.path, prepare_only=True, tools="claude-context")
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
            tools="both" if case == "graphify" else "claude-context",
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
    app.open(project.path, prepare_only=True, tools="claude-context")
    proxy = app.store.directory(project) / "proxy"
    assert (proxy / "gateway/nginx.conf").exists()
    app.close(project)
    assert not [path for path in proxy.rglob("*") if path.is_file()]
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
        ("host_docker_internal_dns", True),
        ("direct_public_ip", True),
        ("direct_metadata", True),
        ("direct_private", True),
        ("etcd", True),
        ("minio", True),
        ("proxy_unlisted", 200),
        ("proxy_bare_ip", 200),
        ("proxy_metadata", 200),
        ("proxy_private", 200),
        ("proxy_host_gateway", 200),
        ("proxy_listed", 403),
        ("proxy_listed_other_port", 200),
        ("milvus", {"error": "unreachable"}),
    ],
)
def test_verify_reports_failures(
    settings: Settings, project: Project, key: str, value: object
) -> None:
    app = app_for(settings, ScriptedRunner({**GOOD, key: value}))
    result = app.verify(project)
    message = {"proxy_listed": "pypi.org:443", "milvus": "unreachable"}.get(key, f"{key} should")
    assert not result["ok"]
    assert len(result["failures"]) == 1 and message in result["failures"][0]


@pytest.mark.parametrize(("listed", "code"), [(200, 0), (403, 1)])
def test_cli_verify_exit_code(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch, listed: int, code: int
) -> None:
    ProjectStore(settings.home).save(project)
    runner = ScriptedRunner({**GOOD, "proxy_listed": listed})
    monkeypatch.setattr("ccx.app.service.SubprocessRunner", lambda: runner)
    result = CliRunner().invoke(cli, ["--home", str(settings.home), "verify", project.slug])
    assert result.exit_code == code
    assert json.loads(result.stdout)["ok"] is (code == 0)


def test_verify_detects_cross_project_access(settings: Settings, project: Project) -> None:
    checks = {**GOOD, "milvus": {"own_collections": ["code_other"], "other_list_status": 0}}
    result = app_for(settings, ScriptedRunner(checks)).verify(project)
    # Its own list, the other project's list, and the two calls without a result.
    assert len(result["failures"]) == 4


def test_verify_without_another_project(settings: Settings, project: Project) -> None:
    checks = {**GOOD, "milvus": {"own_status": 0, "own_collections": []}}
    assert app_for(settings, ScriptedRunner(checks)).verify(project)["ok"]


@pytest.mark.parametrize("call", ["query", "describe"])
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        # What Milvus 2.5.6 answers if the other project has no index, or no database.
        (100, "collection not found[database=ccx_other][collection=code_other]"),
        (800, "database not found[database=ccx_other]"),
        (-1, "StatusCode.UNAVAILABLE"),
        (-1, "StatusCode.DEADLINE_EXCEEDED"),
        (65535, ""),
    ],
)
def test_verify_accepts_only_a_denial(
    settings: Settings, project: Project, call: str, status: int, reason: str
) -> None:
    answer = {f"other_{call}_status": status, f"other_{call}_reason": reason}
    checks = {**GOOD, "milvus": {**GOOD["milvus"], **answer}}
    failures = app_for(settings, ScriptedRunner(checks)).verify(project)["failures"]
    assert failures == [
        f"Milvus other_{call}_status should be a permission error, not: {reason or 'no reason'}"
    ]


@pytest.mark.parametrize(
    ("changes", "failure"),
    [
        ({"other_collections": ["code_other"]}, "lists the collections of another project"),
        ({"other_query_status": 0}, "other_query_status should be a permission error"),
        ({"other_describe_status": 0}, "other_describe_status should be a permission error"),
        ({"other_list_status": 65535}, ""),
    ],
)
def test_verify_checks_each_way_into_another_project(
    settings: Settings, project: Project, changes: dict[str, Any], failure: str
) -> None:
    checks = {**GOOD, "milvus": {**GOOD["milvus"], **changes}}
    failures = app_for(settings, ScriptedRunner(checks)).verify(project)["failures"]
    assert len(failures) == bool(failure) and all(failure in text for text in failures)


@pytest.mark.parametrize("key", ["INFERENCE_API_KEY", "EMBEDDING_API_KEY", "MILVUS_ROOT_PASSWORD"])
def test_verify_detects_real_key_in_environment(
    settings: Settings, project: Project, key: str
) -> None:
    real = configured(settings, **{key: "real-secret-value"})
    runner = ScriptedRunner(GOOD, environ="OPENAI_API_KEY=real-secret-value\n")
    result = app_for(real, runner).verify(project)
    assert result["failures"] == [f"The agent container environment holds {key}."]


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
    targets: list[str] = []

    def through_proxy(target: str) -> int:
        targets.append(target)
        return 200 if target == "pypi.org:443" else 403

    monkeypatch.setattr(netcheck, "connect_via_proxy", through_proxy)
    monkeypatch.setattr("sys.argv", ["netcheck", "--skip-milvus"])
    netcheck.main()
    checks = json.loads(capsys.readouterr().out)
    assert checks["proxy_listed"] == 200 and checks["proxy_unlisted"] == 403
    assert checks["gateway_inference"] is True and checks["public_dns"] is False
    # The listed host on a port that is not listed.
    assert "pypi.org:8443" in targets


def test_cli_denied_without_logging(tmp_path: Path, project: Project) -> None:
    home = tmp_path / "home"
    runner = CliRunner()
    assert runner.invoke(cli, ["--home", str(home), "init"]).exit_code == 0
    Application(Settings.load(home)).store.save(project)
    result = runner.invoke(cli, ["--home", str(home), "policy", "denied", str(project.path)])
    assert result.exit_code == 0, result.output
    assert "CCX_PROXY_LOG=on" in result.output and "ccx open" in result.output
