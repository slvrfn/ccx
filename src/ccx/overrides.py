"""Find where a repository's OpenCode config loosens ccx's permission rules. Reads only.

OpenCode adds the repository's rules after ccx's rules and uses the last match, then does the
same for each agent's own rules. Its managed policies can only tighten that result, so they are
how ccx enforces its rules. Checked against OpenCode 2.6.7; see docs/architecture.md.
"""

import hashlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml

RepoPermissions = Literal["enforce", "allow", "cancel"]
RECORD = "repo-permissions.json"
RANK = {"allow": 0, "ask": 1, "deny": 2}
CONFIG_NAMES = ("opencode.json", "opencode.jsonc")
AGENT_FOLDERS = ("agent", "agents", "mode", "modes")
MAX_SIZE = 1024 * 1024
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


class Unreadable(Exception):
    """The file may contain rules, but ccx cannot tell what OpenCode makes of them."""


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


@dataclass(frozen=True)
class Overrides:
    """Repository rules that are looser than ccx's. Lines are ready to print."""

    mode: str
    lines: tuple[str, ...]
    digest: str
    certain: bool = True  # False if every line is a file that cannot be checked

    def describe(self) -> str:
        loosens = "loosens" if self.certain else "may loosen"
        return "\n".join(
            [
                f"This repository's OpenCode config {loosens} ccx's permission rules "
                f"({self.mode}):",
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
        if isinstance(action, str) and isinstance(resource, str) and effect in RANK:
            rules.append(Rule(action, resource, str(effect), source))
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


@lru_cache(maxsize=4096)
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


@lru_cache(maxsize=4096)
def _samples(first: str, second: str, filler: str) -> frozenset[str]:
    def forms(pattern: str) -> list[str]:
        pattern = pattern.replace("\\", "/")
        return [pattern, pattern[:-2]] if pattern.endswith(" *") else [pattern]

    found = (
        _common(a, b, fill) for a in forms(first) for b in forms(second) for fill in ("", filler)
    )
    return frozenset(text for text in found if text is not None)


def shared_samples(first: Rule, second: Rule) -> Iterator[tuple[str, str]]:
    """Example (action, resource) pairs that both rules match; none if they never overlap."""
    for action in _samples(first.action, second.action, "x"):
        for resource in _samples(first.resource, second.resource, " x"):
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


def _strip_comments(text: str) -> str:
    def keep_strings(match: re.Match[str]) -> str:
        return match[0] if match[0].startswith('"') else " "

    text = re.sub(rf"{STRING}|//[^\n]*|/\*.*?\*/", keep_strings, text, flags=re.DOTALL)
    return re.sub(rf"{STRING}|,(?=\s*[}}\]])", keep_strings, text, flags=re.DOTALL)


def _reject_variables(*values: Any) -> None:
    # OpenCode replaces {env:NAME} and {file:path} in the container before it reads the config.
    if re.search(r"\{(env|file):", json.dumps(values, default=str)):
        raise Unreadable("its rules use {env:} or {file:}")


def _legacy_agent(name: str, data: dict[str, Any], source: str) -> Layer:
    permission = data.get("permission")
    if isinstance(permission, str):
        permission = {"*": permission}
    combined = _tools(data.get("tools")) | (permission if isinstance(permission, dict) else {})
    return Layer(name, tuple(legacy_rules(combined, source)), data.get("disable") is True)


def _native_agent(name: str, data: dict[str, Any], source: str) -> Layer:
    rules = _native_rules(data.get("permissions"), source)
    return Layer(name, tuple(rules), data.get("disabled") is True)


def _json_layers(text: str, source: str) -> list[Layer]:
    try:
        data = json.loads(_strip_comments(text))
    except (ValueError, RecursionError):
        raise Unreadable("it is not valid JSON") from None
    if not isinstance(data, dict):
        return []
    _reject_variables(*data, *(data.get(key) for key in ("permission", "permissions", "tools")))
    layers = [
        Layer(
            None,
            (
                *legacy_rules(_tools(data.get("tools")), source),
                *legacy_rules(data.get("permission"), source),
                *_native_rules(data.get("permissions"), source),
            ),
        )
    ]
    for key, read in (("agent", _legacy_agent), ("mode", _legacy_agent), ("agents", _native_agent)):
        agents = data.get(key)
        if isinstance(agents, str):
            _reject_variables(agents)
        if isinstance(agents, dict):
            for name, agent in agents.items():
                if isinstance(agent, dict):
                    _reject_variables(name, *(agent.get(field) for field in RULE_KEYS))
                    layers.append(read(name, agent, f"{source} (agent {name})"))
                else:
                    _reject_variables(agent)
    return layers


def _markdown_layers(text: str, source: str, default_name: str) -> list[Layer]:
    head, _, rest = text.partition("\n")
    if not head.startswith("---"):
        return []
    if head.strip() != "---":
        raise Unreadable("its header is not YAML")
    header = re.split(r"^---", rest, maxsplit=1, flags=re.MULTILINE)[0]
    try:
        data = yaml.safe_load(header)
    except (yaml.YAMLError, ValueError, RecursionError):
        # OpenCode accepts some invalid YAML, such as an unquoted colon in a description.
        if re.search("permission|tools|disable", header):
            raise Unreadable("its header is not valid YAML") from None
        return []
    if not isinstance(data, dict):
        return []
    name = data["name"] if isinstance(data.get("name"), str) else default_name
    read = _native_agent if NATIVE_KEYS & data.keys() else _legacy_agent
    # Unlike in JSON, OpenCode does not replace variables here.
    return [read(name, data, source)]


def _markdown_files(folder: Path) -> Iterator[Path]:
    seen = set()
    for directory, folders, files in os.walk(folder, followlinks=True):
        real = Path(directory).resolve()
        if real in seen:  # A link to a parent folder.
            folders.clear()
            continue
        seen.add(real)
        yield from (Path(directory) / name for name in files if name.endswith(".md"))


def _load(root: Path, shared: Path) -> tuple[list[Layer], dict[str, tuple[str, str]]]:
    """The repository's layers, and the files that cannot be checked: reason and digest."""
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
        if not target.is_relative_to(shared):
            unchecked[str(path.relative_to(root))] = (
                "it links outside the repository",
                str(target),
            )
        return False

    def read(path: Path, agent: str | None = None) -> None:
        if not usable(path) or not path.is_file():
            return
        source = str(path.relative_to(root))
        content = b""
        try:
            if path.stat().st_size > MAX_SIZE:
                raise Unreadable("it is too large")
            content = path.read_bytes()
            text = content.decode("utf-8-sig")
            layers.extend(
                _json_layers(text, source)
                if agent is None
                else _markdown_layers(text, source, agent)
            )
        except (OSError, UnicodeError):
            unchecked[source] = ("it cannot be read", "")
        except Unreadable as exc:
            unchecked[source] = (str(exc), hashlib.sha256(content).hexdigest())

    for name in CONFIG_NAMES:
        read(root / name)
    base = root / ".opencode"
    if not usable(base):
        return layers, unchecked
    for name in CONFIG_NAMES:
        read(base / name)
    for folders in (AGENT_FOLDERS[:2], AGENT_FOLDERS[2:]):
        files = [
            path for name in folders if usable(base / name) for path in _markdown_files(base / name)
        ]
        for path in sorted(files):
            relative = path.relative_to(base).as_posix()
            read(path, relative.split("/", 1)[1].removesuffix(".md"))
    return layers, unchecked


def _quote(text: str) -> str:
    """Repository text for the terminal: escaped, so it cannot contain control sequences."""
    quoted = json.dumps(text)
    return quoted if len(quoted) <= 60 else f'{quoted[:56]}..."'


def _label(rule: Rule) -> str:
    action = "every tool" if rule.action == "*" else _quote(rule.action)[1:-1]
    return action if rule.resource == "*" else f"{action} {_quote(rule.resource)}"


def find(root: Path, shared: Path, permission: dict[str, Any], mode: str) -> Overrides | None:
    """Compare the outcome with and without the repository's rules, or None if none is looser.

    permission holds ccx's rules; shared is the folder with ccx's shared agents, which are the
    user's own and not reported.
    """
    root = root.resolve()
    layers, unchecked = _load(root, shared.resolve())
    ours = legacy_rules(permission)
    limits = [rule for rule in ours if rule.effect != "allow"]
    common = [rule for layer in layers if layer.agent is None for rule in layer.rules]
    agents: dict[str | None, list[Rule]] = {None: []}
    for layer in layers:
        if layer.disabled:
            agents.pop(layer.agent, None)
        elif layer.agent is not None:
            agents.setdefault(layer.agent, []).extend(layer.rules)

    looser: dict[Rule, dict[str, None]] = {}  # Repository rule -> ccx rules, in ccx's order.
    for own in agents.values():
        theirs = [*common, *own]
        combined = [*ours, *theirs]
        for limit in limits:
            for rule in dict.fromkeys(theirs):
                if RANK[rule.effect] >= RANK[limit.effect]:
                    continue
                for action, resource in shared_samples(limit, rule):
                    before = decide(ours, action, resource)
                    after = decide(combined, action, resource)
                    if RANK[after.effect] < RANK[before.effect]:
                        text = f"{before.effect} for {_label(before)}"
                        looser.setdefault(after, {})[text] = None
    if not looser and not unchecked:
        return None

    rows = []
    for rule, reasons in looser.items():
        first, *others = sorted(reasons, key=lambda text: not text.startswith("deny"))
        more = f" and {len(others)} more" if others else ""
        change = f"{_label(rule)}: {rule.effect}"
        rows.append(f"{_quote(rule.source)[1:-1]}: {change} (ccx: {first}{more})")
    for source, (reason, _) in sorted(unchecked.items()):
        rows.append(f"{_quote(source)[1:-1]}: cannot be checked, because {reason}")
    identity = [
        mode,
        sorted((str(k), sorted(v)) for k, v in looser.items()),
        sorted(unchecked.items()),
    ]
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return Overrides(mode, tuple(rows), digest, certain=bool(looser))
