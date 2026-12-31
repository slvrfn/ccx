"""Click presentation layer. All operations delegate to independently testable services."""

import json
import sys
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

import click
from click.core import ParameterSource

from ccx import __version__
from ccx.agents import agent_names, get_agent
from ccx.app import dependencies
from ccx.app.inspection import describe, inspect_config
from ccx.app.service import (
    Application,
    EmbeddingDecision,
)
from ccx.cli.agent_editor import ask_agents
from ccx.cli.questions import (
    announce_update,
    ask_conflicts,
    ask_context_size,
    ask_embedding_change,
    ask_output_limit,
    ask_permissions,
    ask_remove_tools,
    ask_repo_permissions,
    ask_tools,
    ask_update,
)
from ccx.config import LEVELS, Settings, resolve_home
from ccx.containers import openchamber
from ccx.context import watch
from ccx.errors import CcxError
from ccx.network import gitlab
from ccx.network import policy as policies
from ccx.opencode import agent_files, assignments, plugins
from ccx.opencode.conflicts import (
    AGENT_CONFLICTS,
    REPO_CONFIG,
    AgentConflicts,
    RepoConfig,
)
from ccx.opencode.generated import plugin as built_in_plugin
from ccx.opencode.overrides import RepoPermissions, quote
from ccx.project import GRAPH, SEMANTIC, TOOL_CHOICES, UI_CHOICES, Project, ProjectStore


def emit(value: Any) -> None:
    click.echo(json.dumps(value, indent=2))


class Commands(click.Group):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except CcxError as exc:
            raise click.ClickException(str(exc)) from None
        except OSError:
            raise click.ClickException(
                "File operation failed; check paths and permissions."
            ) from None


@click.group(cls=Commands)
@click.option("--home", type=click.Path(path_type=Path), help="Override CCX_HOME.")
@click.version_option(__version__)
@click.pass_context
def cli(ctx: click.Context, home: Path | None) -> None:
    """Local coding agents, semantic search, and knowledge graph environments.

    \b
    Start: ccx init; ccx open .
    Configure: ccx config show .; ccx env check
    Extend: ccx plugin add ./review.js; ccx agents
    Troubleshoot: ccx deps status; ccx verify .
    Maintain: ccx watch . --stop; ccx close .
    """
    ctx.obj = resolve_home(home)


def pass_app(fn: Callable[..., None]) -> Callable[..., None]:
    @wraps(fn)
    def invoke(**kwargs: Any) -> None:
        fn(Application(Settings.load(click.get_current_context().obj)), **kwargs)

    return invoke


@cli.group()
def config() -> None:
    """Locate effective settings and project files."""


@config.command("show")
@click.argument("target", default=".")
@click.option("--json", "machine", is_flag=True)
@click.pass_obj
def config_show(home: Path, target: str, machine: bool) -> None:
    """Show next-open configuration without initializing or contacting services."""
    report = inspect_config(home, target)
    if machine:
        emit(report)
    else:
        click.echo(describe(report))
    if report["error"]:
        click.echo(report["error"], err=True)
        raise click.exceptions.Exit(1)


@cli.command()
@click.option(
    "--force", is_flag=True, help="Also replace templates you edited. Keeps .env and state."
)
@pass_app
def init(app: Application, force: bool) -> None:
    """Install local templates and create a private .env file. Does not contact endpoints."""
    app.initialize(force, update=True)
    click.echo(
        f"Initialized {app.settings.home}. Edit {app.settings.home / '.env'}, then run ccx config show . and ccx env check. Check builds with ccx deps status."
    )


@cli.group()
def plugin() -> None:
    """Manage CCX OpenCode plugins only. Defaults to the current directory."""


project_option = click.option(
    "--project",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    default=".",
    show_default=True,
)


@plugin.command("list")
@project_option
@click.option("--json", "machine", is_flag=True)
@click.pass_obj
def plugin_list(home: Path, project: Path, machine: bool) -> None:
    """List CCX-managed OpenCode files, not live plugin loads."""
    listed = Project.from_path(project)
    built_in = built_in_plugin(ProjectStore(home).stored(listed) or listed)
    data = plugins.listing(home, project, built_in)
    if machine:
        emit(data)
        return
    click.echo(f"{data['project']}  {data['scope']}; running: not checked")
    for row in data["plugins"]:
        click.echo("{kind}  {name}  {digest}  {state}".format(**row))
    click.echo(data["next"])


@plugin.command("add")
@click.argument("file", type=click.Path(path_type=Path))
@project_option
@click.option("--replace", is_flag=True)
@click.pass_obj
def plugin_add(home: Path, file: Path, project: Path, replace: bool) -> None:
    """Snapshot reviewed standalone OpenCode .js for the next open."""
    click.echo(plugins.modify(home, project, file, replace=replace))


@plugin.command("remove")
@click.argument("name")
@project_option
@click.pass_obj
def plugin_remove(home: Path, name: str, project: Path) -> None:
    """Remove an imported OpenCode plugin by name, without launching it."""
    click.echo(plugins.modify(home, project, name=name))


@cli.group("agents", invoke_without_command=True)
@project_option
@click.pass_context
def agent_roles(ctx: click.Context, project: Path) -> None:
    """Choose a model and a role for each OpenCode agent of a project.

    Without a command, ccx lists the agents and the available models, and asks. A role decides what
    an agent may do. The commands do the same without questions.
    """
    if ctx.invoked_subcommand is not None:
        if ctx.get_parameter_source("project") is not ParameterSource.DEFAULT:
            raise click.UsageError("Put --project after the command.")
    elif has_terminal():
        ask_agents(ctx.obj, assignments.desk(ctx.obj, project))
    else:
        click.echo(ctx.get_help(), err=True)
        ctx.exit(2)


@agent_roles.command("list")
@project_option
@click.option("--json", "machine", is_flag=True)
@click.pass_obj
def agents_list(home: Path, project: Path, machine: bool) -> None:
    """List the permission level, the agents with their roles and own models, and the test files."""
    data = assignments.listing(home, project)
    if machine:
        emit(data)
        return
    click.echo(f"{data['project']}  level {data['level']} from {data['source']}")
    for row in data["agents"]:
        unconfirmed = "" if row["confirmed"] else "  (suggested; ccx open asks)"
        mode, source = (quote(row[key])[1:-1] for key in ("mode", "source"))
        model = f"  model {assignments.plain(row['model'])}" if row["model"] else ""
        click.echo(f"{row['name']}  {row['role']}  {mode}  {source}{model}{unconfirmed}")
    click.echo(f"Test files: {'  '.join(data['tests'])}\nRoles:")
    for name, limits in data["roles"].items():
        click.echo(f"  {name}: {limits}")
    click.echo(data["next"])


@agent_roles.command("set")
@click.argument("name")
@click.argument("role")
@project_option
@click.pass_obj
def agents_set(home: Path, name: str, role: str, project: Path) -> None:
    """Give the agent NAME a built-in ROLE, or one from roles.yaml."""
    click.echo(assignments.set_role(home, project, name, role))


@agent_roles.command("model")
@click.argument("name")
@click.argument("model", required=False)
@click.option("--reset", is_flag=True, help="Use the model of the session again.")
@project_option
@click.pass_obj
def agents_model(home: Path, name: str, model: str | None, reset: bool, project: Path) -> None:
    """Give the agent NAME its own MODEL in this project.

    Without MODEL, show the agent's model and those of the inference endpoint. An agent without its
    own model uses the one that you choose for the session.
    """
    if model is not None and reset:
        raise click.UsageError("Use either MODEL or --reset.")
    if model is None and not reset:
        click.echo(assignments.show_model(home, project, name))
    else:
        click.echo(assignments.set_model(home, project, name, model))


@agent_roles.command("customize")
@click.argument("name")
@project_option
@click.pass_obj
def agents_customize(home: Path, name: str, project: Path) -> None:
    """Give a project its own copy of the shared agent file NAME."""
    click.echo(agent_files.customize(home, project, name))


@agent_roles.command("tests")
@click.argument("patterns", nargs=-1, required=True)
@project_option
@click.pass_obj
def agents_tests(home: Path, patterns: tuple[str, ...], project: Path) -> None:
    """Set the files that testers may edit, such as "tests/*" "*.spec.ts"."""
    click.echo(assignments.set_tests(home, project, patterns))


@cli.group()
def deps() -> None:
    """Inspect the installed release and home build context offline."""


@deps.command("status")
@click.option("--json", "machine", is_flag=True)
@click.option("--check", is_flag=True, help="Fail for missing or incompatible inputs.")
@click.pass_obj
def deps_status(home: Path, machine: bool, check: bool) -> None:
    """Compare local files, not registry or running service versions."""
    report = dependencies.status(home)
    if machine:
        emit(report)
    else:
        click.echo(dependencies.describe(report))
    if report["error"]:
        click.echo(report["error"], err=True)
        raise click.exceptions.Exit(1)
    if check and any(
        row["home_state"] in ("missing", "incompatible") for row in report["components"]
    ):
        raise click.exceptions.Exit(1)


@cli.group()
def env() -> None:
    """Inspect configuration without revealing credentials."""


@env.command("check")
@pass_app
def env_check(app: Application) -> None:
    emit({**app.settings.check(), "claude_context": app.settings.semantic_problem() or "ok"})


@cli.group()
def platform() -> None:
    """Manage shared Milvus, MinIO, etcd and optional Attu."""


@platform.command("up")
@click.option("--ui", is_flag=True, help="Also start Attu on loopback.")
@pass_app
def platform_up(app: Application, ui: bool) -> None:
    app.initialize()
    app.docker.platform_up(ui)


@platform.command("down")
@click.option("--yes", is_flag=True)
@pass_app
def platform_down(app: Application, yes: bool) -> None:
    if yes or click.confirm("Stop shared services for ALL ccx projects? Volumes will be retained"):
        app.docker.compose("--profile", "ui", "down")  # Without the profile, Attu keeps running.


@platform.command("status")
@pass_app
def platform_status(app: Application) -> None:
    app.docker.compose("ps")


def has_terminal() -> bool:
    return sys.stdin.isatty()


@cli.command("open")
@click.argument("path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--agent", type=click.Choice(agent_names()), default="opencode", show_default=True)
@click.option(
    "--tools",
    type=click.Choice(list(TOOL_CHOICES)),
    default=None,
    help="Set and remember which context tools the project includes. ccx asks at the first open.",
)
@click.option(
    "--ui",
    type=click.Choice(UI_CHOICES),
    default=None,
    help="Set and remember how you work with OpenCode: in the terminal, or with OpenChamber, a GUI "
    "in your browser that runs until ccx close (default for new projects from CCX_UI).",
)
@click.option("--watch", "enable_watch", is_flag=True)
@click.option(
    "--interval",
    type=click.FloatRange(min=0.1),
    default=None,
    help="Watcher quiet-period debounce in seconds (default from .env).",
)
@click.option("--no-interactive", is_flag=True)
@click.option("--prepare-only", is_flag=True, help="Configure/start container, but do not index.")
@click.option("--rebuild", is_flag=True, help="Rebuild the project image.")
@click.option(
    "--keep-alive",
    is_flag=True,
    help="Leave the project containers and any watcher running after /exit (default: stop them). "
    "With --ui openchamber, they always stay until ccx close.",
)
@click.option(
    "--reindex-on-change",
    is_flag=True,
    help="Rebuild the semantic index without asking if the embedding model changed.",
)
@click.option(
    "--update",
    is_flag=True,
    help="Update a project from an older ccx without asking.",
)
@click.option(
    "--repo-permissions",
    type=click.Choice(["enforce", "allow"]),
    default=None,
    help="Decide without asking if the repository's OpenCode config loosens ccx's rules, or has "
    "MCP servers that can pass as ccx's.",
)
@click.option(
    "--repo-config",
    type=click.Choice(REPO_CONFIG),
    default=None,
    help="Set and remember whether to use the repository's OpenCode config, ccx's shared agents, or "
    "both.",
)
@click.option(
    "--agent-conflicts",
    type=click.Choice(AGENT_CONFLICTS),
    default=None,
    help="With both: whose agent ccx's agents use if the repository has one with the same name. "
    "Yours becomes ccx-NAME, or is left out with skip.",
)
@click.option(
    "--permissions",
    type=click.Choice(LEVELS),
    default=None,
    help="Set and remember how much OpenCode agents ask in this project.",
)
@click.option(
    "--agent-scripts/--no-agent-scripts",
    default=None,
    help="Let OpenCode agents start other agents from scripts, for this open only (experimental; "
    "default from CCX_AGENT_SCRIPTS).",
)
@pass_app
def open_project(
    app: Application,
    path: Path,
    agent: str,
    tools: str | None,
    ui: str | None,
    enable_watch: bool,
    interval: float | None,
    no_interactive: bool,
    prepare_only: bool,
    rebuild: bool,
    keep_alive: bool,
    reindex_on_change: bool,
    update: bool,
    repo_permissions: RepoPermissions | None,
    repo_config: RepoConfig | None,
    agent_conflicts: AgentConflicts | None,
    permissions: str | None,
    agent_scripts: bool | None,
) -> None:
    can_ask = not no_interactive and has_terminal()
    tools = app.choose_tools(path, tools, ask_tools if can_ask else None)
    if enable_watch and tools == "none":
        raise CcxError("--watch needs claude-context or graphify; this project includes neither.")
    if not prepare_only:
        names = {"claude-context": "semantic search", "graphify": "knowledge graph"}
        indexed = " + ".join(names[tool] for tool in TOOL_CHOICES[tools])
        click.echo(f"Setting up project{f' and indexing ({indexed})' if indexed else ''}...")
        if "graphify" in TOOL_CHOICES[tools] and app.settings.boolean(
            "GRAPHIFY_SEMANTIC_EXTRACTION"
        ):
            click.echo(
                "  Graph semantic extraction is enabled: this runs LLM calls and can take a "
                "while; live progress is shown below."
            )
    harness = get_agent(agent)
    skipped = False

    def decide(reason: str) -> EmbeddingDecision:
        nonlocal skipped
        if reindex_on_change:
            click.echo(f"{reason} Rebuilding the semantic index (--reindex-on-change).")
            return "rebuild"
        decision = ask_embedding_change(reason)
        skipped = decision == "skip"
        return decision

    can_decide = reindex_on_change or can_ask
    project = app.open(
        path,
        tools=tools,
        ui=ui,
        rebuild=rebuild,
        prepare_only=prepare_only,
        agent=harness,
        on_embedding_change=decide if can_decide else None,
        on_context_size=ask_context_size if can_ask else None,
        on_output_limit=ask_output_limit if can_ask else None,
        on_update=announce_update if update else ask_update if can_ask else None,
        on_repo_permissions=ask_repo_permissions if can_ask else None,
        repo_permissions=repo_permissions,
        on_permissions=ask_permissions if can_ask else None,
        permissions=permissions,
        shared_agents=not no_interactive,
        on_conflicts=ask_conflicts if can_ask else None,
        repo_config=repo_config,
        agent_conflicts=agent_conflicts,
        agent_scripts=agent_scripts,
        on_remove_tools=ask_remove_tools if can_ask else None,
    )
    click.echo(f"Project: {project.slug}")
    if skipped:
        click.echo(
            "Semantic search stays blocked until you run "
            f"ccx reindex {project.slug} --full or restore the previous embedding settings."
        )
    if enable_watch and skipped:
        # Every refresh would fail on the mismatch and be retried until it is resolved.
        click.echo("Watcher not started, because it cannot refresh the semantic index.", err=True)
    elif enable_watch:
        watch.start(
            app.settings.home,
            app.store.directory(project),
            project,
            interval or app.settings.number("WATCH_DEBOUNCE_SECONDS"),
        )
    if no_interactive:
        return
    if project.gui:
        click.echo("Starting OpenChamber...")
        app.start_ui(project)
        password = openchamber.password_file(app.store.location(project)).read_text()
        click.echo(
            f"OpenChamber: {openchamber.url(project)}\n"
            f"Password: {password}\n"
            f"For the first chat, choose the project {project.slug} above the message box.\n"
            f"It runs in the background. To stop it, run: ccx close {project.slug}"
        )
        return
    app.docker.interactive(project, harness.command(app.settings, project))
    # OpenCode exited (/exit or session end): stop the watcher and project containers, unless
    # --keep-alive was requested.
    app.release_shared_agents(project)
    if not keep_alive and not app.end_session(project):
        click.echo(
            "The watcher is still finishing an index update, so the project containers were "
            f"left running. The watcher stops when it is done; then run: ccx close {project.slug}",
            err=True,
        )


@cli.command()
@click.argument("target")
@click.option("--full", is_flag=True, help="Drop/rebuild vectors and force graph extraction.")
@click.option("--yes", is_flag=True)
@pass_app
def reindex(app: Application, target: str, full: bool, yes: bool) -> None:
    if full and not yes:
        click.confirm("Rebuild this project's semantic index and graph?", abort=True)
    emit(app.refresh(app.store.resolve(target), full=full))


@cli.command("build-graph")
@click.argument("target")
@click.option("--full", is_flag=True)
@pass_app
def build_graph(app: Application, target: str, full: bool) -> None:
    emit(app.refresh(app.store.resolve(target), full=full, graph_only=True))


@cli.command()
@click.argument("target")
@pass_app
def status(app: Application, target: str) -> None:
    emit(app.status(app.store.resolve(target)))


@cli.command("graph-status")
@click.argument("target")
@pass_app
def graph_status(app: Application, target: str) -> None:
    project = app.store.resolve(target)
    emit({"enabled": project.graph_enabled, **app.graph.status(project)})


@cli.command("graph-query")
@click.argument("target")
@click.argument("query")
@pass_app
def graph_query(app: Application, target: str, query: str) -> None:
    project = app.store.resolve(target)
    project.require(GRAPH)
    app.require_running(project)
    click.echo(app.graph.query(project, query))


@cli.command("search")
@click.argument("target")
@click.argument("query")
@pass_app
def search(app: Application, target: str, query: str) -> None:
    project = app.store.resolve(target)
    project.require(SEMANTIC)
    app.require_running(project)
    click.echo(app.semantic.search(project, query))


@cli.command("clear-index")
@click.argument("target")
@click.option("--yes", is_flag=True)
@pass_app
def clear_index(app: Application, target: str, yes: bool) -> None:
    project = app.store.resolve(target)
    if project.semantic_enabled:
        app.require_running(project)
    if watch.is_running(app.store.directory(project)):
        raise CcxError("Stop the watcher before clearing an index.")
    if yes or click.confirm(f"Delete semantic collection {project.collection}?"):
        if project.semantic_enabled:
            click.echo(app.semantic.clear(project))
        elif not app.data_of(project, SEMANTIC):
            click.echo("This project has no semantic index.")
        else:  # The project's container does not have claude-context.
            app.clear_removed(project, SEMANTIC)
            click.echo("Semantic index deleted.")


@cli.command("clear-graph")
@click.argument("target")
@click.option("--yes", is_flag=True)
@pass_app
def clear_graph(app: Application, target: str, yes: bool) -> None:
    project = app.store.resolve(target)
    if watch.is_running(app.store.directory(project)):
        raise CcxError("Stop the watcher before clearing a graph.")
    if yes or click.confirm(f"Delete all generated files in {project.path / project.graph_out}?"):
        if project.graph_enabled:
            # Container lock protects against concurrent OpenCode MCP writers.
            app.require_running(project)
            app.docker.exec(project, ["python", "-m", "ccx.runtime.clear_graph"])
        else:  # Nothing in the project's container can write to it.
            app.clear_removed(project, GRAPH)
        kept = "; semantic index retained" if project.semantic_enabled else ""
        click.echo(f"Graph output deleted{kept}.")


@cli.command("watch")
@click.argument("target")
@click.option("--interval", type=click.FloatRange(min=0.1), default=None)
@click.option("--stop", is_flag=True)
@pass_app
def watch_project(app: Application, target: str, interval: float | None, stop: bool) -> None:
    project = app.store.resolve(target)
    state = app.store.directory(project)
    if stop:
        watch.stop(state)
        click.echo("Watcher stopped.")
    else:
        project.require_any()
        app.require_running(project)
        watch.start(
            app.settings.home,
            state,
            project,
            interval or app.settings.number("WATCH_DEBOUNCE_SECONDS"),
        )
        click.echo(f"Watcher started. Logs: {state / 'watch.log'}")


@cli.command("_watch-run", hidden=True)
@click.argument("target")
@click.option("--interval", type=float, required=True)
@click.option("--token", required=True)
@pass_app
def watch_run(app: Application, target: str, interval: float, token: str) -> None:
    project = app.store.resolve(target)
    watch.run_loop(
        project,
        app.store.directory(project),
        interval,
        token,
        lambda: app.refresh(project),
        lambda: app.docker.gone(project.container),
    )


@cli.command("export")
@click.argument("target")
@click.argument("destination", type=click.Path(path_type=Path))
@pass_app
def export(app: Application, target: str, destination: Path) -> None:
    project = app.store.resolve(target)
    project.require(SEMANTIC)
    app.require_running(project)
    app.transfers.export(project, destination.resolve())
    click.echo(f"Exported {destination}")


@cli.command("import")
@click.argument("target")
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True)
@pass_app
def import_bundle(app: Application, target: str, source: Path, yes: bool) -> None:
    project = app.store.resolve(target)
    project.require(SEMANTIC)
    app.require_running(project)
    if watch.is_running(app.store.directory(project)):
        raise CcxError("Stop the watcher before importing.")
    if yes or click.confirm(
        f"Import {source} into {project.slug}? Existing indexes are never replaced"
    ):
        if notes := app.transfers.restore(project, source.resolve()):
            click.echo(notes)
        click.echo("Imported. First refresh will rebuild path-dependent indexing snapshots.")


@cli.group()
def policy() -> None:
    """Inspect the egress policy. These commands never start containers."""


@policy.command("check")
@click.argument("path", required=False, type=click.Path(exists=True, path_type=Path))
@pass_app
def policy_check(app: Application, path: Path | None) -> None:
    """Validate and print the merged policy. PATH adds one overlay file or directory."""
    files = policies.sources(app.settings, None)
    if path is not None:
        extra = sorted(path.glob("*.yaml")) if path.is_dir() else [path]
        files += [(item, "user") for item in extra]
    # An empty setting is fine if no project includes claude-context.
    merged = policies.merge(files, app.settings, bool(app.settings.get("EMBEDDING_API_BASE_URL")))
    policies.print_warnings(merged)
    emit(merged.as_dict())


@policy.command("show")
@click.argument("target")
@pass_app
def policy_show(app: Application, target: str) -> None:
    """Print the policy that applies to one project."""
    project = app.store.resolve(target)
    access = gitlab.find(app.settings, project.path)
    merged = policies.load(app.settings, project.slug, project.semantic_enabled, access)
    policies.print_warnings(merged)
    emit(merged.as_dict())


@policy.command("denied")
@click.argument("target")
@pass_app
def policy_denied(app: Application, target: str) -> None:
    """Print unique denied destinations from the proxy log, with counts."""
    counts = app.denied(app.store.resolve(target))
    if counts is None:
        click.echo(
            "Proxy logging is off. Set CCX_PROXY_LOG=on in the ccx .env file, "
            "then run ccx open again."
        )
        return
    if not counts:
        click.echo("No denied requests in the proxy log.")
    for destination, count in counts.items():
        click.echo(f"{count:6d}  {destination}")


@cli.command("close")
@click.argument("target")
@pass_app
def close(app: Application, target: str) -> None:
    """Remove the project's containers and network, and stop its GUI. Keeps volumes."""
    app.close(app.store.resolve(target))
    click.echo("Project containers and network removed. Volumes and indexes are kept.")


@cli.command("verify")
@click.argument("target")
@pass_app
def verify(app: Application, target: str) -> None:
    """Check network isolation and credential scoping for a running project."""
    result = app.verify(app.store.resolve(target))
    emit(result)
    if not result["ok"]:
        raise CcxError("Verification failed: " + "; ".join(result["failures"]))


def main() -> None:
    cli()
