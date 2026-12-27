"""Application use cases. UI and adapters contain no cross-backend orchestration."""

import json
import sys
import traceback
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from filelock import FileLock

from ccx import assignments, overrides, updates
from ccx import policy as policies
from ccx.agents import Agent, OpenCode
from ccx.assignments import Proposal
from ccx.config import Settings
from ccx.docker import Docker
from ccx.errors import CcxError
from ccx.generated import (
    link_shared_agents,
    unlink_shared_agents,
    write_project_files,
)
from ccx.graph import Graphify
from ccx.graph.output import require_owned
from ccx.io import read_json, safe_child, write_json
from ccx.models import resolve_models
from ccx.overrides import Overrides, RepoPermissions
from ccx.permissions import BUILTIN_TEAM, permission_rules
from ccx.process import Runner, SubprocessRunner
from ccx.project import Project, ProjectStore
from ccx.provision import Provisioner, get_provisioner, milvus_route
from ccx.render import remove_proxy_files, write_proxy_files
from ccx.semantic import ClaudeContext
from ccx.transfer import Transfers
from ccx.watch import is_running
from ccx.watch import stop as stop_watcher

EmbeddingDecision = Literal["rebuild", "skip", "cancel"]
CONTEXT_SIZES = "/opt/ccx/ccx/runtime/context-sizes/sizes.mjs"


@dataclass(frozen=True)
class ContextSize:
    """Comparison of a model's stored context size with the inference server."""

    model: str
    stored: int | None
    server: int | None


@dataclass(frozen=True)
class OutputLimit:
    """A model whose output limit is unknown. The limit must be below the context size."""

    model: str
    context: int
    default: int


class Application:
    def __init__(
        self,
        settings: Settings,
        runner: Runner | None = None,
        provisioner: Provisioner | None = None,
    ) -> None:
        self.settings = settings
        self.provisioner = provisioner
        self.store = ProjectStore(settings.home)
        self.docker = Docker(settings, runner or SubprocessRunner())
        self.semantic = ClaudeContext(settings)
        self.graph = Graphify(self.docker)
        self.transfers = Transfers(self.docker)

    def initialize(self, force: bool = False, update: bool = False) -> None:
        self.settings.initialize(force, update)
        self._use(Settings.load(self.settings.home))

    def _use(self, settings: Settings, changes: Mapping[str, str] | None = None) -> None:
        """Apply settings everywhere, with changes that hold only for this project or open."""
        if changes:
            settings = Settings(settings.home, {**settings.values, **changes})
        self.settings = self.docker.settings = self.semantic.settings = settings

    def require_running(self, project: Project) -> None:
        if not self.docker.inspect_running(project):
            raise CcxError(
                "Project container is not running. Run ccx open <path> --no-interactive."
            )

    def link_shared_agents(self, project: Project) -> None:
        link_shared_agents(self.settings, project, self.store.directory(project))

    def unlink_shared_agents(self, project: Project) -> None:
        unlink_shared_agents(self.settings, project, self.store.directory(project))

    def open(
        self,
        path: Path,
        *,
        graph: bool | None = None,
        rebuild: bool = False,
        prepare_only: bool = False,
        agent: Agent | None = None,
        on_embedding_change: Callable[[str], EmbeddingDecision] | None = None,
        on_context_size: Callable[[ContextSize], int | None] | None = None,
        on_output_limit: Callable[[OutputLimit], int | None] | None = None,
        on_update: Callable[[updates.Updates], bool] | None = None,
        on_repo_permissions: Callable[[Overrides], RepoPermissions] | None = None,
        repo_permissions: RepoPermissions | None = None,
        on_permissions: Callable[[Proposal], Proposal | None] | None = None,
        permissions: str | None = None,
        shared_agents: bool = False,
        agent_scripts: bool | None = None,
    ) -> Project:
        """Register, configure and start a project, then refresh its context.

        on_embedding_change receives the reason when the index does not match the live
        embedding endpoint. Without it, a mismatch is an error. on_context_size returns the
        size to use for the default model, or None to cancel. Without it, ccx only warns.
        on_output_limit does the same for an unknown output limit; without it, a default applies.
        on_update approves updating a project or home from an older ccx. Without it, that is an
        error; declining changes nothing.
        on_repo_permissions decides about a repository whose OpenCode config loosens ccx's
        permission rules, unless repo_permissions or an earlier choice does. Without any of
        them, that is an error; cancelling changes nothing.
        permissions sets the project's permission level. on_permissions confirms what is new about
        the level, agent roles and test files, or returns None to cancel. Without it, ccx uses its
        suggestions and prints a note. shared_agents tells whether the caller will link them.
        agent_scripts replaces CCX_AGENT_SCRIPTS for this open.
        """
        enabled = self.settings.boolean("GRAPHIFY_ENABLED") if graph is None else graph
        project = Project.from_path(path, enabled, self.settings.get("GRAPHIFY_OUT_DIR"))
        graph_directory = safe_child(project.path, project.graph_out)
        if enabled and graph_directory.exists() and any(graph_directory.iterdir()):
            require_owned(graph_directory)
        state = self.store.location(project)
        if is_running(state):
            raise CcxError("Stop the watcher before reopening or changing project configuration.")
        changes = updates.pending(self.settings, project, state)
        if changes is not None:
            if on_update is None:
                raise CcxError(f"{changes.describe()}\nTo update, run ccx open with --update.")
            if not on_update(changes):
                raise CcxError(
                    "Cancelled; nothing was changed. To use the project as it is, install the ccx "
                    "version that generated it."
                )
        enforce, choice, proposal, team = False, None, None, BUILTIN_TEAM
        chosen: dict[str, str] = {}
        if agent is None or isinstance(agent, OpenCode):
            proposal = self.check_permissions(
                project, state, permissions, shared_agents, on_permissions
            )
            chosen[assignments.LEVEL] = proposal.level
            if agent_scripts is not None:
                chosen["CCX_AGENT_SCRIPTS"] = str(agent_scripts).lower()
            self._use(self.settings, chosen)
            enforce, choice = self.check_repo_permissions(
                project, state, proposal, repo_permissions, on_repo_permissions
            )
        elif permissions:
            raise CcxError("--permissions applies to OpenCode only.")
        elif agent_scripts is not None:
            raise CcxError("--agent-scripts and --no-agent-scripts apply to OpenCode only.")
        self.initialize(update=changes is not None)
        if proposal is not None:
            self._use(self.settings, chosen)  # initialize read the settings again.
            # An update may just have replaced the shared agents, and with them their own rules.
            team = proposal.refreshed(self.settings.home, project, shared_agents).team()
        self.store.directory(project)
        with FileLock(state / "operation.lock", timeout=30):
            if is_running(state):
                raise CcxError("Stop the watcher before reopening.")
            self.store.save(project)
            # Save the answers first, so that a later error does not cause the same questions.
            if proposal is not None:
                confirmed = proposal.pending and on_permissions is not None
                assignments.remember(self.settings.home, state, proposal, confirmed)
            if choice:
                write_json(state / overrides.RECORD, choice)
            # An invalid overlay stops here, before any container changes.
            policy = policies.load(self.settings, project.slug)
            policies.print_warnings(policy)
            self.settings, catalog = resolve_models(self.settings)
            if (
                enabled
                and self.settings.boolean("GRAPHIFY_SEMANTIC_EXTRACTION")
                and not self.settings.get("INFERENCE_MODEL")
            ):
                raise CcxError(
                    "GRAPHIFY_SEMANTIC_EXTRACTION needs one model, and the inference endpoint "
                    "lists several. Set INFERENCE_MODEL."
                )
            write_project_files(
                self.settings,
                project,
                state,
                self.semantic.mcp_config(project),
                self.graph.mcp_config(project),
                agent,
                policy,
                catalog,
                enforce,
                team,
            )
            updates.record(state)
            if self.settings.get("SIDECAR_MODE") == "local":
                self.docker.platform_up()
            credentials = (self.provisioner or get_provisioner(self.settings)).provision(project)
            write_proxy_files(
                state, policy, self.settings, milvus_route(self.settings, credentials)
            )
            was_running = self.docker.inspect_running(project)
            self.docker.ensure(
                project,
                state,
                rebuild,
                aliases=policy.aliases(),
                log_dir=self.log_directory(project),
            )
        if not prepare_only:
            if agent is None or isinstance(agent, OpenCode):
                self.check_context_size(
                    project,
                    on_context_size,
                    on_output_limit,
                    ask=catalog.bifrost,
                    was_running=was_running,
                )
            self.refresh_on_open(project, on_embedding_change, was_running=was_running)
        return project

    def check_permissions(
        self,
        project: Project,
        state: Path,
        level: str | None,
        shared_agents: bool,
        confirm: Callable[[Proposal], Proposal | None] | None,
    ) -> Proposal:
        """The project's level, roles and test files, confirmed if anything about them is new."""
        proposal = assignments.propose(
            self.settings.home,
            project,
            state,
            option=level,
            linking=shared_agents,
            attended=confirm is not None,
        )
        if not proposal.pending:
            return proposal
        if confirm is None:
            print(assignments.notice(proposal), file=sys.stderr)
            return proposal
        confirmed = confirm(proposal)
        if confirmed is None:
            raise CcxError("Cancelled; nothing was changed.")
        return confirmed

    def check_repo_permissions(
        self,
        project: Project,
        state: Path,
        proposal: Proposal,
        answer: RepoPermissions | None,
        decide: Callable[[Overrides], RepoPermissions] | None,
    ) -> tuple[bool, dict[str, str] | None]:
        """Whether to enforce ccx's questions as well, and a new choice to remember."""
        setting = self.settings.get("CCX_REPO_PERMISSIONS")
        if answer is None and setting != "ask":
            return setting == "enforce", None
        team = proposal.team()
        found = overrides.find(
            project.path,
            self.settings.home / "agents",
            permission_rules(proposal.level, team.readers),
            proposal.level,
            team.rules(proposal.level, proposal.limited),
        )
        if found is None:
            return (answer or setting) == "enforce", None
        if answer is None:
            answer = self._remembered(state, found)
            if answer is not None:
                rules = "ccx's" if answer == "enforce" else "the repository's looser"
                print(
                    f"Note: using {rules} OpenCode permission rules, as you chose for this "
                    "project. Change this with ccx open --repo-permissions.",
                    file=sys.stderr,
                )
                return answer == "enforce", None
        if answer is None:
            if decide is None:
                raise CcxError(
                    f"{found.describe()}\nTo continue, run ccx open with --repo-permissions "
                    "enforce or allow."
                )
            answer = decide(found)
        if answer == "cancel":
            raise CcxError("Cancelled; nothing was changed.")
        return answer == "enforce", {"choice": answer, "overrides": found.digest}

    def _remembered(self, state: Path, found: Overrides) -> RepoPermissions | None:
        try:
            data = read_json(state / overrides.RECORD)
            if data["overrides"] == found.digest and data["choice"] in ("enforce", "allow"):
                return cast(RepoPermissions, data["choice"])
        except (CcxError, KeyError, TypeError):
            pass
        return None

    def check_context_size(
        self,
        project: Project,
        decide: Callable[[ContextSize], int | None] | None,
        decide_output: Callable[[OutputLimit], int | None] | None = None,
        *,
        ask: bool,
        was_running: bool = False,
    ) -> None:
        """Compare the default model's stored context size with the server.

        With ask, also ask for limits that neither side knows. OpenCode runs the same check at
        startup and for every other selected model.
        """
        model = self.settings.get("INFERENCE_MODEL")
        result = self._limits(project, model) if model else None
        if result is None:
            return
        state, size = result["state"], ContextSize(model, result["stored"], result["server"])
        if state == "kept":
            print(
                f"Note: {model} uses the stored context size of {size.stored} tokens; "
                f"the server reports {size.server}.",
                file=sys.stderr,
            )
        if state == "mismatch" or (state == "missing" and ask):
            if decide is None:
                detail = (
                    f"the stored context size is {size.stored} tokens, but the server reports "
                    f"{size.server}"
                    if state == "mismatch"
                    else "the server reports no context size, and none is stored"
                )
                print(f"Warning: {model}: {detail}. OpenCode asks at startup.", file=sys.stderr)
                return
            chosen = self._decided(project, decide(size), was_running)
            args = [str(chosen)] + ([str(size.server)] if size.server else [])
            if not self._save_limit(project, ["set", model, *args]):
                return
            if ask and decide_output:  # The default output limit depends on the new size.
                result = self._limits(project, model) or {}
        if ask and decide_output and result.get("askOutput"):
            limit = OutputLimit(model, result["stored"], result["outputDefault"])
            chosen = self._decided(project, decide_output(limit), was_running)
            self._save_limit(project, ["set-output", model, str(chosen)])

    def _save_limit(self, project: Project, args: list[str]) -> bool:
        try:
            self.docker.exec(project, ["node", CONTEXT_SIZES, *args])
        except CcxError as exc:
            print(f"Warning: the limit of {args[1]} was not saved: {exc}", file=sys.stderr)
            return False  # Never block opening; OpenCode asks again.
        return True

    def _limits(self, project: Project, model: str) -> dict[str, Any] | None:
        """Result of the check in context-sizes/sizes.mjs, or None if it failed."""
        try:
            output = self.docker.exec(project, ["node", CONTEXT_SIZES, "check", model]).stdout
            result = json.loads(output)
            return result if {"state", "stored", "server"} <= result.keys() else None
        except (CcxError, ValueError, AttributeError):
            return None  # Never block opening; OpenCode checks again.

    def _decided(self, project: Project, chosen: int | None, was_running: bool) -> int:
        if chosen is None:
            if not was_running:  # Otherwise another session may be using the containers.
                self.docker.remove(project)
            raise CcxError("Cancelled; no further model limits were changed.")
        return chosen

    def embedding_change(self, project: Project) -> str | None:
        """Why the index does not match the live embedding endpoint, or None."""
        try:
            output = self.docker.exec(project, ["python", "-m", "ccx.runtime.embedding_check"])
        except CcxError:
            return None  # An unreachable endpoint is not a mismatch; the refresh reports it.
        reason = json.loads(output.stdout)["change"]
        return None if reason is None else str(reason)

    def refresh_on_open(
        self,
        project: Project,
        decide: Callable[[str], EmbeddingDecision] | None,
        *,
        was_running: bool = False,
    ) -> None:
        reason = self.embedding_change(project)
        if reason is None:
            self.refresh(project)
            return
        if decide is None:
            raise CcxError(
                f"{reason} The semantic index must be rebuilt. Run ccx reindex {project.slug} "
                "--full, or ccx open with --reindex-on-change, or restore the previous "
                "embedding settings."
            )
        decision = decide(reason)
        if decision == "cancel":
            if not was_running:  # Otherwise another session may be using the containers.
                self.docker.remove(project)
            raise CcxError(
                "Cancelled; the semantic index is unchanged. Restore the previous embedding "
                "settings, or open again to rebuild."
            )
        if decision == "rebuild":
            self.refresh(project, rebuild_semantic=True)
        elif project.graph_enabled:
            self.refresh(project, graph_only=True)

    def refresh(
        self,
        project: Project,
        *,
        full: bool = False,
        graph_only: bool = False,
        rebuild_semantic: bool = False,
    ) -> dict[str, Any]:
        """Refresh both contexts. full rebuilds both; rebuild_semantic only the index."""
        self.require_running(project)
        if graph_only and not project.graph_enabled:
            raise CcxError("Graphify is disabled for this project.")
        state = self.store.directory(project)
        result: dict[str, Any] = {}
        failures: dict[str, str] = {}
        with FileLock(
            state / "operation.lock", timeout=self.settings.number("INDEX_TIMEOUT_SECONDS")
        ):
            if not graph_only:
                try:
                    result["semantic"] = self.semantic.build(project, full=full or rebuild_semantic)
                except Exception as exc:
                    failures["semantic"] = str(exc)
                    traceback.print_exc()
            if project.graph_enabled:
                try:
                    result["graph"] = self.graph.build(project, full=full)
                except Exception as exc:
                    failures["graph"] = str(exc)
                    traceback.print_exc()
            write_json(state / "last-refresh.json", {"result": result, "errors": failures})
        if failures:
            raise CcxError(
                "Refresh incomplete: " + "; ".join(f"{k}: {v}" for k, v in failures.items())
            )
        return result

    def status(self, project: Project) -> dict[str, Any]:
        running = self.docker.inspect_running(project)
        result: dict[str, Any] = {
            "project": project.slug,
            "container": project.container,
            "path": str(project.path),
            "container_running": running,
            "collection": project.collection,
            "watcher_running": is_running(self.store.directory(project)),
            "graph_enabled": project.graph_enabled,
        }
        result["graph"] = self.graph.status(project)
        if running:
            try:
                result["semantic"] = self.semantic.status(project)
            except Exception as exc:
                result["semantic"] = {"error": str(exc)}
        return result

    def log_directory(self, project: Project) -> Path | None:
        """Proxy log directory (mode 0700), or None when CCX_PROXY_LOG=off."""
        if self.settings.get("CCX_PROXY_LOG") != "on":
            return None
        directory = self.settings.log_directory(project.slug)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        return directory

    def close(self, project: Project) -> None:
        """Remove the agent container, proxy, gateway and internal network. Keep volumes."""
        state = self.store.directory(project)
        if is_running(state):
            raise CcxError("Stop the watcher before closing the project.")
        self.docker.remove(project)
        remove_proxy_files(state)

    def end_session(self, project: Project) -> bool:
        """Stop the watcher, then remove the project's containers and internal network.

        Return False, with the containers left running, when the watcher is still
        indexing: removing the container mid-update can force a full reindex.
        """
        try:
            stop_watcher(self.store.directory(project))
        except CcxError:
            return False
        self.docker.remove(project)
        return True

    def denied(self, project: Project) -> dict[str, int] | None:
        """Unique denied host:port values with counts, or None when logging is off."""
        if self.settings.get("CCX_PROXY_LOG") != "on":
            return None
        counts: Counter[str] = Counter()
        directory = self.settings.log_directory(project.slug)
        for path in sorted(directory.glob("access.log*")):
            for line in path.read_text(errors="replace").splitlines():
                fields = line.split()
                if len(fields) == 5 and fields[1] == "deny":
                    counts[f"{fields[2]}:{fields[3]} ({fields[4]})"] += 1
        return dict(counts.most_common())

    def verify(self, project: Project) -> dict[str, Any]:
        """Run the network and credential checks from docs/verification.md."""
        self.require_running(project)
        failures: list[str] = []
        version = self.docker.server_version()
        try:
            if int(version.split(".")[0]) < 26:
                failures.append(f"Docker Engine {version} is older than 26.")
        except ValueError:
            failures.append(f"Unknown Docker Engine version {version!r}.")
        args = ["python", "-m", "ccx.runtime.netcheck"]
        for other in self.store.all():
            if other.slug != project.slug:
                args += [
                    "--other-database",
                    other.milvus_name,
                    "--other-collection",
                    other.collection,
                ]
                break
        checks: dict[str, Any] = json.loads(self.docker.exec(project, args).stdout)
        expected_false = (
            "public_dns",
            "host_docker_internal_dns",
            "direct_public_ip",
            "direct_metadata",
            "direct_private",
            "etcd",
            "minio",
        )
        for key in expected_false:
            if checks.get(key) is not False:
                failures.append(f"{key} should fail but succeeded.")
        for key in (
            "proxy_unlisted",
            "proxy_bare_ip",
            "proxy_metadata",
            "proxy_private",
            "proxy_host_gateway",
            "proxy_listed_other_port",
        ):
            if checks.get(key) == 200:
                failures.append(f"{key} should be denied by the egress proxy.")
        if checks.get("proxy_listed") != 200:
            failures.append("pypi.org:443 should be allowed by the egress proxy.")
        milvus = checks.get("milvus", {})
        if "error" in milvus:
            failures.append(f"Milvus check failed: {milvus['error']}")
        else:
            extra = set(milvus.get("own_collections", [])) - {project.collection}
            if extra:
                failures.append(f"Project credentials see other collections: {sorted(extra)}")
            for key in ("other_list_status", "other_query_status"):
                if key in milvus and milvus[key] == 0:
                    failures.append(f"Milvus {key} should be a permission error.")
        environ = self.docker.exec(
            project, ["sh", "-c", "cat /proc/[0-9]*/environ 2>/dev/null | tr '\\0' '\\n'"]
        ).stdout
        for key in ("INFERENCE_API_KEY", "EMBEDDING_API_KEY", "MILVUS_ROOT_PASSWORD"):
            value = self.settings.get(key)
            if len(value) >= 8 and value in environ:
                failures.append(f"The agent container environment holds {key}.")
        return {"checks": checks, "failures": failures, "ok": not failures}
