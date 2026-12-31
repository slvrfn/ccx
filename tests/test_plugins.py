from pathlib import Path
from unittest.mock import patch

import pytest
from filelock import FileLock

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.opencode import plugins
from ccx.opencode.generated import plugin, write_project_files
from ccx.project import Project, ProjectStore
from tests.conftest import StubAgent


def test_lifecycle(settings: Settings, project: Project, tmp_path: Path) -> None:
    home = settings.home
    state = ProjectStore(home).location(project)
    src = tmp_path / "demo.js"
    src.write_bytes(b"// one\r\n")
    plugins.modify(home, project.path, src)
    assert not (state / "project.json").exists()
    other = tmp_path / "second" / project.path.name
    other.mkdir(parents=True)
    assert len(plugins.listing(home, other, plugin(Project.from_path(home)))["plugins"]) == 1

    def status() -> str:
        return str(
            plugins.listing(home, project.path, plugin(Project.from_path(home)))["plugins"][-1][
                "state"
            ]
        )

    assert status() == "pending add"
    server = {"command": ["test"], "timeout": 1000}
    write_project_files(settings, project, state, server, server, StubAgent())
    dst = state / "agent/opencode/plugins/ccx-user-demo.js"
    assert not dst.exists()
    for _ in range(2):
        write_project_files(settings, project, state, {}, {})
        assert dst.read_bytes() == src.read_bytes() and status() == "rendered"
    plugins.modify(home, project.path, src)
    src.write_text("// two")
    assert status() == "rendered"
    with pytest.raises(CcxError, match="replace"):
        plugins.modify(home, project.path, src)
    plugins.modify(home, project.path, src, replace=True)
    assert status() == "pending update"
    with (
        patch.object(plugins.Inventory, "recover", side_effect=[None, None, OSError]),
        pytest.raises(OSError),
    ):
        plugins.render(state)
    plugins.render(state)
    assert dst.read_text() == "// two"
    plugins.modify(home, project.path, name="demo")
    assert status() == "pending removal"
    dst.write_text("edited")
    with pytest.raises(CcxError, match="edited"):
        plugins.render(state)
    assert dst.read_text() == "edited"
    dst.write_text("// two")
    plugins.render(state)
    assert not dst.exists() and (dst.parent / "ccx-context.js").read_text() == plugin(project)


def test_refuse(settings: Settings, project: Project, tmp_path: Path) -> None:
    home = settings.home
    state = ProjectStore(home).location(project)
    for name in ("ccx-context", "ccx-user-a", "../demo", "x.js", "A", "a" * 65):
        with pytest.raises(CcxError):
            plugins.modify(home, project.path, name=name)
    src = tmp_path / "demo.js"
    (tmp_path / "dir.js").mkdir()
    (tmp_path / "link.js").symlink_to(src)
    for f in ("demo.js", "link.js", "dir.js", "demo.ts", "npm"):
        with pytest.raises(CcxError):
            plugins.modify(home, project.path, tmp_path / f)
    src.write_text("import x from 'external'")
    with pytest.raises(CcxError, match="dependency"):
        plugins.modify(home, project.path, src)
    src.write_text("// ok")
    with FileLock(state / "operation.lock"), pytest.raises(CcxError, match="progress"):
        plugins.modify(home, project.path, src)
    with (
        patch("ccx.opencode.plugins.is_running", return_value=True),
        pytest.raises(CcxError, match="watcher"),
    ):
        plugins.modify(home, project.path, src)
    dst = state / "agent/opencode/plugins/ccx-user-demo.js"
    dst.parent.mkdir(parents=True)
    dst.write_text("mine")
    with pytest.raises(CcxError, match="Unmanaged"):
        plugins.modify(home, project.path, src)
    assert dst.read_text() == "mine"
