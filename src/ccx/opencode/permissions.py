"""Permission levels and agent roles, turned into OpenCode rules.

A level says how much is asked; a role says what an agent is for. Role rules go into OpenCode's
managed settings, which load last. They only tighten the level, except that a read-only shell
runs its reading commands without a question. Checked against OpenCode 2.6.7; see docs/architecture.md.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from ccx.config import LEVELS, safe_home_root
from ccx.context.graph.serve import READ_TOOLS
from ccx.errors import CcxError
from ccx.opencode import egm
from ccx.opencode.overrides import (
    AGENT_FOLDERS,
    RANK,
    Rule,
    covers,
    decide,
    legacy_rules,
    matches,
    overlap,
)
from ccx.project import CONTEXT_TOOLS
from ccx.runtime.merge_request import SCRATCH

ROLES_FILE = "roles.yaml"
ROLE_NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")
# Used when a repository has no test files yet.
DEFAULT_TESTS = ("tests/*", "test/*", "*/tests/*", "*/test/*")
# OpenCode config that could change the rules of a running session, or run commands without a rule:
# OpenCode runs the shell parts of a command file without checking any permission.
PROTECTED = (
    "opencode.json*",
    ".opencode/opencode.json*",
    *(
        f".opencode/{folder}/*"
        for folder in (*AGENT_FOLDERS, "plugin", "plugins", "command", "commands")
    ),
)
# Moves the running session to another folder without asking. Edit rules are relative to the
# session's folder, so they would no longer match.
MOVE_TOOL = "opencode_session_move"
# Does not ask either, so it is denied where "git worktree" would be denied or every command asks.
WORKTREE_TOOL = "opencode_worktree_create"
COMMENT = "ccx-mr comment *"  # Posts to GitLab.

# --- Levels ---

Effects = tuple[str, str, str]  # In the order of LEVELS: strict, standard, open.
ALLOW: Effects = ("allow", "allow", "allow")
WORK: Effects = ("ask", "allow", "allow")
CHANGE: Effects = ("ask", "ask", "allow")
ASK: Effects = ("ask", "ask", "ask")
DENY: Effects = ("deny", "deny", "deny")


def _git(effects: Effects, *commands: str) -> list[tuple[str, str, Effects]]:
    # The first form also matches "git push>log". The second covers options before the command, such
    # as "git -C folder push"; there, "push*" would also match file names in other commands.
    return [
        ("bash", pattern, effects)
        for command in commands
        for pattern in (
            f"git {command[:-2]}*" if command.endswith(" *") else f"git {command}",
            f"git -* {command}",
        )
    ]


# One table for all levels, so that none can be looser than a stricter one. Within a tool, the last
# match wins: general rows first. The names are those of OpenCode's "permission" key.
TABLE: tuple[tuple[str, str, Effects], ...] = (
    ("*", "*", WORK),
    *((name, "*", ALLOW) for name in ("glob", "grep", "question", "skill", "todowrite")),
    ("read", "*", ALLOW),
    ("read", "*.env", CHANGE),
    ("read", "*.env.*", CHANGE),
    ("read", "*.env.example", ALLOW),
    ("webfetch", "*", DENY),
    ("websearch", "*", DENY),
    # Reviewers read their own instructions there. The files are part of the image.
    ("external_directory", f"{egm.BUNDLE}/*", ALLOW),
    ("claude-context_search_code", "*", ALLOW),
    ("claude-context_get_indexing_status", "*", ALLOW),
    ("claude-context_index_codebase", "*", ALLOW),
    ("claude-context_clear_index", "*", ASK),
    ("graphify_*", "*", ASK),
    *((f"graphify_{name}", "*", ALLOW) for name in READ_TOOLS),
    ("bash", "*", WORK),
    # Commands that change state.
    *_git(
        CHANGE,
        *(
            f"{command} *"
            for command in (
                "add am apply bisect checkout cherry-pick commit config fast-import gc merge mv "
                "notes prune pull reflog replace restore revert rm reset stash submodule switch "
                "symbolic-ref tag worktree"
            ).split()
        ),
        "branch -*",
    ),
    *(
        ("bash", f"git {command}*", WORK)
        for command in ("branch --show-current", "branch --list", "merge-base")
    ),
    *(("bash", command, CHANGE) for command in ("rm *", "dd *", "eval *", "find * -delete*")),
    # Commands that can lose work, or publish it.
    *_git(
        ASK,
        "push *",
        "reset*--hard*",
        "clean *",
        "rebase *",
        "commit*--amend*",
        "filter-*",
        *(f"branch {option}*" for option in ("-D", "-f", "--force", "* -D", "* --force")),
        *(f"checkout {target}" for target in ("-- *", "* -- *", ".*", "* .", "-f*", "--force*")),
        *(f"switch {option}*" for option in ("-f", "--force", "--discard-changes")),
        "restore *",
        "stash drop*",
        "stash clear*",
        "reflog expire*",
        "update-ref *",
    ),
    # Merge requests. "glab api" and others can change GitLab, as far as the gateway allows.
    ("bash", "glab *", ASK),
    *(("bash", f"glab mr {command} *", WORK) for command in ("list", "view", "diff")),
    ("bash", "ccx-mr *", ASK),
    *(("bash", f"ccx-mr {command} *", WORK) for command in ("check", "fetch")),
    # Recursive, forced deletion in its usual spellings, and scripts piped into a shell. OpenCode
    # checks each command of a pipe by itself, so the shell at the end is a bare "sh".
    *(
        ("bash", command, DENY)
        for command in (
            *(f"rm -{flags}*" for flags in ("rf", "fr", "Rf", "fR", "rvf", "vrf")),
            *(f"rm * -{flags}*" for flags in ("rf", "fr", "Rf", "fR")),
            *(f"rm -{first}* -{second}*" for first, second in ("rf", "fr", "Rf", "fR")),
            "rm *--recursive*--force*",
            "rm *--force*--recursive*",
            "rm -r*--force*",
            "rm --force* -r*",
            *(
                f"{shell}{options}"
                for shell in ("sh", "bash", "/bin/sh", "/bin/bash")
                for options in ("", " -", " -?", " -??", " -s*")
            ),
        )
    ),
)


def permission_rules(
    level: str, readers: Sequence[str] = (), trusted: Collection[str] = CONTEXT_TOOLS
) -> dict[str, Any]:
    """The rules of a level, in the format of OpenCode's "permission" key.

    readers are the agents that cannot change anything, so every level may start them. trusted are
    the context tools whose names only ccx's own servers use. For the others, a repository may
    bring a server with that name, so every call asks.
    """
    others = [tool for tool in CONTEXT_TOOLS if tool not in trusted]
    table = [row for row in TABLE if not row[0].startswith(tuple(f"{tool}_" for tool in others))]
    table += [(f"{tool}_*", "*", ASK) for tool in others]
    # Validation guarantees a known level; the fallback is defensive only.
    column = LEVELS.index(level) if level in LEVELS else LEVELS.index("standard")
    starts = (
        ("task", "*", WORK),
        *(("task", name, ALLOW) for name in (*readers, *egm.reviewers())),
    )
    tools: dict[str, dict[str, str]] = {}
    for tool, resource, effects in (*table, *starts):
        entries = tools.setdefault(tool, {})
        entries.pop(resource, None)  # A repeated row counts at its last position.
        entries[resource] = effects[column]
    return {
        tool: entries["*"] if entries.keys() == {"*"} else entries
        for tool, entries in tools.items()
    }


def protected_policies(level: str) -> list[dict[str, str]]:
    """OpenCode policies that every level adds to its rules.

    A denied "experimental.tool.auto" always asks, without "Allow always". In strict, approvals
    for edits and reads are not saved, because OpenCode saves them for every file.
    """
    statements = [("experimental.tool.auto", f"edit:{path}") for path in PROTECTED]
    # The user confirms each comment, since others see it.
    statements.append(("experimental.tool.auto", f"shell:{COMMENT}"))
    if level == "strict":
        statements += [("experimental.permission.save", f"{name}:*") for name in ("edit", "read")]
    return [
        {"action": action, "resource": resource, "effect": "deny"}
        for action, resource in statements
    ]


# --- Roles ---


@dataclass(frozen=True)
class Role:
    """What an agent may do at most. A level or the agent's own rules can only be stricter."""

    name: str
    edit: bool | Literal["tests"] | tuple[str, ...] = False  # Or only the files listed.
    shell: Literal["level", "read-only"] = "read-only"
    start: Literal["any", "read-only", "none"] = "none"  # Which agents it may start.
    commands: tuple[str, ...] = ()  # What a read-only shell also runs, as the level allows.
    ask: tuple[str, ...] = ()  # Files that instruct agents, which it edits only after a question.

    @property
    def read_only(self) -> bool:
        return self.edit is False and self.shell == "read-only"

    def starts(self, mode: str, limited: bool) -> str:
        """Which agents an agent with this role and mode may start."""
        if not limited or mode == "primary":
            return self.start
        return "read-only" if self.start == "any" else "none"  # The second level only reads.

    def describe(self, mode: str = "primary", limited: bool = False) -> str:
        if isinstance(self.edit, bool):
            edits = "edits as the level allows" if self.edit else "no edits"
        else:
            edits = f"edits {'test files' if self.edit == 'tests' else ', '.join(self.edit)} only"
        if self.ask:
            edits += ", asks before files that instruct agents"
        shell = "shell as the level allows" if self.shell == "level" else "read-only shell"
        if self.commands:
            shell += f" and {', '.join(command.removesuffix(' *') for command in self.commands)}"
        starts = {"any": "any agent", "read-only": "read-only agents", "none": "no agents"}
        return f"{edits}; {shell}; starts {starts[self.starts(mode, limited)]}"


ROLES = {
    role.name: role
    for role in (
        Role("coordinator", start="any"),
        Role("reviewer", start="read-only"),
        Role("tester", edit="tests", shell="level", start="read-only"),
        Role("implementer", edit=True, shell="level", start="any"),
        # Models often create a folder before they write a file there.
        Role("designer", egm.FILES, start="any", commands=("mkdir *",), ask=egm.GUIDES),
        Role("command-runner", shell="level"),
        Role(
            "mr-reviewer",
            (f"{SCRATCH}/*",),
            start="read-only",
            commands=(
                *(f"glab mr {command} *" for command in ("list", "view", "diff")),
                *("ccx-mr check *", "ccx-mr fetch *", COMMENT),
            ),
        ),
    )
}
# Agents that ccx ships, and OpenCode's built-in ones.
AGENT_ROLES = {
    "orchestrator": "coordinator",
    "design-orchestrator": "coordinator",
    "ultracode": "coordinator",
    # Upstream's guard limits the agents that it may start to its reviewers.
    egm.AGENT: "designer",
    "code-reviewer": "reviewer",
    "test-writer": "tester",
    "command-runner": "command-runner",
    "mr-reviewer": "mr-reviewer",
    "mr-goldfish": "reviewer",
    "build": "implementer",
    "general": "implementer",
    "plan": "reviewer",
    "explore": "reviewer",
}


def check_pattern(pattern: Any) -> str:
    """A file pattern that is safe in OpenCode's config, which replaces {env:} and {file:}."""
    if (
        not isinstance(pattern, str)
        or not re.fullmatch(r"[^\x00-\x1f\x7f{}\\]{1,200}", pattern)
        or pattern != pattern.strip()
        or pattern.startswith(("/", "~"))
        or ".." in pattern.split("/")
    ):
        raise CcxError(
            f"Invalid file pattern {pattern!r}. Use a path relative to the repository, such as "
            '"docs/*" or "*.md"; * also matches subfolders.'
        )
    return pattern


def load_roles(home: Path) -> dict[str, Role]:
    """The built-in roles and those in roles.yaml. A key that is left out means the strictest."""
    path = home / ROLES_FILE
    if not path.is_file():
        return dict(ROLES)
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
        raise CcxError(f"Cannot read {path}: {exc}") from None
    if not isinstance(data, dict | None):
        raise CcxError(f"{path} must map role names to their limits.")
    return ROLES | {str(name): _role(path, name, limits) for name, limits in (data or {}).items()}


def _role(path: Path, name: Any, limits: Any) -> Role:
    def fail(problem: str) -> CcxError:
        return CcxError(f"{path}, role {name!r}: {problem}")

    if not isinstance(name, str) or not ROLE_NAME.fullmatch(name):
        raise fail("use lowercase letters, digits and hyphens, starting with a letter.")
    if name in ROLES:
        raise fail("this is a built-in role; choose another name.")
    if not isinstance(limits, dict) or not limits.keys() <= {"edit", "shell", "start_agents"}:
        raise fail("the keys are edit, shell and start_agents.")
    edit = limits.get("edit", False)
    if isinstance(edit, list) and edit:
        try:
            edit = tuple(check_pattern(item) for item in edit)
        except CcxError as exc:
            raise fail(str(exc)) from None
    elif not isinstance(edit, bool) and edit != "tests":
        raise fail("edit must be true, false, tests or a list of file patterns.")
    shell = limits.get("shell", "read-only")
    if shell not in ("level", "read-only"):
        raise fail("shell must be level or read-only.")
    start = limits.get("start_agents", False)
    if start is not True and start is not False and start != "read-only":
        raise fail("start_agents must be true, false or read-only.")
    if start == "read-only":
        return Role(name, edit, shell, "read-only")
    return Role(name, edit, shell, "any" if start else "none")


@dataclass(frozen=True)
class Member:
    """An agent with its role, the rules that it brings itself, and the user's model for it."""

    name: str
    role: Role
    mode: str = "primary"
    rules: tuple[Rule, ...] = ()
    model: str = ""  # Without one, a subagent uses the model of the session that starts it.


@dataclass(frozen=True)
class Team:
    """The agents of a session. common holds the repository's rules for every agent."""

    members: tuple[Member, ...]
    common: tuple[Rule, ...] = ()
    tests: tuple[str, ...] = DEFAULT_TESTS

    @property
    def readers(self) -> tuple[str, ...]:
        """Agents that cannot change anything. OpenCode never starts a primary agent."""
        return tuple(m.name for m in self.members if m.role.read_only and m.mode != "primary")

    @property
    def models(self) -> dict[str, str]:
        return {member.name: member.model for member in self.members if member.model}

    def rules(self, level: str, limited: bool = True) -> dict[str, list[Rule]]:
        """What each agent's role adds to the level's rules."""
        return {
            member.name: rules
            for member in self.members
            if (rules := _role_rules(member, self, level, limited))
        }


BUILTIN_MODES = {
    "build": "primary",
    "plan": "primary",
    "general": "subagent",
    "explore": "subagent",
}
BUILTIN_TEAM = Team(
    tuple(Member(name, ROLES[AGENT_ROLES[name]], mode) for name, mode in BUILTIN_MODES.items())
)

# Commands that a read-only shell allows, at every level. None can write a file by itself.
PRINT_COMMANDS = (
    *(
        f"git{pager} {command}"
        for pager in ("", " --no-pager")
        for command in ("diff", "log", "show")
    ),
    *("git blame", "cat", "head", "tail", "grep"),
)
READ_COMMANDS = (
    *(f"{command} *" for command in PRINT_COMMANDS),
    *(f"git {command} *" for command in ("status", "ls-files", "rev-parse", "merge-base")),
    "git branch --show-current",  # Without options: another one could make it change a branch.
    *("ls *", "pwd *", "wc *"),
)
# How the commands that print files name a .env file. "*.env*" would also match "os.environ".
ENV_FILES = (
    *(
        f"{command} {file}"
        for command in PRINT_COMMANDS
        for file in (".env*", "* .env*", "*/.env*", "*:.env*")
    ),
    *("cat *.env", "head *.env", "tail *.env"),
)
# Redirections that write no file. OpenCode includes a redirection in the command it checks.
HARMLESS = ("2>/dev/null", "2>&1")
WRITES = ("*>*>*", "*<(*", "*--output*", "*--ext-diff*", "*--textconv*")


def _strictest(*effects: str) -> str:
    return max(effects, key=RANK.__getitem__)


def _hold(grants: Sequence[Rule], own: Sequence[Rule]) -> list[Rule]:
    """grants, each limited to what the agent's and the repository's own rules allow.

    The last own rule that covers a whole grant counts for it. Later, narrower ones follow it, so
    a "tests/golden/*: deny" survives a grant for "tests/*". If ccx cannot express what both match,
    the result is stricter than necessary, never looser.
    """
    result: list[Rule] = []
    narrower: dict[tuple[int, str], Rule] = {}
    for grant in grants:
        effect = grant.effect  # The least strict one for the rules before the current one.
        for index, rule in reversed(list(enumerate(own))):
            if not matches(grant.action, rule.action):
                continue
            if covers(rule.resource, grant.resource):
                effect = _strictest(effect, rule.effect)
                break
            shared = overlap(rule.resource, grant.resource)
            if shared is None and rule.effect == "ask":
                effect = _strictest(effect, "ask")
            elif shared is None and rule.effect == "deny":
                shared = (rule.resource,)  # Denying more than the grant is harmless here.
            for resource in shared or ():
                # OpenCode would replace {env:NAME} in its managed settings; "?" matches a "{".
                resource = resource.replace("{", "?")
                narrower[index, resource] = Rule(
                    grant.action, resource, _strictest(rule.effect, effect)
                )
        result.append(Rule(grant.action, grant.resource, effect))
    # No rule here is looser than the grants, so one that is as loose changes something only after a
    # stricter one.
    least = min((RANK[grant.effect] for grant in grants), default=0)
    stricter = any(RANK[rule.effect] > least for rule in result)
    for key in sorted(narrower):
        stricter = stricter or RANK[narrower[key].effect] > least
        if stricter:
            result.append(narrower[key])
    return result


def _role_rules(member: Member, team: Team, level: str, limited: bool) -> list[Rule]:
    role, own = member.role, [*team.common, *member.rules]
    ours = legacy_rules(permission_rules(level))

    def grant(action: str, resource: str) -> Rule:
        return Rule(action, resource, decide(ours, action, resource).effect)

    rules = [Rule(MOVE_TOOL, "*", "deny")] if limited else []
    if role.shell == "read-only" or decide(ours, "shell", "x").effect == "ask":
        rules.append(Rule(WORKTREE_TOOL, "*", "deny"))
    if role.edit is not True:
        files = team.tests if role.edit == "tests" else role.edit or ()
        rules += [Rule("edit", "*", "deny"), *_hold([grant("edit", file) for file in files], own)]
        if member.name == "plan":  # OpenCode's planner keeps its own notes, outside the project.
            rules.append(grant("edit", f"{safe_home_root()}/.opencode/plan/*"))
    rules += _hold([Rule("edit", file, "ask") for file in role.ask], own)
    if role.shell == "read-only":
        extra = [grant("shell", command) for command in role.commands]
        rules += _read_only_shell(decide(ours, "read", ".env").effect, own, extra)
    start = role.starts(member.mode, limited)
    if start != "any":
        names = team.readers if start == "read-only" else ()
        rules.append(Rule("subagent", "*", "deny"))
        rules += _hold([Rule("subagent", name, "allow") for name in names], own)
    return rules


def _read_only_shell(env: str, own: Sequence[Rule], extra: Sequence[Rule] = ()) -> list[Rule]:
    def allowed(ending: str = "") -> list[Rule]:
        def grants(commands: Sequence[str], effect: str) -> list[Rule]:
            gap = {command: " " if ending and command[-1] != "*" else "" for command in commands}
            return [Rule("shell", f"{c}{gap[c]}{ending}", effect) for c in commands]

        rules = _hold(grants(READ_COMMANDS, "allow"), own)
        for rule in extra:
            rules += _hold(grants([rule.resource], rule.effect), own)
        return rules if env == "allow" else rules + _hold(grants(ENV_FILES, env), own)

    return [
        Rule("shell", "*", "deny"),
        *allowed(),
        Rule("shell", "*>*", "deny"),
        *(rule for ending in HARMLESS for rule in allowed(ending)),
        *(Rule("shell", pattern, "deny") for pattern in WRITES),
    ]


def native(rules: Sequence[Rule]) -> list[dict[str, str]]:
    """Rules in the format of OpenCode's "permissions" key."""
    return [{"action": r.action, "resource": r.resource, "effect": r.effect} for r in rules]
