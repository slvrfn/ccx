"""OpenChamber, the optional GUI for OpenCode (ccx open --ui openchamber).

The last part uses real containers. Opt in with CCX_RUN_DOCKER_TESTS=1. It builds the project image,
which needs network access, but it uses a scripted model.
"""

import fcntl
import http.client
import http.cookiejar
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ccx.app.dependencies import check_build
from ccx.app.service import Application
from ccx.app.verification import verify_gui
from ccx.cli.commands import cli
from ccx.config import Settings, asset_root, shipped_defaults
from ccx.containers import openchamber
from ccx.containers.docker import Docker
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.opencode.generated import managed_config
from ccx.project import Project
from ccx.runtime import openchamber as runtime
from tests.conftest import FakeRunner, StubAgent, configured
from tests.test_opencode_permissions import script, shell, write
from tests.test_service_network import GOOD, ScriptedRunner, app_for
from tests.test_tools import DroppingProvisioner

PLUGIN = "-openchamber"


@pytest.fixture
def app(settings: Settings) -> Application:
    return app_for(settings, ScriptedRunner(GOOD))


@pytest.fixture(autouse=True)
def ports(monkeypatch: pytest.MonkeyPatch) -> set[int]:
    """Ports that other programs use. Tests do not depend on those of this computer."""
    taken: set[int] = set()
    monkeypatch.setattr(openchamber, "free", lambda port: port not in taken)
    return taken


def opened(app: Application, project: Project, ui: str | None = None, **options: Any) -> Project:
    options = {"tools": "none", "prepare_only": True, "shared_agents": True, **options}
    return app.open(project.path, ui=ui, **options)


def calls(app: Application) -> list[str]:
    runner = app.docker.runner
    assert isinstance(runner, FakeRunner)
    return [" ".join(map(str, call)) for call in runner.calls]


def find(app: Application, *words: str) -> list[str]:
    return [call for call in calls(app) if all(word in call for word in words)]


# The choice


def test_the_choice_is_remembered(settings: Settings, project: Project) -> None:
    def ui(option: str | None = None, **values: str) -> str:
        app = app_for(configured(settings, **values), ScriptedRunner(GOOD))
        # Application.open reads the settings again; environment variables are how they persist.
        with pytest.MonkeyPatch.context() as patch:
            for key, value in values.items():
                patch.setenv(key, value)
            opened(app, project, option)
        return app.store.resolve(project.slug).ui

    assert ui() == "terminal"
    assert ui(CCX_UI="openchamber") == "terminal"  # The setting is for new projects only.
    assert ui("openchamber") == "openchamber"
    assert ui() == "openchamber"
    assert ui("terminal") == "terminal"


def test_the_setting_is_for_new_projects(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCX_UI", "openchamber")
    app = app_for(Settings.load(settings.home), ScriptedRunner(GOOD))
    assert opened(app, project).gui


@pytest.mark.parametrize("key,value", [("CCX_UI", "browser"), ("CCX_UI_PORT", "70000")])
def test_invalid_settings(settings: Settings, key: str, value: str) -> None:
    with pytest.raises(CcxError, match=key):
        configured(settings, **{key: value}).validate()


def test_an_older_project_uses_the_terminal(app: Application, project: Project) -> None:
    opened(app, project)
    path = app.store.location(project) / "project.json"
    data = {key: value for key, value in read_json(path).items() if not key.startswith("ui")}
    write_json(path, data)
    stored = app.store.resolve(project.slug)
    assert (stored.ui, stored.ui_port) == ("terminal", 0)


def test_only_for_opencode(app: Application, project: Project) -> None:
    with pytest.raises(CcxError, match="--ui terminal"):
        opened(app, project, "openchamber", agent=StubAgent())
    assert not calls(app)
    opened(app, project, "openchamber")
    with pytest.raises(CcxError, match="--ui terminal"):
        opened(app, project, agent=StubAgent())
    assert not opened(app, project, "terminal", agent=StubAgent()).gui


def test_the_setting_does_not_affect_other_agents(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCX_UI", "openchamber")
    app = app_for(Settings.load(settings.home), ScriptedRunner(GOOD))
    assert not opened(app, project, agent=StubAgent()).gui


# The image


def test_the_image_has_openchamber_only_on_request(settings: Settings) -> None:
    def build(ui: str) -> str:
        app = app_for(settings, FakeRunner())
        app.docker.build("none", rebuild=True, ui=ui)
        return find(app, "docker build")[0]

    assert "OPENCHAMBER" not in build("terminal") and "CCX_UI=" not in build("terminal")
    assert "--build-arg CCX_UI=openchamber" in build("openchamber")
    version = settings.get("OPENCHAMBER_VERSION")
    assert f"--build-arg OPENCHAMBER_VERSION={version}" in build("openchamber")
    newer = Docker(configured(settings, OPENCHAMBER_VERSION="9.9.9"), FakeRunner())
    docker = Docker(settings, FakeRunner())
    assert newer.image_tag("none") == docker.image_tag("none")
    assert newer.image_tag("none", "openchamber") != docker.image_tag("none", "openchamber")
    assert docker.image_tag("none", "openchamber") != docker.image_tag("none")


def test_a_wrong_version_matters_only_with_the_gui(settings: Settings) -> None:
    settings.initialize()
    other = configured(settings, OPENCHAMBER_VERSION="9.9.9")
    check_build(other, "none")
    with pytest.raises(CcxError, match="OPENCHAMBER_VERSION"):
        check_build(other, "none", "openchamber")


def test_an_edited_dockerfile_needs_the_stage(
    settings: Settings, app: Application, project: Project
) -> None:
    settings.initialize()
    path = settings.home / "Dockerfile"
    path.write_text(re.sub(r"(?m)^ARG CCX_UI.*\n", "", path.read_text()))
    with pytest.raises(CcxError, match="does not install OpenChamber.*CCX_UI"):
        opened(app, project, "openchamber")
    assert not calls(app)
    opened(app, project, "terminal")


# Files and containers


def test_a_terminal_project_has_nothing_of_the_gui(app: Application, project: Project) -> None:
    state = app.store.location(opened(app, project))
    assert not (state / "openchamber").exists() and not (state / "proxy/relay").exists()
    assert PLUGIN not in read_json(state / "agent/managed/opencode.json")["plugins"]
    assert not find(app, "openchamber") and not find(app, project.relay)
    assert not find(app, "--publish")


def test_policy_and_password(app: Application, project: Project) -> None:
    state = app.store.location(opened(app, project, "openchamber"))
    policy = read_json(state / "openchamber/policy.json")
    assert policy["enterpriseMode"] is True
    assert policy["permissionModes"] == ["ask"] and policy["permissionDefaultMode"] == "ask"
    assert policy["workflows"]["enabled"] is False
    # Everything that opens another way in or out stays off, which is the default.
    allowed = {key for key in policy if key.startswith("allow") or key in ("relayUrl", "jev")}
    assert allowed == {"allowNetworkAccess"}
    password = state / "openchamber/password"
    text = password.read_text()
    assert len(text) >= 32
    assert password.stat().st_mode & 0o777 == 0o600
    assert password.parent.stat().st_mode & 0o777 == 0o700
    opened(app, project)
    assert password.read_text() == text
    assert not find(app, text)  # Never on a command line.


def test_the_relay_is_the_only_published_port(app: Application, project: Project) -> None:
    gui = opened(app, project, "openchamber")
    state = app.store.location(project)
    (relay,) = find(app, "docker create", "ccx.role=ui")
    assert find(app, "--publish") == [relay]
    assert f"--publish 127.0.0.1:{gui.ui_port}:3000" in relay
    for flag in ("--cap-drop=ALL", "no-new-privileges", "--read-only", "--network ccx-egress"):
        assert flag in relay
    assert app.settings.get("CCX_GATEWAY_IMAGE") in relay
    mounts = re.findall(r"src=(\S+?),dst=(\S+)", relay)
    assert mounts == [(str(state / "proxy/relay"), "/etc/ccx-relay,readonly")]
    everything = calls(app)
    agent = next(i for i, call in enumerate(everything) if "sleep infinity" in call)
    joined = f"docker network connect {project.network} {project.relay}"
    assert agent < everything.index(relay) < everything.index(joined)
    assert f"src={state / 'openchamber'},dst=/etc/openchamber,readonly" in everything[agent]
    assert f"--network {project.network}" in everything[agent]
    config = (state / "proxy/relay/nginx.conf").read_text()
    assert re.findall(r"proxy_pass (\S+);", config) == [f"http://{project.container}:3000"]
    assert "server_name 127.0.0.1 localhost;" in config and "return 403;" in config


@pytest.mark.parametrize(
    "delegation,gui,off",
    [("limited", True, True), ("limited", False, False), ("full", True, False)],
)
def test_agents_get_no_session_tools(
    settings: Settings, delegation: str, gui: bool, off: bool
) -> None:
    config = managed_config(configured(settings, CCX_AGENT_DELEGATION=delegation), gui=gui)
    assert (PLUGIN in config["plugins"]) is off


def test_reuse_and_changes(app: Application, project: Project, ports: set[int]) -> None:
    def created() -> int:
        return len(find(app, "docker create", "ccx.role=ui"))

    gui = opened(app, project, "openchamber")
    opened(app, project)
    assert created() == 1
    password = app.store.location(project) / "openchamber/password"
    password.write_text("another")
    opened(app, project)
    assert created() == 2
    ports.add(gui.ui_port)  # By this project's own relay.
    assert opened(app, project).ui_port == gui.ui_port
    assert created() == 2


def test_a_stopped_relay_is_not_reused(app: Application, project: Project) -> None:
    gui = opened(app, project, "openchamber")
    assert app.docker.stack_running(gui)
    running = app.docker.running
    app.docker.running = lambda name: name != gui.relay and running(name)  # type: ignore[method-assign]
    assert not app.docker.stack_running(gui)
    assert app.docker.stack_running(replace(gui, ui="terminal"))


# Ports


def test_each_project_has_its_own_port(
    app: Application, project: Project, tmp_path: Path, ports: set[int]
) -> None:
    first = int(shipped_defaults()["CCX_UI_PORT"])
    ports.add(first)
    assert opened(app, project, "openchamber").ui_port == first + 1
    other = tmp_path / "other"
    other.mkdir()
    # The first project keeps its port, even while it is closed.
    assert opened(app, Project.from_path(other), "openchamber").ui_port == first + 2


def test_a_taken_port_changes(
    app: Application, project: Project, ports: set[int], capsys: pytest.CaptureFixture[str]
) -> None:
    gui = opened(app, project, "openchamber")
    app.docker.running = lambda name: name != gui.relay  # type: ignore[method-assign]
    app.docker.wait_running = lambda name: None  # type: ignore[method-assign]
    ports.add(gui.ui_port)
    moved = opened(app, project)
    assert moved.ui_port == gui.ui_port + 1
    assert f"another program uses port {gui.ui_port}" in capsys.readouterr().err
    assert app.store.resolve(project.slug).ui_port == moved.ui_port


def test_no_free_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openchamber, "free", lambda port: False)
    with pytest.raises(CcxError, match="CCX_UI_PORT"):
        openchamber.choose_port(65000, ())


def test_free_finds_a_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        assert not openchamber.free(port)
    assert openchamber.free(port)


# Commands


def test_open_prints_the_address_and_returns(
    settings: Settings, project: Project, app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ccx.cli.commands.Application", lambda settings: app)
    args = ["--home", str(settings.home), "open", str(project.path), "--tools", "none"]
    result = CliRunner().invoke(cli, [*args, "--ui", "openchamber"])
    assert result.exit_code == 0, result.output
    state = app.store.location(project)
    gui = app.store.resolve(project.slug)
    assert f"http://127.0.0.1:{gui.ui_port}\n" in result.output
    assert (state / "openchamber/password").read_text() in result.output
    assert f"ccx close {project.slug}" in result.output
    (run,) = find(app, "ccx.runtime.openchamber run")
    assert run.startswith("docker exec -d ")
    assert find(app, "ccx.runtime.openchamber wait")
    assert not find(app, "docker exec", f"opencode {project.mount}")  # No terminal session.
    assert not find(app, "docker rm")
    assert (state / "agent/opencode/agents").is_symlink()  # The GUI's sessions need them.

    result = CliRunner().invoke(cli, ["--home", str(settings.home), "close", str(project.path)])
    assert result.exit_code == 0, result.output
    assert not (state / "agent/opencode/agents").is_symlink()


def test_no_interactive_does_not_start_the_gui(
    settings: Settings, project: Project, app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ccx.cli.commands.Application", lambda settings: app)
    args = ["--home", str(settings.home), "open", str(project.path), "--tools", "none"]
    result = CliRunner().invoke(cli, [*args, "--ui", "openchamber", "--no-interactive"])
    assert result.exit_code == 0, result.output
    assert find(app, "ccx.role=ui") and not find(app, "ccx.runtime.openchamber")


def test_clearing_the_index_uses_the_same_image(settings: Settings, project: Project) -> None:
    app = app_for(settings, ScriptedRunner(GOOD))
    app.provisioner = DroppingProvisioner()
    gui = opened(app, project, "openchamber", tools="claude-context")
    app.close(gui)
    built: list[str] = []
    app.docker.build = lambda tools, rebuild=False, ui="terminal": built.append(ui)  # type: ignore[method-assign,assignment]
    app.clear(gui, "claude-context")
    assert set(built) == {"openchamber"}


def test_close_stops_the_watcher(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    gui = opened(app, project, "openchamber")
    watching = [True]
    monkeypatch.setattr("ccx.app.service.is_running", lambda state: watching[0])
    with pytest.raises(CcxError, match="Stop the watcher"):
        app.close(replace(gui, ui="terminal"))
    monkeypatch.setattr("ccx.app.service.stop_watcher", lambda state: watching.clear())
    monkeypatch.setattr("ccx.app.service.is_running", lambda state: bool(watching))
    app.close(gui)


def test_status_and_verify(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    gui = opened(app, project, "openchamber")
    answers = {"/health": 200, "/api/config/settings": 401, "foreign": 403}
    monkeypatch.setattr(
        openchamber, "request", lambda project, path, host="": answers["foreign" if host else path]
    )
    published = [f"127.0.0.1:{gui.ui_port}"]
    monkeypatch.setattr(app.docker, "published", lambda name: published)
    status = app.status(gui)
    assert status["ui"] == "openchamber" and status["gui"]["ready"] is True
    password = app.store.location(project) / "openchamber/password"
    assert status["gui"]["password_file"] == str(password)
    assert password.read_text() not in json.dumps(status)
    assert verify_gui(app.docker, gui)[1] == []
    assert "gui" in app.verify(gui)["checks"]
    for key, value, message in (
        ("/api/config/settings", 200, "without a login"),
        ("/api/config/settings", 502, "does not run"),
        ("/api/config/settings", 0, "does not run"),
        ("foreign", 200, "another host name"),
    ):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(answers, key, value)
            (failure,) = verify_gui(app.docker, gui)[1]
            assert message in failure
    published[:] = [f"0.0.0.0:{gui.ui_port}"]
    assert "should be published on" in verify_gui(app.docker, gui)[1][0]
    terminal = replace(gui, ui="terminal")
    assert "gui" not in app.status(terminal) and "gui" not in app.verify(terminal)["checks"]


def test_published_ports(settings: Settings) -> None:
    runner = FakeRunner()
    runner.response = replace(runner.response, stdout="3000/tcp -> 127.0.0.1:3900\n")
    assert Docker(settings, runner).published("x") == ["127.0.0.1:3900"]


# In the container


@pytest.fixture
def container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(runtime, "RUN", tmp_path / "run")
    monkeypatch.setattr(runtime, "LOG", tmp_path / "home/log")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CCX_PROJECT_PATH", "/workspace/sample")
    monkeypatch.delenv("OPENCHAMBER_DATA_DIR", raising=False)
    return tmp_path


def test_the_first_start_adds_the_project(container: Path) -> None:
    runtime.seed_settings("/workspace/sample")
    path = container / "home/.config/openchamber/settings.json"
    data = read_json(path)
    assert [entry["path"] for entry in data["projects"]] == ["/workspace/sample"]
    assert data["activeProjectId"] == data["projects"][0]["id"]
    write_json(path, {"projects": []})
    runtime.seed_settings("/workspace/sample")
    assert read_json(path) == {"projects": []}  # The user's own choice.


def test_a_second_start_reloads(container: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(runtime, "supervise", lambda password: seen.append(password) or 0)
    assert not runtime.running()
    assert runtime.run() == 0
    assert not runtime.running()
    commands: list[Any] = []

    def reload(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        commands.append((args, env["OPENCODE_SERVER_PASSWORD"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", reload)
    with (container / "run/lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert runtime.running()
        assert runtime.run() == 0
    assert commands == [(["opencode", "reload", "--server", runtime.SERVER_URL], seen[0])]
    assert len(seen) == 1


def test_one_process_ends_the_other(container: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pids = container / "pids"
    save = "import os,sys,time; open(sys.argv[1],'a').write(f'{os.getpid()}\\n'); "
    server = [sys.executable, "-c", save + "time.sleep(60)", str(pids)]
    show = "print({k: os.environ[k] for k in os.environ if k.startswith(('OPENCODE_','OPENCHAMBER_'))})"
    monkeypatch.setattr(runtime, "SERVER", server)
    monkeypatch.setattr(runtime, "GUI", [sys.executable, "-c", save + show, str(pids)])
    monkeypatch.setattr(runtime, "fetch", lambda url, password="": pids.exists())
    assert runtime.supervise("secret") == 1
    first = int(pids.read_text().splitlines()[0])
    with pytest.raises(ProcessLookupError):
        os.kill(first, 0)
    log = runtime.LOG.read_text()
    assert "'OPENCODE_SKIP_START': 'true'" in log and "'OPENCODE_PORT': '4096'" in log
    assert "/etc/openchamber/password" in log


def test_wait(
    container: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(runtime, "fetch", lambda url, password="": {"isOpenCodeReady": True})
    assert runtime.wait() == 0
    monkeypatch.setattr(runtime, "START_SECONDS", 0)
    monkeypatch.setattr(runtime, "fetch", lambda url, password="": None)
    runtime.LOG.parent.mkdir(parents=True)
    runtime.LOG.write_text("the reason")
    assert runtime.wait() == 1
    assert "the reason" in capsys.readouterr().err


def test_both_sides_agree() -> None:
    assert runtime.GUI_PORT == openchamber.GUI_PORT
    assert str(runtime.PASSWORD) == f"{openchamber.CONFIG_DIR}/password"
    dockerfile = (asset_root() / "Dockerfile").read_text()
    assert f"COPY --from=openchamber {runtime.ROOT} {runtime.ROOT}" in dockerfile


# With real containers


class Gui:
    """A project that ccx opened with the GUI, and a logged-in browser."""

    def __init__(self, root: Path, model: str) -> None:
        self.path, self.log = root / "repo", root / "log"
        self.env = {
            **{key: value for key, value in os.environ.items() if not key.startswith("CCX_")},
            "CCX_HOME": str(root / "home"),
            "CCX_SAFE_HOME": "/home/ccx",
            "INFERENCE_API_BASE_URL": f"http://{model}:8000/v1",
            "INFERENCE_MODEL": "listed-model",
        }
        cookies = urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        self.browser = urllib.request.build_opener(urllib.request.ProxyHandler({}), cookies)

    def ccx(self, *args: str) -> str:
        command = [sys.executable, "-m", "ccx", *args]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=900)
        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
        return result.stdout

    def open(self, *args: str) -> str:
        output = self.ccx("open", str(self.path), *args)
        status = json.loads(self.ccx("status", str(self.path)))
        self.slug, self.container = status["project"], status["container"]
        self.mount, self.gui = f"/workspace/{self.slug}", status.get("gui")
        return output

    def call(self, method: str, path: str, data: Any = None) -> Any:
        url = self.gui["url"]
        request = urllib.request.Request(
            url + path,
            None if data is None else json.dumps(data).encode(),
            {"Content-Type": "application/json", "Origin": url},
            method=method,
        )
        with self.browser.open(request, timeout=30) as response:
            return json.loads(response.read() or b"null")

    def login(self) -> None:
        password = Path(self.gui["password_file"]).read_text()
        self.call("POST", "/auth/session", {"password": password})

    def prompt(self, name: str, *steps: Any, agent: str = "", **metadata: Any) -> str:
        body: dict[str, Any] = {"location": {"directory": self.mount}, "metadata": metadata}
        session = self.call("POST", "/api/session", {**body, **({"agent": agent} if agent else {})})
        identity = str(session["data"]["id"])
        self.call("POST", f"/api/session/{identity}/prompt", {"text": script(name, *steps)})
        return identity

    def results(self, name: str, count: int) -> list[str]:
        """The answers to the first tool calls of a script."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            lines = self.log.read_text().splitlines() if self.log.exists() else []
            entries = [entry for entry in map(json.loads, lines) if entry["id"] == name]
            if entries and len(entries[-1]["results"]) >= count:
                return list(entries[-1]["results"])
            time.sleep(0.2)
        raise AssertionError(f"{name} did not get {count} results")

    def question(self, session: str) -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if found := self.call("GET", f"/api/session/{session}/permission")["data"]:
                return dict(found[0])
            time.sleep(0.2)
        raise AssertionError("OpenCode did not ask")


def docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], check=True, capture_output=True, text=True)
    return result.stdout


@pytest.fixture(scope="module")
def gui(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Gui]:
    if os.environ.get("CCX_RUN_DOCKER_TESTS") != "1":
        pytest.skip("Opt in with CCX_RUN_DOCKER_TESTS=1")
    root = tmp_path_factory.mktemp("gui").resolve()
    model = f"ccx-test-model-{uuid.uuid4().hex[:8]}"
    result = Gui(root, model)
    result.path.mkdir()
    subprocess.run(["git", "init", "-q", str(result.path)], check=True)
    (result.path / "app.py").write_text("original")
    if "ccx-egress" not in docker("network", "ls", "--format", "{{.Name}}").splitlines():
        docker("network", "create", "--label", "ccx.managed=true", "ccx-egress")
    fixtures = Path(__file__).parent / "fixtures"
    docker(
        *("run", "-d", "--rm", "--name", model, "--network", "ccx-egress"),
        *("-e", "BUN_BE_BUN=1", "-e", "MODEL_PORT=8000", "-e", "MODEL_LOG=/out/log"),
        *("-v", f"{fixtures}:/fixtures:ro", "-v", f"{root}:/out"),
        *(shipped_defaults()["OPENCODE_IMAGE"], "run", "/fixtures/scripted_model.js"),
    )
    try:
        output = result.open("--tools", "none", "--ui", "openchamber")
        assert result.gui["url"] in output and result.gui["ready"]
        yield result
    finally:
        docker("rm", "-f", model)
        if hasattr(result, "slug"):
            result.ccx("close", result.slug)
            docker("volume", "rm", f"ccx-{result.slug}-home")
        shutil.rmtree(root, ignore_errors=True)


def test_real_access(gui: Gui) -> None:
    gui.ccx("verify", str(gui.path))  # Published address, login and host name.
    with pytest.raises(urllib.error.HTTPError, match="401"):
        gui.call("POST", "/auth/session", {"password": "wrong"})
    gui.login()
    policy = gui.call("GET", "/api/config/settings")
    assert policy["permissionDefaultMode"] == "ask"


def test_real_terminal_socket(gui: Gui) -> None:
    gui.login()
    jar = next(h for h in gui.browser.handlers if hasattr(h, "cookiejar")).cookiejar
    address = gui.gui["url"].removeprefix("http://")
    connection = http.client.HTTPConnection(address, timeout=10)
    headers = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Origin": gui.gui["url"],
    }
    path = f"/api/terminal/ws?directory={gui.mount}"
    connection.request("GET", path, headers=headers)
    assert connection.getresponse().status == 401
    connection.close()
    cookies = "; ".join(f"{cookie.name}={cookie.value}" for cookie in jar)
    connection.request("GET", path, headers={**headers, "Cookie": cookies})
    assert connection.getresponse().status == 101
    connection.close()


def test_real_rules_hold(gui: Gui) -> None:
    """Neither the GUI's automatic mode nor its plugin answers ccx's questions."""
    gui.login()
    settings = gui.call("PUT", "/api/config/settings", {"permissionDefaultMode": "auto"})
    assert settings["permissionDefaultMode"] == "ask"
    route = "/api/config/external-opencode-plugin"
    assert gui.call("POST", f"{route}/global-config", {})["added"]
    time.sleep(2)  # OpenCode reads its config again.
    commit = shell("git commit --allow-empty -m x")
    steps = [commit, shell("rm -rf app.py"), write("made.py")]
    session = gui.prompt("auto", *steps, agent="build", permissions={"mode": "auto"})
    question = gui.question(session)
    assert question["resources"] == ["git commit --allow-empty -m x"]
    assert not gui.call("GET", f"{route}?directory={gui.mount}")["loadedInDirectory"]
    reply = f"/api/session/{session}/permission/{question['id']}/reply"
    gui.call("POST", reply, {"decision": "once"})
    results = gui.results("auto", 3)
    assert "Permission denied" not in results[0]
    assert "Permission denied" in results[1]
    assert (gui.path / "app.py").read_text() == "original"
    assert (gui.path / "made.py").read_text() == "changed"


def test_real_start_agent(gui: Gui) -> None:
    gui.login()
    gui.prompt("start", write("app.py"), shell("touch x.py"))  # The orchestrator cannot do it.
    results = gui.results("start", 2)
    assert "is currently available" in results[0] and "Permission denied" in results[1]


def test_real_lifecycle(gui: Gui) -> None:
    def started() -> str:
        return docker("inspect", "--format", "{{.State.StartedAt}}", gui.container)

    before = started()
    kill = (
        "import os,signal\n"
        "for p in filter(str.isdigit, os.listdir('/proc')):\n"
        "    try: name = open(f'/proc/{p}/cmdline').read()\n"
        "    except OSError: continue\n"
        "    if name.startswith('/opt/openchamber/bin/node'): os.kill(int(p), signal.SIGKILL)\n"
    )
    docker("exec", gui.container, "python", "-c", kill)
    deadline = time.monotonic() + 20
    while json.loads(gui.ccx("status", gui.slug))["gui"]["ready"]:
        assert time.monotonic() < deadline
    gui.open()
    assert gui.gui["ready"] and started() == before
    url = gui.gui["url"]
    # After a close, Docker must find the mounted directories again.
    gui.ccx("close", gui.slug)
    assert gui.slug not in docker("ps", "-a", "--format", "{{.Names}}")
    gui.open()
    assert gui.gui["ready"] and gui.gui["url"] == url
    gui.open("--ui", "terminal", "--no-interactive")
    assert gui.gui is None
    assert f"{gui.container}-ui" not in docker("ps", "-a", "--format", "{{.Names}}").splitlines()
    assert "openchamber" not in docker("exec", gui.container, "ls", "/opt")
