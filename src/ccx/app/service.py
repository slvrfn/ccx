"""Application use cases. UI and adapters contain no cross-backend orchestration."""

import json
import sys
import traceback
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from filelock import FileLock, Timeout

from ccx.agents import Agent, OpenCode
from ccx.app import decisions, model_limits, updates, verification
from ccx.app.dependencies import check_dockerfile
from ccx.config import Settings
from ccx.containers import openchamber
from ccx.containers.docker import Docker
from ccx.context.graph.backend import Graphify
from ccx.context.graph.output import delete_output, require_owned
from ccx.context.semantic import ClaudeContext
from ccx.context.transfer import Transfers
from ccx.context.watch import is_running
from ccx.context.watch import stop as stop_watcher
from ccx.errors import CcxError
from ccx.io import safe_child, write_json
from ccx.network import gitlab
from ccx.network import policy as policies
from ccx.network.models import resolve_models
from ccx.network.provision import Provisioner, get_provisioner, milvus_route
from ccx.network.render import remove_proxy_files, write_proxy_files, write_relay_files
from ccx.opencode import agent_files, assignments, compatibility, conflicts, overrides
from ccx.opencode.agent_files import Setup
from ccx.opencode.assignments import Proposal
from ccx.opencode.conflicts import AgentConflicts, Choice, Conflicts, RepoConfig
from ccx.opencode.generated import (
    unlink_shared_agents,
    write_project_files,
)
from ccx.opencode.overrides import Overrides, RepoPermissions
from ccx.opencode.permissions import BUILTIN_TEAM
from ccx.process import Runner, SubprocessRunner
from ccx.project import (
    GRAPH,
    OPENCHAMBER,
    SEMANTIC,
    TERMINAL,
    TOOL_CHOICES,
    Project,
    ProjectStore,
)

EmbeddingDecision = Literal["rebuild", "skip", "cancel"]
RemovalDecision = Literal["keep", "delete", "cancel"]
CLEAR_COMMANDS = {SEMANTIC: "clear-index", GRAPH: "clear-graph"}
# In the project's state while an index may be gone, but not yet what the HOME volume says about it.
INDEX_DROPPED = "index-dropped.json"


@dataclass(frozen=True)
class Removal:
    """Tools that a project no longer includes, and what each of them leaves behind."""

    project: Project  # As it was last opened.
    data: Mapping[str, str]  # Only for tools with data.

    def commands(self) -> str:
        return " and ".join(f"ccx {CLEAR_COMMANDS[tool]} {self.project.slug}" for tool in self.data)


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

    def _shared_agents(self, project: Project) -> Path:
        """The link that gives the user's agents to OpenCode. It exists while a session needs it."""
        return self.store.location(project) / "agent/opencode/agents"

    def release_shared_agents(self, project: Project) -> None:
        """After an interactive session: the next unattended open does not need its agents."""
        self._shared_agents(project).unlink(missing_ok=True)

    def open(
        self,
        path: Path,
        *,
        tools: str | None = None,
        ui: str | None = None,
        rebuild: bool = False,
        prepare_only: bool = False,
        agent: Agent | None = None,
        on_embedding_change: Callable[[str], EmbeddingDecision] | None = None,
        on_context_size: Callable[[model_limits.ContextSize], int | None] | None = None,
        on_output_limit: Callable[[model_limits.OutputLimit], int | None] | None = None,
        on_update: Callable[[updates.Updates], bool] | None = None,
        on_repo_permissions: Callable[[Overrides], RepoPermissions] | None = None,
        repo_permissions: RepoPermissions | None = None,
        on_permissions: Callable[[Proposal], Proposal | None] | None = None,
        permissions: str | None = None,
        shared_agents: bool = False,
        on_conflicts: Callable[[Conflicts, Choice | None], Choice | None] | None = None,
        repo_config: RepoConfig | None = None,
        agent_conflicts: AgentConflicts | None = None,
        agent_scripts: bool | None = None,
        on_remove_tools: Callable[[Removal], RemovalDecision] | None = None,
    ) -> Project:
        """Register, configure and start a project, then refresh its context.

        tools names the context tools to include, as in TOOL_CHOICES. Without it, the project
        keeps those of its last open; see choose_tools for a new project. on_remove_tools decides
        about the data of tools that the project no longer includes. Without it, ccx keeps the data.
        ui is terminal or openchamber, as in UI_CHOICES; see choose_ui. This does not start the GUI.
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
        suggestions and prints a note. shared_agents adds the user's agents, for a session.
        on_conflicts decides what to use if the repository's OpenCode config conflicts with ccx's,
        unless repo_config and agent_conflicts or an earlier choice do. It gets the part that they
        decide, and returns None to cancel. Without it, ccx uses both sides, but not the user's
        agents that the repository also has.
        agent_scripts replaces CCX_AGENT_SCRIPTS for this open.
        """
        tools = self.choose_tools(path, tools)
        project = Project.from_path(path, tools, self.settings.get("GRAPHIFY_OUT_DIR"))
        previous = self.store.stored(project)
        if not project.graph_enabled:
            if previous is None:
                kept = safe_child(project.path, project.graph_out).exists()
            else:
                # So that a graph from an earlier open can still be found. This stays set after its
                # deletion, because a change would recreate the containers.
                project = replace(project, graph_out=previous.graph_out)
                kept = previous.graph_enabled or previous.graph_kept
            project = replace(project, graph_kept=kept)
        ui = self.choose_ui(previous, ui, agent)
        project = replace(project, ui=ui, ui_port=previous.ui_port if previous else 0)
        if project.semantic_enabled:
            self.settings.validate_semantic()
        graph_directory = safe_child(project.path, project.graph_out)
        if project.graph_enabled and graph_directory.exists() and any(graph_directory.iterdir()):
            require_owned(graph_directory)
        check_dockerfile(self.settings.home, tools, ui)
        agent_files.rendered(self.settings.home, project)  # Fails for a section that is not valid.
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
        removal = self.removal(previous, project)
        delete = self.check_removal(removal, on_remove_tools)
        enforce, choice, proposal, team = False, None, None, BUILTIN_TEAM
        posing: tuple[str, ...] = ()
        chosen: dict[str, str] = {}
        setup, start = Setup(), self.settings.get("CCX_START_AGENT")
        config: Choice | None = None
        answered = False  # Whether the user could choose config in this run.
        # Another terminal may have a session with these agents. Keep them and their rules.
        shared_agents = shared_agents or self._shared_agents(project).is_symlink()
        if agent is None or isinstance(agent, OpenCode):
            found = conflicts.find(self.settings.home, project, start)
            config = decisions.check_conflicts(
                state, found, repo_config, agent_conflicts, on_conflicts
            )
            setup = found.setup(config, shared_agents)
            answered = bool(on_conflicts is not None or repo_config or agent_conflicts)
            try:
                proposal = decisions.check_permissions(
                    self.settings, project, state, permissions, setup, on_permissions
                )
            except assignments.UndefinedRole as exc:
                # ccx agents set, which the message names, needs the answer about a conflict.
                if not (answered and found.lines):
                    raise
                self.store.directory(project)
                with FileLock(state / "operation.lock", timeout=30):
                    decisions.remember_config(state, config, found)
                raise CcxError(
                    f"{exc} ccx remembered your choice about the repository's OpenCode config."
                ) from None
            chosen[assignments.LEVEL] = proposal.level
            if agent_scripts is not None:
                chosen["CCX_AGENT_SCRIPTS"] = str(agent_scripts).lower()
            self._use(self.settings, chosen)
            if setup.repository:
                enforce, choice, posing = decisions.check_repo_permissions(
                    self.settings, project, state, proposal, repo_permissions, on_repo_permissions
                )
            else:  # It also covers plugins and the container's home volume.
                setting = repo_permissions or self.settings.get("CCX_REPO_PERMISSIONS")
                enforce = setting == "enforce"
        elif permissions:
            raise CcxError("--permissions applies to OpenCode only.")
        elif repo_config or agent_conflicts:
            raise CcxError("--repo-config and --agent-conflicts apply to OpenCode only.")
        elif agent_scripts is not None:
            raise CcxError("--agent-scripts and --no-agent-scripts apply to OpenCode only.")
        self.initialize(update=changes is not None)
        if proposal is not None and config is not None:
            self._use(self.settings, chosen)  # initialize read the settings again.
            # An update may just have replaced the shared agents, and with them their own rules.
            # A new conflict is not part of the answer, so the next open asks about it.
            setup = conflicts.find(self.settings.home, project, start).setup(config, shared_agents)
            team = proposal.refreshed(self.settings.home, project, setup).team()
        self.store.directory(project)
        with FileLock(state / "operation.lock", timeout=30):
            if is_running(state):
                raise CcxError("Stop the watcher before reopening.")
            if project.gui:
                project = self._with_port(project)
                openchamber.write_files(state)
            if previous is None:  # So that ccx close works if the containers start only partly.
                self.store.save(project)
            # Save the answers first, so that a later error does not cause the same questions.
            if proposal is not None:
                confirmed = proposal.pending and on_permissions is not None
                assignments.remember(self.settings.home, state, proposal, confirmed)
            if choice:
                write_json(state / overrides.RECORD, choice)
            if config is not None and answered:
                decisions.remember_config(state, config, found)
            unlink_shared_agents(self.settings, project, state)
            # An invalid overlay stops here, before any container changes.
            policy = policies.load(
                self.settings,
                project.slug,
                project.semantic_enabled,
                gitlab.find(self.settings, project.path),
            )
            policies.print_warnings(policy)
            self.settings, catalog = resolve_models(self.settings)
            if (
                project.graph_enabled
                and self.settings.boolean("GRAPHIFY_SEMANTIC_EXTRACTION")
                and not self.settings.get("INFERENCE_MODEL")
            ):
                raise CcxError(
                    "GRAPHIFY_SEMANTIC_EXTRACTION needs one model, and the inference endpoint "
                    "lists several. Set INFERENCE_MODEL."
                )
            default = ""
            if proposal is not None and setup.repository:
                default = compatibility.kept_model(project.path, state)
            team, catalog, notes = assignments.available(state, team, catalog, default)
            for note in notes:
                print(note, file=sys.stderr)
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
                posing,
                setup,
            )
            if proposal is not None and setup.repository:
                compatibility.report(
                    project,
                    policy,
                    catalog,
                    self.settings.get("INFERENCE_MODEL"),
                    state,
                    [tool for tool in TOOL_CHOICES[project.tools] if tool not in posing],
                    team.models,
                )
            for note in agent_files.write(self.settings.home, project, setup):
                print(note, file=sys.stderr)
            updates.record(state)
            route = None
            if project.semantic_enabled:
                if self.settings.get("SIDECAR_MODE") == "local":
                    self.docker.platform_up()
                provisioner = self.provisioner or get_provisioner(self.settings)
                route = milvus_route(self.settings, provisioner.provision(project))
            write_proxy_files(state, policy, self.settings, route)
            if project.gui:
                write_relay_files(state, project)
            was_running = self.docker.inspect_running(project)
            self.docker.ensure(
                project,
                state,
                rebuild,
                aliases=policy.aliases(),
                log_dir=self.log_directory(project),
            )
            # Not earlier: until here, containers with the previous tools may be running.
            self.store.save(project)
            # The containers with the removed tools are gone, so nothing can write to their data.
            if delete:
                self.delete_data(removal)
            elif removal.data:
                print(
                    f"Note: kept the data of {' and '.join(removal.data)}. To delete it, run "
                    f"{removal.commands()}.",
                    file=sys.stderr,
                )
            if previous is not None and previous.semantic_enabled and not project.semantic_enabled:
                self._suggest_platform_down()
        if not prepare_only:
            if agent is None or isinstance(agent, OpenCode):
                model_limits.check_context_size(
                    self.docker,
                    self.settings,
                    project,
                    on_context_size,
                    on_output_limit,
                    ask=catalog.bifrost,
                    was_running=was_running,
                    others=team.models.values(),
                )
            self.refresh_on_open(project, on_embedding_change, was_running=was_running)
        return project

    def choose_tools(
        self, path: Path, option: str | None, ask: Callable[[], str | None] | None = None
    ) -> str:
        """The context tools for the next open. Only a new project needs a choice.

        ask returns a name in TOOL_CHOICES, or None to cancel. Without it, a missing choice is an
        error.
        """
        stored = self.store.stored(Project.from_path(path))
        if option or stored:
            return option or (stored.tools if stored else "")
        if ask is None:
            raise CcxError(
                "Choose the context tools for this new project: run ccx open with --tools "
                f"{', '.join(list(TOOL_CHOICES)[:-1])} or {list(TOOL_CHOICES)[-1]}."
            )
        answer = ask()
        if answer is None:
            raise CcxError("Cancelled; nothing was changed.")
        return answer

    def choose_ui(self, previous: Project | None, option: str | None, agent: Agent | None) -> str:
        """The interface for the next open, as a name in UI_CHOICES. Never needs an answer."""
        remembered = previous.ui if previous else None
        if agent is None or isinstance(agent, OpenCode):
            return option or remembered or self.settings.get("CCX_UI")
        if (option or remembered) == OPENCHAMBER:
            raise CcxError(
                "OpenChamber works with OpenCode only. To use another agent, add --ui terminal."
            )
        return TERMINAL

    def _with_port(self, project: Project) -> Project:
        """The project with a port for its GUI: the one of its last open, if possible."""
        port = project.ui_port
        if port and (self.docker.running(project.relay) or openchamber.free(port)):
            return project
        reserved = {other.ui_port for other in self.store.all() if other.slug != project.slug}
        first = int(self.settings.get("CCX_UI_PORT"))
        chosen = replace(project, ui_port=openchamber.choose_port(first, reserved))
        if port:
            print(
                f"Note: another program uses port {port}, so the GUI moves to port "
                f"{chosen.ui_port}.",
                file=sys.stderr,
            )
        return chosen

    def start_ui(self, project: Project) -> None:
        """Start the GUI in the background and wait until it is ready.

        If it runs already, OpenCode only reads its config again.
        """
        module = ["python", "-m", "ccx.runtime.openchamber"]
        self.docker.exec(project, [*module, "run"], detach=True)
        self.docker.exec(project, [*module, "wait"])

    def removal(self, previous: Project | None, project: Project) -> Removal:
        """What the project's last open included and this one does not."""
        previous = previous or project
        removed = [t for t in TOOL_CHOICES[previous.tools] if t not in TOOL_CHOICES[project.tools]]
        found = {tool: self.data_of(previous, tool) for tool in removed}
        return Removal(previous, {tool: data for tool, data in found.items() if data})

    def data_of(self, project: Project, tool: str) -> str:
        """What a tool stored for the project, for a message, or an empty text."""
        if tool == GRAPH:
            directory = safe_child(project.path, project.graph_out)
            exists = directory.is_dir() and any(directory.iterdir())
            return f"the code graph in {directory}" if exists else ""
        credentials = self.store.location(project) / "credentials.json"
        if self.settings.get("SIDECAR_MODE") == "local" and not credentials.exists():
            return ""
        return f"the semantic index in Milvus ({project.collection})"

    def check_removal(
        self, removal: Removal, decide: Callable[[Removal], RemovalDecision] | None
    ) -> bool:
        """Whether to delete the data of removed tools. Never without an answer."""
        if not removal.data or decide is None:
            return False
        answer = decide(removal)
        if answer == "cancel":
            raise CcxError("Cancelled; nothing was changed.")
        return answer == "delete"

    def delete_data(self, removal: Removal) -> None:
        """Delete what removed tools left. The project works without it, so a failure is a note."""
        for tool in removal.data:
            try:
                self.clear(removal.project, tool)
                print(f"Deleted {removal.data[tool]}.", file=sys.stderr)
            except (CcxError, OSError) as exc:
                print(
                    f"Warning: {tool} was removed from the project, but not "
                    f"{removal.data[tool]}: {exc}\nTo try again, run ccx "
                    f"{CLEAR_COMMANDS[tool]} {removal.project.slug}.",
                    file=sys.stderr,
                )
            except BaseException:  # The next open does not ask again.
                print(
                    f"Interrupted. To delete the rest, run {removal.commands()}.", file=sys.stderr
                )
                raise

    def clear_removed(self, project: Project, tool: str) -> None:
        """Delete the data of a tool that the project does not include, for a ccx command."""
        try:
            with FileLock(self.store.directory(project) / "operation.lock", timeout=30):
                current = self.store.resolve(project.slug)
                if tool in TOOL_CHOICES[current.tools]:
                    raise CcxError(f"The project includes {tool} again. Run the command again.")
                self.clear(current, tool)
        except Timeout:
            raise CcxError(
                "Another ccx command is working on this project. Try again when it is done."
            ) from None

    def clear(self, project: Project, tool: str) -> None:
        """Delete the data of a tool that the project's containers do not have.

        The caller holds operation.lock, so no open can add the tool meanwhile.
        """
        if tool == GRAPH:
            delete_output(safe_child(project.path, project.graph_out))
            return
        drop = getattr(self.provisioner or get_provisioner(self.settings), "drop_index", None)
        if drop is None:
            raise CcxError(
                "The remote provisioner cannot delete an index. Ask the owner of the remote "
                f"Milvus to delete {project.collection} in the database {project.milvus_name}."
            )
        # Everything that is likely to fail comes before the first deletion.
        stored = self.store.stored(project) or project  # Usually, its image exists already.
        self.docker.build(stored.tools, ui=stored.ui)
        if self.settings.get("SIDECAR_MODE") == "local":
            print("Starting the shared services to delete the index...", file=sys.stderr)
            self.docker.platform_up()
        dropped = self.store.directory(project) / INDEX_DROPPED
        write_json(dropped, {"collection": project.collection})
        drop(project)
        self.docker.forget_index(stored)
        dropped.unlink()

    def _suggest_platform_down(self) -> None:
        if self.settings.get("SIDECAR_MODE") == "local" and not any(
            project.semantic_enabled for project in self.store.all()
        ):
            print(
                "Note: no project includes claude-context now. To stop its shared services, run "
                "ccx platform down.",
                file=sys.stderr,
            )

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
        if project.tools == "none":
            return
        dropped = (self.store.directory(project) / INDEX_DROPPED).exists()
        # What the project knows about a dropped index does not matter: refresh builds a new one.
        check = project.semantic_enabled and not dropped
        reason = self.embedding_change(project) if check else None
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
        """Refresh the included contexts. full rebuilds both; rebuild_semantic only the index.

        An index whose deletion did not finish is always rebuilt.
        """
        if graph_only:
            project.require(GRAPH)
        project.require_any()
        self.require_running(project)
        state = self.store.directory(project)
        dropped = state / INDEX_DROPPED
        result: dict[str, Any] = {}
        failures: dict[str, str] = {}
        with FileLock(
            state / "operation.lock", timeout=self.settings.number("INDEX_TIMEOUT_SECONDS")
        ):
            if project.semantic_enabled and not graph_only:
                try:
                    rebuild = full or rebuild_semantic or dropped.exists()
                    result["semantic"] = self.semantic.build(project, full=rebuild)
                    dropped.unlink(missing_ok=True)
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
            "tools": project.tools,
            "watcher_running": is_running(self.store.directory(project)),
            "graph_enabled": project.graph_enabled,
            "ui": project.ui,
        }
        if project.gui:
            result["gui"] = {
                "url": openchamber.url(project),
                "password_file": str(openchamber.password_file(self.store.location(project))),
                "ready": running and openchamber.request(project, "/health") == 200,
            }
        if project.graph_enabled:
            result["graph"] = self.graph.status(project)
        if project.semantic_enabled:
            result["collection"] = project.collection
        if running and project.semantic_enabled:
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
        """Remove the project's containers and internal network. Keep volumes."""
        state = self.store.directory(project)
        if project.gui:  # No session in a terminal ends and stops it.
            stop_watcher(state)
        if is_running(state):
            raise CcxError("Stop the watcher before closing the project.")
        self.docker.remove(project)
        self.release_shared_agents(project)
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
        return verification.verify(self.docker, self.store, self.settings, project)
