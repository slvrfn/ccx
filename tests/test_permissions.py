"""Levels, roles and their assignment. tests/test_opencode_permissions.py runs them for real."""

import hashlib
import json
import random
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import click
import pytest
import yaml
from click.testing import CliRunner

from ccx.app.service import Application
from ccx.cli.commands import cli
from ccx.cli.questions import ask_permissions, change_permissions
from ccx.config import LEVELS, Settings, asset_root
from ccx.context.watch import is_running
from ccx.errors import CcxError
from ccx.io import read_json, write_json
from ccx.network.models import Catalog
from ccx.opencode import agent_files, assignments
from ccx.opencode.agent_files import Setup
from ccx.opencode.assignments import Agent, Proposal, detect_tests, inventory, propose, suggest
from ccx.opencode.generated import managed_config, opencode_config
from ccx.opencode.overrides import RANK, Rule, decide, find, legacy_rules, matches
from ccx.opencode.permissions import (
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
from ccx.opencode.plugins import NEXT
from ccx.project import Project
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
    (
        "shell",
        ["glab mr list", "glab mr view 42 -F json", "ccx-mr check", "ccx-mr fetch 42"],
        ("ask", "allow", "allow"),
    ),
    (
        "shell",
        ["glab api user", "glab mr merge 42", "ccx-mr comment 42 --body x", "ccx-mr new"],
        ("ask", "ask", "ask"),
    ),
    ("subagent", ["explore", "code-reviewer", "mr-goldfish"], ("allow", "allow", "allow")),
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
    for path in ("tests/a.py", "app.py"):
        assert outcome("command-runner", "edit", path) == "deny"
    assert outcome("command-runner", "shell", "pytest") == work
    for agent, targets in {
        **dict.fromkeys(
            coordinators, {"general": work, "command-runner": work, "explore": "allow"}
        ),
        "build": {"general": work, "explore": "allow"},
        "plan": {"general": "deny", "explore": "allow"},
        "general": {"general": "deny", "test-writer": "deny", "code-reviewer": "allow"},
        "test-writer": {"explore": "deny"},
        "code-reviewer": {"explore": "deny"},
        "explore": {"explore": "deny"},
        "command-runner": {"explore": "deny", "general": "deny"},
    }.items():
        for target, effect in targets.items():
            assert outcome(agent, "subagent", target) == effect, (agent, target)
    for agent in (*readers, "build", "general", "test-writer"):
        assert outcome(agent, "opencode_session_move", "*") == "deny"
        read_only = agent in readers or level == "strict"  # The tool never asks.
        assert (outcome(agent, "opencode_worktree_create", "*") == "deny") == read_only


@pytest.mark.parametrize("level", LEVELS)
def test_merge_request_reviewer(settings: Settings, project: Project, level: str) -> None:
    outcome = outcomes(settings, project, level)
    work = "ask" if level == "strict" else "allow"
    reviewer = "mr-reviewer"
    assert outcome(reviewer, "edit", ".ccx-review/mr-42-1.md") == work
    for path in ("app.py", "README.md", "x/.ccx-review/a.md", ".opencode/agents/a.md"):
        assert outcome(reviewer, "edit", path) == "deny"
    for command in ("ccx-mr check", "ccx-mr fetch 42", "glab mr list", "glab mr diff 42 -R a/b"):
        assert outcome(reviewer, "shell", command) == work, command
    comment = "ccx-mr comment 42 --file a.py --line 3 --body .ccx-review/a.md"
    assert outcome(reviewer, "shell", comment) == outcome(reviewer, "shell", f"{comment} 2>&1")
    for agent in (reviewer, "build"):
        assert outcome(agent, "shell", comment) == "ask"
    for command in (*WRITES, "glab api user", "glab mr approve 1", "ccx-mr", "ccx-mr fetch 1 > x"):
        assert outcome(reviewer, "shell", command) == "deny", command
    assert all(outcome(reviewer, "shell", command) == "allow" for command in READS)
    assert outcome(reviewer, "subagent", "mr-goldfish") == "allow"
    assert outcome(reviewer, "subagent", "general") == "deny"
    # Without "Allow always", a saved approval cannot cover the next comment.
    policies = managed_config(with_level(settings, level))["policies"]
    always = {"action": "experimental.tool.auto", "effect": "deny"}
    assert always | {"resource": "shell:ccx-mr comment *"} in policies
    for command in ("ccx-mr fetch 1", "glab mr view 1", "ccx-mr comment 1", "cat a"):
        assert outcome("mr-goldfish", "shell", command) == (
            "allow" if command == "cat a" else "deny"
        )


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
    assert suggest(agents["command-runner"]) == "command-runner"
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
        patch.setattr("ccx.app.service.resolve_models", Mock(side_effect=CcxError("unreachable")))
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


@pytest.mark.parametrize(
    "options",
    [
        {"repo_config": "both", "agent_conflicts": "ccx"},
        {"repo_config": "both", "agent_conflicts": "repository"},
        {"repo_config": "both", "agent_conflicts": "skip"},
        {"repo_config": "repository"},
        {},
    ],
)
def test_missing_role_and_new_conflict(
    app: Application, project: Project, options: dict[str, Any]
) -> None:
    home, state = app.settings.home, app.store.location(project)
    write(home, "roles.yaml", "docs: {edit: ['docs/*']}")
    write(project.path, ".opencode/agents/code-reviewer.md", "---\nmode: subagent\n---\nx")
    open_project(app, project, repo_config="both", agent_conflicts="ccx")
    assignments.set_role(home, project.path, "code-reviewer", "docs")
    (home / "roles.yaml").unlink()
    write(project.path, ".opencode/agents/test-writer.md", "---\nmode: subagent\n---\nx")
    before = (state / assignments.RECORD).read_bytes()
    with pytest.raises(CcxError, match="'docs' of agent code-reviewer is not defined") as error:
        open_project(reopened(app), project, **options)
    assert (state / assignments.RECORD).read_bytes() == before
    assert ("remembered your choice" in str(error.value)) == bool(options)
    if not options:  # Nobody has chosen.
        with pytest.raises(CcxError, match="First choose which to use"):
            assignments.set_role(home, project.path, "code-reviewer", "reviewer")
        return
    assignments.set_role(home, project.path, "code-reviewer", "reviewer")
    assert "code-reviewer" in open_project(reopened(app), project)["agents"]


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


# --- Models of agents ---


def test_model_commands(home: Path, project: Project, listed_models: list[str]) -> None:
    listed_models[:] = ["big", "org/small"]
    where = ["--project", str(project.path)]

    def model(*args: str) -> tuple[int, str]:
        return run(home, "agents", "model", *args, *where)

    def rows() -> dict[str, str]:
        data = json.loads(run(home, "agents", "list", "--json", *where)[1])
        return {row["name"]: row["model"] for row in data["agents"] if row["model"]}

    code, output = model("explore")
    assert code == 0 and "the model of the session" in output and "  org/small\n" in output
    assert model("explore", "org/small")[0] == model("test-writer", "ccx/big")[0] == 0
    assert rows() == {"explore": "org/small", "test-writer": "big"}
    assert "explore uses org/small" in model("explore")[1]
    assert "built-in  model org/small" in run(home, "agents", "list", *where)[1]
    run(home, "agents", "set", "explore", "tester", *where)  # Keeps the models.
    code, output = model("explore", "--reset")
    assert code == 0 and "the model of the session" in output
    assert rows() == {"test-writer": "big"}
    for args, problem in (
        (["explore", "other"], "Available:\n  big\n  org/small"),
        (["nobody", "big"], "No agent named"),
        (["egm-structural", "big"], "No agent named"),  # OpenCode would create it.
    ):
        code, output = model(*args)
        assert code == 1 and problem in output
    assert model("explore", "big", "--reset")[0] == 2
    assert rows() == {"test-writer": "big"}


def test_model_when_the_endpoint_is_down(
    home: Path, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = ["--project", str(project.path)]
    state = home / "projects" / project.slug
    assert run(home, "agents", "model", "explore", "listed-model", *where)[0] == 0
    stored = {"explore": "listed-model"}
    monkeypatch.setattr(
        "ccx.network.models.fetch_models", Mock(side_effect=CcxError("No connection."))
    )
    for name in ("general", "explore"):  # A model that cannot be checked is not saved.
        code, output = run(home, "agents", "model", name, "a", *where)
        assert code == 1 and "No connection." in output and "nothing was changed" in output
        assert assignments.load_choices(state).models == stored
    code, output = run(home, "agents", "model", "explore", *where)
    assert code == 0 and "explore uses listed-model." in output and "No connection." in output
    assert run(home, "agents", "model", "explore", "--reset", *where)[0] == 0
    assert not assignments.load_choices(state).models


def opened(app: Application, project: Project) -> tuple[dict[str, Any], dict[str, Any], str]:
    """The managed settings, the offered models, and the hash that decides on new containers."""
    managed = open_project(reopened(app), project)
    state = app.store.location(project)
    offered = read_json(state / "agent/opencode.json")["provider"]["ccx"]["models"]
    return managed, offered, read_json(state / "stack.json")["hash"]


@pytest.fixture
def outage(monkeypatch: pytest.MonkeyPatch) -> Callable[[], Any]:
    """A context in which the model list cannot be loaded. INFERENCE_MODEL is a."""
    monkeypatch.setenv("INFERENCE_MODEL", "a")
    failure = Mock(side_effect=CcxError("No connection."))
    return lambda: patch("ccx.network.models.fetch_models", failure)


def test_an_outage_keeps_the_models(
    app: Application,
    project: Project,
    listed_models: list[str],
    outage: Callable[[], Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(app.settings.home, project.path, "explore", "b")
    before = opened(app, project)[2]
    capsys.readouterr()
    with outage():
        for _ in range(2):
            managed, offered, during = opened(app, project)
            assert managed["agents"]["explore"]["model"] == "ccx/b"
            assert offered.keys() == {"a", "b"} and during == before  # A session can go on.
    output = capsys.readouterr().err
    assert "did not check" in output and "explore uses b" in output
    assert opened(app, project)[2] == before


def test_the_first_open_in_an_outage_uses_the_models(
    app: Application, project: Project, listed_models: list[str], outage: Callable[[], Any]
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(app.settings.home, project.path, "explore", "b")
    with outage():
        managed, offered, _ = opened(app, project)
    assert managed["agents"]["explore"]["model"] == "ccx/b" and "b" in offered


def test_an_outage_does_not_bring_back_a_removed_model(
    app: Application, project: Project, listed_models: list[str], outage: Callable[[], Any]
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(app.settings.home, project.path, "explore", "b")
    listed_models[:] = ["a"]
    managed, _, before = opened(app, project)
    assert "model" not in managed["agents"]["explore"]
    with outage():
        managed, offered, during = opened(app, project)
    assert "model" not in managed["agents"]["explore"] and "b" not in offered
    assert during == before
    listed_models[:] = ["a", "b"]  # It is back, and the user chooses it again.
    assignments.set_model(app.settings.home, project.path, "explore", "b")
    with outage():
        assert opened(app, project)[0]["agents"]["explore"]["model"] == "ccx/b"


@pytest.mark.parametrize("available", [True, False])
def test_an_outage_keeps_the_default_model_of_a_repository(
    app: Application,
    project: Project,
    listed_models: list[str],
    outage: Callable[[], Any],
    available: bool,
) -> None:
    listed_models[:] = ["a", "b"] if available else ["a"]
    write(project.path, "opencode.json", {"model": "ccx/b"})
    managed, _, before = opened(app, project)
    assert managed.get("model") == (None if available else "ccx/a")
    with outage():
        for _ in range(2):
            managed, offered, during = opened(app, project)
            assert during == before and ("b" in offered) == available
            assert managed.get("model") == (None if available else "ccx/a")
    assert opened(app, project)[2] == before


def test_an_outage_ignores_an_invalid_default_model(
    app: Application, project: Project, listed_models: list[str], outage: Callable[[], Any]
) -> None:
    listed_models[:] = ["a"]
    opened(app, project)
    write(project.path, "opencode.json", {"model": "ccx/{env:HOME}"})
    with outage():
        managed, offered, _ = opened(app, project)
    assert offered.keys() == {"a"} and "model" not in managed


def test_models_are_for_one_project(
    app: Application, project: Project, tmp_path: Path, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    home = app.settings.home
    assignments.set_model(home, project.path, "code-reviewer", "b")
    assignments.set_model(home, project.path, "build", "b")
    files = open_project(app, project)
    # "build" has a role without limits for its edits, but both entries belong together.
    assert files["agents"]["build"]["model"] == files["agents"]["code-reviewer"]["model"] == "ccx/b"
    assert files["agents"]["code-reviewer"]["permissions"]
    assert "model" not in files["agents"]["test-writer"]
    (tmp_path / "other").mkdir()
    other = open_project(reopened(app), Project.from_path(tmp_path / "other"))
    assert not any("model" in agent for agent in other["agents"].values())


def test_an_agent_without_limits_can_have_a_model(settings: Settings) -> None:
    team = Team((Member("x", ROLES["implementer"], model="a"), Member("y", ROLES["implementer"])))
    full = with_level(settings, "open", CCX_AGENT_DELEGATION="full")
    assert managed_config(full, team=team)["agents"] == {"x": {"model": "ccx/a"}}


def test_a_model_that_is_gone_is_left_out(
    app: Application,
    project: Project,
    listed_models: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    listed_models[:] = ["a", "b"]
    for agent, model in (("explore", "a"), ("general", "b")):
        assignments.set_model(app.settings.home, project.path, agent, model)
    listed_models[:] = ["a"]
    files = open_project(app, project)
    assert files["agents"]["explore"]["model"] == "ccx/a"
    assert "model" not in files["agents"]["general"]
    assert 'the model "b" of agent general is not available' in capsys.readouterr().err
    listed_models[:] = ["a", "b"]  # The choice is kept.
    assert open_project(reopened(app), project)["agents"]["general"]["model"] == "ccx/b"


SUBAGENT = "---\nmode: subagent\n---\nx"


def models_of(app: Application, project: Project, name: str, **options: Any) -> list[str | None]:
    """The models of the agent with the original name and of the renamed one."""
    agents = open_project(reopened(app), project, **options)["agents"]
    return [agents.get(name, {}).get("model") for name in (name, f"ccx-{name}")]


# ccx ships the first one. The second one is also built into OpenCode.
@pytest.mark.parametrize("name", ["code-reviewer", "general"])
@pytest.mark.parametrize("calls", ["ccx", "repository"])
def test_agents_with_the_same_name_have_their_own_models(
    app: Application, project: Project, listed_models: list[str], calls: str, name: str
) -> None:
    home, listed_models[:], renamed = app.settings.home, ["a", "b", "c"], f"ccx-{name}"
    if name == "general":
        write(home, "agents/general.md", SUBAGENT)

    def choose(name: str, model: str | None) -> None:
        assignments.set_model(home, project.path, name, model)

    choose(name, "b")
    assert models_of(app, project, name) == ["ccx/b", None]
    theirs = write(project.path, f".opencode/agents/{name}.md", SUBAGENT)
    options: dict[str, Any] = {"repo_config": "both", "agent_conflicts": calls}
    assert models_of(app, project, name, **options) == [None, "ccx/b"]  # It follows the agent.
    choose(name, "a")
    assert models_of(app, project, name) == ["ccx/a", "ccx/b"]
    choose(renamed, "c")
    assert models_of(app, project, name) == ["ccx/a", "ccx/c"]
    listing = assignments.listing(home, project.path)["agents"]
    chosen = {row["name"]: row["model"] for row in listing if row["model"]}
    assert chosen == {name: "a", renamed: "c"}
    assert f"{renamed} uses c." in assignments.show_model(home, project.path, renamed)
    choose(name, None)
    assert models_of(app, project, name) == [None, "ccx/c"]
    choose(name, "a")
    choose(renamed, None)
    assert models_of(app, project, name) == ["ccx/a", None]
    choose(renamed, "c")
    theirs.unlink()
    assert models_of(app, project, name) == ["ccx/c", None]


@pytest.mark.parametrize("name", ["code-reviewer", "general"])
def test_a_model_does_not_reach_the_agent_of_the_repository(
    app: Application, project: Project, listed_models: list[str], name: str
) -> None:
    listed_models[:] = ["a", "b"]
    write(app.settings.home, "agents/general.md", SUBAGENT)
    assignments.set_model(app.settings.home, project.path, name, "b")
    theirs = write(project.path, f".opencode/agents/{name}.md", SUBAGENT)
    options: dict[str, Any] = {"repo_config": "both", "agent_conflicts": "skip"}
    assert models_of(app, project, name, **options) == [None, None]
    theirs.unlink()
    assert models_of(app, project, name) == ["ccx/b", None]


@pytest.mark.parametrize("name", ["general", "explore", "build", "plan", "egm"])
def test_a_model_does_not_reach_a_replaced_built_in_agent(
    app: Application, project: Project, listed_models: list[str], name: str
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(app.settings.home, project.path, name, "b")
    theirs = write(project.path, f".opencode/agents/{name}.md", SUBAGENT)
    assert models_of(app, project, name) == [None, None]
    assignments.set_model(app.settings.home, project.path, name, "a")
    assert models_of(app, project, name) == ["ccx/a", None]
    theirs.unlink()
    assert models_of(app, project, name) == ["ccx/b", None]


def test_undecided_conflicts_stop_the_commands(
    app: Application, project: Project, listed_models: list[str]
) -> None:
    home, listed_models[:] = app.settings.home, ["a", "b"]
    where = ["--project", str(project.path)]
    records = (
        home / "projects" / project.slug / assignments.RECORD,
        home / assignments.SHARED_RECORD,
    )
    assert run(home, "agents", "model", "code-reviewer", "b", *where)[0] == 0
    assert run(home, "agents", "set", "code-reviewer", "tester", *where)[0] == 0
    before = [record.read_bytes() for record in records]
    write(project.path, ".opencode/agents/code-reviewer.md", SUBAGENT)

    def all_refused() -> bool:
        for name in ("code-reviewer", "ccx-code-reviewer"):
            for args in (
                ["set", name, "reviewer"],
                *(["model", name, *x] for x in (["a"], ["--reset"], [])),
            ):
                code, output = run(home, "agents", *args, *where)
                assert code == 1 and "nothing was changed" in output, args
                assert "ccx open" in output and "--agent-conflicts" in output
        return True

    assert all_refused() and [record.read_bytes() for record in records] == before
    assert run(home, "agents", "model", "explore", "a", *where)[0] == 0
    assert run(home, "agents", "set", "explore", "reviewer", *where)[0] == 0

    open_project(reopened(app), project, repo_config="both", agent_conflicts="ccx")
    code, output = run(home, "agents", "model", "ccx-code-reviewer", *where)
    assert code == 0 and "ccx-code-reviewer uses b." in output
    for name in ("code-reviewer", "ccx-code-reviewer"):
        assert run(home, "agents", "set", name, "reviewer", *where)[0] == 0
        assert run(home, "agents", "model", name, "a", *where)[0] == 0

    write(project.path, ".opencode/agents/test-writer.md", SUBAGENT)  # Not the same conflicts.
    assert all_refused()


def wizard(home: Path, project: Project, *lines: str) -> str:
    """The output of ccx agents for these answers. Without save or cancel, the input ends early."""
    args = ["--home", str(home), "agents", "--project", str(project.path)]
    with patch("ccx.cli.commands.has_terminal", return_value=True):
        result = CliRunner().invoke(cli, args, input="".join(f"{line}\n" for line in lines))
    assert result.exit_code == 0, result.output
    return result.output


def files_of(home: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in home.rglob("*.json")}


def test_wizard(app: Application, project: Project, listed_models: list[str]) -> None:
    home, listed_models[:] = app.settings.home, ["a", "org/b", "c"]
    state = home / "projects" / project.slug
    number = 1 + [row["name"] for row in assignments.listing(home, project.path)["agents"]].index(
        "general"
    )
    explore = ["explore", "org/b", ""]
    general = [str(number), "1", "reviewer"]
    output = wizard(home, project, *explore, *general, "code-reviewer", "", "tester", "save")
    assert "Models: a  org/b  c" in output
    assert "Role of general, in this project" in output
    assert "Role of code-reviewer, in all projects" in output
    saved = output.partition("Saved:")[2]
    assert "explore uses org/b, in this project" in saved and "explore has" not in saved
    assert (
        "general uses a, in this project" in saved
        and "general has the role reviewer, in this" in saved
    )
    assert "code-reviewer has the role tester, in all projects" in saved and NEXT in saved
    choices = assignments.load_choices(state)
    assert choices.models == {"explore": "org/b", "general": "a"}
    assert {name: role for name, (role, _) in choices.roles.items()} == {"general": "reviewer"}
    assert read_json(home / assignments.SHARED_RECORD)["code-reviewer"]["role"] == "tester"
    agents = open_project(app, project)["agents"]
    assert agents["explore"]["model"] == "ccx/org/b" and agents["general"]["model"] == "ccx/a"
    output = wizard(
        home, project, "explore", "c", "", "explore", "session", "", "general", "", "", "save"
    )
    assert "2  org/b (now)" in output
    assert assignments.load_choices(state).models == {"general": "a"}


def test_wizard_writes_nothing_before_save(
    home: Path, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(home, project.path, "explore", "a")
    before, change = files_of(home), ["explore", "b", "tester"]
    for end in (["cancel"], [], ["general"], ["explore", "a", "reviewer", "save"], ["1", "", ""]):
        output = wizard(home, project, *change, *end)
        assert "* changed, but not saved yet" in output and "Nothing was changed." in output
        assert files_of(home) == before
    assert "* changed" not in wizard(home, project, "explore", "", "", "save")
    output = wizard(
        home, project, "0", "99", "-1", "x", "explore", "9", "\u00b2", "b", "0", "2", "cancel"
    )
    assert output.count("Error: Enter a number or a name") == 7
    assert files_of(home) == before


def test_wizard_model_names(home: Path, project: Project, listed_models: list[str]) -> None:
    # Two names that OpenCode cannot use, one like the entry for no model, and one to escape.
    listed_models[:] = ["x\x1b[2J", "bad#x", "session", "mod\u00e8le"]
    answers = ["explore", "1", "", "general", "mod\u00e8le", "", "save"]
    output = wizard(home, project, *answers)
    assert "Models: session  mod\\u00e8le\n" in output and "bad#x" not in output
    models = assignments.load_choices(home / "projects" / project.slug).models
    assert models == {"explore": "session", "general": "mod\u00e8le"}


def test_wizard_without_a_model_list(
    home: Path, project: Project, listed_models: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed_models[:] = ["a"]
    assignments.set_model(home, project.path, "explore", "a")
    state = home / "projects" / project.slug
    monkeypatch.setattr(
        "ccx.network.models.fetch_models", Mock(side_effect=CcxError("No connection."))
    )
    output = wizard(home, project, "explore", "", "tester", "general", "tester", "save")
    assert "No connection. So you can change roles now" in output
    assert "1  a (now, not checked)" in output and "Model of general" not in output
    choices = assignments.load_choices(state)
    assert choices.models == {"explore": "a"} and choices.roles.keys() == {"explore", "general"}
    wizard(home, project, "explore", "session", "", "save")
    assert not assignments.load_choices(state).models
    monkeypatch.setattr("ccx.network.models.fetch_models", lambda settings: Catalog())
    assert "lists no chat models. So you" in wizard(home, project, "cancel")


def test_wizard_with_a_model_that_is_gone(
    home: Path, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    assignments.set_model(home, project.path, "explore", "b")
    del listed_models[1]
    output = wizard(home, project, "explore", "", "tester", "save")
    assert "2  b (now, not available)" in output
    assert assignments.load_choices(home / "projects" / project.slug).models == {"explore": "b"}


def test_wizard_with_an_undecided_conflict(
    home: Path, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a"]
    write(project.path, ".opencode/agents/code-reviewer.md", SUBAGENT)
    output = wizard(home, project, "code-reviewer", "explore", "a", "", "save")
    assert re.search(r"code-reviewer +reviewer +session +undecided", output)
    assert "First choose which to use" in output and "Model of code-reviewer" not in output
    choices = assignments.load_choices(home / "projects" / project.slug)
    assert choices.models == {"explore": "a"} and not choices.roles


@pytest.mark.parametrize("answer", ["number", "name", "other", ""])
def test_wizard_confirms_a_suggested_role_only_if_typed(
    app: Application,
    project: Project,
    listed_models: list[str],
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    listed_models[:] = ["a"]
    home = app.settings.home
    write(project.path, ".opencode/agents/db.md", SUBAGENT)
    data = assignments.listing(home, project.path)
    suggested = next(row["role"] for row in data["agents"] if row["name"] == "db")
    number = str(1 + list(data["roles"]).index(suggested))
    typed = {"number": number, "name": suggested, "other": "tester", "": ""}[answer]
    output = wizard(home, project, "db", "a", typed, "save")
    assert re.search(rf"db +{suggested} +session +suggested", output)
    assert f"{suggested} (suggested)" in output and "Enter leaves it open" in output
    role = "tester" if answer == "other" else suggested
    assert (f"db has the role {role}, in this project" in output) == bool(answer)
    files = open_project(reopened(app), project)
    assert files["agents"]["db"]["model"] == "ccx/a"
    assert ("db as" in capsys.readouterr().err) == (not answer)
    # A confirmed one is like every other agent.
    output = wizard(home, project, "db", "", "", "save")
    assert ("suggested" in output) == (not answer) and "Nothing was changed." in output


def test_wizard_keeps_the_answers_if_it_cannot_save(
    home: Path, project: Project, listed_models: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed_models[:] = ["a"]
    running = Mock(side_effect=[True, False])
    monkeypatch.setattr("ccx.opencode.plugins.is_running", running)
    output = wizard(home, project, "explore", "a", "", "save", "save")
    assert "Not saved: Stop the watcher" in output and "explore uses a" in output
    assert assignments.load_choices(home / "projects" / project.slug).models == {"explore": "a"}


def test_wizard_needs_a_terminal(home: Path, project: Project) -> None:
    code, output = run(home, "agents", "--project", str(project.path))
    assert code == 2 and "Usage:" in output and "customize" in output
    code, output = run(home, "agents", "--project", str(project.path), "list")
    assert code == 2 and "Put --project after the command." in output


def test_a_custom_role_can_be_called_runner(home: Path, project: Project) -> None:
    write(home, "roles.yaml", "runner: {shell: level, edit: ['out/*']}")
    where = ["--project", str(project.path)]
    assert run(home, "agents", "set", "explore", "runner", *where)[0] == 0
    code, output = run(home, "agents", "list", *where)
    assert code == 0 and "out/*" in output


def test_a_model_stays_if_the_repository_changes_the_agent(
    app: Application, project: Project, listed_models: list[str]
) -> None:
    listed_models[:] = ["a", "b"]
    for name in ("code-reviewer", "general", "egm"):
        assignments.set_model(app.settings.home, project.path, name, "b")
    changes = {"steps": 5, "description": "x", "model": "ccx/a"}  # Still the same agents.
    config = {"agent": dict.fromkeys(("code-reviewer", "general", "egm"), changes)}
    write(project.path, "opencode.json", config)
    agents = open_project(app, project)["agents"]
    assert all(agents[name]["model"] == "ccx/b" for name in config["agent"])


@pytest.mark.parametrize("models", [None, [], "x", {"general": 1, "explore": "{env:X}"}])
def test_damaged_models_are_ignored(home: Path, models: Any) -> None:
    write_json(home / assignments.RECORD, {"level": "open", "models": models})
    choices = assignments.load_choices(home)
    assert choices.level == "open" and not choices.models


def test_list_escapes_file_names(home: Path, project: Project) -> None:
    write(project.path, ".opencode/agents/a\x1b[2J\nfake.md", "---\nname: x\nmode: all\n---\nx")
    write(project.path, "opencode.json", {"agent": {"y": {"mode": "\x1b[1m\nz"}}})
    output = run(home, "agents", "list", "--project", str(project.path))[1]
    assert "\x1b" not in output and "\\u001b[2J\\nfake.md" in output


def test_commands_wait_for_the_watcher(
    home: Path, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not is_running(home)
    monkeypatch.setattr("ccx.opencode.plugins.is_running", lambda state: True)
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
