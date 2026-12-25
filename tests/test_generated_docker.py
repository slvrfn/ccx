import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from ccx.config import Settings, asset_root
from ccx.docker import REMOVAL_POLL_SECONDS, Docker
from ccx.errors import CcxError
from ccx.generated import (
    DUMMY_KEY,
    GUIDANCE,
    link_shared_agents,
    managed_config,
    opencode_config,
    unlink_shared_agents,
    write_project_files,
)
from ccx.graph import Graphify
from ccx.graph.serve import READ_TOOLS
from ccx.models import Catalog, Model
from ccx.process import Result
from ccx.project import Project
from ccx.semantic import ClaudeContext
from tests.conftest import FakeRunner, StubAgent


def test_guidance_promotes_mcp_tools_and_keeps_safety_rules() -> None:
    guidance = GUIDANCE.lower()
    # Names both connected MCP servers.
    assert "claude-context" in guidance
    assert "graphify" in guidance
    # Tells the model to consult them before grepping/reading many files.
    assert "consult them first" in guidance
    assert "grep" in guidance or "reading" in guidance
    # Generated for every project, so it must not name skills that exist only in this repository.
    assert "ccx-codebase" not in guidance
    # Names at least one real semantic search tool.
    assert "search_code" in guidance
    # Preserves the key safety rules.
    assert "clear_index" in guidance
    assert "uv_project_environment" in guidance
    assert "gpu" in guidance


def test_permissions_default_to_permissive(settings: Settings, project: Project) -> None:
    # The shipped default is permissive: the contained agent runs unattended,
    # except state-changing git commands, destructive shell commands (rm, find
    # -delete, dd and eval ask; rm -rf, rm -fr and curl|sh, wget|sh style pipes
    # are denied) and destructive MCP tools.
    assert settings.get("CCX_AGENT_PERMISSIONS") == "permissive"
    config = opencode_config(settings, project, {"enabled": True}, {"enabled": True})
    permission = config["permission"]
    assert permission["*"] == "allow"
    bash = permission["bash"]
    assert bash["*"] == "allow"
    ask = {
        "git add*",
        "git am*",
        "git apply*",
        "git bisect*",
        "git checkout*",
        "git cherry-pick*",
        "git clean*",
        "git commit*",
        "git config*",
        "git fast-import*",
        "git filter-branch*",
        "git filter-repo*",
        "git gc*",
        "git merge*",
        "git mv*",
        "git notes*",
        "git prune*",
        "git pull*",
        "git push*",
        "git rebase*",
        "git reflog*",
        "git replace*",
        "git restore*",
        "git revert*",
        "git rm*",
        "git reset*",
        "git stash*",
        "git submodule*",
        "git switch*",
        "git symbolic-ref*",
        "git tag*",
        "git update-ref*",
        "git worktree*",
        "rm *",
        "find * -delete*",
        "dd *",
        "eval *",
    }
    deny = {"rm -rf*", "rm -fr*", "curl * | *", "wget * | *"}
    assert {k for k in bash if k.endswith("*") and k != "*"} == ask | deny
    assert all(bash[entry] == "ask" for entry in ask)
    assert all(bash[entry] == "deny" for entry in deny)
    # Read-only git commands have no explicit entry and fall through to allow.
    for read_only in ("git status*", "git log*", "git diff*"):
        assert read_only not in bash
    assert permission["claude-context_clear_index"] == "ask"
    for name in READ_TOOLS:
        assert permission[f"graphify_{name}"] == "allow"
    # Subagents run unattended; unknown ones and test-writer still ask.
    task = permission["task"]
    assert task["*"] == "ask"
    for agent in ("explore", "general", "builder", "code-reviewer"):
        assert task[agent] == "allow"
    assert task["test-writer"] == "ask"


def test_permissions_missing_key_falls_back_to_permissive(
    settings: Settings, project: Project
) -> None:
    # A Settings built directly can lack the key that config.py validation
    # normally guarantees; opencode_config() falls back to the permissive policy.
    values = {k: v for k, v in settings.values.items() if k != "CCX_AGENT_PERMISSIONS"}
    direct = Settings(settings.home, values)
    config = opencode_config(direct, project, {"enabled": True}, {"enabled": True})
    permission = config["permission"]
    assert permission["*"] == "allow"
    assert permission["bash"]["*"] == "allow"
    assert permission["bash"]["git push*"] == "ask"


def test_permissions_strict_mode_is_conservative(settings: Settings, project: Project) -> None:
    strict = Settings(settings.home, {**settings.values, "CCX_AGENT_PERMISSIONS": "strict"})
    config = opencode_config(strict, project, {"enabled": True}, {"enabled": True})
    permission = config["permission"]
    assert permission["*"] == "ask"
    assert permission["read"] == "allow"
    assert permission["glob"] == "allow"
    assert permission["grep"] == "allow"
    assert permission["graphify_*"] == "ask"
    assert permission["claude-context_search_code"] == "allow"
    assert permission["claude-context_get_indexing_status"] == "allow"
    assert permission["claude-context_index_codebase"] == "allow"
    assert permission["claude-context_clear_index"] == "ask"
    for name in READ_TOOLS:
        assert permission[f"graphify_{name}"] == "allow"
    assert "bash" not in permission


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
    assert limited["experimental"] == {"subagent_depth": 1}
    assert limited["automations"] is False
    # These tools never request a permission, so only removing their plugin stops them.
    assert limited["plugins"] == ["-opencode.tool.cross-session"]
    full = Settings(settings.home, {**settings.values, "CCX_AGENT_DELEGATION": "full"})
    assert set(managed_config(full)) == {"$schema"}
    # A repository's config overrides opencode.json, so the limits must not live only there.
    assert not {"automations", "experimental"} & set(opencode_config(settings, project, {}, {}))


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
        docker.ensure(project, state)
        created = [c for c in runner.calls if c[:3] == ["docker", "run", "-d"]][-1]
        assert (expected[1] in created) == (name == "opencode")


@pytest.mark.parametrize(
    "change", [{"CCX_AGENT_DELEGATION": "full"}, {"CCX_AGENT_PERMISSIONS": "strict"}]
)
def test_agent_rules_change_the_stack_hash(
    settings: Settings, project: Project, runner: FakeRunner, change: dict[str, str]
) -> None:
    state = settings.home / "state"
    hashes = []
    for values in ({}, change):
        current = Settings(settings.home, {**settings.values, **values})
        write_project_files(current, project, state, {}, {})
        hashes.append(
            Docker(current, runner).stack_hash(project, state, state, state, (), log_dir=None)
        )
    assert hashes[0] != hashes[1]


def test_no_graph_means_no_server(settings: Settings, project: Project) -> None:
    disabled = Project(project.path, project.slug, False)
    config = opencode_config(settings, disabled, {}, {})
    assert "graphify" not in config["mcp"]
    assert "claude-context" in config["mcp"]


def test_generated_files_do_not_embed_keys(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    configured = Settings(
        settings.home,
        {**settings.values, "INFERENCE_API_KEY": "secret-one", "EMBEDDING_API_KEY": "secret-two"},
    )
    configured.values["SAME_EMBEDDING_COSINE"] = "0.97"
    configured.values["INFERENCE_MODEL"] = "m"
    state = tmp_path / "state"
    write_project_files(configured, project, state, {}, {})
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
    write_project_files(configured, project, state, {}, {})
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
    remote = Settings(
        settings.home,
        {**settings.values, "SIDECAR_MODE": "remote", "MILVUS_REMOTE_ADDRESS": "milvus.corp:443"},
    )
    remote.validate_isolation()
    outputs = []
    for index, current in enumerate((settings, remote)):
        state = tmp_path / f"state{index}"
        write_project_files(current, project, state, {}, {})
        outputs.append(
            ((state / "runtime.env").read_text(), (state / "agent/opencode.json").read_text())
        )
    assert outputs[0] == outputs[1]


def test_legacy_opencode_files_are_removed(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    skill = project.path / ".opencode/skills/ccx-context/SKILL.md"
    plugin = project.path / ".opencode/plugins/ccx-context.js"
    own = project.path / ".opencode/plugins/team.js"
    skill.parent.mkdir(parents=True)
    plugin.parent.mkdir(parents=True)
    skill.write_text("---\nname: ccx-context\n---\n")
    plugin.write_text("export const CcxContext = async () => ({});\n")
    own.write_text("export const Team = 1;\n")
    write_project_files(settings, project, tmp_path / "state", {}, {})
    assert not skill.exists() and not plugin.exists()
    assert own.exists()


def test_legacy_cleanup_ignores_symlink(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "plugins").mkdir(parents=True)
    target = elsewhere / "plugins/ccx-context.js"
    target.write_text("export const CcxContext = 1;\n")
    (project.path / ".opencode").symlink_to(elsewhere, target_is_directory=True)
    write_project_files(settings, project, tmp_path / "state", {}, {})
    assert target.exists()


def test_legacy_plugin_define_format_is_removed(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    plugin = project.path / ".opencode/plugins/ccx-context.js"
    own = project.path / ".opencode/plugins/team.js"
    plugin.parent.mkdir(parents=True)
    plugin.write_text(
        'import { Plugin } from "@opencode/plugin"\n'
        "\n"
        "export default Plugin.define({\n"
        '  id: "ccx-context",\n'
        "  async setup(ctx) {\n"
        '    ctx.session.hook("context", () => {})\n'
        "  }\n"
        "})\n"
    )
    own.write_text("export const Team = 1;\n")
    write_project_files(settings, project, tmp_path / "state", {}, {})
    assert not plugin.exists()
    assert own.exists() and own.read_text() == "export const Team = 1;\n"


def test_uv_settings_forwarded_to_container(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    configured = Settings(
        settings.home,
        {
            **settings.values,
            "UV_HTTP_TIMEOUT": "600",
            "UV_CONCURRENT_DOWNLOADS": "1",
        },
    )
    state = tmp_path / "state"
    write_project_files(configured, project, state, {}, {})
    values = dict(line.split("=", 1) for line in (state / "runtime.env").read_text().splitlines())
    assert values["UV_HTTP_TIMEOUT"] == "600"
    assert values["UV_CONCURRENT_DOWNLOADS"] == "1"
    assert values["UV_CACHE_DIR"] == os.environ.get("UV_CACHE_DIR", "/home/ccx/.cache/uv")
    assert values["UV_PROJECT_ENVIRONMENT"] == os.environ.get(
        "UV_PROJECT_ENVIRONMENT", "/home/ccx/.venvs/project"
    )
    assert values["UV_LINK_MODE"] == "copy"
    assert "UV_HTTP_RETRIES" not in values  # Not available in pinned uv 0.6.14.


def ensure(settings: Settings, project: Project, runner: FakeRunner, state: Path) -> Docker:
    docker = Docker(settings, runner)
    docker.settle = 0
    docker.ensure(project, state, aliases=["inference", "embedding", "milvus", "team-svc"])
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
        Docker(settings, runner).build()
    assert runner.calls == []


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
    off = Settings(settings.home, {**settings.values, "CCX_PROTECT_GIT_HOOKS": "false"})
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
    # Logging is off by default: no log mount on any container.
    assert not any("/var/log/ccx" in a for a in proxy)


def test_proxy_log_mount_only_on_proxy(
    settings: Settings, project: Project, runner: FakeRunner, tmp_path: Path
) -> None:
    docker = Docker(settings, runner)
    docker.settle = 0
    docker.ensure(project, tmp_path, log_dir=tmp_path / "logs")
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
    remote = Settings(
        settings.home,
        {**settings.values, "SIDECAR_MODE": "remote", "MILVUS_REMOTE_ADDRESS": "m.corp:443"},
    )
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
    state.mkdir(parents=True)
    (state / "runtime.env").write_text("PROJECT_DIR=/workspace/sample\n")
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
    assert stack["image"] == Docker(settings, runner).image_tag()
    assert lifecycle_calls(runner), "the first open takes the full lifecycle path"
    runner.calls.clear()
    ensure(settings, project, runner, state)
    # Nothing that shapes the stack changed and all three containers run:
    # no remove, network, create or run command at all.
    assert lifecycle_calls(runner) == []
    # The config re-seed and prepare_home still run on every open.
    target = "/home/ccx/.config/ccx-opencode"
    execs = [c[5:] for c in runner.calls if c[:2] == ["docker", "exec"]]
    assert execs == [
        ["rm", "-rf", target],
        ["mkdir", "-p", target],
        ["cp", "-a", "/ccx-config/opencode/.", target],
        ["python", "-m", "ccx.runtime.prepare_home"],
    ]
    for c in runner.calls:
        if c[:2] == ["docker", "exec"]:
            assert c[2:5] == ["--workdir", project.mount, project.container]


def test_ensure_rebuilds_when_a_hashed_input_drifts(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())
    running_stack(runner, project)
    (state / "runtime.env").write_text("PROJECT_DIR=/workspace/sample\nDRIFT=1\n")
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    stack = json.loads((state / "stack.json").read_text())
    assert stack["hash"] != first["hash"]
    assert stack["image"] == first["image"]


def test_ensure_rebuilds_when_a_container_is_stopped(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    runner.stopped.add(project.proxy)  # Inputs unchanged, but the proxy died.
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    # The record is rewritten with the same hash: only the containers changed.
    assert json.loads((state / "stack.json").read_text())["hash"] == first


def test_ensure_rebuilds_when_stack_json_is_missing(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    (state / "stack.json").unlink()
    running_stack(runner, project)
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    stack = json.loads((state / "stack.json").read_text())
    assert stack["hash"] == first  # Same inputs, but the record was gone.


def drift_settings(settings: Settings, **values: str) -> Settings:
    """A Settings copy whose only change is `values`, never equal to the current value."""
    for key, value in values.items():
        assert value != settings.get(key), f"drift value for {key} equals the current setting"
    return Settings(settings.home, {**settings.values, **values})


@pytest.mark.parametrize(
    ("key", "drift"),
    [
        ("CCX_PROXY_IMAGE", "ubuntu/squid:7.2-26.04@sha256:" + "0" * 64),
        ("CCX_GATEWAY_IMAGE", "nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:" + "1" * 64),
    ],
)
def test_ensure_rebuilds_when_a_sidecar_image_pin_drifts(
    settings: Settings, project: Project, tmp_path: Path, key: str, drift: str
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    runner.calls.clear()
    ensure(drift_settings(settings, **{key: drift}), project, runner, state)
    assert lifecycle_calls(runner)
    stack = json.loads((state / "stack.json").read_text())
    assert stack["hash"] != first
    assert stack["image"] == Docker(settings, runner).image_tag()  # The agent image is unchanged.


@pytest.mark.parametrize(
    ("key", "drift"),
    [("CCX_MEMORY", "16g"), ("CCX_CPUS", "8"), ("CCX_PIDS_LIMIT", "2048")],
)
def test_ensure_rebuilds_when_a_resource_limit_drifts(
    settings: Settings, project: Project, tmp_path: Path, key: str, drift: str
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    runner.calls.clear()
    ensure(drift_settings(settings, **{key: drift}), project, runner, state)
    assert lifecycle_calls(runner)
    assert json.loads((state / "stack.json").read_text())["hash"] != first


def test_ensure_rebuilds_when_a_gateway_alias_drifts(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    runner.calls.clear()
    # The helper pins the four aliases; the second open resolves a fifth one.
    docker = Docker(settings, runner)
    docker.settle = 0
    docker.ensure(
        project, state, aliases=["inference", "embedding", "milvus", "team-svc", "team-db"]
    )
    assert lifecycle_calls(runner)
    assert json.loads((state / "stack.json").read_text())["hash"] != first


def test_ensure_rebuilds_when_shared_agents_drift(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    agents = settings.home / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.md").write_text("# reviewer\n")
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    assert json.loads((state / "stack.json").read_text())["hash"] != first


def test_ensure_rebuilds_when_the_log_dir_drifts(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)  # First open: no log directory.
    first = json.loads((state / "stack.json").read_text())["hash"]
    running_stack(runner, project)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    runner.calls.clear()
    docker = Docker(settings, runner)
    docker.settle = 0
    docker.ensure(
        project, state, aliases=["inference", "embedding", "milvus", "team-svc"], log_dir=log_dir
    )
    assert lifecycle_calls(runner)
    assert json.loads((state / "stack.json").read_text())["hash"] != first
    # The rebuilt proxy really carries the new log mount.
    proxy = command(runner, ["docker", "create"], project.proxy)
    assert f"type=bind,src={log_dir},dst=/var/log/ccx" in proxy


def test_ensure_rebuilds_when_stack_json_is_not_an_object(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    runner = StackReuseRunner()
    state = stack_state(tmp_path)
    ensure(settings, project, runner, state)
    first = json.loads((state / "stack.json").read_text())["hash"]
    (state / "stack.json").write_text('["not", "an", "object"]\n')
    running_stack(runner, project)
    runner.calls.clear()
    ensure(settings, project, runner, state)
    assert lifecycle_calls(runner)
    stack = json.loads((state / "stack.json").read_text())
    assert isinstance(stack, dict)  # Rewritten as an object, not copied back as a list.
    assert stack["hash"] == first  # Same inputs, but the record was unusable.
    assert {"hash", "image", "updated"} <= set(stack)


class RemovalScript(FakeRunner):
    """Scripted FakeRunner for Docker.remove tests.

    Every `docker ps` call consumes one entry of `ps_answers` (the label and
    name lookups each count); the last entry repeats once the list is used up.
    `rm_error` and `network_error` make `docker rm -f` and `docker network rm`
    fail with that daemon message; `network_name` is what `network ls` reports.
    """

    def __init__(
        self,
        ps_answers: list[str],
        *,
        rm_error: str | None = None,
        network_name: str | None = None,
        network_error: str | None = None,
    ) -> None:
        super().__init__()
        self.ps_answers = ps_answers or [""]
        self.rm_error = rm_error
        self.network_name = network_name
        self.network_error = network_error
        self.ps_index = 0

    def run(self, args: Any, **kwargs: Any) -> Result:
        self.calls.append(list(args))
        self.environments.append(kwargs.get("env"))
        if list(args[:2]) == ["docker", "ps"]:
            answer = self.ps_answers[min(self.ps_index, len(self.ps_answers) - 1)]
            self.ps_index += 1
            return Result(stdout=answer)
        if list(args[:3]) == ["docker", "rm", "-f"] and self.rm_error is not None:
            raise CcxError(f"docker failed (exit 1): {self.rm_error}")
        if list(args[:3]) == ["docker", "network", "ls"]:
            return Result(stdout=f"{self.network_name}\n" if self.network_name else "")
        if list(args[:3]) == ["docker", "network", "rm"] and self.network_error is not None:
            raise CcxError(f"docker failed (exit 1): {self.network_error}")
        return self.response


def test_remove_cleans_project_resources(settings: Settings, project: Project) -> None:
    runner = RemovalScript(["abc123\n", "abc123\n", ""], network_name=project.network)
    Docker(settings, runner).remove(project)
    # Label and name lookups resolve to the same id; dedup keeps a single rm.
    rm = [c for c in runner.calls if c[:3] == ["docker", "rm", "-f"]]
    assert rm == [["docker", "rm", "-f", "abc123"]]
    # The name fallback anchors on the container name; the volume is never touched.
    assert any(f"name=^/{project.container}$" in c for c in runner.calls)
    assert project.volume not in rm[0]
    assert ["docker", "network", "rm", project.network] in runner.calls


def test_remove_tolerates_already_in_progress(settings: Settings, project: Project) -> None:
    """A container the daemon is already removing must not fail the exit."""
    runner = RemovalScript(
        ["abc123\n", "", ""],
        rm_error="Error response from daemon: removal of container abc123 is already in progress",
    )
    Docker(settings, runner).remove(project)
    assert ["docker", "rm", "-f", "abc123"] in runner.calls


def test_remove_tolerates_no_such_container(settings: Settings, project: Project) -> None:
    """A container that vanished between lookup and rm must not fail the exit."""
    runner = RemovalScript(
        ["dead123\n", "", ""],
        rm_error="Error response from daemon: No such container: dead123",
    )
    Docker(settings, runner).remove(project)
    assert ["docker", "rm", "-f", "dead123"] in runner.calls


def test_remove_raises_unexpected_docker_error(settings: Settings, project: Project) -> None:
    runner = RemovalScript(["abc123\n", "", ""], rm_error="permission denied")
    with pytest.raises(CcxError, match="permission denied"):
        Docker(settings, runner).remove(project)


def test_remove_polls_until_container_is_gone(
    settings: Settings, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """docker rm can return while the container still shows in ps; remove()
    re-checks until the daemon confirms it is gone."""
    sleeps: list[float] = []
    monkeypatch.setattr("ccx.docker.time.sleep", sleeps.append)
    runner = RemovalScript(["abc123\n", "abc123\n", "abc123\n", ""])
    Docker(settings, runner).remove(project)
    assert [c for c in runner.calls if c[:3] == ["docker", "rm", "-f"]] == [
        ["docker", "rm", "-f", "abc123"]
    ]
    # Initial lookups (2), a first poll that still sees it (2), an empty second poll (2).
    assert sum(c[:2] == ["docker", "ps"] for c in runner.calls) == 6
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
    runner = RemovalScript(["abc123\n", "abc123\n"])
    with pytest.raises(CcxError) as excinfo:
        Docker(settings, runner).remove(project)
    message = str(excinfo.value)
    assert "Containers still present" in message and "abc123" in message


@pytest.mark.parametrize(
    "phrase",
    [
        "network {network} not found",
        "no such network: {network}",
    ],
)
def test_remove_tolerates_missing_network(
    settings: Settings, project: Project, phrase: str
) -> None:
    message = f"Error response from daemon: {phrase.format(network=project.network)}"
    runner = RemovalScript(
        ["abc123\n", "", ""],
        network_name=project.network,
        network_error=message,
    )
    Docker(settings, runner).remove(project)
    assert ["docker", "network", "rm", project.network] in runner.calls


def test_remove_raises_unexpected_network_error(settings: Settings, project: Project) -> None:
    runner = RemovalScript(
        ["abc123\n", "", ""],
        network_name=project.network,
        network_error="permission denied",
    )
    with pytest.raises(CcxError, match="permission denied"):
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


def test_link_shared_agents_missing_source_dir_returns_empty(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    assert link_shared_agents(settings, project, tmp_path / "state") == []
    assert not (project.path / ".opencode").exists()


def test_link_shared_agents_creates_symlinks_for_md_files_only(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    source_dir = settings.home / "agents"
    source_dir.mkdir(parents=True)
    (source_dir / "reviewer.md").write_text("# reviewer\n")
    (source_dir / "summarizer.md").write_text("# summarizer\n")
    (source_dir / "notes.txt").write_text("# notes\n")

    state = tmp_path / "state"
    created = link_shared_agents(settings, project, state)

    target_dir = project.path / ".opencode" / "agents"
    assert [p.name for p in created] == ["reviewer.md", "summarizer.md"]
    for name in ("reviewer.md", "summarizer.md"):
        target = target_dir / name
        assert target.is_symlink()
        assert target.resolve() == (source_dir / name).resolve()
    assert not (target_dir / "notes.txt").exists()
    assert json.loads((state / "shared-agents.json").read_text()) == [
        "reviewer.md",
        "summarizer.md",
    ]


def test_link_shared_agents_skips_conflicting_regular_file(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    source_dir = settings.home / "agents"
    source_dir.mkdir(parents=True)
    (source_dir / "a.md").write_text("# a\n")
    (source_dir / "b.md").write_text("# b\n")

    target_dir = project.path / ".opencode" / "agents"
    target_dir.mkdir(parents=True)
    (target_dir / "a.md").write_text("# user-owned\n")

    created = link_shared_agents(settings, project, tmp_path / "state")

    assert [p.name for p in created] == ["b.md"]
    assert (target_dir / "a.md").read_text() == "# user-owned\n"
    assert (target_dir / "b.md").is_symlink()


def test_link_shared_agents_skips_conflicting_symlink(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    source_dir = settings.home / "agents"
    source_dir.mkdir(parents=True)
    (source_dir / "a.md").write_text("# a\n")
    (source_dir / "b.md").write_text("# b\n")

    target_dir = project.path / ".opencode" / "agents"
    target_dir.mkdir(parents=True)
    (target_dir / "a.md").symlink_to(source_dir / "a.md")

    created = link_shared_agents(settings, project, tmp_path / "state")

    assert [p.name for p in created] == ["b.md"]
    assert (target_dir / "a.md").is_symlink()


def test_link_shared_agents_refuses_symlink_agents_dir(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    (settings.home / "agents").mkdir(parents=True)
    (project.path / ".opencode").mkdir()
    (project.path / ".opencode" / "agents").symlink_to(
        tmp_path / "elsewhere", target_is_directory=True
    )
    with pytest.raises(CcxError, match="symlink"):
        link_shared_agents(settings, project, tmp_path / "state")


def test_unlink_shared_agents_no_record_is_noop(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    unlink_shared_agents(tmp_path / "state", project)


def test_unlink_shared_agents_removes_recorded_symlinks(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    source_dir = settings.home / "agents"
    source_dir.mkdir(parents=True)
    (source_dir / "a.md").write_text("# a\n")

    state = tmp_path / "state"
    link_shared_agents(settings, project, state)
    target = project.path / ".opencode" / "agents" / "a.md"
    assert target.is_symlink()

    unlink_shared_agents(state, project)

    assert not target.exists()
    assert not (state / "shared-agents.json").exists()


def test_unlink_shared_agents_keeps_user_owned_regular_file(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    (state / "shared-agents.json").write_text(json.dumps(["a.md"]))

    target_dir = project.path / ".opencode" / "agents"
    target_dir.mkdir(parents=True)
    (target_dir / "a.md").write_text("# user-owned\n")

    unlink_shared_agents(state, project)

    assert (target_dir / "a.md").read_text() == "# user-owned\n"
    assert not (state / "shared-agents.json").exists()


def test_unlink_shared_agents_tolerates_missing_symlink(
    settings: Settings, project: Project, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    (state / "shared-agents.json").write_text(json.dumps(["gone.md"]))

    unlink_shared_agents(state, project)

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
