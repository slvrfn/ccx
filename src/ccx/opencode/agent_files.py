"""The user's own OpenCode agents, as one project gets them.

The files in ``<ccx home>/agents`` serve all projects, and projects include different context
tools. So a file can mark text that depends on a tool, and every open renders the result into the
project's state. A file in ``<ccx home>/projects/<slug>/agents`` replaces the shared one there.

    {{ccx:graphify}}Use graphify for impact analysis.{{ccx:end}}

The conditions are the names in CONDITIONS. Sections can nest and span lines.

OpenCode finds the result in its global config folder, which it loads before the repository's config.
ccx writes nothing into the repository. If both have an agent with the same name, the user decides in
conflicts.py, and Setup holds what that means for the files.
"""

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ccx.config import asset_root
from ccx.errors import CcxError
from ccx.io import atomic_write
from ccx.opencode.overrides import PLAIN_NAME, quote, shared_layer
from ccx.opencode.plugins import NEXT, editing
from ccx.project import GRAPH, SEMANTIC, TOOL_CHOICES, Project, ProjectStore

RENDERED = "rendered-agents"  # In the project's state; mounted read-only at its host path.
CONDITIONS: dict[str, Callable[[Project], bool]] = {
    SEMANTIC: lambda project: project.semantic_enabled,
    GRAPH: lambda project: project.graph_enabled,
    "one": lambda project: project.tools in (SEMANTIC, GRAPH),
    "both": lambda project: project.tools == "both",
    "any": lambda project: project.tools != "none",
}
TAG = re.compile(r"\{\{ccx:([^{}\n]*)\}\}")
HEADER = re.compile(r"\ufeff?---[^\n]*\n.*?^---[^\n]*(?:\n|\Z)", re.DOTALL | re.MULTILINE)
EMPTY_LINE = re.compile(r"\s*(?:[-*+]|\d+[.)])?\s*")


@dataclass(frozen=True)
class Setup:
    """Which agents and config OpenCode gets in a session."""

    shared: bool = False  # The user's agents.
    repository: bool = True  # The repository's own OpenCode config.
    left_out: frozenset[str] = frozenset()  # The user's agents that the repository replaces.
    renamed: Mapping[str, str] = field(default_factory=dict)  # Or that get another name.
    own: bool = False  # The user's agents call the renamed ones, not the repository's.
    start: str = ""  # The agent to start with, whatever the repository says.


def folders(home: Path, project: Project) -> tuple[Path, Path]:
    """The rendered agents of the project, and the shared files. An older ccx linked to both."""
    return ProjectStore(home).location(project) / RENDERED, home / "agents"


def link_problem(project: Project) -> str | None:
    """What is unusual about the repository's folder for agents, or None."""
    for name in (".opencode", ".opencode/agents"):
        path = project.path / name
        if path.is_symlink():
            target = os.readlink(path)
            # The container has the repository at another path.
            inside = path.resolve().is_relative_to(project.path) and not os.path.isabs(target)
            note = "" if inside else ", which the container cannot read"
            return f"{name} is a symbolic link to {quote(target)[1:-1]}{note}"
        if path.exists() and not path.is_dir():
            return f"{name} is not a folder"
    return None


def overrides(home: Path, project: Project) -> dict[str, Path]:
    """The agents that only this project has, or has in another version."""
    return _files(ProjectStore(home).location(project) / "agents")


def sources(home: Path, project: Project) -> dict[str, Path]:
    """The file that each of the user's agents comes from in this project."""
    # Before the first open, the shipped files are not in the ccx home yet.
    shared = _files(asset_root() / "agents") | _files(home / "agents")
    return dict(sorted((shared | overrides(home, project)).items()))


def _files(folder: Path) -> dict[str, Path]:
    return {path.name: path for path in folder.glob("*.md") if path.is_file()}


def render(text: str, project: Project, source: str) -> str:
    """The text without the sections for tools that the project does not include."""
    header = found[0] if (found := HEADER.match(text)) else ""
    if TAG.search(header):
        # ccx reads the rules there from the source file, so they must not depend on a tool.
        raise CcxError(f"{source}: use {{{{ccx:...}}}} only below the header.")
    opened: list[tuple[int, bool]] = []  # The line of each open section, and whether it counts.
    result = [header]
    lines = re.findall(r"[^\n]*\n|[^\n]+", text[len(header) :])
    for number, line in enumerate(lines, header.count("\n") + 1):
        kept, tagged = [], False
        for index, part in enumerate(TAG.split(line)):
            if index % 2 == 0:
                if all(active for _, active in opened):
                    kept.append(part)
                continue
            tagged, name = True, part.strip()
            if name == "end":
                if not opened:
                    raise CcxError(f"{source}:{number}: {{{{ccx:end}}}} closes no section.")
                opened.pop()
            elif name in CONDITIONS:
                opened.append((number, CONDITIONS[name](project)))
            else:
                raise CcxError(
                    f"{source}:{number}: unknown section {{{{ccx:{part}}}}}. Use one of "
                    f"{', '.join(CONDITIONS)}, and end."
                )
        remaining = "".join(kept)
        if not (tagged and EMPTY_LINE.fullmatch(remaining)):
            result.append(remaining)
    if opened:
        raise CcxError(f"{source}:{opened[-1][0]}: this section has no {{{{ccx:end}}}}.")
    return "".join(result)


def names(home: Path, project: Project) -> dict[str, Path]:
    """The user's agents by the name that OpenCode gives them."""
    return {shared_layer(path).agent or path.stem: path for path in sources(home, project).values()}


def _placed(home: Path, project: Project, setup: Setup) -> Iterator[tuple[str, Path, str]]:
    """The file name, source, and new name of each agent that the project gets."""
    for name, path in names(home, project).items():
        if name in setup.left_out or not PLAIN_NAME.fullmatch(name):
            continue
        new = setup.renamed.get(name, name)
        yield new.removesuffix(name) + path.name, path, new


def _with_name(text: str, name: str, setup: Setup) -> str:
    """The text with the agent's new name, and those of the agents that it calls."""
    header = found[0] if (found := HEADER.match(text)) else ""
    body = text[len(header) :]
    line = f"name: {json.dumps(name)}"
    header = re.sub(r"^name[ \t]*:.*$", line.replace("\\", r"\\"), header, flags=re.MULTILINE)
    for old, new in setup.renamed.items() if setup.own else ():
        # Only where it is certainly a name. In other places, it may be an ordinary word.
        body = re.sub(rf"([`\"'])(@?){re.escape(old)}(?=\1)", rf"\g<1>\g<2>{new}", body)
    return header + body


def rendered(home: Path, project: Project, setup: Setup | None = None) -> dict[str, bytes]:
    """The content of each agent in this project. Fails for a section that is not valid."""
    result = {}
    setup = setup or Setup()
    for file, path, name in _placed(home, project, setup):
        content = path.read_bytes()
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            result[file] = content  # ccx cannot read its rules either, and says so.
            continue
        text = render(text, project, str(path))
        result[file] = (_with_name(text, name, setup) if setup.renamed else text).encode()
    return result


def write(home: Path, project: Project, setup: Setup | None = None) -> list[str]:
    """Render the agents into the project's state. Returns notes about what the user may not expect:
    text about tools that the project does not include, and agents that ccx leaves out."""
    # The folder stays, because a running container has it mounted.
    target = folders(home, project)[0]
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    setup = setup or Setup()
    contents = rendered(home, project, setup)
    for path in target.iterdir():
        if path.name not in contents:
            path.unlink()
    for name, content in contents.items():
        path = target / name
        if not path.is_file() or path.read_bytes() != content:
            path.write_bytes(content)
    return _notes(home, project, setup, contents)


def _notes(home: Path, project: Project, setup: Setup, contents: dict[str, bytes]) -> list[str]:
    absent = [tool for tool in (SEMANTIC, GRAPH) if tool not in TOOL_CHOICES[project.tools]]
    own = overrides(home, project)
    notes = [
        f"Note: {path} is not used, because ccx cannot limit an agent named {quote(name)}. "
        "Use only unaccented letters, digits, and . _ - in its name."
        for name, path in names(home, project).items()
        if not PLAIN_NAME.fullmatch(name)
    ]
    for file, path, _ in _placed(home, project, setup):
        text = contents[file].decode("utf-8", "replace").lower()
        for tool in (tool for tool in absent if tool in text):
            fix = f"Put that text between {{{{ccx:{tool}}}}} and {{{{ccx:end}}}}"
            if path.name not in own:
                fix += f", or give this project its own copy with ccx agents customize {path.stem}"
            notes.append(
                f"Note: {path} mentions {tool}, which this project does not include. {fix}."
            )
    return notes


def customize(home: Path, path: Path, name: str) -> str:
    """Copy a shared agent, so that this project can have another version of it."""
    project = Project.from_path(path)
    shared = _files(asset_root() / "agents") | _files(home / "agents")
    source = shared.get(f"{name}.md")
    if source is None:
        available = ", ".join(sorted(Path(item).stem for item in shared))
        raise CcxError(f"No shared agent file named {name!r}. Available: {available}.")
    target = ProjectStore(home).location(project) / "agents" / source.name
    with editing(home, project, "agents"):
        if target.exists() or target.is_symlink():
            raise CcxError(f"This project already has its own copy: {target}")
        atomic_write(target, source.read_text("utf-8"), 0o644)
    return (
        f"{project.slug} now uses its own copy of {name}: {target}\n"
        f"Edit it there. Delete it to use the shared agent again. {NEXT}"
    )
