"""The questions of ccx open. Application.open gets them as callbacks."""

import re
import shlex
from collections.abc import Callable
from dataclasses import replace
from typing import cast

import click

from ccx.app.model_limits import ContextSize, OutputLimit
from ccx.app.service import (
    EmbeddingDecision,
    Removal,
    RemovalDecision,
)
from ccx.app.updates import Updates
from ccx.cli import tui
from ccx.cli.tui import Option
from ccx.config import LEVELS
from ccx.errors import CcxError
from ccx.opencode import assignments
from ccx.opencode.assignments import Proposal
from ccx.opencode.conflicts import (
    AgentConflicts,
    Choice,
    Conflicts,
    RepoConfig,
)
from ccx.opencode.overrides import Overrides, RepoPermissions, quote
from ccx.opencode.permissions import check_pattern

CANCEL = Option("cancel", "Stop without a change")


def ask_tools() -> str | None:
    click.echo(
        "Which context tools should this project include? The isolation and permissions are the\n"
        "same for all of them. To change this later, use ccx open --tools."
    )
    options = [
        Option("both", "Semantic search and a code graph"),
        Option("claude-context", "Semantic search. Needs an embedding endpoint, and starts Milvus"),
        Option("graphify", "A graph of the code's structure and dependencies"),
        Option("none", "Neither, only the isolated environment"),
        CANCEL,
    ]
    try:
        # No default: the choice decides what is installed and started.
        answer = tui.choose("Context tools", options)
    except click.Abort:
        click.echo()
        return None
    return None if answer == "cancel" else answer


def ask_remove_tools(removal: Removal) -> RemovalDecision:
    rows = "\n".join(f"  {tool}: {data}" for tool, data in removal.data.items())
    click.echo(f"This open removes tools from the project. They leave data behind:\n{rows}")
    options = [
        Option("keep", "Keep the data, in case you add the tool again"),
        Option("delete", "Delete the data. This cannot be undone; a later open can index again"),
        CANCEL,
    ]
    try:
        # No default: pressing Enter must not delete anything.
        return cast(RemovalDecision, tui.choose("Data of removed tools", options))
    except click.Abort:
        click.echo()
        return "cancel"


def ask_embedding_change(reason: str) -> EmbeddingDecision:
    click.echo(f"{reason}\nExisting vectors cannot be searched with the new embeddings.")
    options = [
        Option("rebuild", "Rebuild the semantic index now (re-embeds the repository)"),
        Option("skip", "Continue without semantic search; the index is unchanged"),
        Option("cancel", "Stop, so you can restore the previous embedding settings"),
    ]
    try:
        # No default: pressing Enter must not start a rebuild.
        return cast(EmbeddingDecision, tui.choose("Semantic index", options))
    except click.Abort:
        click.echo()
        return "cancel"


def ask_update(changes: Updates) -> bool:
    click.echo(changes.describe())
    try:
        # No default: an update cannot be undone from here.
        if not tui.available():
            return click.confirm("Update now?", default=None)
        options = [Option("update", "Update now"), CANCEL]
        return tui.choose("Update", options) == "update"
    except click.Abort:
        click.echo()
        return False


def announce_update(changes: Updates) -> bool:
    click.echo(f"{changes.describe()}\nUpdating (--update).")
    return True


def ask_permissions(proposal: Proposal) -> Proposal | None:
    options = [
        Option("accept", "Use and remember this"),
        Option("change", "Choose something else"),
        CANCEL,
    ]
    try:
        while True:
            click.echo(f"OpenCode permissions for this project:\n\n{proposal.describe()}\n")
            # No default: pressing Enter must not grant anything.
            answer = tui.choose("Permissions", options)
            if answer != "change":
                return proposal if answer == "accept" else None
            try:
                proposal = change_permissions(proposal)
            except tui.Back:
                click.echo("Nothing was changed.\n")
    except click.Abort:
        click.echo()
        return None


def change_permissions(proposal: Proposal) -> Proposal:
    if proposal.ask_level:
        levels = [Option(name, assignments.LEVEL_SUMMARY[name]) for name in LEVELS]
        proposal = replace(proposal, level=tui.choose("Level", levels, proposal.level))
    if proposal.new:
        chosen = dict(proposal.agents)
        for agent in proposal.new:
            roles = [
                Option(role.name, role.describe(agent.mode, proposal.limited))
                for role in proposal.roles.values()
            ]
            chosen[agent] = tui.choose(f"Role of {agent.name}", roles, chosen[agent])
        proposal = replace(proposal, agents=chosen)
    if proposal.ask_tests:
        shown = " ".join(
            shlex.quote(test) if re.search(r"[\s'\"]", test) else test for test in proposal.tests
        )
        tests = tui.text("Test files, separated by spaces", parse_patterns, shown)
        proposal = replace(proposal, tests=tests)
    return proposal


def parse_patterns(text: str) -> tuple[str, ...]:
    try:
        patterns = tuple(dict.fromkeys(check_pattern(pattern) for pattern in shlex.split(text)))
    except (CcxError, ValueError) as exc:
        raise click.UsageError(str(exc)) from None
    if not patterns:
        raise click.UsageError("Enter at least one pattern.")
    return patterns


def ask_conflicts(found: Conflicts, choice: Choice | None) -> Choice | None:
    """choice is what the options decided. The rest is a question."""
    theirs = quote(found.other_start)[1:-1] if found.other_start else ""
    starts = f", and OpenCode starts with {theirs}" if theirs else ""
    # No default for either question: neither side is the obvious one.
    try:
        if choice is None:
            click.echo(found.describe())
            options = [
                Option("both", "Use the repository's config and your shared agents"),
                Option(
                    "ccx",
                    "Ignore the repository's OpenCode config for this project: settings, agents, "
                    "commands, skills, plugins and MCP servers",
                ),
                Option(
                    "repository",
                    f"Use the repository's config without your shared agents{starts}",
                ),
                CANCEL,
            ]
            use = tui.choose("OpenCode config", options)
            if use == "cancel":
                return None
            choice = Choice(cast(RepoConfig, use))
        if choice.use != "both" or not found.about_agents:
            return choice
        if found.renames:
            start = dict(found.renames).get(found.start, found.start)
            changed = found.other_start or start != found.start
            mine = f", and OpenCode starts with {start}" if changed else ""
            old = ", ".join(name for name, _ in found.renames)
            new = ", ".join(name for _, name in found.renames)
            click.echo(
                f"\nYour {old} can stay available as {new}.\n"
                "Which should ccx's agents and workflows use?"
            )
            options = [
                Option("ccx", f"Keep both. ccx's agents call {new}{mine}"),
                Option(
                    "repository", f"Keep both. ccx's agents call the repository's {old}{starts}"
                ),
                Option(
                    "skip", f"Do not add {new}. Only the repository's {old} is available{starts}"
                ),
            ]
            label = "Agents with the same name"
        else:
            click.echo("\nWhich agent should OpenCode start with? The others stay available.")
            options = [Option("ccx", found.start), Option("repository", theirs)]
            label = "First agent"
        return replace(choice, agents=cast(AgentConflicts, tui.choose(label, options)))
    except click.Abort:
        click.echo()
        return None


def ask_repo_permissions(found: Overrides) -> RepoPermissions:
    click.echo(found.describe())
    options = [
        Option(
            "enforce",
            "Keep ccx's questions and its own MCP servers; stricter repository rules still apply. "
            'OpenCode offers no "Allow always" for commands that ccx asks about',
        ),
        Option(
            "allow",
            "Use the repository's rules and servers. Whatever ccx denies stays denied",
        ),
        CANCEL,
    ]
    try:
        # No default: pressing Enter must not loosen the rules.
        return cast(RepoPermissions, tui.choose("Repository rules", options))
    except click.Abort:
        click.echo()
        return "cancel"


def whole_number(limits: click.IntRange) -> Callable[[str], int]:
    return lambda text: int(limits(text))


def ask_context_size(size: ContextSize) -> int | None:
    try:
        if size.stored is None or size.server is None:
            click.echo(f"The inference server reports no context size for {size.model}.")
            limits = click.IntRange(1, 1_000_000_000)
            return tui.text("Context size in tokens", whole_number(limits))
        click.echo(
            f"{size.model}: the stored context size is {size.stored} tokens, but the inference "
            f"server reports {size.server}."
        )
        risk = " (long requests may fail)" if size.stored > size.server else ""
        options = [
            Option("server", f"Use {size.server}"),
            Option("stored", f"Keep {size.stored}{risk}"),
            CANCEL,
        ]
        answer = tui.choose("Context size", options)
    except click.Abort:
        click.echo()
        return None
    return {"server": size.server, "stored": size.stored}.get(answer)


def ask_output_limit(limit: OutputLimit) -> int | None:
    click.echo(
        f"The inference server reports no output limit for {limit.model}. "
        f"It must be below the context size of {limit.context} tokens."
    )
    limits = whole_number(click.IntRange(1, limit.context - 1))
    try:
        return tui.text("Output limit in tokens", limits, str(limit.default))
    except click.Abort:
        click.echo()
        return None
