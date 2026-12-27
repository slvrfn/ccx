import json
import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from ccx.agent_files import RENDERED
from ccx.config import Settings, asset_root
from ccx.docker import REMOVAL_POLL_SECONDS, Docker
from ccx.errors import CcxError
from ccx.generated import (
    DUMMY_KEY,
    guidance,
    link_shared_agents,
    managed_config,
    opencode_config,
    unlink_shared_agents,
    write_project_files,
)
from ccx.graph.backend import Graphify
from ccx.models import Catalog, Model
from ccx.permissions import permission_rules
from ccx.process import Result
from ccx.project import Project
from ccx.semantic import ClaudeContext
from tests.conftest import FakeRunner, StubAgent, configured


def test_guidance_promotes_mcp_tools_and_keeps_safety_rules(project: Project) -> None:
    text = guidance(project).lower()
    # Names both connected MCP servers.
    assert "claude-context" in text
    assert "graphify" in text
    # Tells the model to consult them before grepping/reading many files.
    assert "consult them first" in text
    assert "grep" in text or "reading" in text
    # Generated for every project, so it must not name skills that exist only in this repository.
    assert "ccx-codebase" not in text
    # Names at least one real semantic search tool.
    assert "search_code" in text
    # Preserves the key safety rules.
    assert "clear_index" in text
    assert "uv_project_environment" in text
    assert "gpu" in text


def test_permissions_default_to_standard(settings: Settings, project: Project) -> None:
    # tests/test_permissions.py checks what the levels decide.
    assert settings.get("CCX_AGENT_PERMISSIONS") == "standard"
    config = opencode_config(settings, project, {"enabled": True}, {"enabled": True})
    assert config["permission"] == permission_rules("standard", ["explore"])
    assert config["default_agent"] == "orchestrator"
    # A Settings built directly can lack the key that config.py validation guarantees.
    values = {k: v for k, v in settings.values.items() if k != "CCX_AGENT_PERMISSIONS"}
    direct = opencode_config(Settings(settings.home, values), project, {}, {})
    assert direct["permission"] == config["permission"]


def test_model_list_and_default(settings: Settings, project: Project) -> None:
    config = opencode_config(settings, project, {}, {}, Catalog((Model("a"), Model("org/b"))))
    assert config["provider"]["ccx"]["models"] == {"a": {"name": "a"}, "org/b": {"name": "org/b"}}
    assert "model" not in config  # OpenCode keeps its own selection.
    settings.values["INFERENCE_MODEL"] = "org/b"
    config = opencode_config(settings, project, {}, {}, Catalog((Model("a"), Model("org/b"))))
    assert config["model"] == "ccx/org/b"
    assert list(config["provider"]["ccx"]["models"]) == ["a", "org/b"]
    assert list(opencode_config(settings, project, {}, {})["provider"]["ccx"]["models"]) == [
        "org/b"
    ]


def test_bifrost_details_go_into_the_config(settings: Settings, project: Project) -> None:
    settings.values["INFERENCE_MODEL"] = "alias"
    full = Model("x/a", context=9000, output=500, tools=False, images=True)
    plain = Model("x/b", tools=True, images=False)
    catalog = Catalog((Model("alias"), full, plain), bifrost=True)
    config = opencode_config(settings, project, {}, {}, catalog)
    assert config["model"] == "ccx/alias"
    assert config["provider"]["ccx"]["name"] == "Bifrost"
    # In the provider block, OpenCode would let the limits override a size the user kept.
    assert config["plugins"][0]["options"]["limits"] == {"x/a": {"context": 9000, "output": 500}}
    assert config["provider"]["ccx"]["models"] == {
        "alias": {"name": "alias"},
        "x/a": {
            "name": "x/a",
            "tool_call": False,
            "modalities": {"input": ["text", "image"], "output": ["text"]},
        },
        "x/b": {
            "name": "x/b",
            "tool_call": True,
            "modalities": {"input": ["text"], "output": ["text"]},
        },
    }


@pytest.mark.parametrize("bifrost", [False, True])
def test_only_the_local_plugin_is_configured(
    settings: Settings, project: Project, bifrost: bool
) -> None:
    # A package name would make OpenCode download it, which the network does not allow.
    config = opencode_config(settings, project, {}, {}, Catalog((Model("a"),), bifrost))
    (plugin,) = config["plugins"]
    assert plugin["package"].startswith("/opt/ccx/") and plugin["options"] == {
        "ask": bifrost,
        "limits": {},
    }


def test_delegation_is_limited_unless_full(settings: Settings, project: Project) -> None:
    assert settings.get("CCX_AGENT_DELEGATION") == "limited"
    limited = managed_config(settings)
    assert limited["experimental"]["subagent_depth"] == 2
    assert limited["experimental"]["all_flags"] is False
    assert limited["automations"] is False
    # These tools never request a permission, so only removing their plugin stops them.
    # A repository could switch off the other one, and with it every permission rule.
    first, *_, last = limited["plugins"]
    assert (first, last) == ("opencode.config.agent", "-opencode.tool.cross-session")
    full = configured(settings, CCX_AGENT_DELEGATION="full")
    assert set(managed_config(full)) == {"$schema", "plugins", "policies", "agents"}
    # A repository's config overrides opencode.json, so the limits must not live only there.
    assert not {"automations", "experimental"} & set(opencode_config(settings, project, {}, {}))


def test_agent_scripts_are_off_unless_chosen(settings: Settings) -> None:
    def experimental(**changes: str) -> Any:
        return managed_config(configured(settings, **changes)).get("experimental")

    # Written also when off, so that a repository cannot turn it on.
    assert experimental()["codemode_agents"] is False
    limited = experimental(CCX_AGENT_SCRIPTS="true")
    assert limited == {"subagent_depth": 2, "all_flags": False, "codemode_agents": True}
    # With full, the repository's config decides about the rest.
    full = experimental(CCX_AGENT_SCRIPTS="true", CCX_AGENT_DELEGATION="full")
    assert full == {"codemode_agents": True}


def test_managed_settings_are_mounted_for_opencode_only(
    settings: Settings, project: Project, runner: FakeRunner
) -> None:
    docker = Docker(settings, runner)
    for name, agent in (("opencode", None), ("stub", StubAgent())):
        state = settings.home / name
        write_project_files(settings, project, state, {}, {}, agent)
        managed = state / "agent/managed"
        expected = ["--mount", f"type=bind,src={managed},dst=/etc/opencode,readonly"]
        assert docker.managed_mounts(state) == (expected if name == "opencode" else [])
        docker.ensure(project, state, aliases=[])
        created = [c for c in runner.calls if c[:3] == ["docker", "run", "-d"]][-1]
        assert (expected[1] in created) == (name == "opencode")


def test_gitignore_keeps_the_lines_of_the_user(settings: Settings, project: Project) -> None:
    ignore = project.path / ".gitignore"
    ignore.write_text("node_modules/\n*.log")
    write_project_files(settings, project, settings.home / "state", {}, {})
    text = ignore.read_text()
    assert text.startswith("node_modules/\n*.log\n") and "graphify-out/" in text
    write_project_files(settings, project, settings.home / "state", {}, {})
    assert ignore.read_text() == text


def test_gitignore_symlink_is_refused(settings: Settings, project: Project, tmp_path: Path) -> None:
    target = tmp_path / "outside"
    target.write_text("keep\n")
    (project.path / ".gitignore").symlink_to(target)
    with pytest.raises(CcxError, match="symlink .gitignore"):
        write_project_files(settings, project, settings.home / "state", {}, {})
    assert target.read_text() == "keep\n"


def test_no_graph_means_no_server(settings: Settings, project: Project) -> None:
    disabled = Project(project.path, project.slug, False)
    config = opencode_config(settings, disabled, {}, {})
    assert "graphify" not in config["mcp"]
    assert "claude-context" in config["mcp"]


def test_generated_files_do_not_embed_keys(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    current = configured(settings, INFERENCE_API_KEY="secret-one", EMBEDDING_API_KEY="secret-two")
    current.values["SAME_EMBEDDING_COSINE"] = "0.97"
    current.values["INFERENCE_MODEL"] = "m"
    state = tmp_path / "state"
    write_project_files(current, project, state, {}, {})
    config = (state / "agent/opencode.json").read_text()
    runtime = (state / "runtime.env").read_text()
    for text in (config, runtime):
        assert "secret-one" not in text and "secret-two" not in text
    values = dict(line.split("=", 1) for line in runtime.splitlines())
    assert values["CCX_INFERENCE_API_KEY"] == DUMMY_KEY
    assert values["OPENAI_API_KEY"] == DUMMY_KEY
    assert values["MILVUS_TOKEN"] == DUMMY_KEY
    assert values["OPENAI_BASE_URL"] == "http://embedding:8081/v1"
    assert values["SAME_EMBEDDING_COSINE"] == "0.97"
    assert values["CCX_INFERENCE_BASE_URL"] == "http://inference:8080/v1"
    assert values["MILVUS_ADDRESS"] == "milvus:19530"
    assert json.loads(config)["provider"]["ccx"]["options"]["baseURL"] == (
        "http://inference:8080/v1"
    )
    # ccx no longer writes into the repository's .opencode directory.
    assert not (project.path / ".opencode").exists()
    assert (state / "agent/opencode/skills/ccx-context/SKILL.md").exists()
    assert (state / "agent/opencode/plugins/ccx-context.js").exists()
    before = (project.path / ".gitignore").read_text()
    write_project_files(current, project, state, {}, {})
    assert (project.path / ".gitignore").read_text() == before


def test_proxy_and_outbound_settings(settings: Settings, project: Project, tmp_path: Path) -> None:
    state = tmp_path / "state"
    write_project_files(settings, project, state, {}, {})
    values = dict(line.split("=", 1) for line in (state / "runtime.env").read_text().splitlines())
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert values[key] == "http://egress-proxy:3128"
    assert {"inference", "embedding", "milvus"} <= set(values["NO_PROXY"].split(","))
    assert values["no_proxy"] == values["NO_PROXY"]
    assert values["NODE_USE_ENV_PROXY"] == "1"
    assert values["OPENCODE_DISABLE_AUTOUPDATE"] == "true"
    assert values["OPENCODE_DISABLE_MODELS_FETCH"] == "true"
    assert values["OPENCODE_CONFIG_DIR"] == "/home/ccx/.config/ccx-opencode"
    config = json.loads((state / "agent/opencode.json").read_text())
    assert config["autoupdate"] is False
    assert config["share"] == "disabled"


def test_local_and_remote_agent_config_are_identical(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    remote = configured(settings, SIDECAR_MODE="remote", MILVUS_REMOTE_ADDRESS="milvus.corp:443")
    remote.validate_isolation()
    outputs = []
    for index, current in enumerate((settings, remote)):
        state = tmp_path / f"state{index}"
        write_project_files(current, project, state, {}, {})
        outputs.append(
            ((state / "runtime.env").read_text(), (state / "agent/opencode.json").read_text())
        )
    assert outputs[0] == outputs[1]


def test_uv_settings_forwarded_to_container(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    current = configured(settings, UV_HTTP_TIMEOUT="600", UV_CONCURRENT_DOWNLOADS="1")
    state = tmp_path / "state"
    write_project_files(current, project, state, {}, {})
    values = dict(line.split("=", 1) for line in (state / "runtime.env").read_text().splitlines())
    assert values["UV_HTTP_TIMEOUT"] == "600"
    assert values["UV_CONCURRENT_DOWNLOADS"] == "1"
    assert values["UV_CACHE_DIR"] == os.environ.get("UV_CACHE_DIR", "/home/ccx/.cache/uv")
    assert values["UV_PROJECT_ENVIRONMENT"] == os.environ.get(
        "UV_PROJECT_ENVIRONMENT", "/home/ccx/.venvs/project"
    )
    assert values["UV_LINK_MODE"] == "copy"
    assert "UV_HTTP_RETRIES" not in values  # Not available in pinned uv 0.6.14.


def ensure(
    settings: Settings, project: Project, runner: FakeRunner, state: Path, **options: Any
) -> Docker:
    docker = Docker(settings, runner)
    docker.settle = 0
    aliases = ["inference", "embedding", "milvus", "team-svc"]
    docker.ensure(project, state, **{"aliases": aliases, **options})
    return docker


def command(runner: FakeRunner, prefix: list[str], name: str) -> list[str]:
    return next(c for c in runner.calls if c[: len(prefix)] == prefix and name in c)


@pytest.mark.parametrize(("uid", "gid"), [(0, 1000), (1000, 0), (0, 0)])
def test_build_refuses_root(
    settings: Settings,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    uid: int,
    gid: int,
) -> None:
    """A root uid or gid fails before any docker command is issued.

    The autouse non_root_host_user fixture pins uid/gid to 1000; this override
    runs after it and wins, so the guard in Docker.build is what the test sees.
    """
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "getgid", lambda: gid)
    with pytest.raises(CcxError, match="non-root host user"):
        Docker(settings, runner).build("both")
    assert runner.calls == []


def test_build_maps_the_host_user(
    settings: Settings, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1234)
    monkeypatch.setattr(os, "getgid", lambda: 2345)
    settings.initialize()
    docker = Docker(settings, runner)
    docker.build("both")  # The image exists.
    assert [c[:3] for c in runner.calls] == [["docker", "image", "inspect"]]
    docker.build("both", rebuild=True)
    build = runner.calls[-1]
    assert build[:4] == ["docker", "build", "-t", docker.image_tag("both")]
    assert build[-1] == str(settings.home)
    arguments = {build[i + 1] for i, a in enumerate(build) if a == "--build-arg"}
    pins = ("OPENCODE_IMAGE", "GRAPHIFY_VERSION", "CLAUDE_CONTEXT_VERSION")
    assert arguments == {
        "CCX_UID=1234",
        "CCX_GID=2345",
        *(f"{key}={settings.get(key)}" for key in pins),
    }


def test_missing_image_is_built(settings: Settings) -> None:
    class NoImage(FakeRunner):
        def run(self, args: Any, **kwargs: Any) -> Result:
            result = super().run(args, **kwargs)
            if list(args[:3]) == ["docker", "image", "inspect"]:
                raise CcxError("No such image")
            return result

    settings.initialize()
    runner = NoImage()
    Docker(settings, runner).build("both")
    assert [c[1] for c in runner.calls] == ["image", "build"]


def test_docker_command_isolated(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    ensure(settings, project, runner, tmp_path)
    run = command(runner, ["docker", "run"], project.container)
    assert "--privileged" not in run
    assert "--cap-drop=ALL" in run
    assert "no-new-privileges" in run
    assert "--cap-add" not in " ".join(run)
    assert "host.docker.internal:host-gateway" not in run
    assert "context-net" not in run
    assert run[run.index("--network") + 1] == project.network
    assert run.count("--network") == 1
    assert run[run.index("--dns") + 1] == "127.0.0.1"
    assert not any("docker.sock" in argument for argument in run)
    assert f"type=bind,src={project.path},dst={project.mount}" in run
    assert f"type=volume,src={project.volume},dst=/home/ccx" in run
    assert f"type=bind,src={tmp_path / 'agent'},dst=/ccx-config,readonly" in run
    # The agent never mounts the state root, the policy, the rendered files, or logs.
    for argument in run:
        assert f"src={tmp_path}," not in argument
        assert "/proxy" not in argument and "/logs" not in argument


def test_agent_hardening(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    ensure(settings, project, runner, tmp_path)
    run = command(runner, ["docker", "run"], project.container)
    assert "--read-only" in run
    assert "/tmp:rw,exec,nosuid,nodev" in run
    assert "/run:rw,nosuid,nodev" in run
    assert run[run.index("--pids-limit") + 1] == settings.get("CCX_PIDS_LIMIT")
    assert run[run.index("--memory") + 1] == settings.get("CCX_MEMORY")
    assert run[run.index("--cpus") + 1] == settings.get("CCX_CPUS")


def test_git_hooks_mounted_read_only(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    (project.path / ".git/hooks").mkdir(parents=True)
    (project.path / ".git/config").write_text("[core]\n")
    ensure(settings, project, runner, tmp_path)
    run = command(runner, ["docker", "run"], project.container)
    for name in ("hooks", "config"):
        src = project.path / ".git" / name
        assert f"type=bind,src={src},dst={project.mount}/.git/{name},readonly" in run
    runner.calls.clear()
    off = configured(settings, CCX_PROTECT_GIT_HOOKS="false")
    ensure(off, project, runner, tmp_path)
    run = command(runner, ["docker", "run"], project.container)
    assert not any(".git/hooks" in argument for argument in run)


def test_internal_network_created(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    ensure(settings, project, runner, tmp_path)
    create = command(runner, ["docker", "network", "create"], project.network)
    assert "--internal" in create
    assert "ccx.managed=true" in create
    egress = command(runner, ["docker", "network", "create"], "ccx-egress")
    assert "--internal" not in egress


def test_proxy_and_gateway_containers(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    ensure(settings, project, runner, tmp_path)
    proxy = command(runner, ["docker", "create"], project.proxy)
    gateway = command(runner, ["docker", "create"], project.gateway)
    for args, image in ((proxy, "CCX_PROXY_IMAGE"), (gateway, "CCX_GATEWAY_IMAGE")):
        assert settings.get(image) in args and "@sha256:" in settings.get(image)
        assert "--read-only" in args and "--cap-drop=ALL" in args
        assert args[args.index("--user") + 1] != "0:0"
        assert not any("docker.sock" in a for a in args)
    assert proxy[proxy.index("--network-alias") + 1] == "egress-proxy"
    aliases = [gateway[i + 1] for i, a in enumerate(gateway) if a == "--network-alias"]
    assert aliases == ["inference", "embedding", "milvus", "team-svc"]
    assert "host.docker.internal:host-gateway" in gateway
    assert "host.docker.internal:host-gateway" not in proxy
    connects = [c for c in runner.calls if c[:3] == ["docker", "network", "connect"]]
    assert ["docker", "network", "connect", "ccx-egress", project.proxy] in connects
    assert ["docker", "network", "connect", "context-net", project.gateway] in connects
    assert ["docker", "network", "connect", "context-net", project.proxy] not in connects
    for source, target in (("squid", "/etc/ccx-proxy"), ("gateway", "/etc/ccx-gateway")):
        mount = f"type=bind,src={tmp_path / 'proxy' / source},dst={target},readonly"
        assert mount in (proxy if source == "squid" else gateway)
    # Docker.remove finds the containers by these labels.
    for args in (proxy, gateway, command(runner, ["docker", "run"], project.container)):
        labels = {args[i + 1] for i, a in enumerate(args) if a == "--label"}
        assert {"ccx.managed=true", f"ccx.slug={project.slug}"} <= labels
    # Logging is off by default: no log mount on any container.
    assert not any("/var/log/ccx" in a for a in proxy)


def test_proxy_log_mount_only_on_proxy(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    ensure(settings, project, runner, tmp_path, log_dir=tmp_path / "logs")
    proxy = command(runner, ["docker", "create"], project.proxy)
    assert f"type=bind,src={tmp_path / 'logs'},dst=/var/log/ccx" in proxy
    for other in (
        command(runner, ["docker", "create"], project.gateway),
        command(runner, ["docker", "run"], project.container),
    ):
        assert not any("logs" in a for a in other)


def test_remote_gateway_skips_platform_network(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    remote = configured(settings, SIDECAR_MODE="remote", MILVUS_REMOTE_ADDRESS="m.corp:443")
    ensure(remote, project, runner, tmp_path)
    assert ["docker", "network", "connect", "context-net", project.gateway] not in runner.calls


def test_sidecar_failure_reports_logs(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    runner.running = "false"
    with pytest.raises(CcxError, match="not running"):
        ensure(settings, project, runner, tmp_path)
    assert any(c[:3] == ["docker", "logs", "--tail"] for c in runner.calls)


class StackReuseRunner(FakeRunner):
    """Scripted FakeRunner for stack reuse tests.

    `docker ps` lists every id in `containers`; `docker rm -f <id>` drops it,
    so Docker.remove() finds what it must remove and its poll loop then sees an
    empty list. `docker inspect` answers "false" for names in `stopped` and
    `self.running` for everything else.
    """

    def __init__(self, *containers: str) -> None:
        super().__init__()
        self.containers = set(containers)
        self.stopped: set[str] = set()

    def run(self, args: Any, **kwargs: Any) -> Result:
        self.calls.append(list(args))
        self.environments.append(kwargs.get("env"))
        if list(args[:2]) == ["docker", "ps"]:
            return Result(stdout="\n".join(sorted(self.containers)))
        if list(args[:3]) == ["docker", "rm", "-f"]:
            self.containers.discard(args[3])
            self.stopped.discard(args[3])
        if list(args[:2]) == ["docker", "inspect"] and "{{json .State.Running}}" in args:
            return Result(stdout="false" if args[-1] in self.stopped else self.running)
        return self.response


def stack_state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    for name in (
        "runtime.env",
        "proxy/squid/squid.conf",
        "proxy/gateway/nginx.conf",
        "agent/managed/opencode.json",
    ):
        path = state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("first")
    return state


def running_stack(runner: StackReuseRunner, project: Project) -> None:
    """Pretend the daemon still lists the three containers the last ensure made."""
    runner.containers.update((project.container, project.proxy, project.gateway))


def lifecycle_calls(runner: FakeRunner) -> list[list[str]]:
    """The commands that only appear on the full remove/recreate path."""
    return [
        c
        for c in runner.calls
        if c[:2] in (["docker", "rm"], ["docker", "run"], ["docker", "create"])
        or c[:3] == ["docker", "network", "create"]
    ]


def test_ensure_reuses_untouched_stack(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner("stale123")
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    stack = json.loads((state / "stack.json").read_text())
    assert {"hash", "image", "updated"} <= set(stack)
    assert stack["image"] == Docker(settings, runner).image_tag("both")
    assert lifecycle_calls(runner), "the first open takes the full lifecycle path"
    # Every open copies the generated config into the agent container again.
    target = "/home/ccx/.config/ccx-opencode"
    enter = ["docker", "exec", "--workdir", project.mount, project.container]
    seed = [
        [*enter, "rm", "-rf", target],
        [*enter, "mkdir", "-p", target],
        [*enter, "cp", "-a", "/ccx-config/opencode/.", target],
        [*enter, "python", "-m", "ccx.runtime.prepare_home"],
    ]
    assert runner.calls[-len(seed) :] == seed
    runner.calls.clear()
    ensure(settings, project, runner, state)
    # Nothing that shapes the stack changed and all three containers run:
    # no remove, network, create or run command at all.
    assert lifecycle_calls(runner) == []
    assert [c for c in runner.calls if c[:2] == ["docker", "exec"]] == seed


@pytest.mark.parametrize(
    "change",
    [
        {"CCX_PROXY_IMAGE": "ubuntu/squid:7.2-26.04@sha256:" + "0" * 64},
        {"CCX_GATEWAY_IMAGE": "nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:" + "1" * 64},
        {"CCX_MEMORY": "16g"},
        {"CCX_CPUS": "8"},
        {"CCX_PIDS_LIMIT": "2048"},
        {"CCX_AGENT_PERMISSIONS": "strict"},
        {"CCX_AGENT_DELEGATION": "full"},
        {"CCX_AGENT_SCRIPTS": "true"},
        {"CCX_START_AGENT": "build"},
        {"CCX_PROXY_LOG": "on"},
        {"SIDECAR_MODE": "remote", "MILVUS_REMOTE_ADDRESS": "m.corp:443"},
        {"file": "state/runtime.env"},
        {"file": "state/proxy/squid/squid.conf"},
        {"file": "state/proxy/gateway/nginx.conf"},
        {"file": "state/agent/managed/opencode.json"},
        {"file": "state/rendered-agents/reviewer.md"},
        {"aliases": ["inference", "embedding", "milvus", "team-svc", "team-db"]},
        {"log_dir": Path("/var/log/project")},
    ],
    ids=lambda change: str(change.get("file") or next(iter(change))),
)
def test_changed_input_recreates_the_containers(
    settings: Settings, project: Project, tmp_path: Path, change: dict[str, Any]
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())
    running_stack(runner, project)
    if file := change.get("file"):
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed")
    options = {key: value for key, value in change.items() if key in ("aliases", "log_dir")}
    values = {key: value for key, value in change.items() if key.isupper()}
    assert all(value != settings.get(key) for key, value in values.items())
    runner.calls.clear()
    ensure(configured(settings, **values), project, runner, state, **options)
    assert lifecycle_calls(runner)
    stack = json.loads((state / "stack.json").read_text())
    assert stack["hash"] != first["hash"]
    assert stack["image"] == first["image"]


@pytest.mark.parametrize("problem", ["agent", "proxy", "gateway", "missing", "not an object"])
def test_unusable_stack_is_recreated(
    settings: Settings, project: Project, tmp_path: Path, problem: str
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    record = state / "stack.json"
    first = json.loads(record.read_text())["hash"]
    running_stack(runner, project)
    if problem == "missing":
        record.unlink()
    elif problem == "not an object":
        record.write_text('["not", "an", "object"]\n')
    else:
        names = {"agent": project.container, "proxy": project.proxy, "gateway": project.gateway}
        runner.stopped.add(names[problem])
        record.write_text(json.dumps({"hash": first}))
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    # The inputs are the same, so the hash is too. The record was written again.
    stack = json.loads(record.read_text())
    assert stack["hash"] == first and {"image", "updated"} <= set(stack)


class RemovalRunner(FakeRunner):
    """Docker for the Docker.remove tests.

    Each `docker ps` uses one entry of `ps_answers`; the last one repeats. `errors` maps the
    second word of a command, "rm" or "network", to the message its removal fails with.
    """

    def __init__(self, project: Project, ps_answers: list[str], **errors: str) -> None:
        super().__init__()
        self.network, self.ps_answers, self.errors = project.network, ps_answers, errors

    def run(self, args: Any, **kwargs: Any) -> Result:
        super().run(args, **kwargs)
        if args[1] == "ps":
            answers = self.ps_answers
            return Result(stdout=answers.pop(0) if len(answers) > 1 else answers[0])
        if args[1:3] == ["network", "ls"]:
            return Result(stdout=f"{self.network}\n")
        if args[1] in self.errors:
            raise CcxError(f"docker failed (exit 1): {self.errors[args[1]]}")
        return self.response


def test_remove_cleans_project_resources(settings: Settings, project: Project) -> None:
    runner = RemovalRunner(project, ["abc123\ndef456\n", ""])
    Docker(settings, runner).remove(project)
    find = ["docker", "ps", "-aq", "--filter", "label=ccx.managed=true"]
    find += ["--filter", f"label=ccx.slug={project.slug}"]
    assert [c for c in runner.calls if c[:3] != ["docker", "network", "ls"]] == [
        find,
        ["docker", "rm", "-f", "abc123"],
        ["docker", "rm", "-f", "def456"],
        find,
        ["docker", "network", "rm", project.network],
    ]
    assert not any(project.volume in argument for call in runner.calls for argument in call)


@pytest.mark.parametrize(
    ("command", "message", "tolerated"),
    [
        ("rm", "Error response from daemon: No such container: abc123", True),
        ("rm", "removal of container abc123 is already in progress", True),
        ("rm", "permission denied", False),
        ("network", "Error response from daemon: network ccx-x-int not found", True),
        ("network", "Error response from daemon: no such network: ccx-x-int", True),
        ("network", "permission denied", False),
    ],
)
def test_remove_tolerates_only_what_is_already_gone(
    settings: Settings, project: Project, command: str, message: str, tolerated: bool
) -> None:
    runner = RemovalRunner(project, ["abc123\n", ""], **{command: message})
    remove = {"rm": ["rm", "-f", "abc123"], "network": ["network", "rm", project.network]}
    if tolerated:
        Docker(settings, runner).remove(project)
        assert runner.calls[-1] == ["docker", "network", "rm", project.network]
    else:
        with pytest.raises(CcxError, match=message):
            Docker(settings, runner).remove(project)
    assert ["docker", *remove[command]] in runner.calls


def test_remove_polls_until_container_is_gone(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """docker rm can return while the container still shows in ps; remove()
    re-checks until the daemon confirms it is gone."""
    sleeps: list[float] = []
    monkeypatch.setattr("ccx.docker.time.sleep", sleeps.append)
    runner = RemovalRunner(project, ["abc123\n", "abc123\n", ""])
    Docker(settings, runner).remove(project)
    assert [c[1] for c in runner.calls] == ["ps", "rm", "ps", "ps", "network", "network"]
    assert sleeps == [REMOVAL_POLL_SECONDS]


def test_remove_raises_when_removal_times_out(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every poll still lists the container; once the deadline passes the
    failure names the survivors instead of hanging."""
    clock = [0.0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr("ccx.docker.time.sleep", fake_sleep)
    monkeypatch.setattr("ccx.docker.time.monotonic", lambda: clock[0])
    runner = RemovalRunner(project, ["abc123\n"])
    with pytest.raises(CcxError, match="Containers still present.*abc123"):
        Docker(settings, runner).remove(project)


def test_exec_never_interpolates_shell(
    settings: Settings, project: Project, runner: FakeRunner
) -> None:
    query = 'hello; "$(touch /tmp/unsafe)"'
    Graphify(Docker(settings, runner)).query(project, query)
    assert query in runner.calls[-1]
    assert "sh" not in runner.calls[-1]


def test_platform_waits_for_health(settings: Settings, runner: FakeRunner) -> None:
    Docker(settings, runner).platform_up(ui=True)
    assert "--wait" in runner.calls[-1]
    assert "--profile" in runner.calls[-1]
    assert "ui" in runner.calls[-1]


def test_mcp_commands(settings: Settings, project: Project, runner: FakeRunner) -> None:
    semantic = ClaudeContext(settings).mcp_config(project)
    graph = Graphify(Docker(settings, runner)).mcp_config(project)
    assert semantic["command"] == ["python", "-m", "ccx.runtime.mcp_server"]
    assert graph["command"][-1] == f"{project.mount}/graphify-out/graph.json"
    json.dumps(semantic)


def test_compose_persistence_and_loopback() -> None:
    data = yaml.safe_load((asset_root() / "compose.yaml").read_text())
    assert set(data["services"]) == {"milvus", "minio", "etcd", "attu"}
    for service in data["services"].values():
        for binding in service.get("ports", []):
            assert binding.startswith("127.0.0.1:")
    assert data["services"]["attu"]["profiles"] == ["ui"]
    assert len(data["volumes"]) == 3
    assert data["networks"]["context-net"]["name"] == "context-net"
    assert data["networks"]["ccx-storage"]["name"] == "ccx-storage"


def test_storage_is_separate_from_project_networks() -> None:
    services = yaml.safe_load((asset_root() / "compose.yaml").read_text())["services"]
    # Gateways join context-net. etcd and minio must not be on it.
    assert services["etcd"]["networks"] == ["ccx-storage"]
    assert services["minio"]["networks"] == ["ccx-storage"]
    milvus = services["milvus"]
    assert set(milvus["networks"]) == {"context-net", "ccx-storage"}
    assert milvus["networks"]["context-net"]["aliases"] == ["milvus-upstream"]
    assert "./milvus-user.yaml:/milvus/configs/user.yaml:ro" in milvus["volumes"]
    user = yaml.safe_load((asset_root() / "milvus-user.yaml").read_text())
    assert user["common"]["security"]["authorizationEnabled"] is True


def test_graph_build_streams_and_reads_host_status(settings: Settings, project: Project) -> None:
    out = Path(project.path) / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "graph.json").write_text(json.dumps({"nodes": [{"id": "a"}, {"id": "b"}], "links": []}))
    runner = Mock(return_value=Result())
    build = Graphify(Docker(settings, runner)).build(project)
    assert build["exists"] is True
    assert build["nodes"] == 2
    # Streaming: the docker exec forwards graphify output to the host console.
    assert runner.run.call_args.kwargs["stream"] is True
    assert "ccx.runtime.graph_build" in runner.run.call_args.args[0]


@pytest.fixture
def linked(project: Project, tmp_path: Path) -> Path:
    """The folder that shared agents are linked into. Two agents are installed."""
    source = tmp_path / "state" / RENDERED
    source.mkdir(parents=True)
    for name in ("a.md", "b.md", "notes.txt"):
        (source / name).write_text(f"# {name}\n")
    return project.path / ".opencode/agents"


def record_of(state: Path) -> Any:
    return json.loads((state / "shared-agents.json").read_text())


def test_link_shared_agents_missing_source_dir_returns_empty(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    assert link_shared_agents(settings, project, tmp_path / "state") == []
    assert not (project.path / ".opencode").exists()


def test_link_and_unlink_shared_agents(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    state = tmp_path / "state"
    created = link_shared_agents(settings, project, state)
    assert [p.name for p in created] == ["a.md", "b.md"] == record_of(state)
    for name in ("a.md", "b.md"):
        assert (linked / name).is_symlink()
        assert (linked / name).resolve() == (state / RENDERED / name).resolve()
    assert not (linked / "notes.txt").exists()
    unlink_shared_agents(settings, project, state)
    assert list(linked.iterdir()) == []
    assert not (state / "shared-agents.json").exists()
    unlink_shared_agents(settings, project, state)  # Without a record, nothing happens.


def test_link_shared_agents_skips_conflicting_regular_file(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    linked.mkdir(parents=True)
    (linked / "a.md").write_text("# user-owned\n")
    created = link_shared_agents(settings, project, tmp_path / "state")
    assert [p.name for p in created] == ["b.md"] == record_of(tmp_path / "state")
    assert (linked / "a.md").read_text() == "# user-owned\n"


def test_links_of_an_earlier_session_are_adopted(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    state = tmp_path / "state"
    linked.mkdir(parents=True)
    # Those sessions were killed. Older versions of ccx linked the file in the ccx home.
    (linked / "a.md").symlink_to(state / RENDERED / "a.md")
    (linked / "b.md").symlink_to(settings.home / "agents/b.md")
    assert [p.name for p in link_shared_agents(settings, project, state)] == ["b.md"]
    assert record_of(state) == ["a.md", "b.md"]
    assert (linked / "b.md").resolve() == (state / RENDERED / "b.md").resolve()
    unlink_shared_agents(settings, project, state)
    assert list(linked.iterdir()) == []


def test_link_shared_agents_refuses_symlink_agents_dir(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    linked.parent.mkdir()
    linked.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(CcxError, match="symlink"):
        link_shared_agents(settings, project, tmp_path / "state")


def test_unlink_shared_agents_keeps_user_owned_regular_file(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    state = tmp_path / "state"
    link_shared_agents(settings, project, state)
    (linked / "a.md").unlink()  # During the session.
    (linked / "a.md").write_text("# user-owned\n")
    unlink_shared_agents(settings, project, state)
    assert [p.name for p in linked.iterdir()] == ["a.md"]
    assert (linked / "a.md").read_text() == "# user-owned\n"
    assert not (state / "shared-agents.json").exists()


def test_unlink_shared_agents_keeps_other_links(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    state = tmp_path / "state"
    link_shared_agents(settings, project, state)
    (linked / "a.md").unlink()  # After a session that ended with an error.
    (linked / "a.md").symlink_to("../../team/a.md")

    assert link_shared_agents(settings, project, state) == []
    assert record_of(state) == ["b.md"]
    (linked / "b.md").unlink()  # During the session.
    (linked / "b.md").symlink_to("../../team/b.md")
    unlink_shared_agents(settings, project, state)

    assert {path.name for path in linked.iterdir()} == {"a.md", "b.md"}


def test_link_shared_agents_skips_names_without_rules(
    settings: Settings, project: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_dir = tmp_path / "state" / RENDERED
    source_dir.mkdir(parents=True)
    (source_dir / "db expert.md").write_text("---\nmode: subagent\n---\nx")
    (source_dir / "b.md").write_text('---\nname: "x*"\n---\nx')
    (source_dir / "c.md").write_text("---\nmode: subagent\n---\nx")

    created = link_shared_agents(settings, project, tmp_path / "state")

    assert [path.name for path in created] == ["c.md"]
    notes = capsys.readouterr().err
    assert 'cannot limit an agent named "db expert"' in notes and '"x*"' in notes


def test_unlink_shared_agents_tolerates_missing_symlink(
    settings: Settings, project: Project, tmp_path: Path, linked: Path
) -> None:
    state = tmp_path / "state"
    link_shared_agents(settings, project, state)
    (linked / "a.md").unlink()
    unlink_shared_agents(settings, project, state)
    assert not (state / "shared-agents.json").exists() and not list(linked.iterdir())
    link_shared_agents(settings, project, state)
    shutil.rmtree(project.path / ".opencode")  # An error here would skip the end of the session.
    unlink_shared_agents(settings, project, state)
    assert not (state / "shared-agents.json").exists()


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("true\n", False),
        ("false\n", True),
        (CcxError("docker failed (exit 1): Error: No such object: ccx-x"), True),
        (CcxError("docker failed (exit 1): Cannot connect to the Docker daemon"), False),
        (CcxError("docker timed out after 120s."), False),
    ],
)
def test_gone_needs_confirmation_from_docker(
    settings: Settings, outcome: str | CcxError, expected: bool
) -> None:
    runner = Mock()
    if isinstance(outcome, CcxError):
        runner.run.side_effect = outcome
    else:
        runner.run.return_value = Result(stdout=outcome)
    assert Docker(settings, runner).gone("ccx-x") is expected
