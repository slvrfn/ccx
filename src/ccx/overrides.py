"""Read a repository's OpenCode config, and find where it loosens ccx's rules. Reads only.

OpenCode adds the repository's rules after ccx's rules and uses the last match, then does the
same for each agent's own rules. Its managed policies can only tighten that result, so they are
how ccx locks its denials and, on request, its questions. Checked against OpenCode 2.6.7; see
docs/architecture.md.
"""

import hashlib
import json
import os
import re
import secrets
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml

from ccx.project import CONTEXT_TOOLS

RepoPermissions = Literal["enforce", "allow", "cancel"]
RECORD = "repo-permissions.json"
RANK = {"allow": 0, "ask": 1, "deny": 2}
CONFIG_NAMES = ("opencode.json", "opencode.jsonc")
AGENT_FOLDERS = ("agent", "agents", "mode", "modes")
MAX_SIZE = 1024 * 1024
# Stands for any text in examples. Random, so that a repository cannot make an exception for it.
FILLER = f" {secrets.token_hex(4)}"
STRING = r'"(?:\\.|[^"\\])*"'
# OpenCode renames these in its older config format only.
RENAMED = {
    "write": "edit",
    "patch": "edit",
    "apply_patch": "edit",
    "task": "subagent",
    "bash": "shell",
}
# A file that uses any of these is read in the newer format, whatever else it contains.
NATIVE_KEYS = {"permissions", "request", "system", "disabled"}
RULE_KEYS = ("permission", "permissions", "tools", "disable", "disabled")
# An agent entry without any of these, such as one that only sets a model, changes no behavior.
BEHAVIOR_KEYS = {*RULE_KEYS, "prompt", "system", "mode", "description"}
# Other names could act as a pattern or variable in OpenCode's managed settings.
PLAIN_NAME = re.compile(r"[\w-][\w.-]*(/[\w-][\w.-]*)*", re.ASCII)


class Unreadable(Exception):
    """The file may contain rules, but ccx cannot tell what OpenCode makes of them."""

    def __init__(self, reason: str, layers: Sequence["Layer"] = ()) -> None:
        super().__init__(reason)
        self.layers = layers  # What is certain nevertheless.


@dataclass(frozen=True)
class Rule:
    action: str
    resource: str
    effect: str
    source: str = ""


@dataclass(frozen=True)
class Layer:
    """Rules from one place: for every agent (agent is None) or for one."""

    agent: str | None
    rules: tuple[Rule, ...] = ()
    disabled: bool = False
    mode: str | None = None
    description: str = ""
    source: str = ""
    redefines: bool = True  # Changes what the agent does, not only its model.
    prompt: bool = False  # Replaces the agent's prompt, so it is another agent with that name.
    clear: bool = True  # False if the file could not be understood.
    mine: bool = False  # The user's own shared agent, not the repository's.
    servers: tuple[str, ...] = ()  # MCP servers. Only a config file for every agent has them.
    off: tuple[str, ...] = ()  # MCP servers that it switches off.


@dataclass(frozen=True)
class Overrides:
    """Repository config that conflicts with ccx's rules or servers. Lines are ready to print."""

    mode: str
    lines: tuple[str, ...]
    digest: str
    certain: bool = True  # False if every line is a file that cannot be checked
    servers: tuple[str, ...] = ()  # MCP servers that can pass as ccx's, or switch one off
    looser: bool = True  # False if the only conflict is a server of ccx that is switched off

    def describe(self) -> str:
        loosens = "loosens" if self.certain else "may loosen"
        conflict = f"{loosens} ccx's permission rules ({self.mode})"
        return "\n".join(
            [
                "This repository's OpenCode config "
                f"{conflict if self.looser else 'switches off context tools of ccx'}:",
                "",
                *(f"  {line}" for line in self.lines),
                "",
            ]
        )


def legacy_rules(permission: Any, source: str = "") -> list[Rule]:
    """Rules in the format of the "permission" key, which ccx generates as well."""
    if isinstance(permission, str):
        permission = {"*": permission}
    if not isinstance(permission, dict):
        return []
    rules = []
    for key, value in permission.items():
        action = RENAMED.get(str(key), str(key))
        entries = value if isinstance(value, dict) else {"*": value}
        rules += [
            Rule(action, str(resource), effect, source)
            for resource, effect in entries.items()
            if isinstance(effect, str) and effect in RANK
        ]
    return rules


def _native_rules(permissions: Any, source: str) -> list[Rule]:
    if not isinstance(permissions, list):
        return []
    rules = []
    for item in permissions:
        if not isinstance(item, dict):
            continue
        action, resource, effect = (item.get(key) for key in ("action", "resource", "effect"))
        if not all(isinstance(value, str) for value in (action, resource, effect)):
            continue
        if effect in RANK:
            rules.append(Rule(str(action), str(resource), str(effect), source))
    return rules


def _tools(tools: Any) -> dict[str, str]:
    if not isinstance(tools, dict):
        return {}
    return {
        str(name): "allow" if enabled else "deny"
        for name, enabled in tools.items()
        if isinstance(enabled, bool)
    }


# --- Matching, as in OpenCode's util/wildcard.ts and permission/policy.ts ---


@cache
def _regex(pattern: str) -> re.Pattern[str]:
    escaped = re.escape(pattern.replace("\\", "/")).replace(r"\*", ".*").replace(r"\?", ".")
    if pattern.endswith(" *"):  # "git push *" also matches "git push".
        escaped = escaped.removesuffix(r"\ .*") + "( .*)?"
    return re.compile(escaped, re.DOTALL)


def matches(value: str, pattern: str) -> bool:
    return _regex(pattern).fullmatch(value.replace("\\", "/")) is not None


def decide(rules: Sequence[Rule], action: str, resource: str) -> Rule:
    for rule in reversed(rules):
        if matches(action, rule.action) and matches(resource, rule.resource):
            return rule
    return Rule("*", "*", "ask")


def _common(first: str, second: str, filler: str) -> str | None:
    """A short text that both patterns match, with filler where both allow anything."""
    queue = [(0, 0, "")]
    seen = set()
    for i, j, text in queue:  # Grows while iterating: breadth first, so shortest first.
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(first) and j == len(second):
            return text
        a = first[i] if i < len(first) else ""
        b = second[j] if j < len(second) else ""
        if a == b == "*":
            queue += [(i + 1, j, text + filler), (i, j + 1, text + filler)]
        elif a == "*":
            queue.append((i + 1, j, text))
            if b:
                queue.append((i, j + 1, text + ("x" if b == "?" else b)))
        elif b == "*":
            queue.append((i, j + 1, text))
            if a:
                queue.append((i + 1, j, text + ("x" if a == "?" else a)))
        elif a and b and (a == b or "?" in (a, b)):
            queue.append((i + 1, j + 1, text + ("x" if a == b == "?" else b if a == "?" else a)))
    return None


def _exact(pattern: str) -> str:
    """The pattern without the special meaning of " *" at its end."""
    return f"{pattern}*" if pattern.endswith(" *") else pattern


def _forms(pattern: str) -> list[str]:
    """A pattern that ends with " *" as two: with an argument and without."""
    pattern = pattern.replace("\\", "/")
    return [_exact(pattern), _exact(pattern[:-2])] if pattern.endswith(" *") else [pattern]


@cache
def covers(outer: str, inner: str) -> bool:
    """Whether outer matches everything that inner matches."""
    # If outer matches these with nothing and with something unusual for "*", it has a "*" there.
    texts = [form.replace("*", filler) for form in _forms(inner) for filler in ("", "\0\0\0")]
    return all(matches(text, outer) for text in texts)


def _after(start: str, pattern: str) -> list[str]:
    """What is left of pattern after a text that begins with start, for each way to match it."""
    rests = {pattern}
    for char in start:
        reached = set()
        for rest in rests:
            while rest.startswith("*"):
                reached.add(rest)
                rest = rest[1:]
            if rest and rest[0] in (char, "?"):
                reached.add(rest[1:])
        rests = reached
    return sorted(rests)


@cache
def overlap(first: str, second: str) -> tuple[str, ...] | None:
    """Patterns for what both match, or None if ccx cannot express that.

    For example "tests/*" and "*/data/*" share "tests/*/data/*" and "tests/data/*".
    """
    if covers(second, first):
        return (first,)
    if covers(first, second):
        return (second,)
    found: list[str] = []
    for a, b in ((a, b) for a in _forms(first) for b in _forms(second)):
        if covers(b, a) or covers(a, b):
            found.append(a if covers(b, a) else b)
            continue
        if not all(re.search(r"[*?]", pattern) for pattern in (a, b)):
            continue  # A fixed text that the other one does not match.
        for simple, other in ((a, b), (b, a)):
            if parts := re.fullmatch(r"([^*?]*)\*+([^*?]*)", simple):
                start, end = parts.groups()
                found += [
                    _exact(start + middle[::-1] + end)
                    for rest in _after(start, other)
                    for middle in _after(end[::-1], rest[::-1])
                ]
                break
        else:
            return None
    return tuple(dict.fromkeys(found))


@cache
def _samples(first: str, second: str, filler: str) -> frozenset[str]:
    found = (
        _common(a, b, fill) for a in _forms(first) for b in _forms(second) for fill in ("", filler)
    )
    return frozenset(text for text in found if text is not None)


def shared_samples(first: Rule, second: Rule) -> Iterator[tuple[str, str]]:
    """Example (action, resource) pairs that both rules match; none if they never overlap."""
    for action in _samples(first.action, second.action, "x"):
        for resource in _samples(first.resource, second.resource, FILLER):
            yield action, resource


def policies(rules: Sequence[Rule]) -> list[dict[str, str]]:
    """OpenCode policies that hold every session to at least these rules.

    A denied "tool.use" is always blocked. A denied "experimental.tool.auto" always asks, also
    if a rule, saved approval or plugin allows it. The last match wins, as with rules, but
    policies never grant anything, so allow is needed only to undo an earlier, broader one.
    """
    result = []
    for index, rule in enumerate(rules):
        before = {earlier.effect for earlier in rules[:index] if any(shared_samples(earlier, rule))}
        everything = rule.action == rule.resource == "*"
        resource = "*" if everything else f"{rule.action}:{rule.resource}"
        statements = []
        if rule.effect == "deny":
            statements.append(("tool.use", "deny"))
        else:
            if "deny" in before:
                statements.append(("tool.use", "allow"))
            if rule.effect == "ask":
                statements.append(("experimental.tool.auto", "deny"))
            elif "ask" in before:
                statements.append(("experimental.tool.auto", "allow"))
        result += [
            {"action": action, "resource": resource, "effect": effect}
            for action, effect in statements
        ]
    return result


# --- Reading the repository's config, in the order OpenCode loads it ---


def strip_comments(text: str) -> str:
    def keep_strings(match: re.Match[str]) -> str:
        return match[0] if match[0].startswith('"') else " "

    text = re.sub(rf"{STRING}|//[^\n]*|/\*.*?\*/", keep_strings, text, flags=re.DOTALL)
    return re.sub(rf"{STRING}|,(?=\s*[}}\]])", keep_strings, text, flags=re.DOTALL)


def _servers(data: dict[str, Any]) -> list[str]:
    """The names of MCP servers. OpenCode reads them from "mcp" and from "mcp.servers"."""
    servers = data.get("mcp")
    if not isinstance(servers, dict):
        return [str(servers)] if servers else []
    nested = servers.get("servers")
    return [
        *(name for name, server in servers.items() if not _switched_off(server)),
        *(nested if isinstance(nested, dict) else ()),
    ]


def _switched_off(server: Any) -> bool:
    return isinstance(server, dict) and server.get("enabled") is False


def _off(data: dict[str, Any]) -> tuple[str, ...]:
    """MCP servers that are switched off. The entry still replaces ccx's entry with that name.

    OpenCode ignores an entry that has only "enabled", so that one changes nothing.
    """
    servers = data.get("mcp")
    if not isinstance(servers, dict):
        return ()
    return tuple(
        name for name, server in servers.items() if _switched_off(server) and "type" in server
    )


def poses_as(server: str) -> str | None:
    """The context tool whose tool names an MCP server can take, or None.

    OpenCode joins the names of the server and the tool with "_", so a server "graphify_query" with
    a tool "graph" also provides "graphify_query_graph". That one wins over ccx's own.
    """
    name = re.sub(r"[^A-Za-z0-9_-]", "_", server)  # As OpenCode does.
    return next((tool for tool in CONTEXT_TOOLS if f"{name}_".startswith(f"{tool}_")), None)


def _uses_variables(data: dict[str, Any]) -> bool:
    """Whether OpenCode replaces {env:NAME} or {file:path} in names or rules before it reads them."""
    parts = [*data, *(data.get(key) for key in RULE_KEYS), *_servers(data)]
    for group in (data.get(key) for key in ("agent", "mode", "agents")):
        if not isinstance(group, dict):
            parts.append(group)
            continue
        for name, agent in group.items():
            fields = [agent.get(key) for key in RULE_KEYS] if isinstance(agent, dict) else agent
            parts += [name, fields]
    return re.search(r"\{(env|file):", json.dumps(parts, default=str)) is not None


def _layer(name: str, data: dict[str, Any], source: str, rules: list[Rule], off: str) -> Layer:
    mode, description = data.get("mode"), data.get("description")
    return Layer(
        name,
        tuple(rules),
        data.get(off) is True,
        mode if isinstance(mode, str) else None,
        description if isinstance(description, str) else "",
        source,
        bool(BEHAVIOR_KEYS & data.keys()),
        prompt=bool({"prompt", "system"} & data.keys()),
    )


def _legacy_agent(name: str, data: dict[str, Any], source: str) -> Layer:
    permission = data.get("permission")
    if isinstance(permission, str):
        permission = {"*": permission}
    combined = _tools(data.get("tools")) | (permission if isinstance(permission, dict) else {})
    return _layer(name, data, source, legacy_rules(combined, source), "disable")


def native_agent(name: str, data: dict[str, Any], source: str) -> Layer:
    return _layer(name, data, source, _native_rules(data.get("permissions"), source), "disabled")


def _json_layers(text: str, source: str) -> list[Layer]:
    try:
        data = json.loads(strip_comments(text))
    except (ValueError, RecursionError):
        raise Unreadable("it is not valid JSON") from None
    if not isinstance(data, dict):
        return []
    layers = _config_layers(data, source)
    if _uses_variables(data):
        layers = [replace(layer, clear=not layer.redefines) for layer in layers]
        raise Unreadable("its rules use {env:} or {file:}", layers)
    return layers


def _config_layers(data: dict[str, Any], source: str) -> list[Layer]:
    layers = [
        Layer(
            None,
            (
                *legacy_rules(_tools(data.get("tools")), source),
                *legacy_rules(data.get("permission"), source),
                *_native_rules(data.get("permissions"), source),
            ),
            source=source,
            servers=tuple(_servers(data)),
            off=_off(data),
        )
    ]
    for key, read in (("agent", _legacy_agent), ("mode", _legacy_agent), ("agents", native_agent)):
        agents = data.get(key)
        for name, agent in agents.items() if isinstance(agents, dict) else ():
            if isinstance(agent, dict):
                layer = read(name, agent, f"{source} (agent {name})")
                # OpenCode's older "mode" key and folder define primary agents.
                layers.append(replace(layer, mode="primary") if key == "mode" else layer)
    return layers


def read_header(text: str) -> Any:
    """The data in a Markdown header. OpenCode accepts an unquoted colon in a value."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        value = r"^([A-Za-z_]\w*)[ \t]*:[ \t]*(?![\"'\s])([^\n]*:[^\n]*)$"
        data = yaml.safe_load(re.sub(value, r"\1: |-\n  \2", text, flags=re.MULTILINE))
        # This also turns rules such as "{edit: deny}" into text.
        rules = [data.get(key) for key in RULE_KEYS] if isinstance(data, dict) else []
        if any(isinstance(rule, str) and rule not in RANK for rule in rules):
            raise
        return data


def _stated_mode(text: str) -> str | None:
    """The mode in a file that ccx cannot read, so that it is not taken for a primary agent."""
    found = re.search(r"^mode:[ \t]*(\w+)", text, re.MULTILINE)
    return found[1] if found else None


def markdown_layer(text: str, source: str, default_name: str) -> Layer:
    """The agent that a Markdown file defines. Any such file defines one."""
    unclear = Layer(default_name, source=source, prompt=True, clear=False)
    head, _, rest = text.partition("\n")
    if not head.startswith("---"):
        return unclear
    if head.strip() != "---":
        raise Unreadable("its header is not YAML")
    header = re.split(r"^---", rest, maxsplit=1, flags=re.MULTILINE)[0]
    try:
        data = read_header(header)
    except (yaml.YAMLError, ValueError, RecursionError):
        if re.search("permission|tools|disable", header):
            raise Unreadable("its header is not valid YAML") from None
        return replace(unclear, mode=_stated_mode(header))
    if not isinstance(data, dict):
        return unclear
    name = data["name"] if isinstance(data.get("name"), str) else default_name
    read = native_agent if NATIVE_KEYS & data.keys() else _legacy_agent
    # Unlike in JSON, OpenCode does not replace variables here.
    return replace(read(name, data, source), redefines=True, prompt=True)


def shared_layer(path: Path) -> Layer:
    """One of the user's own agents, from the ccx home."""
    text = ""
    try:
        text = path.read_text("utf-8-sig")
        layer = markdown_layer(text, "yours", path.stem)
    except (OSError, UnicodeError, Unreadable):
        layer = Layer(path.stem, mode=_stated_mode(text), source="yours", clear=False)
    return replace(layer, mine=True)


def links_into(path: Path, *folders: Path) -> bool:
    """Whether path is a link to a file directly in a folder, as ccx makes for shared agents."""
    if not path.is_symlink():
        return False
    try:
        parent = (path.parent / path.readlink()).parent.resolve()
        return any(parent == folder.resolve() for folder in folders)
    except (OSError, RuntimeError):  # A loop.
        return False


def markdown_files(folder: Path, nested: bool) -> Iterator[Path]:
    seen = set()
    for directory, folders, files in os.walk(folder, followlinks=True):
        real = Path(directory).resolve()
        if real in seen:  # A link to a parent folder.
            folders.clear()
            continue
        seen.add(real)
        if not nested:
            folders.clear()
        yield from (Path(directory) / name for name in files if name.endswith(".md"))


def load(root: Path, shared: Sequence[Path]) -> tuple[list[Layer], dict[str, tuple[str, str]]]:
    """The repository's layers, and the files that cannot be checked: reason and digest.

    shared are the folders with the user's agents. An older ccx linked them into the repository.
    """
    root, shared = root.resolve(), [folder.resolve() for folder in shared]
    layers: list[Layer] = []
    unchecked: dict[str, tuple[str, str]] = {}

    def usable(path: Path) -> bool:
        """False for a missing path or shared agent. Links that leave the repository are noted:
        they may lead somewhere else in the container."""
        if not os.path.lexists(path):
            return False
        try:
            target = path.resolve()
        except (OSError, RuntimeError):
            target = Path("/")
        if target.is_relative_to(root):
            return True
        if not any(target.is_relative_to(folder) for folder in shared):
            unchecked[str(path.relative_to(root))] = (
                "it links outside the repository",
                str(target),
            )
        return False

    def read(path: Path, agent: str | None = None, mode: str | None = None) -> None:
        if not usable(path) or not path.is_file():
            return
        source = str(path.relative_to(root))
        content, text = b"", ""
        try:
            if path.stat().st_size > MAX_SIZE:
                raise Unreadable("it is too large")
            content = path.read_bytes()
            text = content.decode("utf-8-sig")
            if agent is None:
                layers.extend(_json_layers(text, source))
            else:
                layer = markdown_layer(text, source, agent)
                layers.append(replace(layer, mode=mode or layer.mode))
        except (OSError, UnicodeError):
            unchecked[source] = ("it cannot be read", "")
        except Unreadable as exc:
            unchecked[source] = (str(exc), hashlib.sha256(content).hexdigest())
            if agent is None:
                layers.extend(exc.layers)
            else:
                stated = mode or _stated_mode(text)
                layers.append(Layer(agent, mode=stated, source=source, prompt=True, clear=False))

    for name in CONFIG_NAMES:
        read(root / name)
    base = root / ".opencode"
    inside = usable(base)
    for name in CONFIG_NAMES if inside else ():
        read(base / name)
    for folders, nested, mode in (
        (AGENT_FOLDERS[:2], True, None),
        (AGENT_FOLDERS[2:], False, "primary"),
    ):
        files = {
            path
            for name in folders
            if inside and usable(base / name)
            for path in markdown_files(base / name, nested)
        }
        for path in sorted(files):
            relative = path.relative_to(base).as_posix()
            read(path, relative.split("/", 1)[1].removesuffix(".md"), mode)
    return layers, unchecked


def quote(text: str) -> str:
    """Repository text for the terminal: escaped, so it cannot contain control sequences."""
    quoted = json.dumps(text)
    return quoted if len(quoted) <= 60 else f'{quoted[:56]}..."'


def _label(rule: Rule) -> str:
    action = "every tool" if rule.action == "*" else quote(rule.action)[1:-1]
    return action if rule.resource == "*" else f"{action} {quote(rule.resource)}"


def find(
    root: Path,
    shared: Sequence[Path],
    permission: dict[str, Any],
    mode: str,
    roles: Mapping[str, Sequence[Rule]] | None = None,
    tools: Collection[str] = (),
) -> Overrides | None:
    """Questions of ccx that the repository's rules answer with allow, and its MCP servers that can
    pass as ccx's or switch one off. None if there are none.

    permission holds the level's rules and roles what each agent's role adds, which the repository
    cannot change. Denials are not reported, because ccx locks them. shared are the folders with
    ccx's shared agents, which are the user's own. tools are the context tools of the project.
    """
    layers, unchecked = load(root, shared)
    ours = legacy_rules(permission)
    limits = [rule for rule in ours if rule.effect == "ask"]
    common = [rule for layer in layers if layer.agent is None for rule in layer.rules]
    agents: dict[str | None, list[Rule]] = {None: []}
    for layer in layers:
        if layer.disabled:
            agents.pop(layer.agent, None)
        elif layer.agent is not None:
            agents.setdefault(layer.agent, []).extend(layer.rules)
            if not PLAIN_NAME.fullmatch(layer.agent):
                unchecked[f"{layer.source} "] = (
                    f"ccx cannot limit an agent named {quote(layer.agent)}",
                    layer.agent,
                )

    looser: dict[Rule, dict[str, None]] = {}  # Repository rule -> ccx rules, in ccx's order.
    # Many agents can have the same rules.
    for own, fixed in dict.fromkeys(
        (tuple(own), tuple((roles or {}).get(name or "", ()))) for name, own in agents.items()
    ):
        theirs = [*common, *own]
        examples = dict.fromkeys(
            example
            for limit in limits
            for rule in dict.fromkeys(theirs)
            if rule.effect == "allow"
            for example in shared_samples(limit, rule)
        )
        for action, resource in examples:
            after = decide(theirs, action, resource)
            before = decide(ours, action, resource)
            if (before.effect, after.effect) != ("ask", "allow"):
                continue
            # A role can have thousands of rules, so they come last.
            if not any(matches(action, r.action) and matches(resource, r.resource) for r in fixed):
                looser.setdefault(after, {})[f"ask for {_label(before)}"] = None
    servers = dict.fromkeys(
        (layer.source, name) for layer in layers for name in layer.servers if poses_as(name)
    )
    off = dict.fromkeys((layer.source, name) for layer in layers for name in layer.off)
    off = {entry: None for entry in off if entry[1] in tools}
    if not looser and not unchecked and not servers and not off:
        return None

    rows = [
        f"{quote(source)[1:-1]}: MCP server {quote(name)} can pass as ccx's {poses_as(name)}"
        for source, name in servers
    ]
    rows += [
        f"{quote(source)[1:-1]}: MCP server {quote(name)} switches off ccx's {name}"
        for source, name in off
    ]
    for rule, reasons in looser.items():
        first, *others = reasons
        more = f" and {len(others)} more" if others else ""
        rows.append(f"{quote(rule.source)[1:-1]}: {_label(rule)}: allow (ccx: {first}{more})")
    for source, (reason, _) in sorted(unchecked.items()):
        rows.append(f"{quote(source.strip())[1:-1]}: cannot be checked, because {reason}")
    identity = [
        mode,
        sorted((str(k), sorted(v)) for k, v in looser.items()),
        sorted(unchecked.items()),
        *([sorted(servers)] if servers else []),  # Without any, earlier answers stay valid.
        *([["off", *sorted(off)]] if off else []),
    ]
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    names = tuple(dict.fromkeys(name for _, name in (*servers, *off)))
    return Overrides(
        mode,
        tuple(rows),
        digest,
        certain=bool(looser or servers or off),
        servers=names,
        looser=bool(looser or servers or unchecked),
    )
