"""Docker lifecycle adapter. Compose owns shared services; ccx owns project containers."""

import hashlib
import json
import os
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from ccx.config import Settings, asset_root
from ccx.containers.openchamber import CONFIG_DIR, GUI_PORT, directory
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.network.policy import PROXY_ALIAS
from ccx.network.render import proxy_directory
from ccx.opencode.agent_files import RENDERED
from ccx.process import Result, Runner
from ccx.project import OPENCHAMBER, TERMINAL, TOOL_CHOICES, TOOL_PINS, Project

EGRESS_NETWORK = "ccx-egress"
PLATFORM_NETWORK = "context-net"
SQUID_TEMPLATES = "/usr/share/squid/errors/templates"
SQUID_BIN = "/usr/sbin/squid-gnutls"
REMOVAL_TIMEOUT_SECONDS = 30.0  # Total grace period for docker rm to take effect
REMOVAL_POLL_SECONDS = 1.0  # Wait between rechecks that removed containers are gone


def _error_is_tolerated(message: str, *phrases: str) -> bool:
    """True when a docker failure only means the target is already gone or leaving."""
    lowered = message.lower()
    return any(phrase in lowered for phrase in phrases)


def _file_digest(path: Path) -> str:
    """sha256 hexdigest of a file's bytes, or empty string when it cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


class Docker:
    def __init__(self, settings: Settings, runner: Runner) -> None:
        self.settings, self.runner = settings, runner
        self.settle = 0.5  # seconds between start checks for proxy, gateway and agent

    def compose(self, *args: str) -> None:
        self.runner.run(
            [
                "docker",
                "compose",
                "--project-name",
                "ccx-platform",
                "--env-file",
                str(self.settings.home / ".env"),
                "-f",
                str(self.settings.home / "compose.yaml"),
                *args,
            ],
            env=self.settings.values,
            capture=False,
            timeout=600,
        )

    def platform_up(self, ui: bool = False) -> None:
        self.compose(
            *(["--profile", "ui"] if ui else []), "up", "-d", "--wait", "--wait-timeout", "180"
        )

    def _versions(self, tools: str, ui: str) -> list[str]:
        """The version settings that shape the image (see TOOL_CHOICES and UI_CHOICES)."""
        included = TOOL_CHOICES[tools]
        versions = [key for key, tool in TOOL_PINS.items() if tool in included]
        gui = ["OPENCHAMBER_VERSION"] if ui == OPENCHAMBER else []
        return ["OPENCODE_IMAGE", *versions, *gui]

    def image_tag(self, tools: str, ui: str = TERMINAL) -> str:
        material = "|".join([tools, ui, *map(self.settings.get, self._versions(tools, ui))])
        material += f"|{os.getuid()}|{os.getgid()}"
        for path in sorted(asset_root().parent.rglob("*")):
            if path.is_file() and (
                path.suffix in (".py", ".mjs", ".json", ".txt") or path.name == "Dockerfile"
            ):
                material += hashlib.sha256(path.read_bytes()).hexdigest()
        return "ccx-opencode:" + hashlib.sha256(material.encode()).hexdigest()[:12]

    def build(self, tools: str, rebuild: bool = False, ui: str = TERMINAL) -> None:
        if os.getuid() == 0 or os.getgid() == 0:
            raise CcxError(
                "Run ccx as a non-root host user so repository files retain safe ownership."
            )
        if not rebuild:
            try:
                self.runner.run(["docker", "image", "inspect", self.image_tag(tools, ui)])
                return
            except CcxError:
                pass
        from ccx.app.dependencies import check_build

        check_build(self.settings, tools, ui)
        args = [
            "docker",
            "build",
            "-t",
            self.image_tag(tools, ui),
            "-f",
            str(self.settings.home / "Dockerfile"),
        ]
        for key in self._versions(tools, ui):
            args += ["--build-arg", f"{key}={self.settings.get(key)}"]
        if tools != "both":  # The default. An older Dockerfile that you edited does not know it.
            args += ["--build-arg", f"CCX_TOOLS={tools}"]
        if ui != TERMINAL:
            args += ["--build-arg", f"CCX_UI={ui}"]
        args += [
            "--build-arg",
            f"CCX_UID={os.getuid()}",
            "--build-arg",
            f"CCX_GID={os.getgid()}",
            str(self.settings.home),
        ]
        self.runner.run(args, capture=False, timeout=1800)

    def _names(self, *args: str) -> list[str]:
        return self.runner.run(["docker", *args]).stdout.splitlines()

    def ensure_network(self, project: Project) -> None:
        """Create the project's internal network (no route out) and the shared egress bridge."""
        for name, internal in ((project.network, True), (EGRESS_NETWORK, False)):
            if name in self._names(
                "network", "ls", "--filter", f"name=^{name}$", "--format", "{{.Name}}"
            ):
                continue
            self.runner.run(
                [
                    "docker",
                    "network",
                    "create",
                    *(["--internal"] if internal else []),
                    "--label",
                    "ccx.managed=true",
                    *(["--label", f"ccx.slug={project.slug}"] if internal else []),
                    name,
                ]
            )

    def _containers(self, project: Project) -> list[str]:
        """Ids of the project's containers, running or not."""
        labels = ("ccx.managed=true", f"ccx.slug={project.slug}")
        filters = [argument for label in labels for argument in ("--filter", f"label={label}")]
        return self._names("ps", "-aq", *filters)

    def remove(self, project: Project) -> None:
        """Remove the project's agent container, proxy, gateway, relay and internal network.

        The data volume is kept: project.volume is never touched.
        """
        found = self._containers(project)
        # Remove one id at a time: a bulk rm fails the whole batch when the
        # daemon is already removing one container, breaking a retried exit.
        for container in found:
            try:
                self.runner.run(["docker", "rm", "-f", container])
            except CcxError as exc:
                if not _error_is_tolerated(str(exc), "already in progress", "no such container"):
                    raise
        if found:
            # docker rm can return before ps stops listing the container; wait
            # out the daemon instead of racing the next command against it.
            deadline = time.monotonic() + REMOVAL_TIMEOUT_SECONDS
            while True:
                survivors = self._containers(project)
                if not survivors:
                    break
                if time.monotonic() >= deadline:
                    raise CcxError(
                        f"Containers still present {REMOVAL_TIMEOUT_SECONDS:.0f}s after"
                        f" docker rm: {', '.join(survivors)}"
                    )
                time.sleep(REMOVAL_POLL_SECONDS)
        if project.network in self._names(
            "network", "ls", "--filter", f"name=^{project.network}$", "--format", "{{.Name}}"
        ):
            try:
                self.runner.run(["docker", "network", "rm", project.network])
            except CcxError as exc:
                if not _error_is_tolerated(str(exc), "no such network", "not found"):
                    raise

    def _common(self, project: Project, name: str, role: str) -> list[str]:
        return [
            "--name",
            name,
            "--label",
            "ccx.managed=true",
            "--label",
            f"ccx.slug={project.slug}",
            "--label",
            f"ccx.role={role}",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
        ]

    def _sidecar(self, name: str, networks: Sequence[str]) -> None:
        for network in networks:
            self.runner.run(["docker", "network", "connect", network, name])
        self.runner.run(["docker", "start", name])
        self.wait_running(name)

    def wait_running(self, name: str) -> None:
        """A config error makes squid or nginx exit at once; report it with its log tail."""
        for attempt in range(3):
            if attempt:
                time.sleep(self.settle)
            if not self.running(name):
                logs = ""
                try:
                    result = self.runner.run(["docker", "logs", "--tail", "20", name])
                    logs = (result.stdout + result.stderr)[-2000:]
                except CcxError:
                    pass
                raise CcxError(f"Container {name} is not running. Last log lines:\n{logs}")

    def start_proxy(self, project: Project, squid: Path, log_dir: Path | None) -> None:
        args = [
            "docker",
            "create",
            *self._common(project, project.proxy, "proxy"),
            "--network",
            project.network,
            "--network-alias",
            PROXY_ALIAS,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--pids-limit",
            "256",
            "--memory",
            "512m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec",
            "--tmpfs",
            "/run:rw,nosuid,nodev,noexec",
            "--tmpfs",
            "/var/spool/squid:rw,nosuid,nodev,noexec",
            "--tmpfs",
            "/var/log/squid:rw,nosuid,nodev,noexec",
            "--tmpfs",
            "/var/cache/squid:rw,nosuid,nodev,noexec",
            "--mount",
            f"type=bind,src={squid},dst=/etc/ccx-proxy,readonly",
            "--mount",
            f"type=bind,src={squid / 'ERR_CCX_DENIED'},dst={SQUID_TEMPLATES}/ERR_CCX_DENIED,readonly",
        ]
        if log_dir is not None:
            args += ["--mount", f"type=bind,src={log_dir},dst=/var/log/ccx"]
        args += [
            "--entrypoint",
            SQUID_BIN,
            self.settings.get("CCX_PROXY_IMAGE"),
            "-N",
            "-f",
            "/etc/ccx-proxy/squid.conf",
        ]
        self.runner.run(args)
        self._sidecar(project.proxy, [EGRESS_NETWORK])

    def start_gateway(self, project: Project, gateway: Path, aliases: Sequence[str]) -> None:
        args = [
            "docker",
            "create",
            *self._common(project, project.gateway, "gateway"),
            "--network",
            project.network,
        ]
        for alias in aliases:
            args += ["--network-alias", alias]
        args += [
            # Only the gateway reaches the host, for inference and embedding endpoints.
            "--add-host",
            "host.docker.internal:host-gateway",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--pids-limit",
            "256",
            "--memory",
            "512m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec",
            "--mount",
            f"type=bind,src={gateway},dst=/etc/ccx-gateway,readonly",
            "--entrypoint",
            "nginx",
            self.settings.get("CCX_GATEWAY_IMAGE"),
            "-e",
            "stderr",
            "-c",
            "/etc/ccx-gateway/nginx.conf",
        ]
        self.runner.run(args)
        networks = [EGRESS_NETWORK]
        if project.semantic_enabled and self.settings.get("SIDECAR_MODE") == "local":
            networks.append(PLATFORM_NETWORK)
        self._sidecar(project.gateway, networks)

    def start_relay(self, project: Project, relay: Path) -> None:
        """Publish the GUI on the host's loopback interface.

        Docker cannot publish a port of the agent container, because its network is internal. The
        relay has no credentials, and forwards only to the GUI's port. The agent container must
        run already, because nginx looks up its name at the start.
        """
        args = [
            "docker",
            "create",
            *self._common(project, project.relay, "ui"),
            "--network",
            EGRESS_NETWORK,
            "--publish",
            f"127.0.0.1:{project.ui_port}:{GUI_PORT}",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec",
            "--mount",
            f"type=bind,src={relay},dst=/etc/ccx-relay,readonly",
            "--entrypoint",
            "nginx",
            self.settings.get("CCX_GATEWAY_IMAGE"),
            "-e",
            "stderr",
            "-c",
            "/etc/ccx-relay/nginx.conf",
        ]
        self.runner.run(args)
        self._sidecar(project.relay, [project.network])

    def git_mounts(self, project: Project) -> list[str]:
        if not self.settings.boolean("CCX_PROTECT_GIT_HOOKS"):
            return []
        git = project.path / ".git"
        if git.is_symlink() or not git.is_dir():
            return []  # Worktrees and submodules use a .git file; nothing to protect here.
        args: list[str] = []
        for name in ("hooks", "config"):
            path = git / name
            if path.exists() and not path.is_symlink() and "," not in str(path):
                args += [
                    "--mount",
                    f"type=bind,src={path},dst={project.mount}/.git/{name},readonly",
                ]
        return args

    def managed_mounts(self, state: Path) -> list[str]:
        """OpenCode's managed settings. Other agents do not generate any."""
        managed = state / "agent" / "managed"
        if not managed.is_dir():
            return []
        return ["--mount", f"type=bind,src={managed},dst=/etc/opencode,readonly"]

    def gui_mounts(self, project: Project, state: Path) -> list[str]:
        """The GUI's administrator policy and its password."""
        if not project.gui:
            return []
        return ["--mount", f"type=bind,src={directory(state)},dst={CONFIG_DIR},readonly"]

    def stack_hash(
        self,
        project: Project,
        state: Path,
        squid: Path,
        gateway: Path,
        aliases: Sequence[str],
        log_dir: Path | None,
    ) -> str:
        """Digest of everything that shapes the project's running stack.

        Pure function of its inputs: no docker calls. The image, runtime env,
        proxy and gateway configs, aliases, resource limits, agent rules, mounts,
        shared agents, log directory and project identity all feed the hash, so
        any change forces a full rebuild on the next ensure().
        """
        parts = [self.image_tag(project.tools, project.ui), _file_digest(state / "runtime.env")]
        if squid.is_dir():
            for path in sorted(squid.iterdir()):
                if path.is_file():
                    parts += [path.name, _file_digest(path)]
        parts.append(_file_digest(gateway / "nginx.conf"))
        parts.extend(aliases)
        parts.extend(
            self.settings.get(key)
            for key in (
                "SIDECAR_MODE",
                "CCX_MEMORY",
                "CCX_CPUS",
                "CCX_PIDS_LIMIT",
                "CCX_PROTECT_GIT_HOOKS",
                "CCX_PROXY_LOG",
                "CCX_PROXY_IMAGE",
                "CCX_GATEWAY_IMAGE",
                # An OpenCode server in a reused container could keep the old rules.
                "CCX_AGENT_PERMISSIONS",
                "CCX_AGENT_DELEGATION",
                "CCX_AGENT_SCRIPTS",
                "CCX_START_AGENT",
            )
        )
        parts.extend(self.git_mounts(project))
        if mounts := self.managed_mounts(state):
            parts += [*mounts, _file_digest(state / "agent" / "managed" / "opencode.json")]
        if mounts := self.gui_mounts(project, state):
            parts += [*mounts, str(project.ui_port)]
            for path in (*sorted(directory(state).iterdir()), gateway.parent / "relay/nginx.conf"):
                parts += [path.name, _file_digest(path)]
        agents = state / RENDERED
        if agents.is_dir():
            for path in sorted(agents.rglob("*")):
                if path.is_file():
                    parts += [str(path.relative_to(agents)), _file_digest(path)]
        parts.append("" if log_dir is None else str(log_dir))
        parts.append(str(project.path))
        parts.append(project.mount)
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    def stack_running(self, project: Project) -> bool:
        """True only when all containers that the project needs are running."""
        return (
            self.running(project.container)
            and self.running(project.proxy)
            and self.running(project.gateway)
            and (not project.gui or self.running(project.relay))
        )

    def ensure(
        self,
        project: Project,
        state: Path,
        rebuild: bool = False,
        *,
        aliases: Sequence[str],
        log_dir: Path | None = None,
    ) -> None:
        self.build(project.tools, rebuild, project.ui)
        squid, gateway = proxy_directory(state) / "squid", proxy_directory(state) / "gateway"
        desired = self.stack_hash(project, state, squid, gateway, aliases, log_dir)
        try:
            stored = read_json(state / "stack.json")
        except CcxError:
            stored = None
        if (
            isinstance(stored, dict)
            and stored.get("hash") == desired
            and self.stack_running(project)
        ):
            # Nothing that shapes the stack changed and all containers are
            # running: reuse them and only refresh the seeded config.
            self.seed_config(project)
            return
        # Runtime env and policy changes must not silently keep stale secrets or rules.
        self.remove(project)
        self.ensure_network(project)
        self.start_proxy(project, squid, log_dir)
        self.start_gateway(project, gateway, aliases)
        agents_dir = state / RENDERED

        args = [
            "docker",
            "run",
            "-d",
            *self._common(project, project.container, "agent"),
            # Internal network only: no default route, no host.docker.internal.
            "--network",
            project.network,
            # Embedded DNS still resolves aliases; external queries go nowhere.
            "--dns",
            "127.0.0.1",
            "--init",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev",
            "--tmpfs",
            "/run:rw,nosuid,nodev",
            "--pids-limit",
            self.settings.get("CCX_PIDS_LIMIT"),
            "--memory",
            self.settings.get("CCX_MEMORY"),
            "--cpus",
            self.settings.get("CCX_CPUS"),
            "--env-file",
            str(state / "runtime.env"),
            "--mount",
            f"type=bind,src={project.path},dst={project.mount}",
            *self.git_mounts(project),
            "--mount",
            f"type=bind,src={state / 'agent'},dst=/ccx-config,readonly",
            *self.managed_mounts(state),
            *self.gui_mounts(project, state),
            "--mount",
            f"type=volume,src={project.volume},dst=/home/ccx",
        ]
        if agents_dir.is_dir():
            args += ["--mount", f"type=bind,src={agents_dir},dst={agents_dir},readonly"]

        args += [
            "--workdir",
            project.mount,
            self.image_tag(project.tools, project.ui),
            "sleep",
            "infinity",
        ]
        self.runner.run(args)
        self.wait_running(project.container)
        if project.gui:
            self.start_relay(project, proxy_directory(state) / "relay")
        write_json(
            state / "stack.json",
            {
                "hash": desired,
                "image": self.image_tag(project.tools, project.ui),
                "updated": datetime.now(UTC).isoformat(),
            },
        )
        self.seed_config(project)

    def forget_index(self, project: Project) -> None:
        """Delete what the HOME volume records about a semantic index that no longer exists.

        Runs in a container of its own, so the project's containers need not exist.
        """
        self.build(project.tools, ui=project.ui)
        self.runner.run(
            [
                "docker",
                "run",
                "--rm",
                *self._common(project, f"{project.container}-cleanup", "cleanup"),
                "--network",
                "none",
                "--mount",
                f"type=volume,src={project.volume},dst=/home/ccx",
                self.image_tag(project.tools, project.ui),
                "python",
                "-m",
                "ccx.runtime.forget_index",
            ]
        )

    def seed_config(self, project: Project) -> None:
        """Copy the generated agent config into the container on every open.

        Its directory must be writable, because OpenCode writes service.json there. A new
        copy from the read-only mount applies edits to the generated plugin and skill.
        """
        target = "/home/ccx/.config/ccx-opencode"
        self.exec(project, ["rm", "-rf", target])
        self.exec(project, ["mkdir", "-p", target])
        self.exec(project, ["cp", "-a", "/ccx-config/opencode/.", target])
        # Run prepare_home after the re-seed so the seeded node_modules and
        # package.json survive and the SDK sits next to the built-in plugin.
        self.exec(project, ["python", "-m", "ccx.runtime.prepare_home"])

    def running(self, name: str) -> bool:
        try:
            value = self.runner.run(
                ["docker", "inspect", "--format", "{{json .State.Running}}", name]
            ).stdout
            return bool(json.loads(value))
        except (CcxError, ValueError):
            return False

    def published(self, name: str) -> list[str]:
        """The host addresses on which a container's ports are published."""
        return [line.rsplit(" ", 1)[-1] for line in self._names("port", name) if line]

    def gone(self, name: str) -> bool:
        """True only when Docker confirms the container is stopped or missing.

        Unlike running(), an unreachable daemon is not treated as a stopped container.
        """
        try:
            value = self.runner.run(
                ["docker", "inspect", "--format", "{{json .State.Running}}", name]
            ).stdout
            return json.loads(value) is False
        except CcxError as exc:
            return _error_is_tolerated(str(exc), "no such object", "no such container")
        except ValueError:
            return False

    def exec(
        self,
        project: Project,
        args: Sequence[str],
        capture: bool = True,
        tty: bool = False,
        stream: bool = False,
        detach: bool = False,
    ) -> Result:
        return self.runner.run(
            [
                "docker",
                "exec",
                *(["-it"] if tty else []),
                *(["-d"] if detach else []),
                "--workdir",
                project.mount,
                project.container,
                *args,
            ],
            capture=capture,
            stream=stream,
            timeout=None if tty else self.settings.number("COMMAND_TIMEOUT_SECONDS"),
        )

    def interactive(self, project: Project, command: Sequence[str]) -> None:
        self.exec(project, command, capture=False, tty=sys.stdin.isatty())

    def inspect_running(self, project: Project) -> bool:
        return self.running(project.container)

    def server_version(self) -> str:
        return self.runner.run(
            ["docker", "version", "--format", "{{.Server.Version}}"]
        ).stdout.strip()
