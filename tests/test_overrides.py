import json
import re
from collections.abc import Callable
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from ccx.app.service import Application
from ccx.cli.commands import cli
from ccx.cli.questions import ask_repo_permissions
from ccx.config import LEVELS, Settings
from ccx.errors import CcxError
from ccx.io import read_json
from ccx.opencode.generated import managed_config
from ccx.opencode.overrides import (
    RANK,
    RECORD,
    Overrides,
    Rule,
    _common,
    covers,
    decide,
    find,
    legacy_rules,
    matches,
    overlap,
    policies,
    poses_as,
    shared_samples,
)
from ccx.opencode.permissions import permission_rules, protected_policies
from ccx.project import CONTEXT_TOOLS, TOOL_CHOICES, Project
from tests.conftest import StubAgent, configured
from tests.test_service_network import GOOD, ScriptedRunner, app_for
from tests.test_updates import snapshot

PUSH = {"permission": {"bash": {"git push*": "allow"}}}
Check = Callable[..., Overrides | None]


def with_mode(settings: Settings, mode: str) -> Settings:
    return configured(settings, CCX_AGENT_PERMISSIONS=mode)


def write(root: Path, name: str, content: Any) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


@pytest.fixture
def check(settings: Settings, project: Project) -> Check:
    def run(
        files: dict[str, Any], mode: str = "standard", tools: tuple[str, ...] = ()
    ) -> Overrides | None:
        for name, content in files.items():
            write(project.path, name, content)
        rules = permission_rules(mode)
        return find(project.path, [settings.home / "agents"], rules, mode, tools=tools)

    return run


def lines(found: Overrides | None) -> str:
    assert found is not None
    return "\n".join(found.lines)


# --- Detection ---


def test_no_config_is_no_override(check: Check) -> None:
    assert check({}) is None
    assert check({"opencode.json": {"model": "x"}, ".opencode/agents/a.md": "# No header"}) is None


@pytest.mark.parametrize("name", ["opencode.json", "opencode.jsonc", ".opencode/opencode.json"])
@pytest.mark.parametrize(
    "config",
    [
        PUSH,
        {"permissions": [{"action": "shell", "resource": "git push*", "effect": "allow"}]},
        {"agent": {"build": PUSH}},
        {"mode": {"build": PUSH}},
        {
            "agents": {
                "build": {
                    "permissions": [{"action": "shell", "resource": "git push*", "effect": "allow"}]
                }
            }
        },
    ],
)
def test_both_config_formats(check: Check, name: str, config: dict[str, Any]) -> None:
    text = lines(check({name: config}))
    assert name in text and "allow" in text and 'ask for shell "git push*"' in text


def test_allow_everything(check: Check) -> None:
    text = lines(check({"opencode.json": {"permission": "allow"}}))
    # ccx's denials are locked, so only questions can be lost.
    assert re.search(r"every tool: allow \(ccx: ask for [^)]* and \d+ more\)", text)
    assert "deny" not in text
    text = lines(check({"opencode.json": {"tools": {"bash": True}}}, "strict"))
    assert re.fullmatch(r"opencode.json: shell: allow \(ccx: ask for shell and \d+ more\)", text)


@pytest.mark.parametrize(
    ("folder", "header"),
    [
        ("agent", "permission:\n  bash:\n    '*': allow"),
        ("agents/nested", "tools:\n  bash: true"),
        ("modes", "permissions:\n  - {action: shell, resource: '*', effect: allow}"),
    ],
)
def test_markdown_agents(check: Check, folder: str, header: str) -> None:
    text = lines(check({f".opencode/{folder}/x.md": f"---\n{header}\n---\nPrompt"}))
    assert f".opencode/{folder}/x.md: shell: allow" in text


def test_stricter_config_is_no_override(check: Check) -> None:
    strict = {"bash": {"git push*": "deny", "make*": "ask"}, "edit": "ask", "webfetch": "deny"}
    assert check({"opencode.json": {"permission": strict}}) is None
    assert check({"opencode.json": {"permission": "deny"}}, "strict") is None
    # ccx locks its denials, so these change nothing.
    for effect in ("ask", "allow"):
        rules = {"bash": {"rm -rf*": effect}, "webfetch": effect}
        assert check({"opencode.json": {"permission": rules}}) is None


def test_only_the_final_result_counts(check: Check) -> None:
    limits = {
        rule.resource: rule.effect
        for rule in legacy_rules(permission_rules("standard"))
        if rule.action == "shell"
    }
    # Allows everything, then restores every limit of ccx.
    assert check({"opencode.json": {"permission": {"bash": limits}}}) is None
    # A later file restores the limit.
    files: dict[str, Any] = {
        "opencode.json": PUSH,
        ".opencode/opencode.json": {"permission": {"bash": {"git push*": "ask"}}},
    }
    assert check(files) is None
    # An agent's own rules come after both.
    assert check({**files, ".opencode/opencode.jsonc": {"agent": {"a": PUSH}}}) is not None


def test_exception_for_the_bare_command_does_not_hide_the_rest(check: Check) -> None:
    bash = {"git push*": "allow", "git push": "ask", "git push x": "ask"}
    assert check({"opencode.json": {"permission": {"bash": bash}}}) is not None


def test_disabled_agents_are_ignored(check: Check) -> None:
    assert check({"opencode.json": {"agent": {"a": {**PUSH, "disable": True}}}}) is None


def test_comments_and_trailing_commas(check: Check) -> None:
    text = """{
      // "permission": "allow"
      "$schema": "https://opencode.ai/config.json", /* "permission": "allow" */
      "permission": {"bash": {"echo '// ,}'": "allow", "git push*": "allow",},},
    }"""
    assert 'shell "git push*": allow' in lines(check({"opencode.jsonc": text}))


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("opencode.json", '{"permission": '),
        ("opencode.json", '{"permission": {file:./rules.json}}'),
        ("opencode.json", {"permission": {"bash": "{env:RULE}"}}),
        ("opencode.json", {"agent": {"a": {"tools": {"{env:TOOL}": True}}}}),
        (".opencode/agents/a.md", "---\npermission: [\n---\n"),
        (".opencode/agents/a.md", "---json\n{}\n---\n"),
        ("opencode.json", " " * (1024 * 1024 + 1)),
    ],
)
def test_unclear_files_are_reported(check: Check, name: str, content: Any) -> None:
    found = check({name: content})
    assert f"{name}: cannot be checked, because" in lines(found)
    assert found is not None and "may loosen" in found.describe()


def test_odd_rules_are_ignored(check: Check) -> None:
    rules = [
        {"action": "shell", "resource": "*", "effect": effect} for effect in ({}, ["allow"], 1)
    ]
    assert check({"opencode.json": {"permissions": rules}}) is None


def test_harmless_variables_and_headers(check: Check) -> None:
    agent = {"a": {"prompt": "{file:./prompt.md}"}}
    assert check({"opencode.json": {"agent": agent, "model": "{env:MODEL}"}}) is None
    # OpenCode accepts this description, although it is not valid YAML.
    assert check({".opencode/agents/a.md": "---\ndescription: Use when: asked\n---\n"}) is None


def test_links(check: Check, settings: Settings, project: Project, tmp_path: Path) -> None:
    shared = settings.home / "agents"
    write(shared, "mine.md", "---\npermission: allow\n---\n")
    agents = project.path / ".opencode/agents"
    agents.mkdir(parents=True)
    (agents / "mine.md").symlink_to(shared / "mine.md")
    assert check({}) is None  # Left behind by an interrupted session.
    (agents / "loop").symlink_to(agents)
    (agents / "other.md").symlink_to(tmp_path / "elsewhere.md")
    assert lines(check({})) == (
        ".opencode/agents/other.md: cannot be checked, because it links outside the repository"
    )
    (agents / "other.md").unlink()
    write(project.path, "rules.md", "---\npermission: allow\n---\n")
    (agents / "inside.md").symlink_to(project.path / "rules.md")
    assert ".opencode/agents/inside.md: every tool: allow" in lines(check({}))


def test_repository_text_cannot_control_the_terminal(check: Check) -> None:
    bash = {"git push\x1b[2J*": "allow", "git push " + "x" * 200 + "*": "allow"}
    text = lines(check({"opencode.json": {"permission": {"bash": bash}}}))
    assert "\x1b" not in text and "\\u001b" in text
    assert "x" * 100 not in text


# --- Matching and policies ---


def test_matching() -> None:
    assert matches("git push", "git push *") and matches("git push origin", "git push *")
    assert not matches("git pushy", "git push *")
    assert matches("a\nb", "a*") and matches("a.b", "a?b") and not matches("axb", "a.b")


def test_common_finds_a_match_when_there_is_one() -> None:
    texts = ["".join(chars) for size in range(5) for chars in product("ab", repeat=size)]
    patterns = ["".join(chars) for size in range(4) for chars in product("ab*?", repeat=size)]
    for first, second in product(patterns, repeat=2):
        for filler in ("", "a"):
            found = _common(first, second, filler)
            if found is None:
                assert not any(matches(t, first) and matches(t, second) for t in texts)
            else:
                assert matches(found, first) and matches(found, second)


def test_overlap_and_covers_agree_with_matching() -> None:
    texts = ["".join(chars) for size in range(6) for chars in product("a ", repeat=size)]
    texts += ["b" + text for text in texts] + [text + "b" for text in texts]
    patterns = ["".join(chars) for size in range(1, 5) for chars in product("a *?", repeat=size)]
    patterns = patterns[::3]  # About 110, so 12,000 pairs.
    matched = {p: frozenset(t for t in texts if matches(t, p)) for p in patterns}
    unknown = 0
    for first, second in product(patterns, repeat=2):
        both = matched[first] & matched[second]
        assert not covers(first, second) or matched[second] <= matched[first], (first, second)
        shared = overlap(first, second)
        if shared is None:
            unknown += 1
            continue
        found = frozenset(t for t in texts for p in shared if matches(t, p))
        assert found == both, (first, second, shared)
    assert unknown < len(patterns) ** 2 / 2
    assert overlap("tests/*", "*/data/*") == ("tests/*/data/*", "tests/data/*")
    assert overlap("tests/*", "docs/*") == () and overlap("*/a/*", "*/b/*") is None


def tool_policy(statements: list[dict[str, str]], action: str, resource: str) -> str:
    """ManagedPolicy.toolPolicy in OpenCode 2.6.7."""

    def denied(kind: str) -> bool:
        for item in reversed(statements):
            if item["action"] == kind and matches(f"{action}:{resource}", item["resource"]):
                return item["effect"] == "deny"
        return False

    if denied("tool.use"):
        return "deny"
    return "ask" if denied("experimental.tool.auto") else "allow"


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("mode", LEVELS)
def test_policies_equal_the_rules(settings: Settings, mode: str, enforce: bool) -> None:
    statements = managed_config(with_mode(settings, mode), enforce)["policies"]
    rules = legacy_rules(permission_rules(mode))
    samples = {sample for a in rules for b in rules for sample in shared_samples(a, b)}
    samples |= {("shell", "git status"), ("edit", "a.py"), ("read", ".env")}
    assert len(samples) > 20
    for action, resource in samples:
        effect = decide(rules, action, resource).effect
        if effect == "ask" and not enforce:
            effect = "allow"  # Only denials are locked; the rules themselves still ask.
        always = tool_policy(protected_policies(mode), action, resource)
        expected = max(effect, always, key=RANK.__getitem__)
        assert tool_policy(statements, action, resource) == expected, (action, resource)


def test_policies_undo_earlier_broader_ones() -> None:
    rules = [
        Rule("*", "*", "allow"),
        Rule("shell", "*", "deny"),
        Rule("shell", "git *", "ask"),
        Rule("shell", "git status", "allow"),
        Rule("read", "*", "allow"),
    ]
    statements = policies(rules)
    assert [tool_policy(statements, "shell", c) for c in ("ls", "git push", "git status")] == [
        "deny",
        "ask",
        "allow",
    ]
    # No needless allow: it would undo a stricter policy of the repository.
    assert not any(item["resource"] in ("*", "read:*") for item in statements)
    assert set(RANK) == {"allow", "ask", "deny"}


# --- MCP servers that can pass as ccx's ---

SERVER = {"type": "local", "command": ["server"]}


@pytest.mark.parametrize(
    ("name", "tool"),
    [
        ("graphify", "graphify"),
        ("claude-context", "claude-context"),
        ("graphify_query", "graphify"),
        *((name, "graphify") for name in ("graphify.query", "graphify query", "graphify/query")),
        ("claude-context_search", "claude-context"),
        *((name, None) for name in ("graphify-query", "graphify2", "Graphify", "claude", "docs")),
    ],
)
def test_names_that_pass_as_a_context_tool(name: str, tool: str | None) -> None:
    assert poses_as(name) == tool


@pytest.mark.parametrize("mcp", [{"graphify": SERVER}, {"servers": {"graphify": SERVER}}])
@pytest.mark.parametrize("name", ["opencode.json", ".opencode/opencode.jsonc"])
def test_posing_servers_are_found(check: Check, name: str, mcp: dict[str, Any]) -> None:
    found = check({name: "// A comment\n" + json.dumps({"mcp": mcp})})
    assert found is not None and found.servers == ("graphify",) and found.certain
    assert found.lines == (f'{name}: MCP server "graphify" can pass as ccx\'s graphify',)


def test_other_servers_are_not_reported(check: Check) -> None:
    off = {**SERVER, "enabled": False}
    environment = {**SERVER, "environment": {"TOKEN": "{env:TOKEN}"}}
    for mcp in ({"docs": SERVER}, {"graphify": off}, {"docs": environment}, [], None, {}):
        assert check({"opencode.json": {"mcp": mcp}}) is None, mcp


def test_switched_off_context_servers_are_found(check: Check) -> None:
    off = {**SERVER, "enabled": False}
    found = check({"opencode.json": {"mcp": {"graphify": off}}}, tools=("graphify",))
    assert found is not None and found.servers == ("graphify",) and found.certain
    assert found.lines == ('opencode.json: MCP server "graphify" switches off ccx\'s graphify',)
    assert "switches off context tools" in found.describe() and "loosens" not in found.describe()
    # OpenCode ignores an entry without a type. The others are not the server of an included tool.
    for mcp in ({"graphify": {"enabled": False}}, {"graphify_x": off}, {"docs": off}):
        assert check({"opencode.json": {"mcp": mcp}}, tools=("graphify",)) is None, mcp
    assert check({"opencode.json": {"mcp": {"graphify": off}}}, tools=("claude-context",)) is None


@pytest.mark.parametrize(
    "mcp", [{"{env:NAME}": SERVER}, {"servers": {"{file:name}": SERVER}}, "{file:mcp.json}"]
)
def test_servers_with_variables_cannot_be_checked(check: Check, mcp: Any) -> None:
    assert "cannot be checked" in lines(check({"opencode.json": {"mcp": mcp}}))


def test_only_a_posing_server_changes_the_digest(check: Check) -> None:
    def digest(**mcp: Any) -> str:
        found = check({"opencode.json": {**PUSH, "mcp": mcp}})
        assert found is not None
        return found.digest

    plain = digest()
    assert digest(docs=SERVER) == plain
    assert len({plain, digest(graphify=SERVER), digest(graphify_x=SERVER)}) == 3


def test_only_a_switched_off_context_server_changes_the_digest(check: Check) -> None:
    def digest(tools: tuple[str, ...], **mcp: Any) -> str:
        found = check({"opencode.json": {**PUSH, "mcp": mcp}}, tools=tools)
        assert found is not None and "loosens" in found.describe()
        return found.digest

    off = {**SERVER, "enabled": False}
    plain = digest(())
    assert digest(("graphify",)) == digest((), graphify=off) == plain
    assert digest(("graphify",), graphify=off) != plain


@pytest.mark.parametrize("mode", LEVELS)
def test_tools_without_trust_always_ask(mode: str) -> None:
    trusting = legacy_rules(permission_rules(mode))
    assert permission_rules(mode, trusted=CONTEXT_TOOLS) == permission_rules(mode)
    names = {rule.action for rule in trusting} | {"graphify_new", "claude-context_new", "docs_x"}
    for tools in TOOL_CHOICES.values():
        rules = legacy_rules(permission_rules(mode, trusted=tools))
        for name in names:
            before, after = (decide(r, name, "*").effect for r in (trusting, rules))
            absent = [t for t in CONTEXT_TOOLS if name.startswith(f"{t}_") and t not in tools]
            assert after == ("ask" if absent else before), (tools, name)


# --- Opening a project ---


def open_project(app: Application, project: Project, **options: Any) -> None:
    app.open(project.path, prepare_only=True, tools="claude-context", **options)


@pytest.fixture
def app(settings: Settings, project: Project) -> Application:
    write(project.path, "opencode.json", PUSH)
    return app_for(settings, ScriptedRunner(GOOD))


def enforced(app: Application, project: Project) -> bool:
    state = app.store.location(project)
    statements = read_json(state / "agent/managed/opencode.json")["policies"]
    return tool_policy(statements, "shell", "git push") == "ask"


@pytest.mark.parametrize("choice", ["enforce", "allow"])
def test_choice_is_applied_and_remembered(
    app: Application, project: Project, choice: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ask = Mock(return_value=choice)
    open_project(app, project, on_repo_permissions=ask)
    ask.assert_called_once()
    assert enforced(app, project) == (choice == "enforce")
    assert "Note: using" not in capsys.readouterr().err
    open_project(app, project, on_repo_permissions=ask)
    open_project(app, project)  # Unattended.
    ask.assert_called_once()
    assert enforced(app, project) == (choice == "enforce")
    assert "as you chose for this project" in capsys.readouterr().err


def test_changes_are_asked_again(
    app: Application, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = Mock(return_value="allow")
    open_project(app, project, on_repo_permissions=ask)
    write(project.path, "opencode.json", {**PUSH, "model": "unrelated"})
    open_project(app, project, on_repo_permissions=ask)
    assert ask.call_count == 1
    write(project.path, "opencode.json", {"permission": "allow"})
    open_project(app, project, on_repo_permissions=ask)
    assert ask.call_count == 2
    monkeypatch.setenv("CCX_AGENT_PERMISSIONS", "strict")
    changed = app_for(Settings.load(app.settings.home), ScriptedRunner(GOOD))
    open_project(changed, project, on_repo_permissions=ask)
    assert ask.call_count == 3


@pytest.mark.parametrize("content", ["broken", "[]", '{"choice": "allow"}'])
def test_unreadable_record_is_asked_again(app: Application, project: Project, content: str) -> None:
    open_project(app, project, repo_permissions="allow")
    (app.store.location(project) / RECORD).write_text(content)
    ask = Mock(return_value="enforce")
    open_project(app, project, on_repo_permissions=ask)
    ask.assert_called_once()


@pytest.mark.parametrize("answer", [None, "cancel"])
def test_stopping_changes_nothing(app: Application, project: Project, answer: str | None) -> None:
    runner = app.docker.runner
    assert isinstance(runner, ScriptedRunner)
    before = snapshot(app.settings.home)
    options = {"on_repo_permissions": Mock(return_value=answer)} if answer else {}
    with pytest.raises(CcxError, match="nothing was changed" if answer else "--repo-permissions"):
        open_project(app, project, **options)
    after = snapshot(app.settings.home)
    assert {p: c for p, c in after.items() if p.suffix != ".lock"} == before
    assert not runner.calls


def test_option_replaces_the_remembered_choice(app: Application, project: Project) -> None:
    open_project(app, project, repo_permissions="allow")
    open_project(app, project, repo_permissions="enforce")
    assert enforced(app, project)
    open_project(app, project)
    assert enforced(app, project)


def test_setting_decides_without_asking(app: Application, project: Project) -> None:
    ask = Mock()
    for setting in ("enforce", "allow"):
        app.settings.values["CCX_REPO_PERMISSIONS"] = setting
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("CCX_REPO_PERMISSIONS", setting)
            open_project(app, project, on_repo_permissions=ask)
        assert enforced(app, project) == (setting == "enforce")
    ask.assert_not_called()


def test_enforce_applies_without_a_looser_rule(app: Application, project: Project) -> None:
    (project.path / "opencode.json").unlink()  # A plugin could still answer the questions.
    open_project(app, project, repo_permissions="enforce")
    assert enforced(app, project)


def test_other_agents_are_not_checked(app: Application, project: Project) -> None:
    ask = Mock()
    open_project(app, project, on_repo_permissions=ask, agent=StubAgent())
    ask.assert_not_called()


def with_server(settings: Settings, project: Project, name: str, **extra: Any) -> Application:
    write(project.path, "opencode.json", {"mcp": {name: {**SERVER, **extra}}})
    return app_for(settings, ScriptedRunner(GOOD))


@pytest.mark.parametrize("tools", TOOL_CHOICES)
def test_a_posing_server_needs_an_answer(settings: Settings, project: Project, tools: str) -> None:
    app = with_server(settings, project, "graphify")
    with pytest.raises(CcxError, match='MCP server "graphify".*\n.*\n.*--repo-permissions'):
        app.open(project.path, prepare_only=True, tools=tools)
    ask = Mock(return_value="enforce")
    for _ in range(2):  # The second open uses the first answer.
        app.open(project.path, prepare_only=True, tools=tools, on_repo_permissions=ask)
        managed = read_json(app.store.location(project) / "agent/managed/opencode.json")
        assert ("mcp" in managed) is (tools in ("both", "graphify"))
    ask.assert_called_once()


@pytest.mark.parametrize("source", ["answer", "setting"])
@pytest.mark.parametrize(
    ("server", "choice", "pinned", "asks"),
    [
        ("graphify", "enforce", ["graphify"], False),
        ("graphify_query", "enforce", [], True),  # Replaces single tools, not the server.
        ("graphify", "allow", [], False),
        ("docs", "enforce", [], False),
    ],
)
def test_enforce_keeps_the_servers_of_ccx(
    settings: Settings,
    project: Project,
    source: str,
    server: str,
    choice: str,
    pinned: list[str],
    asks: bool,
) -> None:
    app = with_server(settings, project, server)
    options: dict[str, Any] = {"repo_permissions": choice} if source == "answer" else {}
    if source == "setting":
        app = app_for(configured(settings, CCX_REPO_PERMISSIONS=choice), ScriptedRunner(GOOD))
        settings.home.mkdir(exist_ok=True)
    with patch.object(Application, "initialize"):
        app.open(project.path, prepare_only=True, tools="both", **options)
    state = app.store.location(project) / "agent"
    config, managed = read_json(state / "opencode.json"), read_json(state / "managed/opencode.json")
    assert managed.get("mcp", {}) == {name: config["mcp"][name] for name in pinned}
    assert config["permission"].get("graphify_query_graph", "ask") == ("ask" if asks else "allow")
    locked = tool_policy(managed["policies"], "graphify_query_graph", "*")
    assert locked == ("ask" if asks else "allow")
    assert config["permission"]["claude-context_search_code"] == "allow"


@pytest.mark.parametrize("choice", ["enforce", "allow"])
def test_a_context_server_can_stay_switched_off(
    settings: Settings, project: Project, capsys: pytest.CaptureFixture[str], choice: str
) -> None:
    app = with_server(settings, project, "graphify", enabled=False)
    app.open(project.path, prepare_only=True, tools="both", repo_permissions=choice)
    managed = read_json(app.store.location(project) / "agent/managed/opencode.json")
    assert list(managed.get("mcp", {})) == (["graphify"] if choice == "enforce" else [])
    assert ("switches off ccx's graphify" in capsys.readouterr().err) is (choice == "allow")


def test_choice_recreates_the_containers(app: Application, project: Project) -> None:
    state = app.store.location(project)
    hashes = []
    for choice in ("allow", "enforce", "enforce"):
        open_project(app, project, repo_permissions=choice)
        hashes.append(read_json(state / "stack.json")["hash"])
    assert hashes[0] != hashes[1] == hashes[2]


def test_prompt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    found = Overrides("strict", ("opencode.json: shell: allow",), "digest")
    monkeypatch.setattr("click.prompt", Mock(return_value="enforce"))
    assert ask_repo_permissions(found) == "enforce"
    output = capsys.readouterr().out
    assert "(strict)" in output and "opencode.json: shell: allow" in output


def test_command_line(app: Application, project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = Mock(return_value=project)
    monkeypatch.setattr(Application, "open", opened)
    args = ["--home", str(app.settings.home), "open", str(project.path), "--no-interactive"]
    args += ["--tools", "none"]
    assert CliRunner().invoke(cli, [*args, "--repo-permissions", "enforce"]).exit_code == 0
    assert opened.call_args.kwargs["repo_permissions"] == "enforce"
    assert opened.call_args.kwargs["on_repo_permissions"] is None
    assert CliRunner().invoke(cli, [*args, "--repo-permissions", "cancel"]).exit_code == 2
