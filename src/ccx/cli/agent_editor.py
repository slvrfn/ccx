"""The table of ccx agents: change models and roles, then save them together."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import click

from ccx.cli import tui
from ccx.cli.tui import Option
from ccx.errors import CcxError
from ccx.opencode import assignments, plugins
from ccx.opencode.assignments import Desk


@dataclass(frozen=True)
class Assigned:
    role: str
    model: str  # Empty for that of the session.
    confirmed: bool  # Otherwise ccx only suggests the role.


class Draft:
    """The roles and models of a project's agents, with changes that are not saved yet."""

    def __init__(self, desk: Desk) -> None:
        proposal = desk.proposal
        self.desk = desk
        self.agents = {agent.name: agent for agent in proposal.agents}
        self.before = {
            agent.name: Assigned(role, proposal.model(agent), agent not in proposal.new)
            for agent, role in proposal.agents.items()
        }
        self.now = dict(self.before)

    @property
    def roles(self) -> dict[str, str]:
        """The new roles, and suggested ones that the user confirmed."""
        return {
            name: row.role
            for name, row in self.now.items()
            if (row.role, row.confirmed) != (self.before[name].role, self.before[name].confirmed)
        }

    @property
    def models(self) -> dict[str, str]:
        return {
            name: row.model
            for name, row in self.now.items()
            if row.model != self.before[name].model
        }

    def rows(self) -> list[tuple[str, str, str, str]]:
        rows = []
        for name, agent in self.now.items():
            note = "" if agent.confirmed else "suggested"
            if name in self.desk.undecided:
                note = "undecided"
            elif agent != self.before[name]:
                note = f"*{note and f' {note}'}"
            rows.append((name, agent.role, assignments.plain(agent.model) or "session", note))
        return rows

    def legend(self) -> list[str]:
        undecided = self.desk.undecided
        lines = []
        if self.now != self.before:
            lines.append("* changed, but not saved yet")
        if any(not row.confirmed for name, row in self.now.items() if name not in undecided):
            lines.append("suggested: ccx suggests this role, and you have not confirmed it yet")
        if undecided:
            lines.append("undecided: you and the repository both have an agent with this name")
        return lines

    def ask(self, name: str, model: bool, role: bool) -> None:
        """Change one agent. An answer that the user gave stays if they leave the next question."""
        if model:
            self.now[name] = replace(
                self.now[name], model=ask_model(self.desk, name, self.now[name].model)
            )
        if role:
            self.now[name] = ask_role(self.desk, self.agents[name], self.now[name])


AGENT_COLUMNS = ("Agent", "Role", "Model", "")


AGENT_KEYS = {"m": "model", "r": "role", tui.ENTER: "both", "s": "save"}


def ask_agents(home: Path, desk: Desk) -> None:
    """Let the user change agents until they save or cancel. Only then ccx writes anything."""
    draft = Draft(desk)
    if desk.problem:
        click.echo(f"{desk.problem} So you can change roles now, but not choose a model.")
    elif not tui.available():
        click.echo(f"Models: {'  '.join(map(assignments.plain, desk.models))}")
    click.echo(
        'An agent with the model "session" uses the one that you choose in OpenCode, unless its\n'
        "file or the repository names one.\n"
    )
    edit = edit_table if tui.available() else edit_typed
    problem = ""
    try:
        while edit(draft, problem):
            if not draft.roles and not draft.models:
                break
            try:
                chosen = {name: model or None for name, model in draft.models.items()}
                assignments.assign(home, desk.project, draft.roles, chosen)
            except CcxError as exc:
                problem = f"Not saved: {exc}"  # The user can fix it and save again.
                continue
            show_saved(draft)
            return
    except click.Abort:
        click.echo()
    click.echo("Nothing was changed.")


def edit_table(draft: Draft, problem: str) -> bool:
    """Whether to save. Raises Abort for Ctrl+C."""
    click.echo(f"{draft.desk.project.slug}  level {draft.desk.proposal.level}\n")
    names, at = list(draft.agents), 0
    while True:
        status = "\n".join(
            [*([problem] if problem else []), *draft.legend()]
        )  # The end is cut first.
        try:
            key, at = tui.table(AGENT_COLUMNS, draft.rows(), AGENT_KEYS, at, status)
        except tui.Back:
            if draft.now == draft.before or discard():
                return False
            continue
        problem = ""
        if key == "s":
            return True
        name = names[at]
        if name in draft.desk.undecided:
            problem = assignments.undecided_message(draft.desk.undecided[name])
        elif key == "m" and draft.desk.problem and not draft.now[name].model:
            problem = f"{draft.desk.problem} So you cannot choose a model now."
        else:
            try:
                draft.ask(name, model=key != "r", role=key != "m")
            except tui.Back:
                pass  # Only out of the question, not of the table.


def discard() -> bool:
    options = [
        Option("continue", "Go back to the agents"),
        Option("discard", "Leave without saving"),
    ]
    try:
        return tui.choose("Unsaved changes", options, "continue", keep=False) == "discard"
    except tui.Back:
        return False


def edit_typed(draft: Draft, problem: str) -> bool:
    """Whether to save. The same as edit_table for a terminal that cannot show it."""
    if problem:
        click.echo(f"\n{problem}\n")
    names = list(draft.agents)
    parse = row_of(names, 1, ("save", "cancel"))
    while True:
        show_agents(draft)
        answer = click.prompt("Agent to change, or save / cancel", value_proc=parse)
        if answer in ("save", "cancel"):
            return bool(answer == "save")
        name = names[int(answer)]
        if name in draft.desk.undecided:
            click.echo(f"\n{assignments.undecided_message(draft.desk.undecided[name])}\n")
        else:
            draft.ask(name, model=True, role=True)


def show_saved(draft: Draft) -> None:
    click.echo("Saved:")
    for name, model in draft.models.items():
        uses = assignments.plain(model) if model else assignments.SESSION_MODEL
        click.echo(f"  {name} uses {uses}, in this project")
    for name, role in draft.roles.items():
        click.echo(f"  {name} has the role {role}, in {scope(draft.agents[name])}")
    click.echo(plugins.NEXT)


def show_agents(draft: Draft) -> None:
    rows = [("", *AGENT_COLUMNS)]
    rows += [(str(number), *row) for number, row in enumerate(draft.rows(), 1)]
    widths = [max(len(row[column]) for row in rows) for column in range(5)]
    click.echo(f"{draft.desk.project.slug}  level {draft.desk.proposal.level}\n")
    for row in rows:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        click.echo("  ".join(cells).rstrip())
    click.echo()
    for line in draft.legend():
        click.echo(line)


def row_of(
    names: Sequence[str], first: int, words: Sequence[str] = ()
) -> Callable[[str], int | str]:
    """Reads a row of a list, by number or name. Returns its index, or one of the words."""

    def parse(text: str) -> int | str:
        text = text.strip()
        if text in words:
            return text
        if text.isascii() and text.isdigit() and 0 <= int(text) - first < len(names):
            return int(text) - first
        if text in names:
            return names.index(text)
        raise click.UsageError("Enter a number or a name from the list.")

    return parse


def ask_model(desk: Desk, name: str, current: str) -> str:
    """The name of a model, or an empty string for that of the session."""
    options = ["session", *desk.models]
    gone = bool(current) and current not in desk.models
    if gone:
        options.append(current)
    if len(options) == 1:
        return ""
    at = options.index(current, 1) if current else 0
    state = "checked" if desk.problem else "available"
    if tui.available():
        # By row, because a model can also be called "session".
        rows = [Option(str(row), label=assignments.plain(name)) for row, name in enumerate(options)]
        rows[at] = replace(rows[at], note=f"now, not {state}" if gone else "now")
        chosen = int(tui.choose(f"Model of {name}", rows, str(at), filterable=True, keep=False))
        return options[chosen] if chosen else ""
    click.echo(f"\nModel of {name}")
    for number, option in enumerate(options):
        note = "" if number != at else f" (now, not {state})" if gone else " (now)"
        click.echo(f"  {number}  {assignments.plain(option)}{note}")
    row = click.prompt("Choose", value_proc=row_of(options, 0), default=str(at))
    return options[int(row)] if row else ""


def ask_role(desk: Desk, agent: assignments.Agent, current: Assigned) -> Assigned:
    names = list(desk.proposal.roles)
    if tui.available():
        state = "now" if current.confirmed else "suggested"
        options = [
            Option(
                role.name,
                role.describe(agent.mode, desk.proposal.limited),
                state if role.name == current.role else "",
            )
            for role in desk.proposal.roles.values()
        ]
        # Pressing Enter must not grant anything, so a suggested role is not selected.
        default = current.role if current.confirmed else None
        role_name = tui.choose(
            f"Role of {agent.name}, in {scope(agent)}", options, default, keep=False
        )
        return replace(current, role=role_name, confirmed=True)
    click.echo(f"\nRole of {agent.name}, in {scope(agent)}")
    for number, role in enumerate(desk.proposal.roles.values(), 1):
        note = " (now)" if current.confirmed else " (suggested)"
        limits = role.describe(agent.mode, desk.proposal.limited)
        click.echo(f"  {number}  {role.name}{note if role.name == current.role else ''}: {limits}")
    if current.confirmed:
        default = str(names.index(current.role) + 1)
        row = click.prompt("Choose", value_proc=row_of(names, 1), default=default)
    else:  # Pressing Enter must not grant anything.
        click.echo("A number or name confirms the role. Enter leaves it open.")
        parse = row_of(names, 1, ("",))
        row = click.prompt("Choose", value_proc=parse, default="", show_default=False)
    click.echo()
    return current if row == "" else replace(current, role=names[int(row)], confirmed=True)


def scope(agent: assignments.Agent) -> str:
    """Where a new role of the agent applies."""
    return "all projects" if agent.shared else "this project"
