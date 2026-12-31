"""What applies to OpenCode in a project: an option, a remembered choice, or an answer."""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.opencode import agent_files, assignments, conflicts, overrides
from ccx.opencode.agent_files import Setup
from ccx.opencode.assignments import Proposal
from ccx.opencode.conflicts import AgentConflicts, Choice, Conflicts, RepoConfig
from ccx.opencode.overrides import Overrides, RepoPermissions
from ccx.opencode.permissions import permission_rules
from ccx.project import (
    TOOL_CHOICES,
    Project,
)


def check_conflicts(
    state: Path,
    found: Conflicts,
    use: RepoConfig | None,
    agents: AgentConflicts | None,
    decide: Callable[[Conflicts, Choice | None], Choice | None] | None,
) -> Choice:
    """What the session uses of the repository's OpenCode config and of the user's agents."""
    if agents and use not in (None, "both"):
        raise CcxError("--agent-conflicts needs --repo-config both.")
    if use or agents:
        if agents or use != "both" or not found.about_agents:
            return Choice(use or "both", agents or "skip")
    elif choice := conflicts.remembered(state, found):
        print(
            f"Note: using {choice.describe()}, as you chose for this project. Change this "
            "with ccx open --repo-config.",
            file=sys.stderr,
        )
        return choice
    elif not found.lines:
        return Choice()
    if decide is None:
        print(
            f"{found.describe()}\nNote: using both, but not your agents with the same name. To "
            "choose, run ccx open in a terminal, or use --repo-config and --agent-conflicts.",
            file=sys.stderr,
        )
        return Choice()
    answer = decide(found, Choice("both") if use else None)
    if answer is None:
        raise CcxError("Cancelled; nothing was changed.")
    return answer


def remember_config(state: Path, choice: Choice, found: Conflicts) -> None:
    path = state / conflicts.RECORD
    if choice != Choice() or found.lines:
        write_json(path, conflicts.record(choice, found))
    else:
        path.unlink(missing_ok=True)


def check_permissions(
    settings: Settings,
    project: Project,
    state: Path,
    level: str | None,
    setup: Setup,
    confirm: Callable[[Proposal], Proposal | None] | None,
) -> Proposal:
    """The project's level, roles and test files, confirmed if anything about them is new."""
    proposal = assignments.propose(
        settings.home,
        project,
        state,
        option=level,
        setup=setup,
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
    settings: Settings,
    project: Project,
    state: Path,
    proposal: Proposal,
    answer: RepoPermissions | None,
    decide: Callable[[Overrides], RepoPermissions] | None,
) -> tuple[bool, dict[str, str] | None, tuple[str, ...]]:
    """Whether to enforce ccx's questions as well, a new choice to remember, and the
    repository's MCP servers that must not pass as ccx's."""
    setting = settings.get("CCX_REPO_PERMISSIONS")
    if answer is None and setting == "allow":
        return False, None, ()
    team = proposal.team()
    found = overrides.find(
        project.path,
        agent_files.folders(settings.home, project),
        permission_rules(proposal.level, team.readers, TOOL_CHOICES[project.tools]),
        proposal.level,
        team.rules(proposal.level, proposal.limited),
        TOOL_CHOICES[project.tools],
    )
    if found is None:
        return (answer or setting) == "enforce", None, ()
    if answer is None and setting == "enforce":
        return True, None, found.servers
    if answer is None:
        answer = _remembered(state, found)
        if answer is not None:
            rules = "ccx's" if answer == "enforce" else "the repository's looser"
            print(
                f"Note: using {rules} OpenCode permission rules, as you chose for this "
                "project. Change this with ccx open --repo-permissions.",
                file=sys.stderr,
            )
            return answer == "enforce", None, found.servers if answer == "enforce" else ()
    if answer is None:
        if decide is None:
            raise CcxError(
                f"{found.describe()}\nTo continue, run ccx open with --repo-permissions "
                "enforce or allow."
            )
        answer = decide(found)
    if answer == "cancel":
        raise CcxError("Cancelled; nothing was changed.")
    choice = {"choice": answer, "overrides": found.digest}
    return answer == "enforce", choice, found.servers if answer == "enforce" else ()


def _remembered(state: Path, found: Overrides) -> RepoPermissions | None:
    try:
        data = read_json(state / overrides.RECORD)
        if data["overrides"] == found.digest and data["choice"] in ("enforce", "allow"):
            return cast(RepoPermissions, data["choice"])
    except (CcxError, KeyError, TypeError):
        pass
    return None
