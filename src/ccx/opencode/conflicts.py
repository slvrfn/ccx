"""What a session uses if the repository's OpenCode config conflicts with ccx's. Reads only.

A conflict is an agent of the repository with the name of one of the user's, another default agent,
or a folder for agents that is a link. The user chooses one side or both; see agent_files.Setup.
"""

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ccx.config import inputs
from ccx.errors import CcxError
from ccx.io import read_json
from ccx.opencode import agent_files
from ccx.opencode.agent_files import Setup
from ccx.opencode.compatibility import default_agent
from ccx.opencode.overrides import load, quote
from ccx.opencode.permissions import AGENT_ROLES
from ccx.project import Project, ProjectStore

RepoConfig = Literal["both", "ccx", "repository"]
AgentConflicts = Literal["ccx", "repository", "skip"]
REPO_CONFIG: tuple[RepoConfig, ...] = ("both", "ccx", "repository")
AGENT_CONFLICTS: tuple[AgentConflicts, ...] = ("ccx", "repository", "skip")
RECORD = "repo-config.json"  # Per project.
PREFIX = "ccx-"


@dataclass(frozen=True)
class Choice:
    use: RepoConfig = "both"
    # Whose agents ccx's own agents call and start with. With skip, ccx's version is left out.
    agents: AgentConflicts = "skip"

    def describe(self) -> str:
        if self.use == "ccx":
            return "ccx's OpenCode config without the repository's"
        if self.use == "repository":
            return "the repository's OpenCode config without your shared agents"
        return {
            "ccx": "both OpenCode configs, with your version of agents that both have",
            "repository": "both OpenCode configs, with the repository's version of agents that "
            "both have",
            "skip": "both OpenCode configs, without your agents that the repository also has",
        }[self.agents]


@dataclass(frozen=True)
class Conflicts:
    lines: tuple[str, ...] = ()  # Ready to print.
    renames: tuple[tuple[str, str], ...] = ()  # The user's agents, and their free names.
    start: str = ""  # ccx's default agent, and the repository's if it is another one.
    other_start: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.lines).encode()).hexdigest() if self.lines else ""

    @property
    def about_agents(self) -> bool:
        """Whether the user has to choose between agents if they use both sides."""
        return bool(self.renames or self.other_start)

    def describe(self) -> str:
        return "\n".join(
            ["This repository's OpenCode config conflicts with ccx's:", ""]
            + [f"  {line}" for line in self.lines]
            + [""]
        )

    def setup(self, choice: Choice, shared: bool) -> Setup:
        """shared tells whether the session can have the user's agents at all."""
        if choice.use == "ccx":
            return Setup(shared, repository=False)
        if choice.use == "repository":
            return Setup()
        if choice.agents == "skip" or not shared:
            return Setup(shared, left_out=frozenset(old for old, _ in self.renames))
        renamed, own = dict(self.renames), choice.agents == "ccx"
        start = renamed.get(self.start, self.start) if own else ""
        return Setup(shared, renamed=renamed, own=own, start=start)


def find(home: Path, project: Project, start: str) -> Conflicts:
    """start is ccx's default agent, or empty."""
    problem = agent_files.link_problem(project)
    lines = [problem] if problem else []
    mine = agent_files.names(home, project)
    layers, _ = load(project.path, agent_files.folders(home, project))
    theirs = {layer.agent: layer.source for layer in layers if layer.agent}
    clashes = {}
    for layer in layers:
        if layer.agent in mine and layer.prompt and not layer.disabled:
            clashes[layer.agent] = layer.source
    for name, source in clashes.items():
        lines.append(f"{quote(source)[1:-1]} has the name of your shared agent {name}")
    other = default_agent(project.path)
    other = "" if not start or other in (None, start) else other or ""
    if other:
        lines.append(f"It starts with the agent {quote(other)[1:-1]}, ccx with {start}")
    taken = {*mine, *theirs, *AGENT_ROLES}
    renames = tuple((name, _free(name, taken)) for name in clashes)
    return Conflicts(tuple(lines), renames, start, other)


def _free(name: str, taken: Collection[str]) -> str:
    new = PREFIX + name
    while new in taken:
        new = PREFIX + new
    return new


def remembered(state: Path, found: Conflicts) -> Choice | None:
    """The earlier answer, if it was about the same conflicts."""
    try:
        data = read_json(state / RECORD)
        choice = Choice(data["use"], data["agents"])
        valid = choice.use in REPO_CONFIG and choice.agents in AGENT_CONFLICTS
        return choice if valid and data["conflicts"] == found.digest else None
    except (CcxError, KeyError, TypeError):
        return None


def record(choice: Choice, found: Conflicts) -> dict[str, str]:
    return {"use": choice.use, "agents": choice.agents, "conflicts": found.digest}


def _current(home: Path, project: Project) -> tuple[Conflicts, Choice | None]:
    found = find(home, project, inputs(home)[0]["CCX_START_AGENT"])
    return found, remembered(ProjectStore(home).location(project), found)


def next_setup(home: Path, project: Project) -> Setup:
    """What the next interactive session uses, unless the user chooses something else."""
    found, choice = _current(home, project)
    return found.setup(choice or Choice(), True)


def undecided(home: Path, project: Project) -> dict[str, str]:
    """Names that can mean the user's agent or the repository's until the user chooses, each with
    the name that both have."""
    found, choice = _current(home, project)
    return {} if choice else {name: old for old, new in found.renames for name in (old, new)}
