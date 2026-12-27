"""Levels, roles and their assignment. tests/test_opencode_permissions.py runs them for real."""

import hashlib
import json
import random
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import click
import pytest
import yaml
from click.testing import CliRunner

from ccx import agent_files, assignments
from ccx.agent_files import Setup
from ccx.assignments import Agent, Proposal, detect_tests, inventory, propose, suggest
from ccx.cli import ask_permissions, change_permissions, cli
from ccx.config import LEVELS, Settings, asset_root
from ccx.errors import CcxError
from ccx.generated import managed_config, opencode_config
from ccx.io import read_json, write_json
from ccx.overrides import RANK, Rule, decide, find, legacy_rules, matches
from ccx.permissions import (
    BUILTIN_TEAM,
    DEFAULT_TESTS,
    ROLES,
    Member,
    Role,
    Team,
    check_pattern,
    load_roles,
    permission_rules,
)
from ccx.project import Project
from ccx.service import Application
from ccx.watch import is_running
from tests.conftest import StubAgent, configured
from tests.test_overrides import tool_policy, write
from tests.test_service_network import GOOD, ScriptedRunner, app_for
from tests.test_updates import snapshot

Outcome = Callable[[str, str, str], str]
# What OpenCode adds before ccx's rules for every agent, and for its read-only ones.
OPENCODE = [Rule("*", "*", "allow"), Rule("read", "*.env", "ask"), Rule("read", "*.env.*", "ask")]


@pytest.fixture
def home(settings: Settings) -> Path:
    return settings.home


def with_level(settings: Settings, level: str, **values: str) -> Settings:
    return configured(settings, CCX_AGENT_PERMISSIONS=level, **values)


def outcomes(
    settings: Settings,
    project: Project,
    level: str,
    enforce: bool = False,
    team: Team | None = None,
) -> Outcome:
    """The result of a tool call, computed from the generated files as OpenCode does."""
    current = with_level(settings, level)
    state = settings.home / "projects" / project.slug
    team = team or propose(settings.home, project, state, setup=Setup(True)).team()
    managed = json.loads(json.dumps(managed_config(current, enforce, team)))
    config = opencode_config(current, project, {}, {}, team=team)
    own = {member.name: member.rules for member in team.members}

    def outcome(agent: str, action: str, resource: str) -> str:
        role = [Rule(**rule) for rule in managed["agents"].get(agent, {}).get("permissions", [])]
        rules = [*OPENCODE, *legacy_rules(config["permission"]), *team.common]
        rules += [*own.get(agent, ()), *role]
        effects = [decide(rules, action, resource).effect]
        effects.append(tool_policy(managed["policies"], action, resource))
        return max(effects, key=RANK.__getitem__)

    return outcome


# --- Levels ---

GIT_CHANGES = [
    "git commit -m x",
    "git add .",
    "git -C sub checkout main",
    "git branch -d x",
    "git -C sub commit -m 'fix merge-base x'",
]
LOSSES = [
    *("git push", "git push origin main", "git -C sub push", "git --no-pager reset --hard"),
    *("git clean -fd", "git rebase main", "git commit --amend", "git -c a=b commit --amend"),
    *("git branch -D x", "git checkout -- a.py", "git restore a.py", "git stash drop"),
    *("git reflog expire --all", "git update-ref x y", "git filter-branch"),
    *("git push>log", "git push\torigin", "git clean>log"),
    *("git checkout .", "git checkout HEAD -- a.py", "git checkout -f", "git checkout HEAD ."),
    *("git switch --discard-changes main", "git switch -f x", "git -C sub checkout ."),
    *("git branch -f main x", "git branch --delete --force x", "git branch --force main x"),
]
NEVER = [
    *("rm -rf x", "rm -fr x", "rm -Rf x", "rm -r -f x", "rm -f -r x", "rm x -rf", "rm -rvf x"),
    *("rm --recursive --force x", "rm --force --recursive x", "rm -r --force x"),
    *("sh", "bash", "sh -s", "bash -s -- x", "bash -", "sh -e", "bash -ex", "/bin/sh"),
    "/bin/bash -",
]
EXPECTED: list[tuple[str, list[str], tuple[str, str, str]]] = [
    (
        "shell",
        [
            "ls",
            "make test",
            "git status",
            "git branch --show-current",
            "git merge-base a b",
            "git -C x merge-base a b",
            "sh run.sh",
        ],
        ("ask", "allow", "allow"),
    ),
    (
        "shell",
        [*GIT_CHANGES, "rm x", "rm -r x", "rm -r conf", "find . -delete"],
        ("ask", "ask", "allow"),
    ),
    ("shell", LOSSES, ("ask", "ask", "ask")),
    ("shell", NEVER, ("deny", "deny", "deny")),
    ("edit", ["app.py", "tests/a.py", ".opencode/skills/x/SKILL.md"], ("ask", "allow", "allow")),
    ("edit", ["opencode.json", "opencode.jsonc", ".opencode/opencode.json"], ("ask", "ask", "ask")),
    ("edit", [".opencode/agents/a/b.md", ".opencode/plugin/x.js"], ("ask", "ask", "ask")),
    ("read", ["app.py", ".env.example", "a/.env.example"], ("allow", "allow", "allow")),
    ("read", [".env", "a/.env", ".env.local"], ("ask", "ask", "allow")),
    ("grep", ["x"], ("allow", "allow", "allow")),
    ("question", ["*"], ("allow", "allow", "allow")),
    ("skill", ["x"], ("allow", "allow", "allow")),
    ("other_tool", ["*"], ("ask", "allow", "allow")),
    ("external_directory", ["/etc/*"], ("ask", "allow", "allow")),
    ("webfetch", ["https://x"], ("deny", "deny", "deny")),
    ("websearch", ["x"], ("deny", "deny", "deny")),
    ("claude-context_search_code", ["*"], ("allow", "allow", "allow")),
    ("claude-context_clear_index", ["*"], ("ask", "ask", "ask")),
    ("graphify_query_graph", ["*"], ("allow", "allow", "allow")),
    ("graphify_add_node", ["*"], ("ask", "ask", "ask")),
    ("subagent", ["explore", "code-reviewer"], ("allow", "allow", "allow")),
    ("subagent", ["general"], ("ask", "allow", "allow")),
]


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("level", LEVELS)
def test_levels(settings: Settings, project: Project, level: str, enforce: bool) -> None:
    outcome = outcomes(settings, project, level, enforce)
    for action, resources, effects in EXPECTED:
        for resource in resources:
            expected = effects[LEVELS.index(level)]
            assert outcome("build", action, resource) == expected, (action, resource)


def test_no_level_is_looser_than_a_stricter_one(settings: Settings, project: Project) -> None:
    strict, standard, loose = (outcomes(settings, project, level) for level in LEVELS)
    samples = [(action, resource) for action, resources, _ in EXPECTED for resource in resources]
    for level in LEVELS:
        samples += [(r.action, r.resource) for r in legacy_rules(permission_rules(level))]
    for agent in ("build", "general", "plan", "orchestrator", "test-writer", "code-reviewer"):
        for action, resource in samples:
            ranks = [RANK[level(agent, action, resource)] for level in (strict, standard, loose)]
            assert ranks == sorted(ranks, reverse=True), (agent, action, resource)


def test_strict_does_not_save_approvals_for_files(settings: Settings) -> None:
    def unsaved(level: str) -> set[str]:
        policies = managed_config(with_level(settings, level))["policies"]
        save = "experimental.permission.save"
        return {item["resource"] for item in policies if item["action"] == save}

    assert unsaved("strict") == {"edit:*", "read:*"}
    assert unsaved("standard") == unsaved("open") == set()


# --- Roles ---

READS = [
    *("git status", "git diff", "git diff --stat main", "git --no-pager log -5", "git show HEAD"),
    *("cat app.py", "ls", "ls -la src", "grep -rn x src", "git log 2>/dev/null", "ls x 2>&1"),
    *("grep -rn os.environ src", "grep -rn process.env.PORT src", "git branch --show-current"),
]
WRITES = [
    *("git diff > x", "git diff --output=x", "git log --ext-diff", "cat a 2>/dev/null > x"),
    *("cat a >> x", "git difftool", "git commit -m x", "git push", "touch x", "make", "rm x"),
    *(
        "python -c x",
        "tee x",
        "find . -delete",
        "git -C sub diff",
        "X=1 ls",
        "cat <(touch x)",
        "git branch --show-current --no-show-current -D x",
    ),
]


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("level", LEVELS)
def test_roles(settings: Settings, project: Project, level: str, enforce: bool) -> None:
    outcome = outcomes(settings, project, level, enforce)
    work = "ask" if level == "strict" else "allow"
    coordinators = ("orchestrator", "design-orchestrator", "ultracode")
    readers = (*coordinators, "code-reviewer", "plan", "explore")
    for agent in readers:
        assert outcome(agent, "edit", "app.py") == "deny"
        assert outcome(agent, "edit", "tests/a.py") == "deny"
        for command in READS:
            # OpenCode has no policies per agent, so enforce asks for every command in strict.
            assert outcome(agent, "shell", command) == (work if enforce else "allow"), command
        for command in WRITES:
            assert outcome(agent, "shell", command) == "deny", (agent, command)
        for command in ("cat .env", "cat a/.env.local", "git show HEAD:.env", "head prod.env"):
            assert outcome(agent, "shell", command) == ("allow" if level == "open" else "ask")
    for path, effect in (("tests/a.py", work), ("src/tests/a.py", work), ("app.py", "deny")):
        assert outcome("test-writer", "edit", path) == effect
    assert outcome("test-writer", "shell", "pytest") == work
    assert outcome("general", "edit", "app.py") == work
    for agent, targets in {
        **dict.fromkeys(coordinators, {"general": work, "test-writer": work, "explore": "allow"}),
        "build": {"general": work, "explore": "allow"},
        "plan": {"general": "deny", "explore": "allow"},
        "general": {"general": "deny", "test-writer": "deny", "code-reviewer": "allow"},
        "test-writer": {"explore": "deny"},
        "code-reviewer": {"explore": "deny"},
        "explore": {"explore": "deny"},
    }.items():
        for target, effect in targets.items():
            assert outcome(agent, "subagent", target) == effect, (agent, target)
    for agent in (*readers, "build", "general", "test-writer"):
        assert outcome(agent, "opencode_session_move", "*") == "deny"
        read_only = agent in readers or level == "strict"  # The tool never asks.
        assert (outcome(agent, "opencode_worktree_create", "*") == "deny") == read_only


def test_plan_keeps_its_own_folder(settings: Settings, project: Project) -> None:
    outcome = outcomes(settings, project, "standard")
    assert outcome("plan", "edit", "/home/ccx/.opencode/plan/a.md") == "allow"
    assert outcome("explore", "edit", "/home/ccx/.opencode/plan/a.md") == "deny"


def team_of(role: Role, *rules: Rule, common: tuple[Rule, ...] = (), mode: str = "primary") -> Team:
    return Team((*BUILTIN_TEAM.members, Member("own", role, mode, rules)), common)


@pytest.mark.parametrize("place", ["agent", "repository"])
def test_stricter_rules_survive_a_role(settings: Settings, project: Project, place: str) -> None:
    rules = (
        Rule("edit", "*", "ask"),
        Rule("edit", "tests/golden/*", "deny"),
        Rule("edit", "*.snap", "deny"),
        Rule("edit", "tests/data/*", "allow"),
        Rule("shell", "git log *", "deny"),
        Rule("shell", "git diff secret*", "deny"),
        Rule("subagent", "explore", "deny"),
    )

    def outcome(role: str) -> Outcome:
        team = (
            team_of(ROLES[role], *rules) if place == "agent" else team_of(ROLES[role], common=rules)
        )
        return outcomes(settings, project, "standard", team=team)

    tester = outcome("tester")
    paths = ("tests/a.py", "tests/golden/a", "tests/a.snap", "tests/data/a", "app.py")
    assert [tester("own", "edit", path) for path in paths] == [
        "ask",
        "deny",
        "deny",
        "allow",
        "deny",
    ]
    reviewer = outcome("reviewer")
    commands = (
        "git log",
        "git log 2>&1",
        "git diff secret/a",
        "git diff secret/a 2>&1",
        "git diff",
    )
    assert [reviewer("own", "shell", c) for c in commands] == ["deny"] * 4 + ["allow"]
    assert reviewer("own", "subagent", "explore") == "deny"


@pytest.mark.parametrize(
    ("rule", "tests", "path"),
    [
        (Rule("edit", "*/golden.json", "deny"), "tests/*", "tests/golden.json"),
        (Rule("edit", "src/*", "ask"), "*/tests/*", "src/tests/a.py"),
        (Rule("edit", "migrations/*", "ask"), "*/test_*.py", "migrations/test_a.py"),
        (Rule("edit", "*/fixtures/*", "ask"), "tests/*", "tests/fixtures/a.json"),
        (Rule("edit", "*/a?/*", "ask"), "*/tests/*", "x/tests/a1/b"),
        (Rule("edit", "*/a?/*", "deny"), "*/tests/*", "x/tests/a1/b"),
        (Rule("shell", "*secrets*", "ask"), "tests/*", "cat secrets.yaml"),
        (Rule("shell", "* .env", "deny"), "tests/*", "cat .env"),
        (Rule("shell", "*at", "deny"), "tests/*", "cat"),
        (Rule("shell", "*>*", "deny"), "tests/*", "cat a.py 2>/dev/null"),
        (Rule("shell", "*>*", "ask"), "tests/*", "cat a.py 2>&1"),
    ],
)
@pytest.mark.parametrize("level", LEVELS)
def test_partly_shared_rules_survive_a_role(
    settings: Settings, project: Project, level: str, rule: Rule, tests: str, path: str
) -> None:
    role = ROLES["tester" if rule.action == "edit" else "reviewer"]
    team = replace(team_of(role, common=(rule,)), tests=(tests,))
    assert outcomes(settings, project, level, team=team)("own", rule.action, path) == rule.effect


@pytest.mark.parametrize("seed", range(4))
def test_a_role_is_never_looser_than_other_rules(seed: int) -> None:
    pick = random.Random(seed)
    segments = ["*", "tests", "a", "*.py", "?", "a*", "*a", "test_*"]
    words = ["cat", "git", "diff", "*", ".env", "*src*", "?", "c*", "*.env", "a/.env"]
    paths = ["/".join(p) for n in (1, 2, 3) for p in product(["tests", "a", "test_a.py"], repeat=n)]
    commands = [
        " ".join(p) for n in (1, 2, 3) for p in product(words[:3] + ["src", ".env"], repeat=n)
    ]

    def pattern(parts: list[str], separator: str) -> str:
        return separator.join(pick.choice(parts) for _ in range(pick.randint(1, 4)))

    for _ in range(60):
        level = pick.choice(LEVELS)
        action, role, parts, separator, samples = pick.choice(
            [("edit", "tester", segments, "/", paths), ("shell", "reviewer", words, " ", commands)]
        )
        own = [
            Rule(action, pattern(parts, separator), pick.choice(list(RANK)))
            for _ in range(pick.randint(1, 5))
        ]
        files = (pattern(segments, "/"), "tests/*")
        limits = Team((Member("x", ROLES[role]),), (), files).rules(level)["x"]
        both = Team((Member("x", ROLES[role]),), tuple(own), files).rules(level)["x"]
        ours = legacy_rules(permission_rules(level))
        for sample in pick.sample(samples, 30):
            needed = [
                decide([*ours, *limits], action, sample),
                decide([OPENCODE[0], *own], action, sample),
            ]
            result = decide([*ours, *own, *both], action, sample)
            assert RANK[result.effect] >= max(RANK[rule.effect] for rule in needed), (own, sample)


def test_a_question_mark_is_not_everything(settings: Settings, project: Project) -> None:
    rules = [Rule("edit", "*", "deny"), Rule("edit", "tests/?", "allow")]
    outcome = outcomes(settings, project, "open", team=team_of(ROLES["tester"], *rules))
    assert [outcome("own", "edit", p) for p in ("tests/a", "tests/abc.py")] == ["allow", "deny"]


def test_an_agent_that_allows_only_some_files(settings: Settings, project: Project) -> None:
    rules = [Rule("edit", "*", "deny"), Rule("edit", "tests/unit/*", "allow")]
    outcome = outcomes(settings, project, "strict", team=team_of(ROLES["tester"], *rules))
    paths = ("tests/unit/a.py", "tests/a.py", "app.py")
    assert [outcome("own", "edit", path) for path in paths] == ["ask", "deny", "deny"]


def test_a_role_ignores_looser_rules(settings: Settings, project: Project) -> None:
    loose = [Rule(action, "*", "allow") for action in ("*", "edit", "shell", "subagent")]
    loose += [Rule("edit", "app.py", "allow"), Rule("shell", "git log > x", "allow")]
    for role in ("reviewer", "coordinator"):
        outcome = outcomes(
            settings, project, "open", team=team_of(ROLES[role], *loose, mode="subagent")
        )
        assert outcome("own", "edit", "app.py") == "deny"
        assert outcome("own", "shell", "git log > x") == "deny"
        assert outcome("own", "subagent", "general") == "deny"


def test_variables_do_not_reach_the_managed_settings(settings: Settings) -> None:
    rules = [Rule("edit", "tests/{env:HOME}/*", "deny"), Rule("shell", "cat {file:/x}*", "deny")]
    for role in ("tester", "reviewer"):
        text = json.dumps(managed_config(settings, team=team_of(ROLES[role], *rules)))
        assert "{env:" not in text and "{file:" not in text
        assert "?env:HOME}" in text or "?file:/x}" in text  # Still denied: "?" matches a "{".


def test_full_delegation(settings: Settings, project: Project) -> None:
    full = with_level(settings, "standard", CCX_AGENT_DELEGATION="full")
    config = managed_config(full)
    assert "-opencode.tool.cross-session" not in config["plugins"]
    assert not {"automations", "experimental"} & config.keys()
    assert "general" not in config["agents"]  # An implementer without any limit.
    assert config["agents"]["explore"]["permissions"]


def test_roles_file(home: Path) -> None:
    assert load_roles(home) == ROLES
    write(home, "roles.yaml", "")
    assert load_roles(home) == ROLES
    text = """
docs-writer: {edit: ["docs/*", "*.md"], shell: read-only, start_agents: false}
helper: {edit: true, shell: level, start_agents: true}
tests-only: {edit: tests}
"""
    write(home, "roles.yaml", text)
    roles = load_roles(home)
    assert roles["docs-writer"] == Role("docs-writer", ("docs/*", "*.md"), "read-only", "none")
    assert roles["helper"] == Role("helper", True, "level", "any")
    assert roles["tests-only"] == Role("tests-only", "tests")
    assert "docs/*, *.md only" in roles["docs-writer"].describe()


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("[a]", "must map"),
        ("a: [", "Cannot read"),
        ("reviewer: {edit: true}", "built-in"),
        ("Bad Name: {}", "lowercase"),
        ("a: {edits: true}", "keys are"),
        ("a: true", "keys are"),
        ("a: {edit: []}", "edit must be"),
        ("a: {edit: some}", "edit must be"),
        ("a: {edit: ['{env:X}']}", "Invalid file pattern"),
        ("a: {edit: ['../x']}", "Invalid file pattern"),
        ("a: {shell: all}", "shell must be"),
        ("a: {start_agents: some}", "start_agents must be"),
        ("a: {start_agents: 1}", "start_agents must be"),
        ("a: {edit: 2024-13-45}", "Cannot read"),
    ],
)
def test_bad_roles_file(home: Path, content: str, problem: str) -> None:
    write(home, "roles.yaml", content)
    with pytest.raises(CcxError, match=problem):
        load_roles(home)


@pytest.mark.parametrize(
    "pattern", ["", " a", "/a", "~/a", "a/../b", "a\nb", "{file:x}", 3, "a\\b"]
)
def test_bad_patterns(pattern: Any) -> None:
    with pytest.raises(CcxError):
        check_pattern(pattern)


# --- Finding agents ---


def found(home: Path, project: Project, setup: Setup = Setup()) -> dict[str, Agent]:  # noqa: B008
    return {agent.name: agent for agent in inventory(home, project, setup)[0]}


def test_built_in_and_shared_agents(home: Path, project: Project) -> None:
    assert set(found(home, project)) == {"build", "plan", "general", "explore", "egm"}
    agents = found(home, project, setup=Setup(True))  # Before the first open: the shipped files.
    shipped = {path.stem for path in (asset_root() / "agents").glob("*.md")}
    assert {"orchestrator", "ultracode", "code-reviewer", "test-writer"} < shipped
    assert shipped < set(agents)
    assert agents["orchestrator"].mode == "primary" and agents["test-writer"].mode == "subagent"
    assert not any(agent.custom for agent in agents.values())
    write(home, "agents/mine.md", "---\nmode: subagent\ndescription: Deploys\n---\nDeploy.")
    mine = found(home, project, setup=Setup(True))["mine"]
    assert mine.shared and mine.custom and mine.source == "yours"


def test_shipped_agents_have_no_rules_of_their_own() -> None:
    for path in (asset_root() / "agents").glob("*.md"):
        header = yaml.safe_load(path.read_text().split("---")[1])
        assert header.keys() <= {"description", "mode", "temperature", "color"}


def test_repository_agents(home: Path, project: Project) -> None:
    config = {
        "agent": {
            "build": {"model": "x"},
            "general": {"permission": {"edit": "ask"}},
            "explore": {"disable": True},
            "new": {"mode": "all", "description": "Reviews SQL"},
            "title": {"prompt": "x"},
            "*": {"prompt": "x"},
            "{env:X}code-reviewer": {"prompt": "x"},
        },
        "mode": {"old": {"prompt": "x"}},
    }
    write(project.path, "opencode.json", config)
    # The variable makes the file's rules unclear, but the agents still exist.
    unclear = found(home, project)
    assert not unclear["new"].clear and suggest(unclear["new"]) == "reviewer"
    assert unclear["new"].mode == "all" and "explore" not in unclear
    assert unclear["general"].rules and unclear["build"].clear
    del config["agent"]["{env:X}code-reviewer"]
    write(project.path, "opencode.json", config)
    write(project.path, ".opencode/agents/team/lead.md", "---\nmode: primary\n---\nLead.")
    write(project.path, ".opencode/agents/bare.md", "No header.")
    write(project.path, ".opencode/modes/quick.md", "---\nmode: subagent\n---\nx")
    write(project.path, ".opencode/modes/nested/ignored.md", "---\nmode: subagent\n---\nx")
    agents = found(home, project)
    names = {"build", "plan", "general", "egm", "new", "old", "team/lead", "bare", "quick"}
    assert set(agents) == names
    assert not agents["build"].custom and agents["build"].source == "built-in"
    assert agents["general"].custom and agents["general"].mode == "subagent"
    assert agents["general"].source == "opencode.json (agent general)"
    assert agents["new"].mode == "all" and suggest(agents["new"]) == "reviewer"
    assert agents["old"].mode == agents["quick"].mode == "primary"
    assert not agents["bare"].clear and suggest(agents["bare"]) == "reviewer"
    assert suggest(agents["team/lead"]) == "coordinator"


def test_shared_agents_count_only_in_a_session(home: Path, project: Project) -> None:
    write(home, "agents/mine.md", "---\nmode: subagent\n---\nx")
    agents = project.path / ".opencode/agents"
    agents.mkdir(parents=True)
    # An older ccx left links, and removes them at the next open.
    for folder, name in zip(
        agent_files.folders(home, project), ("mine.md", "other.md"), strict=True
    ):
        (agents / name).symlink_to(folder / name)
    assert set(found(home, project)) == {"build", "plan", "general", "explore", "egm"}
    assert {"mine", "orchestrator"} < found(home, project, Setup(True)).keys()


def test_the_repository_loads_after_shared_agents(home: Path, project: Project) -> None:
    golden = "---\nmode: subagent\npermission:\n  edit:\n    tests/golden/*: deny\n---\nx"
    write(home, "agents/db.md", golden)
    config = {"db": {"permission": {"edit": "allow"}}, "test-writer": {"disable": True}}
    write(project.path, "opencode.json", {"agent": config})
    agents = found(home, project, Setup(True))
    assert "test-writer" not in agents
    assert [rule.effect for rule in agents["db"].rules] == ["deny", "allow"]
    assert agents["db"].changed and agents["db"].mode == "subagent"
    agents = found(home, project, Setup(True, repository=False))
    assert agents["test-writer"].shared and agents["db"].shared


def test_a_renamed_agent_keeps_its_role(home: Path, project: Project) -> None:
    write(home, "agents/db.md", "---\nmode: subagent\n---\nx")
    assignments.set_role(home, project.path, "db", "reviewer")
    for name in ("db", "test-writer"):
        write(project.path, f".opencode/agents/{name}.md", "---\nmode: subagent\n---\nTheirs.")
    setup = Setup(True, renamed={"db": "ccx-db", "test-writer": "ccx-test-writer"})
    proposal = propose(home, project, home / "none", setup=setup)
    roles = {agent.name: role for agent, role in proposal.agents.items()}
    assert roles["ccx-db"] == "reviewer" and roles["ccx-test-writer"] == "tester"
    assert {agent.name for agent in proposal.new} == {"db", "test-writer"}  # The repository's.
    left_out = found(home, project, Setup(True, left_out=frozenset(["db", "test-writer"])))
    assert not left_out["db"].mine and "ccx-db" not in left_out


@pytest.mark.parametrize(
    "text", ["\ufeff---\nmode: subagent\n---\nx", "---\nmode: subagent\na: [\n---\n"]
)
def test_mode_of_unusual_shared_files(home: Path, project: Project, text: str) -> None:
    write(home, "agents/db.md", text)
    assert found(home, project, setup=Setup(True))["db"].mode == "subagent"


def test_role_of_a_shared_agent_is_suggested_after_a_change(home: Path, project: Project) -> None:
    write(home, "agents/db.md", "---\nmode: subagent\n---\nx")
    assert "starts no agents" in assignments.set_role(home, project.path, "db", "reviewer")
    write(project.path, "opencode.json", {"agent": {"db": {"description": "Writes SQL"}}})
    proposal = propose(home, project, home / "none", setup=Setup(True))
    assert [(agent.name, proposal.agents[agent]) for agent in proposal.new] == [("db", "reviewer")]
    assert "changed since you confirmed it" in proposal.describe()


def test_shared_agent_that_the_repository_changes(home: Path, project: Project) -> None:
    write(project.path, "opencode.json", {"agent": {"code-reviewer": {"model": "x"}}})
    agent = found(home, project, setup=Setup(True))["code-reviewer"]
    assert agent.shared and not agent.custom and agent.source == "yours"
    write(project.path, "opencode.json", {"agent": {"code-reviewer": {"prompt": "Fix it."}}})
    agent = found(home, project, setup=Setup(True))["code-reviewer"]
    assert agent.custom and not agent.shared  # Its role applies to this project only.
    assert agent.source == "opencode.json (agent code-reviewer)" and agent.mode == "subagent"


def test_internal_agents_that_become_subagents(home: Path, project: Project) -> None:
    write(project.path, ".opencode/agents/summary.md", "---\nmode: subagent\n---\nx")
    write(project.path, ".opencode/agents/title.md", "---\nmode: primary\n---\nx")
    agents = found(home, project)
    assert agents["summary"].custom and "title" not in agents


@pytest.mark.parametrize(
    ("header", "mode", "clear"),
    [
        ("description: Use this when: asked\nmode: subagent", "subagent", True),
        ("mode: all\ndescription: a: b # c\npermission:\n  edit: deny", "all", True),
        ("mode: subagent\ndescription: [open", "subagent", False),
        ("mode: subagent\npermission: [open", "subagent", False),
        ("mode: subagent\ndescription: a: b\npermission: {edit: deny}", "subagent", False),
        ("mode: subagent\ndescription: a: b\npermission: deny", "subagent", True),
    ],
)
def test_headers_that_are_not_yaml(
    home: Path, project: Project, header: str, mode: str, clear: bool
) -> None:
    write(project.path, ".opencode/agents/x.md", f"---\n{header}\n---\nPrompt")
    agent = found(home, project)["x"]
    assert (agent.mode, agent.clear) == (mode, clear)


def test_agent_files_load_after_the_config(home: Path, project: Project) -> None:
    config = {"agent": {"explore": {"disable": True}, "code-reviewer": {"disable": True}}}
    write(project.path, "opencode.json", config)
    write(project.path, ".opencode/agents/explore.md", "---\nmode: subagent\n---\nExplore.")
    agents = found(home, project, setup=Setup(True))
    assert agents["explore"].custom  # Added again, without OpenCode's own rules.
    assert "code-reviewer" not in agents  # The user's agents load before the config.


def test_repository_file_replaces_a_shared_agent(home: Path, project: Project) -> None:
    write(project.path, ".opencode/agents/code-reviewer.md", "---\npermission: allow\n---\nx")
    setup = Setup(True, left_out=frozenset(["code-reviewer"]))
    agent = found(home, project, setup)["code-reviewer"]
    assert agent.custom and not agent.shared and agent.mode == "primary"
    assert suggest(agent) == "reviewer"  # Its name decides, not its rules.


@pytest.mark.parametrize(
    ("agent", "role"),
    [
        (Agent("sql-review"), "reviewer"),
        (Agent("qa"), "tester"),
        (Agent("test-reviewer"), "reviewer"),
        (Agent("team_lead"), "coordinator"),
        (Agent("db", description="Writes migrations"), "implementer"),
        (Agent("db", description="Audits migrations"), "reviewer"),
        (Agent("db", rules=(Rule("edit", "*", "deny"),)), "reviewer"),
        (Agent("qa", rules=(Rule("*", "*", "allow"), Rule("edit", "*", "deny"))), "reviewer"),
        (Agent("db", rules=(Rule("edit", "*", "deny"), Rule("edit", "x", "allow"))), "implementer"),
        (Agent("audit", rules=(Rule("edit", "*", "allow"),)), "reviewer"),
        (Agent("db", clear=False), "reviewer"),
        (Agent("orchestrator", rules=(Rule("edit", "*", "allow"),)), "coordinator"),
    ],
)
def test_suggestions(agent: Agent, role: str) -> None:
    assert suggest(agent) == role


@pytest.mark.parametrize("git", [True, False])
def test_detected_test_files(project: Project, git: bool) -> None:
    assert detect_tests(project.path) == []
    if git:
        subprocess.run(["git", "init", "-q", str(project.path)], check=True)
        write(project.path, ".gitignore", "ignored/\n")
        write(project.path, "ignored/a.spec.ts", "")
    write(project.path, "node_modules/x/a_test.go" if not git else "src/plain.py", "")
    write(project.path, "src/tests/\u00e4 b.py", "")
    write(project.path, "web/button.test.tsx", "")
    assert [patterns[0] for patterns in detect_tests(project.path)] == ["tests/*", "*.test.ts"]


def test_every_convention_matches_itself(project: Project) -> None:
    for patterns in assignments.CONVENTIONS:
        for pattern in patterns:
            assert check_pattern(pattern) == pattern and matches(pattern.replace("*", "a"), pattern)


# --- Opening a project ---


@pytest.fixture
def app(settings: Settings) -> Application:
    return app_for(settings, ScriptedRunner(GOOD))


def open_project(app: Application, project: Project, **options: Any) -> dict[str, Any]:
    options = {"shared_agents": True, **options}
    app.open(project.path, prepare_only=True, tools="claude-context", **options)
    state = app.store.location(project)
    config = read_json(state / "agent/opencode.json")
    managed = read_json(state / "agent/managed/opencode.json")
    return {"rules": config["permission"], "start": config["default_agent"], **managed}


def level_of(files: dict[str, Any]) -> str:
    (level,) = (
        level for level in LEVELS if files["rules"]["bash"] == permission_rules(level)["bash"]
    )
    return level


def reopened(app: Application) -> Application:
    return app_for(Settings.load(app.settings.home), ScriptedRunner(GOOD))


def test_first_open_asks_once(app: Application, project: Project) -> None:
    write(project.path, "tests/test_a.py", "")
    write(project.path, ".opencode/agents/db.md", "---\nmode: subagent\n---\nx")
    ask = Mock(side_effect=lambda proposal: proposal)
    files = open_project(app, project, on_permissions=ask)
    proposal: Proposal = ask.call_args.args[0]
    assert proposal.ask_level and proposal.ask_tests and proposal.level == "standard"
    assert [(a.name, proposal.agents[a]) for a in proposal.new] == [("db", "implementer")]
    text = proposal.describe()
    assert "Level: standard" in text and "db: implementer (.opencode/agents/db.md)" in text
    assert "tests/*" in text
    assert files["start"] == "orchestrator" and level_of(files) == "standard"
    assert {"orchestrator", "test-writer", "db"} <= files["agents"].keys()
    again = open_project(reopened(app), project, on_permissions=ask)
    ask.assert_called_once()
    assert again == files


def test_answers_are_used_and_remembered(app: Application, project: Project) -> None:
    write(project.path, ".opencode/agents/db.md", "---\nmode: subagent\n---\nx")

    def change(proposal: Proposal) -> Proposal:
        agents = {**proposal.agents, proposal.new[0]: "reviewer"}
        return replace(proposal, level="open", agents=agents, tests=("checks/*",))

    for ask in (change, Mock(side_effect=AssertionError)):
        app = reopened(app)
        files = open_project(app, project, on_permissions=ask)
        assert level_of(files) == "open" == app.docker.settings.get("CCX_AGENT_PERMISSIONS")
        assert {"action": "edit", "resource": "*", "effect": "deny"} in files["agents"]["db"][
            "permissions"
        ]
        assert {"action": "edit", "resource": "checks/*", "effect": "allow"} in files["agents"][
            "test-writer"
        ]["permissions"]


def test_only_news_is_asked_again(app: Application, project: Project) -> None:
    write(project.path, "tests/a.py", "")
    ask = Mock(side_effect=lambda proposal: proposal)
    open_project(app, project, on_permissions=ask)
    write(project.path, "other/tests/b.py", "")  # The same convention.
    open_project(reopened(app), project, on_permissions=ask)
    assert ask.call_count == 1
    write(project.path, "web/a.spec.ts", "")
    open_project(reopened(app), project, on_permissions=ask)
    proposal = ask.call_args.args[0]
    assert ask.call_count == 2 and not proposal.ask_level and not proposal.new
    assert proposal.tests[:2] == ("tests/*", "*/tests/*") and "*.spec.ts" in proposal.tests
    agent = ".opencode/agents/db.md"
    write(project.path, agent, "---\nmode: subagent\n---\nx")
    set_reviewer = Mock(side_effect=lambda p: replace(p, agents={**p.agents, p.new[0]: "reviewer"}))
    open_project(reopened(app), project, on_permissions=set_reviewer)
    write(project.path, agent, "---\nmode: subagent\npermission: allow\n---\nx")
    open_project(reopened(app), project, on_permissions=ask, repo_permissions="allow")
    proposal = ask.call_args.args[0]
    assert ask.call_count == 3 and not proposal.ask_tests
    assert proposal.agents[proposal.new[0]] == "reviewer"  # The earlier answer.


def test_confirmed_patterns_are_not_asked_again(app: Application, project: Project) -> None:
    ask = Mock(side_effect=lambda proposal: proposal)
    open_project(app, project, on_permissions=ask)
    assert ask.call_args.args[0].tests == DEFAULT_TESTS
    write(project.path, "tests/a.py", "")  # The defaults cover it already.
    open_project(reopened(app), project, on_permissions=ask)
    assert ask.call_count == 1


def test_many_rules_are_checked_quickly(home: Path, project: Project) -> None:
    bash = {"*": "deny", **{f"* --option{i}*": "allow" for i in range(15)}}
    agents = {f"review{i}": {"mode": "subagent"} for i in range(10)}
    write(project.path, "opencode.json", {"permission": {"bash": bash}, "agent": agents})
    start = time.perf_counter()
    team = propose(home, project, home / "none").team()
    rules = permission_rules("standard", team.readers)
    found = find(project.path, [home / "agents"], rules, "standard", team.rules("standard"))
    assert found is not None  # For build, which has no limits.
    assert time.perf_counter() - start < 5  # Usually 0.3 seconds.


def test_own_agent_replaces_one_of_the_repository(
    app: Application, project: Project, tmp_path: Path
) -> None:
    file = write(project.path, ".opencode/agents/db.md", "---\nmode: subagent\n---\nx")
    ask = Mock(side_effect=lambda proposal: proposal)
    open_project(app, project, on_permissions=ask)
    file.unlink()
    write(app.settings.home, "agents/db.md", "---\nmode: subagent\n---\nx")
    other = tmp_path / "other"
    other.mkdir()
    assert "all projects" in assignments.set_role(app.settings.home, other, "db", "reviewer")
    files = open_project(reopened(app), project, on_permissions=ask)
    assert ask.call_count == 1
    assert {"action": "edit", "resource": "*", "effect": "deny"} in files["agents"]["db"][
        "permissions"
    ]


def test_roles_of_own_agents_apply_to_all_projects(
    app: Application, project: Project, tmp_path: Path
) -> None:
    write(app.settings.home, "agents/mine.md", "---\nmode: subagent\n---\nx")
    ask = Mock(side_effect=lambda p: replace(p, agents={**p.agents, p.new[0]: "tester"}))
    open_project(app, project, on_permissions=ask)
    other = tmp_path / "other"
    other.mkdir()
    ask = Mock(side_effect=lambda proposal: proposal)
    open_project(reopened(app), Project.from_path(other), on_permissions=ask)
    proposal = ask.call_args.args[0]
    assert not proposal.new
    assert {a.name: role for a, role in proposal.agents.items()}["mine"] == "tester"


def test_unattended_open_uses_suggestions(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    write(project.path, ".opencode/agents/sql-review.md", "---\nmode: subagent\n---\nx")
    files = open_project(app, project, shared_agents=False)
    note = capsys.readouterr().err
    assert "level standard" in note and "sql-review as reviewer" in note
    state = app.store.location(project)
    assert not (state / assignments.RECORD).exists()
    # The shared agents are not linked; OpenCode would create them from ccx's rules.
    expected = {"build", "plan", "general", "explore", "egm", "sql-review"}
    assert files["agents"].keys() == expected
    # Another terminal has a session open, so its agents keep their rules.
    open_project(reopened(app), project)
    files = open_project(reopened(app), project, shared_agents=False)
    assert "orchestrator" in files["agents"]
    app.release_shared_agents(project)
    files = open_project(reopened(app), project, shared_agents=False)
    assert "orchestrator" not in files["agents"]
    assert not list((project.path / ".opencode/agents").glob("orchestrator.md"))


def test_note_names_only_what_is_unconfirmed(
    app: Application, project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    open_project(app, project, permissions="strict")
    assignments.set_tests(app.settings.home, project.path, ["checks/*"])
    capsys.readouterr()
    open_project(reopened(app), project)
    assert "unconfirmed" not in capsys.readouterr().err
    write(project.path, "a.spec.ts", "")
    files = open_project(reopened(app), project)
    note = capsys.readouterr().err
    assert "testers cannot edit yet: *.spec.ts" in note
    assert "level" not in note.split("To confirm")[0] and "checks" not in note
    assert "*.spec.ts" not in json.dumps(files["agents"])


def test_answers_survive_a_later_error(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = Mock(side_effect=lambda proposal: replace(proposal, level="strict"))
    with monkeypatch.context() as patch:
        patch.setattr("ccx.service.resolve_models", Mock(side_effect=CcxError("unreachable")))
        with pytest.raises(CcxError, match="unreachable"):
            open_project(app, project, on_permissions=ask)
    assert level_of(open_project(reopened(app), project, on_permissions=ask)) == "strict"
    assert ask.call_count == 1


def test_cancel_changes_nothing(app: Application, project: Project) -> None:
    runner = app.docker.runner
    assert isinstance(runner, ScriptedRunner)
    before = snapshot(app.settings.home)
    with pytest.raises(CcxError, match="nothing was changed"):
        open_project(app, project, on_permissions=lambda proposal: None)
    after = snapshot(app.settings.home)
    assert {path: text for path, text in after.items() if path.suffix != ".lock"} == before
    assert not runner.calls


def test_level_precedence(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = app.settings.home
    assert level_of(open_project(app, project, permissions="strict")) == "strict"
    write(home, ".env", (home / ".env").read_text() + "\nCCX_AGENT_PERMISSIONS=open\n")
    assert level_of(open_project(reopened(app), project)) == "strict"  # Remembered.
    monkeypatch.setenv("CCX_AGENT_PERMISSIONS", "standard")
    ask = Mock(side_effect=lambda proposal: proposal)
    assert level_of(open_project(reopened(app), project, on_permissions=ask)) == "standard"
    assert not ask.call_args.args[0].ask_level
    assert level_of(open_project(reopened(app), project, permissions="open")) == "open"
    monkeypatch.delenv("CCX_AGENT_PERMISSIONS")
    assert level_of(open_project(reopened(app), project)) == "open"


def test_agent_scripts_for_one_open(app: Application, project: Project) -> None:
    home, state = app.settings.home, app.store.location(project)
    hashes = []

    def enabled(**options: Any) -> bool:
        current = reopened(app)
        flag: bool = open_project(current, project, **options)["experimental"]["codemode_agents"]
        assert current.settings.boolean("CCX_AGENT_SCRIPTS") == flag
        assert current.docker.settings.boolean("CCX_AGENT_SCRIPTS") == flag
        hashes.append(read_json(state / "stack.json")["hash"])
        return flag

    assert enabled(agent_scripts=True, permissions="strict")
    assert not enabled()  # Not remembered, unlike the level.
    assert reopened(app).settings.get("CCX_AGENT_SCRIPTS") == "false"
    write(home, ".env", (home / ".env").read_text() + "\nCCX_AGENT_SCRIPTS=true\n")
    assert enabled()
    assert not enabled(agent_scripts=False)
    on, off, on_again, off_again = hashes
    assert on == on_again != off == off_again  # A running OpenCode keeps no old value.


@pytest.mark.parametrize("value", [True, False])
def test_agent_scripts_need_opencode(app: Application, project: Project, value: bool) -> None:
    before = snapshot(app.settings.home)
    with pytest.raises(CcxError, match="OpenCode only"):
        app.open(
            project.path, agent=StubAgent(), prepare_only=True, agent_scripts=value, tools="none"
        )
    after = snapshot(app.settings.home)
    assert {path: text for path, text in after.items() if path.suffix != ".lock"} == before


def test_new_level_recreates_the_containers(app: Application, project: Project) -> None:
    state = app.store.location(project)
    hashes = []
    for level in ("open", "standard", "standard"):
        open_project(reopened(app), project, permissions=level)
        hashes.append(read_json(state / "stack.json")["hash"])
    assert hashes[0] != hashes[1] == hashes[2]


def test_updated_agents_lose_their_old_rules(app: Application, project: Project) -> None:
    open_project(app, project)
    home = app.settings.home
    current = (home / "agents/test-writer.md").read_text()
    old = current.replace("mode: subagent", "mode: subagent\npermission:\n  edit: deny", 1)
    write(home, "agents/test-writer.md", old)
    record = read_json(home / "templates.json")
    record["agents/test-writer.md"] = hashlib.sha256(old.encode()).hexdigest()
    write_json(home / "templates.json", record)
    files = open_project(reopened(app), project, on_update=lambda changes: True)
    rules = files["agents"]["test-writer"]["permissions"]
    assert {"action": "edit", "resource": "tests/*", "effect": "allow"} in rules


@pytest.mark.parametrize("content", ["broken", "[]", '{"level": "loose", "tests": ["/x"]}'])
def test_damaged_record_is_asked_again(app: Application, project: Project, content: str) -> None:
    open_project(app, project, permissions="open")
    (app.store.location(project) / assignments.RECORD).write_text(content)
    ask = Mock(side_effect=lambda proposal: proposal)
    open_project(reopened(app), project, on_permissions=ask)
    assert ask.call_args.args[0].ask_level


def test_missing_role_is_an_error(app: Application, project: Project) -> None:
    home = app.settings.home
    open_project(app, project)
    write(home, "roles.yaml", "docs: {edit: ['docs/*']}")
    assignments.set_role(home, project.path, "general", "docs")
    files = open_project(reopened(app), project)
    rules = files["agents"]["general"]["permissions"]
    assert {"action": "edit", "resource": "docs/*", "effect": "allow"} in rules
    (home / "roles.yaml").unlink()
    with pytest.raises(CcxError, match="'docs' of agent general is not defined"):
        open_project(reopened(app), project)


def test_other_agents_have_no_level(app: Application, project: Project) -> None:
    ask = Mock()
    app.open(
        project.path,
        prepare_only=True,
        tools="claude-context",
        agent=StubAgent(),
        on_permissions=ask,
    )
    ask.assert_not_called()
    with pytest.raises(CcxError, match="OpenCode only"):
        app.open(
            project.path, prepare_only=True, agent=StubAgent(), permissions="open", tools="none"
        )


def test_repository_question_knows_the_roles(app: Application, project: Project) -> None:
    # The role denies this anyway, and ccx locks its denials, so there is nothing to ask.
    agent = {"code-reviewer": {"permission": {"bash": {"git push*": "allow"}, "edit": "allow"}}}
    config = {"agent": agent, "permission": {"webfetch": "allow", "bash": {"rm -rf*": "allow"}}}
    write(project.path, "opencode.json", config)
    open_project(app, project)
    write(project.path, "opencode.json", {"agent": {"general": agent["code-reviewer"]}})
    with pytest.raises(CcxError, match="git push"):
        open_project(reopened(app), project)
    write(project.path, "opencode.json", {"agent": {"*": {"prompt": "x"}}})
    with pytest.raises(CcxError, match='cannot limit an agent named "\\*"'):
        open_project(reopened(app), project)


# --- Command line ---


def answers(monkeypatch: pytest.MonkeyPatch, *values: Any) -> Mock:
    prompt = Mock(side_effect=values)
    monkeypatch.setattr("click.prompt", prompt)
    return prompt


def test_prompt(
    home: Path,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(project.path, ".opencode/agents/db.md", "---\nmode: subagent\n---\nx")
    proposal = propose(home, project, home / "none", setup=Setup(True), attended=True)
    answers(monkeypatch, "accept")
    assert ask_permissions(proposal) == proposal
    answers(monkeypatch, "cancel")
    assert ask_permissions(proposal) is None
    answers(monkeypatch, "change", "strict", "reviewer", ("t/*",), "accept")
    changed = ask_permissions(proposal)
    assert changed is not None and changed.level == "strict" and changed.tests == ("t/*",)
    assert changed.agents[changed.new[0]] == "reviewer"
    assert "Level: strict" in capsys.readouterr().out


def test_prompt_shows_the_test_files_for_a_new_tester(
    home: Path,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(project.path, ".opencode/agents/helper.md", "---\nmode: subagent\n---\nx")
    proposal = propose(home, project, home / "none", attended=True)
    assert not proposal.ask_tests
    prompt = answers(monkeypatch, "change", "strict", "tester", ("t/*",), "accept")
    changed = ask_permissions(proposal)
    assert changed is not None and changed.tests == ("t/*",) and prompt.call_count == 5
    assert "Files that testers" in capsys.readouterr().out


def test_test_patterns_with_spaces(home: Path, project: Project) -> None:
    assignments.set_tests(home, project.path, ["integration tests/*", "it's/*"])
    write(project.path, "a.spec.ts", "")
    state = home / "projects" / project.slug
    proposal = propose(home, project, state, setup=Setup(True), option="strict", attended=True)

    @click.command()
    def ask() -> None:
        click.echo("\n".join(change_permissions(proposal).tests))

    kept = CliRunner().invoke(ask, input="\n").output.splitlines()
    assert kept[-len(proposal.tests) :] == list(proposal.tests)
    assert proposal.tests[:3] == ("integration tests/*", "it's/*", "*.spec.ts")
    output = CliRunner().invoke(ask, input="'\n  \n/x\nt/*\n").output
    assert output.count("Error:") == 3 and output.splitlines()[-1] == "t/*"


def run(home: Path, *args: str) -> tuple[int, str]:
    result = CliRunner().invoke(cli, ["--home", str(home), *args])
    return result.exit_code, result.output


def test_commands(home: Path, project: Project) -> None:
    where = ["--project", str(project.path)]
    code, output = run(home, "agents", "list", *where)
    assert code == 0 and "level standard from default" in output
    assert "orchestrator  coordinator  primary  yours" in output
    code, output = run(home, "agents", "set", "general", "tester", *where)
    assert code == 0 and "edits test files only" in output
    code, output = run(home, "agents", "tests", "checks/*", *where)
    assert code == 0 and "checks/*" in output
    data = json.loads(run(home, "agents", "list", "--json", *where)[1])
    assert data["tests"] == ["checks/*"]
    assert {row["name"]: row["role"] for row in data["agents"]}["general"] == "tester"
    for args, problem in (
        (["set", "general", "boss"], "Unknown role"),
        (["set", "nobody", "tester"], "No agent named"),
        (["tests", "/etc/*"], "Invalid file pattern"),
    ):
        code, output = run(home, "agents", *args, *where)
        assert code == 1 and problem in output


def test_list_escapes_file_names(home: Path, project: Project) -> None:
    write(project.path, ".opencode/agents/a\x1b[2J\nfake.md", "---\nname: x\nmode: all\n---\nx")
    write(project.path, "opencode.json", {"agent": {"y": {"mode": "\x1b[1m\nz"}}})
    output = run(home, "agents", "list", "--project", str(project.path))[1]
    assert "\x1b" not in output and "\\u001b[2J\\nfake.md" in output


def test_commands_wait_for_the_watcher(
    home: Path, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not is_running(home)
    monkeypatch.setattr("ccx.plugins.is_running", lambda state: True)
    code, output = run(home, "agents", "tests", "x/*", "--project", str(project.path))
    assert code == 1 and "Stop the watcher" in output


def test_config_show_reports_the_level(home: Path, project: Project) -> None:
    assignments.save_choices(home / "projects" / project.slug, assignments.Choices(level="strict"))
    _, output = run(home, "config", "show", str(project.path))
    assert "CCX_AGENT_PERMISSIONS=strict from this project" in output
    assert "Permission level: open --permissions > environment > this project" in output


def test_open_option(app: Application, project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = Mock(return_value=project)
    monkeypatch.setattr(Application, "open", opened)
    args = ["open", str(project.path), "--no-interactive", "--tools", "none", "--permissions"]
    assert run(app.settings.home, *args, "strict")[0] == 0
    options = opened.call_args.kwargs
    assert options["permissions"] == "strict" and options["on_permissions"] is None
    assert options["shared_agents"] is False and options["agent_scripts"] is None
    assert run(app.settings.home, *args, "permissive")[0] == 2
    for flag, value in (("--agent-scripts", True), ("--no-agent-scripts", False)):
        assert run(app.settings.home, *args, "strict", flag)[0] == 0
        assert opened.call_args.kwargs["agent_scripts"] is value
