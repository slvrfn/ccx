import hashlib
import json
import re
import shlex
from pathlib import Path

import pytest
from click.testing import CliRunner

from ccx.cli import cli
from ccx.config import Settings
from ccx.generated import write_project_files
from ccx.project import Project, ProjectStore

GUIDES = Path(__file__).resolve().parents[1] / "docs/guides"


def test_guides(project: Project, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(project.path)
    run = CliRunner()
    home = ["--home", str(settings.home)]
    # `deps status --check` exits 1 by design on an uninitialized home, so the
    # guide loop runs against an initialized one. `ccx init` is idempotent.
    init = run.invoke(cli, home + ["init"])
    assert init.exit_code == 0, init.output
    for guide in [
        *GUIDES.glob("*.md"),
        *GUIDES.parent.glob("pilot/*.md"),
        GUIDES.parent / "releases/0.1.6.md",
    ]:
        content = guide.read_text()
        for link in re.findall(r"\]\(([^)]+)\)", content):
            assert (guide.parent / link).is_file()
        for command in re.findall(r"^ccx (.+)$", content, re.M):
            args = shlex.split(command)
            assert run.invoke(cli, home + args + ["--help"]).exit_code == 0
            if args[0] in ("open", "close", "verify", "plugin"):
                continue
            assert run.invoke(cli, home + args).exit_code == 0
    # CCX ships no sample plugin. Generate the two reviewed versions the guide assumes.
    assert not list(GUIDES.parent.rglob("*.js"))
    digests = []
    for version, folder in enumerate(("team-tools", "team-tools-v2"), start=1):
        source = project.path.parent / folder / "review.js"
        source.parent.mkdir()
        source.write_text(f"export const Review = async () => ({{}}); // v{version}\n")
        digests.append(hashlib.sha256(source.read_bytes()).hexdigest())
    printed = iter([digests[0], digests[1], digests[1]])
    states = iter(["pending add", "pending update", "pending removal"])
    store = ProjectStore(settings.home)
    store.save(project)
    for command in re.findall(r"^ccx (.+)$", (GUIDES / "opencode-plugins.md").read_text(), re.M):
        if command == "open .":
            # Exercise rendering only. Real sessions need the pinned Docker image.
            write_project_files(settings, project, store.location(project), {}, {})
            continue
        result = run.invoke(cli, home + shlex.split(command))
        assert result.exit_code == 0, result.output
        if command.startswith(("plugin add", "plugin remove")):
            assert next(printed) in result.output
        if command == "plugin list":
            assert next(states) in result.output
    assert (
        len(json.loads(run.invoke(cli, home + ["plugin", "list", "--json"]).stdout)["plugins"]) == 1
    )
    report = json.loads(run.invoke(cli, home + ["config", "show", project.slug, "--json"]).stdout)
    assert report["registered"] and report["path"] == str(project.path)
