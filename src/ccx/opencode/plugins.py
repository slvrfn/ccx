"""Explicit OpenCode imports. Journal each owned file before changing it."""

import hashlib
import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from ccx.context.watch import is_running
from ccx.errors import CcxError
from ccx.io import atomic_write, read_json, write_json
from ccx.project import Project, ProjectStore

GUIDE = "Use a reviewed self-contained .js file. See docs/guides/team-setup.md for bundling."
NEXT = "Exit OpenCode, stop any watcher and run ccx open . in the target project."


def check(name: str) -> None:
    if (
        not isinstance(name, str)
        or not re.fullmatch("[a-z][a-z0-9-]{0,63}", name)
        or name == "ccx-context"
        or name.startswith("ccx-user-")
    ):
        raise CcxError(
            "Invalid or reserved plugin name. Use lowercase letters, digits and hyphens, starting with a letter (max 64)."
        )


def digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def body(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise CcxError("Missing, linked or nonregular file. " + GUIDE)
    try:
        return path.read_bytes().decode()
    except UnicodeError:
        raise CcxError("Expected UTF-8. " + GUIDE) from None


def checked(state: Path, relative: str) -> Path:
    path = state.parent
    if path.is_symlink():
        raise CcxError("Refusing linked project storage.")
    for part in (state.name, *Path(relative).parts):
        path /= part
        if path.is_symlink():
            raise CcxError("Refusing linked plugin state.")
    return path


class Inventory:
    def __init__(self, state: Path, rendered: bool = False) -> None:
        self.folder = checked(state, "agent/opencode/plugins" if rendered else "plugins/opencode")
        self.prefix = "ccx-user-" if rendered else ""
        self.manifest = checked(
            state, "plugins/rendered.json" if rendered else "plugins/imports.json"
        )
        self.journal = checked(state, str(self.manifest.relative_to(state)) + ".pending")
        self.records: dict[str, dict[str, str]] = (
            read_json(self.manifest) if self.manifest.exists() else {}
        )
        if not isinstance(self.records, dict):
            raise CcxError("Invalid plugin manifest.")
        for name, record in self.records.items():
            self.validate(name, record)

    def validate(self, name: str, record: dict[str, str]) -> None:
        check(name)
        if (
            not isinstance(record, dict)
            or record.get("basename") != name + ".js"
            or not re.fullmatch("[0-9a-f]{64}", str(record.get("digest")))
        ):
            raise CcxError("Invalid plugin record.")

    def file(self, name: str) -> Path:
        check(name)
        return self.folder / (self.prefix + name + ".js")

    def actual(self, name: str) -> dict[str, str] | None:
        path = self.file(name)
        if not path.is_symlink() and not path.exists():
            return None
        return {"basename": name + ".js", "digest": digest(body(path))}

    def verify(self, name: str) -> None:
        if self.actual(name) != self.records.get(name):
            raise CcxError(
                f"Unmanaged, edited or missing plugin {name}; preserve it and reconcile with the manifest."
            )

    def recover(self) -> None:
        if not self.journal.exists():
            return
        pending = read_json(self.journal)
        if not isinstance(pending, dict) or set(pending) != {"name", "before", "after"}:
            raise CcxError("Invalid plugin journal.")
        name = pending["name"]
        check(name)
        before, after = pending["before"], pending["after"]
        for entry in (before, after):
            if entry is not None:
                self.validate(name, entry)
        actual = self.actual(name)
        if self.records.get(name) not in (before, after) or actual not in (before, after):
            raise CcxError(
                "Interrupted plugin operation conflicts with local edits; review before retrying."
            )
        if actual is None:
            self.records.pop(name, None)
        else:
            self.records[name] = actual
        write_json(self.manifest, self.records)
        self.journal.unlink()

    def change(self, name: str, text: str | None) -> None:
        self.verify(name)
        after = None if text is None else {"basename": name + ".js", "digest": digest(text)}
        before = self.records.get(name)
        if before == after:
            return
        write_json(self.journal, {"name": name, "before": before, "after": after})
        if text is None:
            self.file(name).unlink()
        else:
            atomic_write(self.file(name), text, 0o644 if self.prefix else 0o600)
        self.recover()


def render(state: Path) -> None:
    src, dst = Inventory(state), Inventory(state, True)
    src.recover()
    dst.recover()
    desired = {}
    for name, record in src.records.items():
        text = body(src.file(name))
        if digest(text) != record["digest"]:
            raise CcxError(f"Edited snapshot {name}; restore the reviewed copy.")
        desired[name] = text
    names = sorted(src.records.keys() | dst.records.keys())
    for name in names:
        dst.verify(name)
    for name in names:
        dst.change(name, desired.get(name))


@contextmanager
def editing(home: Path, project: Project, subject: str) -> Generator[Path]:
    """The project's state directory, locked for a change between sessions."""
    state = ProjectStore(home).location(project)
    checked(state, "operation.lock")
    checked(state, "watch.lock")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = FileLock(state / "operation.lock", timeout=0)
    try:
        lock.acquire()
    except Timeout:
        raise CcxError("Project operation in progress; retry later.") from None
    try:
        if is_running(state):
            raise CcxError(f"Stop the watcher before changing {subject}.")
        yield state
    finally:
        lock.release()


def modify(
    home: Path, path: Path, source: Path | None = None, name: str = "", replace: bool = False
) -> str:
    project = Project.from_path(path)
    text = None
    if source is not None:
        if source.suffix != ".js":
            raise CcxError(GUIDE)
        name = source.stem
        check(name)
        text = body(source)
        if re.search(
            r"""(?:^\s*import\s+(?!type\b)|\bfrom\s*|\b(?:require|import)\s*\()\s*['"](?!node:|bun:)""",
            text,
            re.M,
        ):
            raise CcxError("Possible external dependency. " + GUIDE)
    check(name)
    with editing(home, project, "plugins") as state:
        src = Inventory(state)
        src.recover()
        src.verify(name)
        old = src.records.get(name)
        if text is None and not old:
            raise CcxError("Plugin is not imported.")
        if text is not None:
            dst = Inventory(state, True)
            dst.recover()
            dst.verify(name)
            if old and old["digest"] != digest(text) and not replace:
                raise CcxError("Changed plugin; review and use --replace.")
        src.change(name, text)
        sha = (src.records.get(name) or old or {})["digest"]
        return f"{project.slug} {name} sha256:{sha} {'removed' if text is None else 'configured'}. {NEXT}"


def listing(home: Path, path: Path, builtin: str) -> dict[str, Any]:
    project = Project.from_path(path)
    state = ProjectStore(home).location(project)
    src, dst = Inventory(state), Inventory(state, True)
    if src.journal.exists() or dst.journal.exists():
        raise CcxError("Interrupted plugin operation; retry the change or reopen to reconcile.")
    built = dst.folder / "ccx-context.js"
    status = (
        "pending add"
        if not built.exists()
        else "rendered"
        if body(built) == builtin
        else "different/review"
    )
    rows = [dict(name="ccx-context", kind="built-in", digest=digest(builtin), state=status)]
    for name in sorted(src.records.keys() | dst.records.keys()):
        src.verify(name)
        dst.verify(name)
        new, old = src.records.get(name), dst.records.get(name)
        status = (
            "pending removal"
            if not new
            else "pending add"
            if not old
            else "pending update"
            if new != old
            else "rendered"
        )
        rows.append(
            dict(name=name, kind="imported", digest=(new or old or {})["digest"], state=status)
        )
    return {
        "project": project.slug,
        "scope": "CCX-managed OpenCode only",
        "running": "not checked",
        "plugins": rows,
        "next": NEXT,
    }
