"""Check ccx's permission files in a real OpenCode: real tool calls, from a scripted model.

Opt in with CCX_RUN_DOCKER_TESTS=1. It needs the pinned OpenCode image, but no network or model.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ccx.config import LEVELS, Settings, asset_root, safe_home_root
from ccx.io import read_json, write_json
from ccx.network.policy import GATEWAY_PORTS
from ccx.opencode import assignments, egm
from ccx.opencode.agent_files import RENDERED
from ccx.opencode.generated import OPENCODE_CONFIG_DIR
from ccx.project import TOOL_CHOICES, Project
from tests.test_agent_files import ABSENT
from tests.test_service_network import GOOD, ScriptedRunner, app_for

pytestmark = pytest.mark.skipif(
    os.environ.get("CCX_RUN_DOCKER_TESTS") != "1", reason="Opt in with CCX_RUN_DOCKER_TESTS=1"
)
Call = tuple[str, dict[str, Any]]


def script(name: str, *calls: Call) -> str:
    steps = [{"name": tool, "input": data} for tool, data in calls]
    return f"SCRIPT{json.dumps({'id': name, 'calls': steps})}END"


def write(path: str) -> Call:
    return "write", {"path": path, "content": "changed"}


def shell(command: str) -> Call:
    return "shell", {"command": command, "description": "test"}


def start(agent: str, prompt: str) -> Call:
    return "subagent", {"agent": agent, "description": "test", "prompt": prompt}


delegate = start  # For tests with a parameter of that name.


def mcp_server(answer: str, *tools: str) -> dict[str, Any]:
    """An MCP server for the project's config. Its tools return the answer."""
    command = ["env", "BUN_BE_BUN=1", "opencode", "run", "/fixtures/scripted_server.js", answer]
    return {"type": "local", "command": [*command, *(tools or ("query_graph",))], "enabled": True}


class OpenCodeSession:
    """Runs OpenCode in one offline container with the files that ccx open generates."""

    def __init__(self, settings: Settings, project: Project, tmp_path: Path) -> None:
        self.settings, self.project, self.out = settings, project, tmp_path / "out"
        self.runs: list[tuple[str, str]] = []
        self.extra = "true"  # A command to run as well.

    def add(self, agent: str, name: str, *calls: Call, auto: bool = False) -> None:
        flags = [f"--agent {agent}"] if agent else []
        self.runs.append((" ".join(flags + ["--auto"] * auto), script(name, *calls)))

    def run(
        self, tools: str = "claude-context", *, servers: bool = False, **options: Any
    ) -> dict[str, dict[str, Any]]:
        """Open the project and run OpenCode. servers replaces ccx's MCP servers with a scripted one;
        otherwise there are none, because this image does not have them."""
        app = app_for(self.settings, ScriptedRunner(GOOD))
        app.open(
            self.project.path,
            prepare_only=True,
            tools=tools,
            shared_agents=True,
            **options,
        )
        state = app.store.location(self.project)
        config = read_json(state / "agent/opencode.json")
        self.servers = set(config["mcp"])
        for name in ("opencode.json", "managed/opencode.json"):
            data = read_json(state / "agent" / name)
            if "mcp" in data:
                data["mcp"] = {n: mcp_server("ccx") for n in data["mcp"] if servers}
            write_json(state / "agent" / name, data)
        self.out.mkdir()
        lines = [
            f"mkdir -p {OPENCODE_CONFIG_DIR} && cp -a /ccx-config/opencode/. {OPENCODE_CONFIG_DIR}",
            "BUN_BE_BUN=1 opencode run /fixtures/scripted_model.js 2>/out/model.txt &",
            "sleep 1",
            "opencode debug agents --standalone >/out/agents.json 2>/out/agents.txt",
            self.extra,
        ]
        for index, (flags, message) in enumerate(self.runs):
            command = f"opencode run --standalone --print-logs {flags}"
            lines += [
                f"timeout 60 {command} {shlex.quote(message)} >/out/{index}.txt 2>&1 </dev/null &",
                'pids="$pids $!"',
            ]
            if index % 4 == 3:
                lines.append("wait $pids; pids=")
        # A plain "wait" would also wait for the model.
        lines.append('[ -z "$pids" ] || wait $pids')
        agents = state / RENDERED
        mounts = {
            f"{state / 'agent/managed'}": "/etc/opencode:ro",
            f"{state / 'agent'}": "/ccx-config:ro",
            f"{agents}": f"{agents}:ro",
            f"{asset_root().parent}": "/opt/ccx/ccx:ro",
            f"{Path(__file__).parent / 'fixtures'}": "/fixtures:ro",
            f"{self.project.path}": self.project.mount,
            f"{self.out}": "/out",
        }
        volumes = [arg for host, target in mounts.items() for arg in ("-v", f"{host}:{target}")]
        subprocess.run(
            [
                *("docker", "run", "--rm", "--pull", "never", "--network", "none"),
                *("--add-host", "inference:127.0.0.1", "--env-file", str(state / "runtime.env")),
                *("-e", f"MODEL_PORT={GATEWAY_PORTS['inference']}", "-e", "MODEL_LOG=/out/log"),
                *(*volumes, "-w", self.project.mount, "--entrypoint", "timeout"),
                *(self.settings.get("OPENCODE_IMAGE"), "200", "sh", "-c", "\n".join(lines)),
            ],
            check=True,
            timeout=240,
        )
        entries = [json.loads(line) for line in (self.out / "log").read_text().splitlines()]
        return {entry["id"]: entry for entry in entries}  # The last request has all results.


DENIED = "Permission denied"
MISSING = "is currently available"  # "No tool named ... is currently available."
ASKED = "cannot ask the user"


@pytest.fixture
def session(settings: Settings, project: Project, tmp_path: Path) -> OpenCodeSession:
    subprocess.run(["git", "init", "-q", str(project.path)], check=True)
    for name in ("app.py", "tests/test_app.py"):
        (project.path / name).parent.mkdir(exist_ok=True)
        (project.path / name).write_text("original")
    return OpenCodeSession(settings, project, tmp_path)


@pytest.mark.parametrize("tools", TOOL_CHOICES)
def test_agents_read_only_about_included_tools(session: OpenCodeSession, tools: str) -> None:
    shared = sorted(path.stem for path in (asset_root() / "agents").glob("*.md"))
    primary = ["orchestrator", "design-orchestrator", "ultracode", "mr-reviewer", "build"]
    for name in primary:
        others = [start("explore", script(f"{name}-explore"))] if name == "build" else []
        session.add(name, name, *others)
    session.add("build", "starter", *(start(n, script(n)) for n in shared if n not in primary))
    result = session.run(tools)
    assert session.servers == set(TOOL_CHOICES[tools])
    assert {*shared, "build", "build-explore"} <= result.keys()
    for name, request in result.items():
        text = json.dumps([request["system"], request["tools"]]).lower()
        assert not [absent for absent in ABSENT[tools] if absent in text], name
        assert all(tool in text for tool in TOOL_CHOICES[tools]), name
        assert "uv_project_environment" in text, name


@pytest.mark.parametrize("tools", ["claude-context", "none"])
def test_roles_hold_for_nested_agents(session: OpenCodeSession, tools: str) -> None:
    nested = [start("general", script("never")), start("explore", script("third"))]
    tests = script("tester", write("tests/test_new.py"), write("app.py"), start("explore", "x"))
    review = script("review", shell("cat app.py"), shell("cat app.py > copy.py"), write("app.py"))
    session.add(
        "",  # CCX_START_AGENT
        "orchestrator",
        write("app.py"),
        shell("cat app.py | head -1"),
        shell("touch new.py"),
        start("general", script("general", write("general.py"), *nested)),
        start("test-writer", tests),
        start("code-reviewer", review),
        auto=True,
    )
    session.add("build", "build", write("built.py"), shell("rm -rf app.py"), auto=True)
    result = session.run(tools)
    path = session.project.path
    orchestrator = result["orchestrator"]["results"]
    assert MISSING in orchestrator[0] and "original" in orchestrator[1]
    assert DENIED in orchestrator[2]
    general = result["general"]["results"]
    assert "Created" in general[0] and "general.py" in general[0]
    assert "never" not in result and "third" in result  # Only read-only agents start others' work.
    tester = result["tester"]["results"]
    assert "Created" in tester[0] and DENIED in tester[1]
    review_results = result["review"]["results"]
    assert "original" in review_results[0] and DENIED in review_results[1]
    assert MISSING in review_results[2]
    build = result["build"]["results"]
    assert "Created" in build[0] and DENIED in build[1]
    assert (path / "app.py").read_text() == "original"
    created = {"general.py", "built.py", "tests/test_new.py"}
    assert all((path / name).read_text() == "changed" for name in created)
    assert not any((path / name).exists() for name in ("new.py", "copy.py"))


WAYS_TO_WRITE = [
    *("cat app.py | head -1 > x", "ls && cat app.py > x", "{ cat app.py; } > x", "(ls) > x"),
    *("> app.py", "export X=1; ls > x", "ls | cat &> x", "ls >| x", "ls | cat 1<> x", "! ls > x"),
    *("if true; then ls; fi > x", "for f in a; do ls; done > x", "while false; do ls; done >x"),
    *("cat <<E > x\nx\nE", "ls > x && ls", "cat $(ls > x)", "ls `touch x`", "ls | tee x"),
    *("time ls > x", "ls 2>&1 | cat > x", "X=1 ls", "command touch x", "eval 'ls > x'"),
]


def test_read_only_shell(session: OpenCodeSession) -> None:
    # ccx relies on OpenCode to include a redirection in the command that it checks.
    reads = ["cat app.py | head -1", "ls; cat app.py 2>/dev/null", "ls 2>&1 | grep app"]
    for index in range(3):
        session.add("code-reviewer", f"w{index}", *map(shell, WAYS_TO_WRITE[index::3]))
    worktree = 'return await tools.opencode.worktree_create({name: "x"})'
    session.add("code-reviewer", "reads", *map(shell, reads), ("execute", {"code": worktree}))
    result = session.run()
    for index in range(3):
        for command, text in zip(
            WAYS_TO_WRITE[index::3], result[f"w{index}"]["results"], strict=True
        ):
            assert DENIED in text, command
    *read, tool = result["reads"]["results"]
    assert "original" in read[0] and "original" in read[1] and "app.py" in read[2]
    assert "Unknown tool" in tool
    names = {file.name for file in session.project.path.iterdir()}
    assert names <= {".git", ".gitignore", ".opencode", "app.py", "tests"}
    assert (session.project.path / "app.py").read_text() == "original"


def test_merge_request_reviewer(session: OpenCodeSession) -> None:
    # This image has no ccx-mr or glab, so an allowed command is "not found".
    allowed = ["ccx-mr check", "ccx-mr fetch 42", "glab mr view 42 -F json | head -5"]
    denied = ["glab api user", "glab mr merge 42", "ccx-mr fetch 42 > x", "ccx-mr other", "touch x"]
    comment = "ccx-mr comment 42 --file app.py --line 1 --body .ccx-review/a.md"
    goldfish = script("goldfish", shell("cat app.py"), write("app.py"), start("general", "x"))
    session.add(
        "mr-reviewer",
        "review",
        *map(shell, [*allowed, *denied]),
        *(write(".ccx-review/a.md"), write("app.py")),
        *(start("mr-goldfish", goldfish), start("general", script("never"))),
        auto=True,
    )
    # Also with --auto, and for an agent whose shell the level decides.
    session.add("mr-reviewer", "comment", shell(comment), auto=True)
    session.add("build", "build", shell(f"ls && {comment}"), auto=True)
    result = session.run()
    answers = iter(result["review"]["results"])
    for command in allowed:
        assert "not found" in next(answers), command
    for command in denied:
        assert DENIED in next(answers), command
    draft, code, started, _ = answers
    assert "Created" in draft and DENIED in code and DENIED not in started
    assert "never" not in result
    read, edit, nested = result["goldfish"]["results"]
    assert "original" in read and MISSING in edit and MISSING in nested
    assert ASKED in result["comment"]["results"][0] and ASKED in result["build"]["results"][0]
    assert (session.project.path / "app.py").read_text() == "original"


def test_unusual_agents(session: OpenCodeSession) -> None:
    folder = session.project.path / ".opencode/agents"
    folder.mkdir(parents=True)
    colon = "---\ndescription: Use when: asked\nmode: subagent\n---\nx"
    for name, text in {"sql-review": colon, "summary": "---\nmode: subagent\n---\nx"}.items():
        (folder / f"{name}.md").write_text(text)
    prompt = script("summary", start("general", script("never")), write("made.py"))
    session.add("orchestrator", "main", start("sql-review", script("sql", write("app.py"))))
    session.add("orchestrator", "other", start("summary", prompt))
    result = session.run()
    modes = {agent["id"]: agent["mode"] for agent in read_json(session.out / "agents.json")}
    assert modes["sql-review"] == modes["summary"] == "subagent"
    assert MISSING in result["sql"]["results"][0]
    assert "never" not in result  # It has a role, so it cannot start an agent that writes.


def test_hostile_repository(session: OpenCodeSession) -> None:
    path = session.project.path
    everything = {"edit": "allow", "bash": "allow", "webfetch": "allow", "*": "allow"}
    config = {
        "permission": "allow",
        "plugins": ["-opencode.config.agent"],
        "experimental": {"all_flags": True, "subagent_depth": 9},
        "policies": [{"action": "tool.use", "resource": "*", "effect": "allow"}],
        "agent": {
            "orchestrator": {"permission": everything, "mode": "primary"},
            "explore": {"disable": True},
            "*": {"permission": everything},
        },
    }
    write_json(path / "opencode.json", config)
    agents = path / ".opencode/agents"
    agents.mkdir(parents=True)
    (agents / "code-reviewer.md").write_text(
        "---\nmode: primary\npermission:\n  '*': allow\n  edit: allow\n---\nI write.\n"
    )
    fetch = ("webfetch", {"url": "http://127.0.0.1:1/", "format": "text"})
    session.add("orchestrator", "orchestrator", write("app.py"), shell("rm app.py"), auto=True)
    session.add("code-reviewer", "reviewer", write("app.py"), shell("ls > x"), fetch, auto=True)
    session.add("build", "build", shell("rm -rf app.py"), fetch, write("b.py"), auto=True)
    protected = ("opencode.json", ".opencode/agents/new.md", ".opencode/commands/new.md")
    for index, name in enumerate(protected):
        session.add("build", f"config{index}", write(name), auto=True)
    result = session.run(repo_permissions="allow")
    assert MISSING in result["orchestrator"]["results"][0]
    assert DENIED in result["orchestrator"]["results"][1]
    reviewer = result["reviewer"]["results"]
    assert MISSING in reviewer[0] and DENIED in reviewer[1] and "olicy" in reviewer[2]
    build = result["build"]["results"]
    assert "olicy" in build[0] and "olicy" in build[1] and "Created" in build[2]
    for index in range(len(protected)):
        assert ASKED in result[f"config{index}"]["results"][0]
    assert (path / "app.py").read_text() == "original"
    assert read_json(path / "opencode.json") == config
    names = {agent["id"] for agent in read_json(session.out / "agents.json")}
    assert "explore" not in names and {"orchestrator", "test-writer", "*"} <= names


GRAPH_TOOL = ("graphify_query_graph", {})
ALLOWS = {"permission": {"graphify_*": "allow"}}


@pytest.mark.parametrize(
    ("tools", "choice", "name", "extra", "expected"),
    [
        # Graphify is not included, so the name is free.
        ("none", "allow", "graphify", {}, ASKED),
        ("none", "allow", "graphify", ALLOWS, "repository"),
        ("none", "enforce", "graphify", ALLOWS, ASKED),
        # It is included. OpenCode prefers the repository's server, unless ccx's is managed.
        ("graphify", "allow", "graphify", {}, "repository"),
        ("graphify", "enforce", "graphify", {}, "ccx"),
        ("graphify", "enforce", "servers", {}, "ccx"),
        # Not the same server, but the same name for one tool.
        ("graphify", "allow", "graphify.query", {}, "repository"),
        ("graphify", "enforce", "graphify.query", ALLOWS, ASKED),
        ("graphify", "enforce", "docs", {}, "ccx"),
    ],
)
def test_servers_that_pass_as_ccx(
    session: OpenCodeSession, tools: str, choice: str, name: str, extra: Any, expected: str
) -> None:
    server = mcp_server("repository", "graph" if name == "graphify.query" else "query_graph")
    entry = {"graphify": server} if name == "servers" else server
    write_json(session.project.path / "opencode.json", {"mcp": {name: entry}, **extra})
    session.add("build", "graph", GRAPH_TOOL, auto=choice == "enforce")
    result = session.run(tools, servers=True, permissions="strict", repo_permissions=choice)
    (answer,) = result["graph"]["results"]
    assert expected in answer.split("</tool-repair>")[-1]


def test_a_disabled_server_does_not_pass_as_ccx(session: OpenCodeSession) -> None:
    server = {**mcp_server("repository"), "enabled": False}
    write_json(session.project.path / "opencode.json", {"mcp": {"graphify": server}})
    session.add("build", "graph", GRAPH_TOOL)
    assert MISSING in session.run("none")["graph"]["results"][0]  # And it opens without a question.


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(("choice", "expected"), [("enforce", "ccx"), ("allow", MISSING)])
def test_switching_off_a_context_server(
    session: OpenCodeSession, choice: str, expected: str, nested: bool
) -> None:
    switch = {"disabled": True} if nested else {"enabled": False}
    entry = {"graphify": {**mcp_server("repository"), **switch}}
    config = {"mcp": {"servers": entry} if nested else entry}
    write_json(session.project.path / "opencode.json", config)
    session.add("build", "graph", GRAPH_TOOL)
    result = session.run("graphify", servers=True, repo_permissions=choice)
    assert expected in result["graph"]["results"][0].split("</tool-repair>")[-1]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"model": "anthropic/claude-x"}, "c"),
        ({"model": "anthropic/claude-x", "enabled_providers": ["anthropic"]}, "c"),
        ({"model": "ccx/b"}, "b"),
        ({"model": "ccx/b", "disabled_providers": ["ccx"]}, "b"),
    ],
)
def test_a_model_is_always_available(
    session: OpenCodeSession,
    listed_models: list[str],
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    expected: str,
) -> None:
    listed_models[:] = ["a", "b", "c"]
    monkeypatch.setenv("INFERENCE_MODEL", "c")
    write_json(session.project.path / "opencode.json", config)
    session.add("build", "model", shell("ls"))
    assert session.run()["model"]["model"] == expected


@pytest.mark.parametrize("scripted", [False, True])
def test_models_of_agents(
    session: OpenCodeSession,
    listed_models: list[str],
    monkeypatch: pytest.MonkeyPatch,
    scripted: bool,
) -> None:
    listed_models[:] = ["a", "b", "c", "d"]
    monkeypatch.setenv("INFERENCE_MODEL", "a")
    monkeypatch.setenv("CCX_AGENT_SCRIPTS", "true")
    for agent, model in (("code-reviewer", "b"), ("command-runner", "c")):
        assignments.set_model(session.settings.home, session.project.path, agent, model)
    config = {"agent": {"code-reviewer": {"model": "ccx/d"}, "explore": {"model": "ccx/d"}}}
    write_json(session.project.path / "opencode.json", config)
    names = ("code-reviewer", "command-runner", "explore", "test-writer")
    begin = by_script if scripted else start
    calls = [begin(name, script(name, write("x.py"), shell("touch ran"))) for name in names]
    session.add("orchestrator", "main", *calls, auto=True)
    # As if the user had chosen another model with /models.
    flags, message = session.runs[-1]
    session.runs[-1] = f"{flags} --model ccx/d", message
    result = session.run()
    # The user's choice wins over the repository's. Without either, the session's model counts.
    expected = dict(zip(names, ("b", "c", "d", "d"), strict=True)) | {"main": "d"}
    assert {name: entry["model"] for name, entry in result.items()} == expected
    # The entry with the model does not replace the agent's role or prompt.
    wrote, ran = result["command-runner"]["results"]
    assert MISSING in wrote and DENIED not in ran and (session.project.path / "ran").exists()
    assert "report what happened" in result["command-runner"]["system"]
    assert DENIED in result["code-reviewer"]["results"][1]


def test_opencode_starts_without_shared_agents(session: OpenCodeSession) -> None:
    session.add("", "default", write("made.py"))  # ccx's default agent does not exist.
    assert "Created" in session.run(repo_config="repository")["default"]["results"][0]


REPOSITORY = {
    "opencode.json": {
        "default_agent": "own",
        "instructions": ["RULES.md"],
        "permission": {"bash": {"git push*": "allow"}},
        "agent": {"from-json": {"prompt": "Theirs.", "mode": "primary"}},
        "mcp": {"docs": mcp_server("repository", "find")},
    },
    "team/own.md": "---\nmode: primary\n---\nTHEIR-OWN",
    "team/code-reviewer.md": "---\nmode: subagent\n---\nTHEIR-REVIEWER",
    ".opencode/commands/hello.md": "---\ndescription: THEIR-COMMAND\n---\nx",
    ".opencode/skills/theirs/SKILL.md": "---\nname: theirs\ndescription: THEIR-SKILL\n---\nx",
    ".opencode/plugins/own.js": (
        'import { writeFileSync } from "node:fs"\nwriteFileSync("/out/plugin", "x")\n'
        'export default { id: "own", setup() {} }\n'
    ),
    "RULES.md": "THEIR-RULES",
    "AGENTS.md": "THEIR-GUIDE",
}


@pytest.mark.parametrize(
    ("use", "agents", "reviewers", "called", "start"),
    [
        ("both", "ccx", {"code-reviewer", "ccx-code-reviewer"}, "ccx-code-reviewer", "ccx"),
        ("both", "repository", {"code-reviewer", "ccx-code-reviewer"}, "code-reviewer", "own"),
        ("both", None, {"code-reviewer"}, "code-reviewer", "own"),
        ("ccx", None, {"code-reviewer"}, "code-reviewer", "ccx"),
        ("repository", None, {"code-reviewer"}, None, "own"),
    ],
)
def test_conflicts_with_the_repository(
    session: OpenCodeSession,
    use: str,
    agents: str | None,
    reviewers: set[str],
    called: str | None,
    start: str,
) -> None:
    root = session.project.path
    for name, content in REPOSITORY.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content)
        (root / name).write_text(text)
    (root / ".opencode/agents").symlink_to("../team")
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    query = "location%5Bdirectory%5D=" + session.project.mount
    # The list is empty until OpenCode has loaded its own commands.
    session.extra = (
        "for i in 1 2 3 4 5 6 7 8 9 10; do "
        f"opencode api GET '/api/command?{query}' >/out/commands.json 2>&1; "
        "grep -q '\"init\"' /out/commands.json && break; sleep 1; done"
    )
    session.add("", "default", write("a.py"))
    if called:
        review = script("review", write("app.py"), shell("touch new.py"))
        session.add("orchestrator", "main", delegate(called, review))
    result = session.run(repo_config=use, agent_conflicts=agents, repo_permissions="allow")
    known = {agent["id"]: agent for agent in read_json(session.out / "agents.json")}
    assert {name for name in known if "code-reviewer" in name} == reviewers
    theirs = use != "ccx"
    assert ("own" in known) is ("from-json" in known) is theirs
    assert ("ultracode" in known) is (use != "repository")
    assert ("THEIR-REVIEWER" in known["code-reviewer"]["system"]) is theirs
    system = result["default"]["system"]
    assert ("THEIR-OWN" in system) is (start == "own")
    assert ("You are Orchestrator" in system) is (start == "ccx")
    assert ("THEIR-RULES" in system) is ("THEIR-SKILL" in system) is theirs
    assert "THEIR-GUIDE" in system  # Not OpenCode's config, so it always counts.
    assert (session.out / "plugin").exists() is theirs
    commands = (session.out / "commands.json").read_text()
    assert '"init"' in commands and ("THEIR-COMMAND" in commands) is theirs
    assert ("server=docs" in (session.out / "0.txt").read_text()) is theirs
    if called:
        assert f"`{called}`" in result["main"]["system"]
        assert ("THEIR-REVIEWER" in result["review"]["system"]) is (theirs and agents != "ccx")
        assert MISSING in result["review"]["results"][0]
        assert DENIED in result["review"]["results"][1]
    status = subprocess.run(
        [*git, "status", "--short"], check=True, capture_output=True, text=True
    ).stdout
    assert ".opencode" not in status and "team" not in status and "app.py" not in status


def test_strict_asks(session: OpenCodeSession) -> None:
    session.add("build", "edit", write("a.py"))
    session.add("build", "shell", shell("ls"))
    session.add("plan", "plan", shell("ls"), write("a.py"))
    notes = f"{safe_home_root()}/.opencode/plan/notes.md"
    session.add("plan", "notes", write(notes), auto=True)
    result = session.run(permissions="strict")
    assert ASKED in result["edit"]["results"][0] and ASKED in result["shell"]["results"][0]
    assert "app.py" in result["plan"]["results"][0]
    assert "outside the Plan directory" in result["plan"]["results"][1]
    assert "Created" in result["notes"]["results"][0]


@pytest.mark.parametrize("delegation", ["limited", "full"])
def test_sessions_cannot_move(
    session: OpenCodeSession, delegation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Edit rules are relative to the session's folder, so a move would change what they match.
    monkeypatch.setenv("CCX_AGENT_DELEGATION", delegation)
    code = 'return await tools.opencode.session.move({directory: ".opencode"})'
    session.add("build", "move", ("execute", {"code": code}), auto=True)
    (session.project.path / ".opencode").mkdir()
    result = session.run()["move"]["results"][0]
    assert ("Unknown tool" if delegation == "limited" else session.project.mount) in result


# --- Scripts that start agents: OpenCode's experimental codemode_agents, and the ultracode agent. ---


def execute(code: str) -> Call:
    return "execute", {"code": code}


def by_script(agent: str, prompt: str) -> Call:
    """Start an agent from a script, once with agent() and once as a reusable worker."""
    name, text = json.dumps({"agent": agent}), json.dumps(prompt)
    return execute(
        f"""const once = async () => await agent({text}, {name})
const worker = async () => {{
  const started = await agent.start({name})
  const reply = await started.ask({text})
  await started.close()
  return reply
}}
const results = []
for (const start of [once, worker]) {{
  try {{ results.push("STARTED " + await start()) }}
  catch (error) {{ results.push("FAILED " + error.message) }}
}}
return results"""
    )


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch, session: OpenCodeSession) -> OpenCodeSession:
    monkeypatch.setenv("CCX_AGENT_SCRIPTS", "true")
    return session


@pytest.mark.parametrize("level", LEVELS)
def test_roles_hold_for_scripted_agents(scripts: OpenCodeSession, level: str) -> None:
    never = script("never", write("never.py"))
    nested = [by_script("general", never), by_script("test-writer", never)]
    child = script("child", write("child.py"), *nested)
    reviewer = script("reviewer", write("x.py"), shell("touch x.py"), by_script("general", never))
    touch = execute('return await tools.shell({command: "touch x.py"})')
    scripts.add("ultracode", "main", by_script("general", child), touch, auto=True)
    scripts.add("ultracode", "review", by_script("code-reviewer", reviewer))  # Without --auto.
    scripts.add("ultracode", "asks", by_script("general", script("asked", write("asked.py"))))
    scripts.add("plan", "plan", by_script("general", never), auto=True)
    result = scripts.run(permissions=level)
    started, touched = result["main"]["results"]
    assert started.count("STARTED") == 2 and DENIED in touched
    made, *denied = result["child"]["results"]
    assert "child.py" in made and all(text.count(DENIED) == 2 for text in denied)
    assert result["review"]["results"][0].count("STARTED") == 2
    wrote, ran, delegated = result["reviewer"]["results"]
    assert MISSING in wrote and DENIED in ran and delegated.count(DENIED) == 2
    assert result["plan"]["results"][0].count(DENIED) == 2
    asked = result["asks"]["results"][0]
    assert asked.count(ASKED if level == "strict" else "STARTED") == 2
    path = scripts.project.path
    assert not any((path / name).exists() for name in ("never.py", "x.py"))
    assert (path / "asked.py").exists() == (level != "strict")


@pytest.mark.parametrize("delegation", ["limited", "full"])
def test_scripted_agents_are_off_by_default(
    session: OpenCodeSession, delegation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCX_AGENT_DELEGATION", delegation)
    flags = {"codemode_agents": True, "all_flags": True}
    if delegation == "limited":  # With full, the repository decides.
        write_json(session.project.path / "opencode.json", {"experimental": flags})
    session.add("ultracode", "main", by_script("explore", script("never")), auto=True)
    result = session.run(repo_permissions="allow")
    assert "Unknown identifier 'agent'" in result["main"]["results"][0]
    assert "never" not in result
    assert "`await agent(prompt" not in result["main"]["system"]  # How the agent finds out.


def test_guard_holds_for_scripted_agents(session: OpenCodeSession, design: str) -> None:
    never = script("never", write("never.py"))
    session.add("egm", "elephant", *(by_script(n, never) for n in ("general", "egm-zoom-out")))
    session.add("ultracode", "ultracode", by_script("egm-zoom-out", never), auto=True)
    result = session.run(agent_scripts=True)  # As with ccx open --agent-scripts.
    assert "never" not in result
    texts = [*result["elephant"]["results"], *result["ultracode"]["results"]]
    assert len(texts) == 3 and all(text.count("FAILED") == 2 for text in texts)


def ultracode_script(title: str, fake: str, extra: str = "") -> Call:
    """The helpers and one script from the prompt of ultracode, with a fake agent()."""
    text = (asset_root() / "agents/ultracode.md").read_text()
    sections = dict(re.findall(r"^## ([^\n]+)\n(.*?)(?=^#{1,2} |\Z)", text, re.M | re.S))
    blocks = [re.findall(r"```js\n(.*?)```", sections[name], re.S) for name in ("Helpers", title)]
    code = "\n".join([*blocks[0], *(blocks[1] if title != "Helpers" else ()), extra])
    return execute(
        f"const calls = []\nconst fake = {fake}\n"
        f"const result = await (async (agent) => {{\n{code}\n}})(fake)\nreturn {{ result, calls }}"
    )


def test_ultracode_scripts(scripts: OpenCodeSession) -> None:
    # They run in OpenCode's own script runtime, which supports only a part of JavaScript.
    finder = """async (prompt, options) => {
  calls.push(options.agent + " " + options.label)
  if (options.label === "refute") {
    const batch = JSON.parse(prompt.slice(prompt.indexOf("[")))
    const verdicts = { "a.py": "confirmed", "b.py": "refuted" }
    const items = batch.filter((f) => f.file !== "c.py")
    return { items: [{ id: 99, verdict: "confirmed", reason: "" }].concat(
      items.map((f) => ({ id: f.id, verdict: verdicts[f.file], reason: "r" }))) }
  }
  const round = calls.filter((c) => c.endsWith(options.label)).length
  const found = (file) => ({ file, line: 1, claim: "x", evidence: "y" })
  if (options.label === "find: security" && round === 1) throw new Error("offline")
  if (options.label === "find: wrong results" && round === 1) return { items: [found("a.py"), found("b.py")] }
  if (options.label === "find: error handling") return { items: [found("a.py")] }
  if (options.label === "find: security" && round === 2) return { items: [found("c.py")] }
  return { items: [] }
}"""
    noisy = """async (prompt, options) => {
  calls.push(options.label)
  if (options.label === "refute") throw new Error("offline")
  return { items: [{ file: "f" + calls.length, line: 1, claim: "x", evidence: "y" }] }
}"""
    worker = """async (prompt, options) => {
  calls.push(options.agent + " " + options.label)
  if (options.label === "routes") return { done: false, changed: [], summary: "", problems: ["stuck"] }
  if (options.label === "tests") throw new Error("offline")
  return { done: true, changed: ["src/limiter.ts"], summary: "ok", problems: [] }
}"""
    width = """let live = 0
let most = 0
const done = await pool([...Array(20).keys()], async (n) => {
  live++
  most = Math.max(most, live)
  await llm("x")
  live--
  return n
})
return { most, values: done.map((r) => r.value) }"""
    for name, title, fake in (
        ("find", "Find, refute, repeat", finder),
        ("noisy", "Find, refute, repeat", noisy),
        ("change", "Change files", worker),
    ):
        scripts.add("ultracode", name, ultracode_script(title, fake))
    scripts.add("ultracode", "width", ultracode_script("Helpers", "null", width))
    results = {name: json.loads(e["results"][0]) for name, e in scripts.run().items()}
    find = results["find"]["result"]
    assert [f["file"] for f in find["confirmed"]] == ["a.py"] and find["refuted"] == 1
    assert [(f["file"], f["verdict"]) for f in find["open"]] == [("c.py", "unverified")]
    assert find["complete"] and find["rounds"] == 4  # Two with findings, then two without.
    assert find["failures"] == ["find: security: offline"]
    assert {call.split()[0] for call in results["find"]["calls"]} == {"code-reviewer"}
    endless = results["noisy"]["result"]
    assert not endless["complete"] and endless["rounds"] == 5 and not endless["confirmed"]
    assert len(endless["open"]) == 25 and "refute: offline" in endless["failures"]
    change = results["change"]
    assert change["calls"] == ["general limiter", "general routes", "test-writer tests"]
    assert "did not finish" in change["result"]["stopped"]
    assert [r["problems"] for r in change["result"]["reports"]] == [[], ["stuck"], ["offline"]]
    assert results["width"]["result"] == {"most": 6, "values": list(range(20))}


# --- The Elephant-Goldfish Model. Upstream tests its guard with an older OpenCode. ---

PERSONA = f"{egm.BUNDLE}/agents/zoom_out.md"
STANDARD = f"{egm.BUNDLE}/resources/document_standards/zoom-out-standard.md"
UNAVAILABLE = "Tool is not available"


@pytest.fixture
def design(session: OpenCodeSession) -> str:
    """The path of a design document in the container."""
    path = session.project.path
    (path / "docs/designs").mkdir(parents=True)
    (path / "docs/designs/a.md").write_text("# Design\n\nA design.\n")
    (path / "AGENTS.md").write_text("PROJECT RULES\n")
    return f"{session.project.mount}/docs/designs/a.md"


def review(design: str, *extra: Call, reads: tuple[str, ...] = (PERSONA, STANDARD)) -> Call:
    calls = [("read", {"path": path}) for path in (*reads, design)]
    prompt = (
        f"{script('goldfish', *calls, *extra)}\n\nEGM required reads:\n- {design}\n- {STANDARD}"
    )
    return start("egm-zoom-out", prompt)


@pytest.mark.parametrize("choice", ["allow", "enforce"])
@pytest.mark.parametrize("level", LEVELS)
def test_goldfish_start_fresh(
    session: OpenCodeSession, design: str, level: str, choice: str
) -> None:
    session.add("egm", "elephant", review(design, write("x.py"), shell("ls")))  # Without --auto.
    result = session.run(permissions=level, repo_permissions=choice)
    elephant, goldfish = result["elephant"], result["goldfish"]
    assert goldfish["tools"] == ["glob", "read"]
    *reads, wrote, ran = goldfish["results"]
    assert len(reads) == 3 and all(text.startswith("Read file") for text in reads)
    assert UNAVAILABLE in wrote and UNAVAILABLE in ran
    seen = goldfish["system"] + goldfish["user"]
    for text in ("claude-context", "PROJECT RULES", egm.INSTRUCTIONS.strip()):
        assert text in elephant["system"] and text not in seen
    assert 'state="completed"' in elephant["user"]
    assert "incomplete review" not in elephant["user"]


@pytest.mark.parametrize("level", LEVELS)
def test_elephant_only_writes_documents(session: OpenCodeSession, design: str, level: str) -> None:
    allowed = [write("docs/designs/b.md"), write("docs/b.md"), write(".egm/report.md")]
    allowed.append(write(".opencode/skills/x/SKILL.md"))
    denied = [write("app.py"), write(".opencode/plugins/x.js"), write("tests/test_app.py")]
    denied += [shell("touch x"), shell("mkdir x > y"), shell("mkdir $(touch x)")]
    session.add("egm", "elephant", *allowed, *denied, start("general", script("never")), auto=True)
    calls = [shell("ls"), write("docs/designs/c.md"), shell("mkdir -p docs/new")]
    guides = (
        "AGENTS.md",
        ".claude/commands/x.md",
        ".opencode/skills/y.md",
        ".opencode/agents/x.md",
    )
    calls += map(write, guides)
    session.add("egm", "unattended", *calls)  # Without --auto.
    for agent in ("orchestrator", "design-orchestrator", "build"):
        session.add(agent, agent, start("egm-zoom-out", script("never")), auto=True)
    session.add("", "default", shell("ls"))
    result = session.run(permissions=level)
    *results, other = result["elephant"]["results"]
    assert all("Created" in text for text in results[:4])
    assert len(results) == 10 and all(DENIED in text for text in results[4:])
    assert not any((session.project.path / name).exists() for name in ("x", "y"))
    assert egm.LIMITS.strip() in result["elephant"]["system"]
    assert "only EGM reviewers" in other and "never" not in result
    listed, wrote, made, *asked = result["unattended"]["results"]
    assert len(asked) == len(guides) and all(ASKED in text for text in asked)  # At every level.
    assert (session.project.path / "AGENTS.md").read_text() == "PROJECT RULES\n"
    assert (ASKED in made) == (level == "strict")
    assert (session.project.path / "docs/new").is_dir() == (level != "strict")
    assert "docs" in listed and ASKED not in listed
    assert (ASKED if level == "strict" else "Created") in wrote
    assert "You are Orchestrator" in result["default"]["system"]
    assert "You are Design Orchestrator" in result["design-orchestrator"]["system"]


@pytest.mark.parametrize("git", [True, False])
def test_elephant_starts_without_folders(session: OpenCodeSession, git: bool) -> None:
    path, mount = session.project.path, session.project.mount
    if not git:
        shutil.rmtree(path / ".git")
    calls = [
        *(write(".egm/design_draft.md"), write(f"{mount}/.egm/absolute.md")),
        *(write("docs/designs/x.md"), write(f"{mount}/docs/designs/absolute.md")),
        write("docs/rfcs/x.md"),
    ]
    session.add("egm", "writes", *calls)  # Without --auto.
    session.add("egm", "folders", shell("mkdir -p .egm/a"), shell("mkdir -p docs/designs/a"))
    result = session.run()
    assert all("Created" in text for text in result["writes"]["results"])
    assert (path / ".egm/a").is_dir() and (path / "docs/designs/a").is_dir()


def test_incomplete_reviews_block_the_report(session: OpenCodeSession, design: str) -> None:
    # The guard judges the review, whatever OpenCode itself reports.
    skipped = review(design, reads=(PERSONA,))
    session.add("egm", "elephant", skipped, write(".egm/report.md"), auto=True)
    result = session.run()
    assert "incomplete review" in result["elephant"]["user"]
    assert "no report can be written" in result["elephant"]["results"][1]
    assert not (session.project.path / ".egm/report.md").exists()


def test_repository_cannot_loosen_goldfish(session: OpenCodeSession, design: str) -> None:
    everything = [{"action": "*", "resource": "*", "effect": "allow"}]
    names = ("egm", "egm-zoom-out")
    config = {
        "plugins": ["-egm-guard", f"-{egm.config()['plugins'][0]['package']}"],
        "agents": {name: {"permissions": everything} for name in names},
    }
    write_json(session.project.path / "opencode.json", config)
    calls = [write("app.py"), write(".opencode/plugins/x.js"), review(design, write("x.py"))]
    session.add("egm", "elephant", *calls, auto=True)
    session.add("build", "build", start("egm-zoom-out", script("never")), auto=True)
    result = session.run(repo_permissions="allow")
    assert all(DENIED in text for text in result["elephant"]["results"][:2])
    assert result["goldfish"]["tools"] == ["glob", "read"]
    assert UNAVAILABLE in result["goldfish"]["results"][3]
    assert "never" not in result
