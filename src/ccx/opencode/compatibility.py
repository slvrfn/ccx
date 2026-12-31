"""Find what a repository's OpenCode config needs and the container does not have. Reads only.

overrides.py asks whether that config loosens ccx's rules. This module asks whether it works: the
container reaches only the hosts in the egress policy, has none of the host's variables, and sees
nothing above the opened folder. OpenCode mostly logs such problems, or picks another model.
Checked against OpenCode 2.6.7; see docs/architecture.md.
"""

import json
import re
import sys
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml

from ccx.errors import CcxError
from ccx.io import read_json
from ccx.network.models import Catalog
from ccx.network.policy import Policy
from ccx.opencode.overrides import (
    AGENT_FOLDERS,
    CONFIG_NAMES,
    MAX_SIZE,
    markdown_files,
    quote,
    read_header,
    strip_comments,
)
from ccx.project import Project

NPM_REGISTRY = "registry.npmjs.org"
NPM_COMMANDS = {"npx", "bunx", "pnpx"}
CONTAINER_COMMANDS = {"docker", "podman"}
# ccx turns these providers off in every project; see generated.opencode_config.
BLOCKED_PROVIDERS = ("openai", "anthropic", "gemini", "opencode")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}  # A server in the container itself.
VARIABLE = re.compile(r"\{env:([^{}]+)\}")


@dataclass(frozen=True)
class Document:
    source: str  # Relative to the repository.
    data: dict[str, Any]


def _read(root: Path, path: Path) -> str | None:
    """The text of a file in the repository. Others may not exist in the container."""
    try:
        inside = path.resolve().is_relative_to(root) and path.is_file()
        if not inside or path.stat().st_size > MAX_SIZE:
            return None
        return path.read_text("utf-8-sig")
    except (OSError, RuntimeError, UnicodeError):
        return None


def config_files(root: Path) -> list[Path]:
    """The repository's OpenCode config files, in the order OpenCode loads them."""
    paths = [folder / name for folder in (root, root / ".opencode") for name in CONFIG_NAMES]
    return [path for path in paths if path.is_file()]


def _documents(root: Path) -> list[Document]:
    """The config files that can be read. OpenCode skips the others, and overrides.py reports them."""
    root, found = root.resolve(), []
    for path in config_files(root):
        text = _read(root, path)
        try:
            data = None if text is None else json.loads(strip_comments(text))
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            found.append(Document(str(path.relative_to(root)), data))
    return found


def _headers(root: Path, folders: Collection[str]) -> Iterator[Document]:
    """The headers of Markdown files that define agents or commands."""
    root = root.resolve()
    for folder in folders:
        for path in sorted(markdown_files(root / ".opencode" / folder, nested=True)):
            text = _read(root, path)
            if text is None or not text.startswith("---"):
                continue
            header = re.split(r"^---", text.partition("\n")[2], maxsplit=1, flags=re.MULTILINE)[0]
            try:
                data = read_header(header)
            except (yaml.YAMLError, ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                yield Document(str(path.relative_to(root)), data)


def _entries(data: dict[str, Any], *keys: str) -> Iterator[tuple[str, dict[str, Any]]]:
    for key in keys:
        group = data.get(key)
        for name, entry in group.items() if isinstance(group, dict) else ():
            if isinstance(entry, dict):
                yield str(name), entry


# --- Models ---


def _model(value: Any) -> tuple[str, str] | None:
    """Provider and model, or None if OpenCode would ignore the value or ccx cannot tell."""
    if isinstance(value, dict):
        value = f"{value.get('providerID')}/{value.get('model')}"
    if not isinstance(value, str) or "{" in value:
        return None
    provider, slash, model = value.partition("#")[0].partition("/")
    return (provider, model) if provider and slash and model else None


def _host(url: Any) -> tuple[str, int] | None:
    """Host and port of a URL, or None if it has none that ccx can read."""
    if not isinstance(url, str) or "{" in url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port or (80 if parts.scheme == "http" else 443)
    except ValueError:
        return None
    return (parts.hostname, port) if parts.hostname else None


def _reachable(host: str, port: int, policy: Policy) -> bool:
    return host in LOCAL_HOSTS or host in policy.aliases() or policy.allows(host, port)


def _provider_hosts(documents: list[Document]) -> dict[str, tuple[str, int]]:
    hosts = {}
    for document in documents:
        for name, entry in _entries(document.data, "provider", "providers"):
            options = entry.get("options") or entry.get("settings")
            if isinstance(options, dict) and (host := _host(options.get("baseURL"))):
                hosts[name] = host
    return hosts


def _available(
    model: tuple[str, str], catalog: Catalog, policy: Policy, hosts: dict[str, tuple[str, int]]
) -> bool:
    """False only if the container certainly cannot use the model."""
    provider, name = model
    if provider == "ccx":
        return not catalog.models or name in catalog.ids
    if provider in BLOCKED_PROVIDERS:
        return False
    if provider in hosts:
        return _reachable(*hosts[provider], policy)
    # ccx does not know the host of another provider. The user may have allowed it.
    return any(rule.source in ("user", "project") for rule in policy.http)


def _default_model(documents: list[Document]) -> tuple[str, tuple[str, str]] | None:
    found = [(d.source, model) for d in documents if (model := _model(d.data.get("model")))]
    return found[-1] if found else None


def replaced_model(root: Path, catalog: Catalog, policy: Policy | None) -> bool:
    """Whether the repository's default model is not available, so that ccx's has to replace it.

    Otherwise OpenCode silently takes the first model that the endpoint lists.
    """
    documents = _documents(root)
    default = _default_model(documents)
    if default is None:
        return False
    hosts = _provider_hosts(documents)
    return not _available(default[1], catalog, policy or Policy(), hosts)


def kept_model(root: Path, state: Path) -> str:
    """The repository's default model if it is one of ccx's and the last open did not replace it."""
    default = _default_model(_documents(root))
    try:
        last = read_json(state / "agent" / "managed" / "opencode.json")
    except CcxError:
        return ""  # The first open.
    if default is None or default[1][0] != "ccx" or not isinstance(last, dict) or "model" in last:
        return ""
    return default[1][1]


def default_agent(root: Path) -> str | None:
    """The agent that the repository starts with."""
    found = [document.data.get("default_agent") for document in _documents(root)]
    return next((name for name in reversed(found) if isinstance(name, str) and name), None)


def _agent_name(document: Document) -> str:
    """The name of the agent that a Markdown file defines."""
    name = document.data.get("name")
    path = PurePosixPath(document.source).with_suffix("")  # .opencode/agents/NAME
    return name if isinstance(name, str) else "/".join(path.parts[2:])


def _model_notes(
    root: Path,
    documents: list[Document],
    catalog: Catalog,
    policy: Policy,
    fallback: str,
    replaced: Collection[str],
) -> Iterator[str]:
    hosts = _provider_hosts(documents)

    def missing(value: Any) -> str | None:
        model = _model(value)
        if model is None or _available(model, catalog, policy, hosts):
            return None
        return quote("/".join(model))

    if (default := _default_model(documents)) and (name := missing("/".join(default[1]))):
        instead = f"ccx uses {fallback}" if fallback else "OpenCode picks another one"
        yield f"{default[0]}: model {name} is not available; {instead}"
    agents = [
        (f"{d.source} (agent {quote(name)[1:-1]})", entry.get("model"))
        for d in documents
        for name, entry in _entries(d.data, "agent", "mode", "agents")
        if name not in replaced
    ]
    agents += [
        (d.source, d.data.get("model"))
        for d in _headers(root, AGENT_FOLDERS)
        if _agent_name(d) not in replaced
    ]
    for source, value in agents:
        if name := missing(value):
            yield f"{source}: model {name} is not available; it fails as a subagent"
    commands = [
        (f"{d.source} (command {quote(name)[1:-1]})", entry.get("model"))
        for d in documents
        for name, entry in _entries(d.data, "command", "commands")
    ]
    commands += [(d.source, d.data.get("model")) for d in _headers(root, ("command", "commands"))]
    for source, value in commands:
        if name := missing(value):
            yield f"{source}: model {name} is not available; the command fails"


# --- MCP servers, plugins and variables ---


def _mcp(data: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any], bool]]:
    """MCP servers in both formats, and whether they are on. Each format has its own switch, and
    OpenCode ignores the other one. It also ignores entries without a type."""
    for name, entry in _entries(data, "mcp"):
        if "type" in entry:
            yield name, entry, entry.get("enabled") is not False
        elif name == "servers":
            for nested, server in _entries(data["mcp"], "servers"):
                if "type" in server:
                    yield nested, server, server.get("disabled") is not True


def _server_notes(
    documents: list[Document], policy: Policy, tools: Collection[str]
) -> Iterator[str]:
    servers = {name: (d.source, entry, on) for d in documents for name, entry, on in _mcp(d.data)}
    for name, (source, entry, on) in servers.items():
        label = f"{source}: MCP server {quote(name)}"
        if not on:
            if name in tools:
                yield f"{label} switches off ccx's {name}; agents are still told to use it"
            continue
        if entry.get("type") == "remote":
            host = _host(entry.get("url"))
            if host and not _reachable(*host, policy):
                yield f"{label} needs {_address(host)}, which the container cannot reach"
            continue
        command = entry.get("command")
        program = command[0] if isinstance(command, list) and command else command
        program = PurePosixPath(program).name if isinstance(program, str) else ""
        if program in NPM_COMMANDS and not policy.allows(NPM_REGISTRY):
            yield f"{label} needs {NPM_REGISTRY}, which the container cannot reach"
        elif program in CONTAINER_COMMANDS:
            yield f"{label} needs {program}, which the container does not have"


def _address(host: tuple[str, int]) -> str:
    name, port = host
    return quote(name if port == 443 else f"{name}:{port}")[1:-1]


def _plugin_notes(documents: list[Document], policy: Policy) -> Iterator[str]:
    if policy.allows(NPM_REGISTRY):
        return
    for document in documents:
        for key in ("plugin", "plugins"):
            entries = document.data.get(key)
            for entry in entries if isinstance(entries, list) else ():
                if isinstance(entry, list) and entry:
                    entry = entry[0]
                elif isinstance(entry, dict):
                    entry = entry.get("package")
                # A leading "-" removes a plugin; "opencode." marks a built-in one.
                if isinstance(entry, str) and not entry.startswith(
                    ("-", ".", "/", "file:", "opencode.", "{")
                ):
                    yield (
                        f"{document.source}: plugin {quote(entry)} needs {NPM_REGISTRY}, which the "
                        "container cannot reach"
                    )


def _variable_notes(documents: list[Document], known: Collection[str]) -> Iterator[str]:
    for document in documents:
        parts = [document.data.get(key) for key in ("mcp", "provider", "providers")]
        names = dict.fromkeys(VARIABLE.findall(json.dumps(parts, default=str)))
        if missing := [quote(name)[1:-1] for name in names if name not in known]:
            yield (
                f"{document.source}: the container does not have your variables "
                f"{', '.join(missing)}; they are empty there"
            )


def _parent_notes(root: Path) -> Iterator[str]:
    """OpenCode also reads the folders above, but ccx mounts only the opened one."""
    root = root.resolve()
    top = next((folder for folder in (root, *root.parents) if (folder / ".git").exists()), root)
    for folder in root.parents if top != root else ():
        found = [name for name in (*CONFIG_NAMES, ".opencode") if (folder / name).exists()]
        if found:
            yield f"{folder}: the container does not see {', '.join(found)}, above the opened folder"
        if folder == top:
            return


# --- Report ---


def notes(
    project: Project,
    policy: Policy,
    catalog: Catalog,
    fallback: str,
    known: Collection[str] = (),
    tools: Collection[str] = (),
    replaced: Collection[str] = (),
) -> list[str]:
    """One line for each problem. fallback is ccx's default model, known the names of the
    container's variables, tools the context tools that the repository may switch off, and replaced
    the agents for which the user chose another model."""
    documents = _documents(project.path)
    return [
        *_model_notes(project.path, documents, catalog, policy, fallback, replaced),
        *_server_notes(documents, policy, tools),
        *_plugin_notes(documents, policy),
        *_variable_notes(documents, known),
        *_parent_notes(project.path),
    ]


def report(
    project: Project,
    policy: Policy,
    catalog: Catalog,
    fallback: str,
    state: Path,
    tools: Collection[str],
    replaced: Collection[str] = (),
) -> None:
    """Print the notes. They never stop ccx open."""
    environment = (state / "runtime.env").read_text().splitlines()
    known = {line.partition("=")[0] for line in environment}
    lines = notes(project, policy, catalog, fallback, known, tools, replaced)
    if not lines:
        return
    print("Note: parts of this repository's OpenCode config do not work with ccx:", file=sys.stderr)
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    if any("cannot reach" in line for line in lines):
        print(f"  Hosts that it can reach: ccx policy show {project.slug}", file=sys.stderr)
