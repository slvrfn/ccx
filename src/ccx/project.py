"""Stable project identities and per-project persistence."""

import hashlib
import re
import shlex
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ccx.errors import CcxError
from ccx.io import read_json, write_json

SEMANTIC, GRAPH = CONTEXT_TOOLS = "claude-context", "graphify"
# What a project can include, by the name that ccx open --tools takes.
TOOL_CHOICES: dict[str, tuple[str, ...]] = {
    "both": CONTEXT_TOOLS,
    SEMANTIC: (SEMANTIC,),
    GRAPH: (GRAPH,),
    "none": (),
}
# How the user works with OpenCode, by the name that ccx open --ui takes.
UI_CHOICES = TERMINAL, OPENCHAMBER = "terminal", "openchamber"
TOOL_PINS = {"GRAPHIFY_VERSION": GRAPH, "CLAUDE_CONTEXT_VERSION": SEMANTIC}


def collection_name(path: str) -> str:
    """The Milvus collection that Claude Context 0.1.15 uses for a codebase path."""
    return "code_chunks_" + hashlib.md5(path.encode(), usedforsecurity=False).hexdigest()[:8]


@dataclass(frozen=True)
class Project:
    path: Path
    slug: str
    graph_enabled: bool = True
    graph_out: str = "graphify-out"
    semantic_enabled: bool = True
    # Graphify is not included, but graph_out may hold a graph that the index must leave out.
    graph_kept: bool = False
    ui: str = TERMINAL
    ui_port: int = 0  # On the host's loopback interface. 0 before the first open with a GUI.

    @classmethod
    def from_path(
        cls, path: Path, tools: str = "both", graph_out: str = "graphify-out"
    ) -> "Project":
        resolved = path.expanduser().resolve()
        if not resolved.is_dir():
            raise CcxError(f"Repository directory does not exist: {resolved}")
        if any(char in str(resolved) for char in ("\n", "\r", ",")):
            raise CcxError("Docker bind paths cannot contain newlines or commas.")
        name = re.sub("[^a-z0-9-]+", "-", resolved.name.lower()).strip("-")[:40] or "repo"
        digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:8]
        included = TOOL_CHOICES[tools]
        return cls(resolved, f"{name}-{digest}", GRAPH in included, graph_out, SEMANTIC in included)

    @property
    def tools(self) -> str:
        """The included context tools, as a name in TOOL_CHOICES."""
        if self.semantic_enabled:
            return "both" if self.graph_enabled else SEMANTIC
        return GRAPH if self.graph_enabled else "none"

    def require(self, tool: str) -> None:
        """Fail if the project does not include a tool that a command needs."""
        if tool not in TOOL_CHOICES[self.tools]:
            wanted = tool if self.tools == "none" else "both"
            raise CcxError(
                f"This project does not include {tool}. To add it, run ccx open "
                f"{shlex.quote(str(self.path))} --tools {wanted}."
            )

    def require_any(self) -> None:
        """Fail if there is nothing to index."""
        if self.tools == "none":
            raise CcxError(
                "This project includes neither claude-context nor graphify, so there is nothing "
                f"to index. To add them, run ccx open {shlex.quote(str(self.path))} --tools both."
            )

    @property
    def mount(self) -> str:
        return f"/workspace/{self.slug}"

    @property
    def container(self) -> str:
        return f"ccx-{self.slug}"

    @property
    def volume(self) -> str:
        return f"ccx-{self.slug}-home"

    @property
    def network(self) -> str:
        return f"ccx-{self.slug}-int"

    @property
    def proxy(self) -> str:
        return f"ccx-{self.slug}-proxy"

    @property
    def gateway(self) -> str:
        return f"ccx-{self.slug}-gw"

    @property
    def relay(self) -> str:
        """The container that publishes the GUI, if the project has one."""
        return f"ccx-{self.slug}-ui"

    @property
    def gui(self) -> bool:
        return self.ui == OPENCHAMBER

    @property
    def milvus_name(self) -> str:
        """Milvus database, role and user name. Milvus limits user names to 32 characters."""
        name, digest = self.slug.rsplit("-", 1)
        return f"ccx_{name.replace('-', '_')[:19]}_{digest}"

    @property
    def collection(self) -> str:
        return collection_name(self.mount)


class ProjectStore:
    def __init__(self, home: Path) -> None:
        self.root = home / "projects"

    def directory(self, project: Project) -> Path:
        result = self.location(project)
        result.mkdir(parents=True, exist_ok=True, mode=0o700)
        return result

    def location(self, project: Project) -> Path:
        return self.root / project.slug

    def discover(self, target: str) -> tuple[Project, bool]:
        if (
            re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{8}", target)
            and (self.root / target / "project.json").is_file()
        ):
            return self.resolve(target), True
        proposed = Project.from_path(Path(target))
        if (self.location(proposed) / "project.json").is_file():
            return self.resolve(proposed.slug), True
        return proposed, False

    def save(self, project: Project) -> None:
        for metadata in self.root.glob("*/project.json"):
            other = read_json(metadata)
            existing = Project(Path(other["path"]), other["slug"])
            if existing.slug != project.slug and existing.collection == project.collection:
                raise CcxError(
                    "Claude Context's 32-bit collection hash collided with another project. "
                    "Use a different repository path."
                )
        data = asdict(project)
        data["path"] = str(project.path)
        write_json(self.directory(project) / "project.json", data)

    def all(self) -> list[Project]:
        return [self.resolve(p.parent.name) for p in sorted(self.root.glob("*/project.json"))]

    def resolve(self, target: str) -> Project:
        if re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{8}", target):
            candidate = self.root / target / "project.json"
        else:
            proposed = Project.from_path(Path(target))
            candidate = self.root / proposed.slug / "project.json"
        if not candidate.is_file():
            raise CcxError("Project not registered. Run ccx open <path> first.")
        data: dict[str, Any] = read_json(candidate)
        path, graph_out = Path(data["path"]), data["graph_out"]
        return Project(
            path,
            data["slug"],
            data["graph_enabled"],
            graph_out,
            data.get("semantic_enabled", True),  # Older projects always include it.
            data.get("graph_kept", (path / graph_out).exists()),
            data.get("ui", TERMINAL),
            data.get("ui_port", 0),
        )

    def stored(self, project: Project) -> Project | None:
        """The project as it was last opened, or None before the first open."""
        if (self.location(project) / "project.json").is_file():
            return self.resolve(project.slug)
        return None
