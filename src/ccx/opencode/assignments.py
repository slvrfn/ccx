"""Which level a project has, and which role and model each of its OpenCode agents has.

The user confirms level and roles once per project. Until then, and for unattended opens, ccx uses
the default level and suggested roles. Agents use the model of the session unless the user sets one.
"""

import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Any

from ccx.config import LEVELS, Settings, inputs
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.network import models
from ccx.opencode import agent_files, conflicts, egm
from ccx.opencode.agent_files import Setup
from ccx.opencode.overrides import (
    PLAIN_NAME,
    Rule,
    covers,
    load,
    matches,
    native_agent,
    quote,
    shared_layer,
)
from ccx.opencode.permissions import (
    AGENT_ROLES,
    BUILTIN_MODES,
    DEFAULT_TESTS,
    Member,
    Role,
    Team,
    check_pattern,
    load_roles,
)
from ccx.opencode.plugins import NEXT, editing
from ccx.process import SubprocessRunner
from ccx.project import Project, ProjectStore

LEVEL = "CCX_AGENT_PERMISSIONS"
RECORD = "permissions.json"  # Per project.
SESSION_MODEL = "the model of the session, unless its file or the repository names one"
SHARED_RECORD = "agent-roles.json"  # For the user's own agents, in the ccx home.
# OpenCode's internal agents, which use no tools unless a repository makes subagents of them.
HIDDEN = {"title", "summary", "compaction"}
LEVEL_SUMMARY = {
    "strict": "asks before every edit and command, except the commands of read-only agents",
    "standard": "asks before git commands that change state, and before deletions",
    "open": "asks mainly before git commands that can lose or publish work",
}
# Each row is one convention, named by its first pattern. A new one is confirmed once.
CONVENTIONS = (
    ("tests/*", "*/tests/*"),
    ("test/*", "*/test/*"),
    ("__tests__/*", "*/__tests__/*"),
    ("spec/*", "*/spec/*"),
    ("test_*.py", "*/test_*.py", "*_test.py", "conftest.py", "*/conftest.py"),
    ("*_test.go", "testdata/*", "*/testdata/*"),
    ("*.test.ts", "*.test.tsx", "*.test.js", "*.test.jsx", "*.test.mjs"),
    ("*.spec.ts", "*.spec.tsx", "*.spec.js", "*.spec.jsx", "*.spec.mjs"),
    ("*Test.java", "*Tests.java", "*Test.kt", "*Tests.cs", "*Test.php"),
    ("*_spec.rb", "*_test.rb"),
)
SKIPPED = {"node_modules", "vendor", "venv", "site-packages", "dist", "build", "target"}
MAX_FILES = 50_000  # When git cannot list the files.
# Checked in this order, first against the name and then the description.
HINTS = (
    ("coordinator", r"orchestrat|coordinat|delegat|\blead\b|\bmanager\b"),
    ("reviewer", r"review|audit|inspect|analy[sz]|explor|research|read-only|\bplan"),
    ("tester", r"\btest|\bqa\b"),
)


# --- Agents ---


@dataclass(frozen=True)
class Agent:
    """An agent that OpenCode will have in the project."""

    name: str
    mode: str = "primary"
    source: str = "built-in"
    rules: tuple[Rule, ...] = ()
    description: str = ""
    clear: bool = True
    mine: bool = False  # From the ccx home.
    changed: bool = False  # By the repository.
    custom: bool = False  # Neither ccx nor OpenCode knows what it is for.
    local: bool = False  # From the ccx home, but only for this project.
    original: str = ""  # Its name in the ccx home, if the repository has an agent with that name.
    foreign: bool = False  # The repository defines it, and does not only change some settings.

    @property
    def known_as(self) -> str:
        return self.original or self.name

    @property
    def shared(self) -> bool:
        """Whether its role applies to all projects."""
        return self.mine and not self.changed and not self.local

    @property
    def model_key(self) -> str:
        """What its model is stored under. The user's agent keeps it with another name, and an agent
        of the repository with the same name has its own. PLAIN_NAME allows no colon."""
        return f"repository:{self.name}" if self.foreign else self.known_as

    @property
    def digest(self) -> str:
        rules = [[rule.action, rule.resource, rule.effect] for rule in self.rules]
        identity = json.dumps([self.mode, self.clear, rules])
        return hashlib.sha256(identity.encode()).hexdigest()


def inventory(home: Path, project: Project, setup: Setup) -> tuple[list[Agent], tuple[Rule, ...]]:
    """The project's agents, and the repository's rules for all of them.

    ccx must not write rules for an agent that does not exist, because OpenCode would create it.
    """
    own = agent_files.overrides(home, project)
    shared = agent_files.names(home, project) if setup.shared else {}
    shared = {name: path for name, path in shared.items() if name not in setup.left_out}
    names = {setup.renamed.get(name, name): name for name in shared}
    # OpenCode loads its global folder, which has the user's agents, before the repository.
    layers = [replace(shared_layer(shared[old]), agent=new) for new, old in names.items()]
    if setup.repository:
        layers += load(project.path, agent_files.folders(home, project))[0]
    local = {new for new, old in names.items() if shared[old].name in own}
    found = {name: Agent(name, mode) for name, mode in BUILTIN_MODES.items()}
    # Its reviewers are not listed: OpenCode would create them from ccx's rules, even without the
    # guard plugin that holds them to a review.
    designer = native_agent(egm.AGENT, egm.agents()[egm.AGENT], "built-in")
    found[egm.AGENT] = Agent(egm.AGENT, designer.mode or "primary", rules=designer.rules)
    for layer in layers:
        name = layer.agent
        if name is None or not PLAIN_NAME.fullmatch(name):
            continue
        if name in HIDDEN and name not in found and layer.mode in (None, "primary"):
            continue
        if layer.disabled:
            found.pop(name, None)
            continue
        base = found.get(name) or Agent(name, source=layer.source, custom=True)
        redefines = layer.redefines and not layer.mine
        changed = base.changed or redefines
        found[name] = Agent(
            name,
            layer.mode or base.mode,
            layer.source if redefines or (layer.mine and not changed) else base.source,
            base.rules + layer.rules,
            layer.description or base.description,
            base.clear and layer.clear,
            base.mine or layer.mine,
            changed,
            changed or (names[name] not in AGENT_ROLES if layer.mine else base.custom),
            original=names[name] if names.get(name, name) != name else "",
            foreign=base.foreign or (not layer.mine and (layer.prompt or name not in found)),
        )
    for name in local & found.keys():
        if found[name].mine and not found[name].changed:
            found[name] = replace(found[name], local=True, source="yours, for this project")
    common = tuple(rule for layer in layers if layer.agent is None for rule in layer.rules)
    return list(found.values()), common


def suggest(agent: Agent) -> str:
    """A role for an agent. Its own rules can only make the suggestion stricter."""
    if agent.known_as in AGENT_ROLES:
        return AGENT_ROLES[agent.known_as]
    if not agent.clear:
        return "reviewer"
    texts = (agent.name.replace("_", "-").lower(), agent.description.lower())
    role = next(
        (role for text in texts for role, hint in HINTS if re.search(hint, text)), "implementer"
    )
    edits = [rule for rule in agent.rules if matches("edit", rule.action)]
    broad = [index for index, rule in enumerate(edits) if covers(rule.resource, "*")]
    never_edits = bool(broad) and all(rule.effect == "deny" for rule in edits[broad[-1] :])
    return "reviewer" if never_edits and role in ("implementer", "tester") else role


# --- Test files ---


def _files(root: Path) -> list[str]:
    if shutil.which("git"):
        # The repository's own git config may name a program to run; do not run it on the host.
        args = ["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=true"]
        args += ["-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"]
        try:
            output = SubprocessRunner().run(args, timeout=30).stdout
            return [line.strip('"') for line in output.splitlines()]
        except CcxError:
            pass  # Not a git repository.
    return list(islice(_walk(root), MAX_FILES))


def _walk(root: Path) -> Iterator[str]:
    for directory, folders, files in os.walk(root):
        folders[:] = sorted(f for f in folders if not f.startswith(".") and f not in SKIPPED)
        for name in files:
            yield (Path(directory) / name).relative_to(root).as_posix()


def detect_tests(root: Path) -> list[tuple[str, ...]]:
    """The test conventions that the repository uses."""
    text = "\n".join(_files(root))

    def used(patterns: Sequence[str]) -> bool:
        options = "|".join(re.escape(p).replace(r"\*", r"[^\n]*") for p in patterns)
        return re.search(rf"^(?:{options})$", text, re.MULTILINE) is not None

    return [patterns for patterns in CONVENTIONS if used(patterns)]


# --- Remembered choices ---


@dataclass(frozen=True)
class Choices:
    """What the user decided for a project. roles maps an agent to its role and digest."""

    level: str | None = None
    roles: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    tests: tuple[str, ...] = ()
    conventions: tuple[str, ...] = ()  # Seen when the user last confirmed the tests.
    models: Mapping[str, str] = field(default_factory=dict)  # By Agent.model_key.
    unlisted: tuple[str, ...] = ()  # Those of models that the last loaded list did not have.


def _roles(data: Any) -> dict[str, tuple[str, str]]:
    if not isinstance(data, dict):
        return {}
    return {
        str(name): (str(entry["role"]), str(entry["digest"]))
        for name, entry in data.items()
        if isinstance(entry, dict) and {"role", "digest"} <= entry.keys()
    }


def _read(path: Path) -> dict[str, Any]:
    try:
        data = read_json(path)
    except CcxError:
        return {}  # Missing or damaged: ask again.
    return data if isinstance(data, dict) else {}


def load_choices(state: Path) -> Choices:
    data = _read(state / RECORD)
    try:
        tests = tuple(check_pattern(item) for item in data.get("tests") or ())
        conventions = tuple(str(item) for item in data.get("conventions") or ())
    except (CcxError, TypeError):
        tests, conventions = (), ()
    level, chosen, unlisted = data.get("level"), data.get("models"), data.get("unlisted")
    return Choices(
        level if level in LEVELS else None,
        _roles(data.get("agents")),
        tests,
        conventions,
        {name: model for name, model in chosen.items() if _valid_model(model)}
        if isinstance(chosen, dict)
        else {},
        tuple(filter(_valid_model, unlisted)) if isinstance(unlisted, list) else (),
    )


def _valid_model(model: Any) -> bool:
    """Whether OpenCode reads it as one model. It replaces {env:NAME}, and "#" starts a variant."""
    return (
        isinstance(model, str)
        and models.MODEL_ID.fullmatch(model) is not None
        and not re.search(r"[{}#]", model)
    )


def _dump(roles: Mapping[str, tuple[str, str]]) -> dict[str, dict[str, str]]:
    return {name: {"role": role, "digest": digest} for name, (role, digest) in roles.items()}


def save_choices(state: Path, choices: Choices) -> None:
    write_json(
        state / RECORD,
        {
            "level": choices.level,
            "agents": _dump(choices.roles),
            "tests": list(choices.tests),
            "conventions": list(choices.conventions),
            "models": dict(choices.models),
            "unlisted": list(choices.unlisted),
        },
    )


def _save_roles(home: Path, choices: Choices, agents: Mapping[Agent, str]) -> Choices:
    """choices with the new roles. Those of the user's own agents apply to all projects."""
    shared = {
        agent.known_as: (role, agent.digest) for agent, role in agents.items() if agent.shared
    }
    if shared:
        record = home / SHARED_RECORD
        write_json(record, _dump(_roles(_read(record)) | shared))
    own = {agent.name: (role, agent.digest) for agent, role in agents.items() if not agent.shared}
    kept = {name: entry for name, entry in choices.roles.items() if name not in shared}
    return replace(choices, roles=kept | own)


def level_for(home: Path, state: Path, option: str | None = None) -> tuple[str, str]:
    """The project's level and where it comes from."""
    values, sources, _ = inputs(home)
    remembered = load_choices(state).level
    if option:
        return option, "--permissions"
    if sources[LEVEL] != "environment" and remembered:
        return remembered, "this project"
    return values[LEVEL], sources[LEVEL]


def _limited(home: Path) -> bool:
    return inputs(home)[0]["CCX_AGENT_DELEGATION"] != "full"


# --- Opening a project ---


class UndefinedRole(CcxError):
    """An agent has a role that roles.yaml no longer has."""


@dataclass(frozen=True)
class Proposal:
    """The level, roles and test files for a project. The user may change any of them."""

    level: str
    source: str
    agents: Mapping[Agent, str]  # Every agent and the name of its role.
    new: tuple[Agent, ...]  # Agents whose role the user has not confirmed.
    tests: tuple[str, ...]
    conventions: tuple[str, ...]
    common: tuple[Rule, ...]
    roles: Mapping[str, Role]
    limited: bool = True  # CCX_AGENT_DELEGATION
    changed: frozenset[str] = frozenset()  # New ones that the user confirmed in an earlier state.
    ask_level: bool = False
    tests_confirmed: bool = False
    new_tests: tuple[str, ...] = ()  # Patterns of conventions that appeared since then.
    models: Mapping[str, str] = field(default_factory=dict)  # As in Choices.

    @property
    def ask_tests(self) -> bool:
        has_testers = any(self.roles[role].edit == "tests" for role in self.agents.values())
        return has_testers and (not self.tests_confirmed or bool(self.new_tests))

    @property
    def pending(self) -> bool:
        return bool(self.ask_level or self.ask_tests or self.new)

    def model(self, agent: Agent) -> str:
        return self.models.get(agent.model_key, "")

    def team(self) -> Team:
        members = [
            Member(agent.name, self.roles[role], agent.mode, agent.rules, self.model(agent))
            for agent, role in self.agents.items()
        ]
        return Team(tuple(members), self.common, self.tests)

    def refreshed(self, home: Path, project: Project, setup: Setup) -> "Proposal":
        """The same choices for the agents as they are now."""
        names = {agent.name: role for agent, role in self.agents.items()}
        agents, common = inventory(home, project, setup)
        assigned = {agent: names.get(agent.name) or suggest(agent) for agent in agents}
        return replace(self, agents=assigned, common=common)

    def describe(self) -> str:
        lines = [f"  Level: {self.level} ({LEVEL_SUMMARY[self.level]})"]
        if self.new:
            lines += ["", "  New or changed agents, and what they may do:"]
            for agent in self.new:
                role = self.agents[agent]
                notes = [quote(agent.source)[1:-1]]
                if agent.name in self.changed:
                    notes.append("changed since you confirmed it")
                if not agent.clear:
                    notes.append("its own rules are unclear")
                lines.append(f"    {agent.name}: {role} ({'; '.join(notes)})")
                lines.append(f"      {self.roles[role].describe(agent.mode, self.limited)}")
        if self.ask_tests:
            lines += ["", "  Files that testers such as test-writer may edit:"]
            lines.append(f"    {'  '.join(self.tests)}")
        return "\n".join(lines)


def propose(
    home: Path,
    project: Project,
    state: Path,
    *,
    option: str | None = None,
    setup: Setup | None = None,
    attended: bool = False,
) -> Proposal:
    """The remembered choices for a project, with suggestions where there are none.

    New test conventions join confirmed test files only if attended, so that the user sees them.
    """
    choices = load_choices(state)
    level, source = level_for(home, state, option)
    roles = load_roles(home)
    remembered = _roles(_read(home / SHARED_RECORD))
    agents, common = inventory(home, project, setup or Setup())
    assigned, new, changed = {}, [], set()
    for agent in agents:
        entry = remembered.get(agent.known_as) if agent.shared else choices.roles.get(agent.name)
        # After a change to the agent, the earlier answer is still the best suggestion.
        earlier = entry or (remembered.get(agent.known_as) if agent.mine else None)
        assigned[agent] = earlier[0] if earlier else suggest(agent)
        if assigned[agent] not in roles:
            raise UndefinedRole(
                f"The role {assigned[agent]!r} of agent {agent.name} is not defined. Add it to "
                f"{home / 'roles.yaml'}, or run ccx agents set {agent.name} ROLE."
            )
        if agent.custom and (entry is None or entry[1] != agent.digest):
            new.append(agent)
            if earlier:
                changed.add(agent.name)
    detected = detect_tests(project.path)
    found = tuple(
        pattern
        for patterns in detected
        if patterns[0] not in choices.conventions and not set(patterns) <= set(choices.tests)
        for pattern in patterns
    )
    tests = choices.tests + found if attended or not choices.tests else choices.tests
    return Proposal(
        level,
        source,
        assigned,
        tuple(new),
        tuple(dict.fromkeys(tests)) or DEFAULT_TESTS,
        tuple(patterns[0] for patterns in detected),
        common,
        roles,
        limited=_limited(home),
        changed=frozenset(changed),
        ask_level=source not in ("--permissions", "this project", "environment"),
        tests_confirmed=bool(choices.tests),
        new_tests=found,
        models=choices.models,
    )


def remember(home: Path, state: Path, proposal: Proposal, confirmed: bool) -> None:
    """Save the user's answers. An unattended open has none, except for the --permissions option."""
    choices = load_choices(state)
    if proposal.source == "--permissions" or (confirmed and proposal.ask_level):
        choices = replace(choices, level=proposal.level)
    if confirmed:
        answers = {agent: proposal.agents[agent] for agent in proposal.new}
        choices = _save_roles(home, choices, answers)
        if proposal.ask_tests:
            seen = dict.fromkeys([*choices.conventions, *proposal.conventions])
            choices = replace(choices, tests=proposal.tests, conventions=tuple(seen))
    if choices != load_choices(state):
        save_choices(state, choices)


def available(
    state: Path, team: Team, catalog: models.Catalog, default: str = ""
) -> tuple[Team, models.Catalog, list[str]]:
    """The team and models that OpenCode can use, and notes for the user.

    A subagent with a model that OpenCode does not offer would fail, so it is left out. Without a
    list, ccx uses the same models as before, default included: another choice would change the
    managed settings, recreate the containers and end a running session.
    """
    choices = load_choices(state)
    if catalog.loaded:
        gone = {model for model in choices.models.values() if model not in catalog.ids}
        if (unlisted := tuple(sorted(gone))) != choices.unlisted:
            save_choices(state, replace(choices, unlisted=unlisted))
    else:
        gone = set(choices.unlisted) - set(catalog.ids)
    missing = {name: model for name, model in team.models.items() if model in gone}
    members = (replace(m, model="") if m.name in missing else m for m in team.members)
    team = replace(team, members=tuple(members))
    notes = [
        f"Note: the model {quote(model)} of agent {name} is not available now, so this session "
        f"does not use it. ccx keeps your choice. To change it, run ccx agents model {name}."
        for name, model in missing.items()
    ]
    if not catalog.loaded:
        kept = [*team.models.values(), *([default] if _valid_model(default) else [])]
        extra = [model for model in dict.fromkeys(kept) if model not in catalog.ids]
        catalog = replace(catalog, models=(*catalog.models, *map(models.Model, extra)))
        uses = [f"{name} uses {plain(model)}" for name, model in team.models.items()]
        if uses:
            notes.append(f"Note: ccx did not check the models of agents: {', '.join(uses)}.")
    return team, catalog, notes


def notice(proposal: Proposal) -> str:
    """What an unattended open used without a confirmation."""
    parts = [f"level {proposal.level}"] if proposal.ask_level else []
    parts += [f"{agent.name} as {proposal.agents[agent]}" for agent in proposal.new]
    if proposal.ask_tests and proposal.tests_confirmed:
        parts.append(f"test files that testers cannot edit yet: {' '.join(proposal.new_tests)}")
    elif proposal.ask_tests:
        parts.append(f"test files {' '.join(proposal.tests)}")
    return (
        f"Note: unconfirmed agent permissions: {'; '.join(parts)}. To confirm or change them, run "
        "ccx open in a terminal, or use ccx open --permissions and ccx agents."
    )


# --- Commands ---


def listing(home: Path, path: Path) -> dict[str, Any]:
    """The level and roles that apply at the next interactive open."""
    project = Project.from_path(path)
    state = ProjectStore(home).location(project)
    proposal = propose(home, project, state, setup=conflicts.next_setup(home, project))
    return {
        "project": project.slug,
        "level": proposal.level,
        "source": proposal.source,
        "tests": list(proposal.tests),
        "agents": [
            {
                "name": agent.name,
                "role": role,
                "mode": agent.mode,
                "source": agent.source,
                "confirmed": agent not in proposal.new,
                "model": proposal.model(agent) or None,
            }
            for agent, role in proposal.agents.items()
        ],
        "roles": {name: role.describe() for name, role in proposal.roles.items()},
        "next": NEXT,
    }


def undecided_message(name: str) -> str:
    return (
        f"You and the repository both have an agent named {quote(name)}, so nothing was changed. "
        "First choose which to use: run ccx open in a terminal, or give it --repo-config and "
        "--agent-conflicts."
    )


def _find(home: Path, project: Project, name: str) -> Agent:
    if both := conflicts.undecided(home, project).get(name):
        raise CcxError(undecided_message(both))
    agents, _ = inventory(home, project, conflicts.next_setup(home, project))
    agent = next((agent for agent in agents if agent.name == name), None)
    if agent is None:
        names = ", ".join(agent.name for agent in agents)
        raise CcxError(f"No agent named {quote(name)}. Available: {names}.")
    return agent


@dataclass(frozen=True)
class Desk:
    """What the user can choose from in ccx agents."""

    project: Project
    proposal: Proposal
    undecided: Mapping[str, str]  # See conflicts.undecided.
    models: tuple[str, ...]
    problem: str  # Why there are no models.


def desk(home: Path, path: Path) -> Desk:
    project = Project.from_path(path)
    state = ProjectStore(home).location(project)
    proposal = propose(home, project, state, setup=conflicts.next_setup(home, project))
    listed: list[str] = []
    problem = ""
    try:
        listed = [model for model in _listed_models(home) if _valid_model(model)]
    except CcxError as exc:
        problem = str(exc)
    if not listed:
        problem = problem or "The inference endpoint lists no chat models."
    return Desk(project, proposal, conflicts.undecided(home, project), tuple(listed), problem)


def assign(
    home: Path, project: Project, roles: Mapping[str, str], chosen: Mapping[str, str | None]
) -> None:
    """Save roles and models by agent. A model of None is that of the session."""
    agents = {name: _find(home, project, name) for name in (*roles, *chosen)}
    with editing(home, project, "agents") as state:
        choices = load_choices(state)
        kept = dict(choices.models)
        unlisted = tuple(model for model in choices.unlisted if model not in chosen.values())
        for name, model in chosen.items():
            kept.pop(agents[name].model_key, None)
            if model is not None:
                kept[agents[name].model_key] = model
        answers = {agents[name]: role for name, role in roles.items()}
        choices = _save_roles(home, choices, answers)
        save_choices(state, replace(choices, models=kept, unlisted=unlisted))


def set_role(home: Path, path: Path, name: str, role: str) -> str:
    project = Project.from_path(path)
    roles = load_roles(home)
    if role not in roles:
        raise CcxError(f"Unknown role {role!r}. Available: {', '.join(roles)}.")
    agent = _find(home, project, name)
    assign(home, project, {name: role}, {})
    scope = "all projects" if agent.shared else project.slug
    limits = roles[role].describe(agent.mode, _limited(home))
    return f"{name} is a {role} in {scope}: {limits}. {NEXT}"


def _listed_models(home: Path) -> list[str]:
    """What OpenCode would offer at the next open. Asks the inference endpoint."""
    settings = Settings.load(home)
    default = settings.get("INFERENCE_MODEL")
    return list(
        dict.fromkeys([*([default] if default else []), *models.fetch_models(settings).ids])
    )


def plain(name: str) -> str:
    """A name from the server for the terminal: escaped, but complete, so that it can be copied."""
    return json.dumps(name)[1:-1]


def _rows(names: Sequence[str]) -> str:
    return "\n".join(f"  {plain(name)}" for name in names) or "  none"


def show_model(home: Path, path: Path, name: str) -> str:
    project = Project.from_path(path)
    agent = _find(home, project, name)
    model = load_choices(ProjectStore(home).location(project)).models.get(agent.model_key)
    current = plain(model) if model else SESSION_MODEL
    try:
        listed = f"Models:\n{_rows(_listed_models(home))}"
    except CcxError as exc:
        listed = str(exc)
    return f"In {project.slug}, {name} uses {current}.\n{listed}"


def set_model(home: Path, path: Path, name: str, model: str | None) -> str:
    """Give an agent its own model in this project, or with None that of the session again."""
    project = Project.from_path(path)
    _find(home, project, name)  # Before the question to the endpoint.
    if model is not None:
        model = _checked_model(home, model)
    assign(home, project, {}, {name: model})
    current = plain(model) if model else SESSION_MODEL
    return f"In {project.slug}, {name} uses {current}. {NEXT}"


def _checked_model(home: Path, model: str) -> str:
    """The name without OpenCode's provider. Fails without a list: ccx open would not use the model."""
    try:
        listed = _listed_models(home)
    except CcxError as exc:
        raise CcxError(f"{exc} ccx cannot check the model, so nothing was changed.") from None
    # A server may itself list a name that starts with "ccx/".
    name = model if model in listed else model.removeprefix("ccx/")
    if not _valid_model(name):
        raise CcxError(f"Invalid model {quote(model)}. Use a name from ccx agents model AGENT.")
    if name not in listed:
        raise CcxError(f"Unknown model {quote(model)}. Available:\n{_rows(listed)}")
    return name


def set_tests(home: Path, path: Path, patterns: Sequence[str]) -> str:
    project = Project.from_path(path)
    tests = tuple(dict.fromkeys(check_pattern(pattern) for pattern in patterns))
    detected = tuple(convention[0] for convention in detect_tests(project.path))
    with editing(home, project, "test files") as state:
        save_choices(state, replace(load_choices(state), tests=tests, conventions=detected))
    return f"Testers in {project.slug} may edit {' '.join(tests)}. {NEXT}"
