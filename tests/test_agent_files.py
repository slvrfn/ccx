"""Agents that depend on a project's context tools, and agents of a single project."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from ccx.cli.commands import cli
from ccx.config import Settings, asset_root
from ccx.errors import CcxError
from ccx.opencode import agent_files, assignments
from ccx.opencode.agent_files import Setup, render
from ccx.project import TOOL_CHOICES, Project, ProjectStore

ABSENT = {
    "both": (),
    "claude-context": ("graphify",),
    "graphify": ("claude-context",),
    "none": ("claude-context", "graphify", "ccx-context"),
}


def including(project: Project, tools: str) -> Project:
    return Project.from_path(project.path, tools)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize("tools", TOOL_CHOICES)
def test_shipped_agents_name_only_included_tools(project: Project, tools: str) -> None:
    for path in (asset_root() / "agents").glob("*.md"):
        text = render(path.read_text(), including(project, tools), path.name)
        assert "{{ccx:" not in text
        assert not [name for name in ABSENT[tools] if name in text.lower()], path.name
        for leftover in ("  ", " ,", " .", ": .", "- \n", "\n\n\n"):
            before = path.read_text().count(leftover)
            assert text.count(leftover) <= before, (path.name, leftover)
    orchestrator = (asset_root() / "agents/orchestrator.md").read_text()
    text = render(orchestrator, including(project, tools), "orchestrator.md")
    assert all(f"the {name} MCP server" in text for name in TOOL_CHOICES[tools])


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ("both", "A\n- use s, and g.\nmid x end\nZ\n"),
        ("claude-context", "A\n- use s.\nmid  end\nZ\n"),
        ("graphify", "A\n- use g.\nmid x end\nZ\n"),
        ("none", "A\nmid  end\nZ\n"),
    ],
)
def test_sections(project: Project, tools: str, expected: str) -> None:
    text = (
        "A\n"
        "- {{ccx:any}}use {{ccx:claude-context}}s{{ccx:end}}{{ccx:both}}, and {{ccx:end}}"
        "{{ccx:graphify}}g{{ccx:end}}.{{ccx:end}}\n"
        "mid {{ccx:graphify}}x{{ccx:end}} end\n"
        "Z\n"
    )
    assert render(text, including(project, tools), "a.md") == expected


def test_sections_can_span_lines(project: Project) -> None:
    text = "a\n{{ccx:graphify}}\nb\n\nc\n{{ccx:end}}\nd"
    assert render(text, including(project, "both"), "a.md") == "a\nb\n\nc\nd"
    assert render(text, including(project, "none"), "a.md") == "a\nd"


@pytest.mark.parametrize("text", ["{{name}} {{ ccx }} {x}\n- \n\n", "---\na: 1\n---\n\n*  \n", ""])
def test_other_text_is_untouched(project: Project, text: str) -> None:
    for tools in TOOL_CHOICES:
        assert render(text, including(project, tools), "a.md") == text


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("---\na: 1\n---\nx\n{{ccx:graphfy}}y{{ccx:end}}", "a.md:5: unknown section"),
        ("x\n{{ccx:any}}y\nz", "a.md:2: this section has no"),
        ("x{{ccx:end}}", "a.md:1: .* closes no section"),
        ("---\nname: {{ccx:any}}a{{ccx:end}}\n---\nx", "only below the header"),
    ],
)
def test_invalid_sections(project: Project, text: str, message: str) -> None:
    for tools in ("both", "none"):
        with pytest.raises(CcxError, match=message):
            render(text, including(project, tools), "a.md")


def test_a_project_can_have_its_own_version(settings: Settings, project: Project) -> None:
    home = settings.home
    shared = write(home / "agents/reviewer.md", "---\nmode: subagent\n---\nshared\n")
    write(home / "agents/notes.txt", "x")
    target = agent_files.folders(home, project)[0]
    ProjectStore(home).save(project)
    result = CliRunner().invoke(
        cli,
        ["--home", str(home), "agents", "customize", "reviewer", "--project", str(project.path)],
    )
    assert result.exit_code == 0, result.output
    own = ProjectStore(home).location(project) / "agents/reviewer.md"
    assert own.read_text() == shared.read_text() and str(own) in result.output
    own.write_text("---\nmode: subagent\n---\nmine\n")
    write(own.parent / "extra.md", "only here\n")
    with pytest.raises(CcxError, match="already has its own copy"):
        agent_files.customize(home, project.path, "reviewer")
    with pytest.raises(CcxError, match="Available: .*reviewer"):
        agent_files.customize(home, project.path, "missing")

    assert agent_files.write(home, project) == []
    assert (target / "reviewer.md").read_text().endswith("mine\n")
    assert (target / "extra.md").exists() and not (target / "notes.txt").exists()
    other = Project.from_path(project.path.parent)
    assert agent_files.rendered(home, other)["reviewer.md"].endswith(b"shared\n")
    assert "extra.md" not in agent_files.rendered(home, other)

    own.unlink()
    (own.parent / "extra.md").unlink()
    agent_files.write(home, project)
    assert (target / "reviewer.md").read_text().endswith("shared\n")
    assert not (target / "extra.md").exists()


def test_the_role_of_an_own_version_is_not_shared(settings: Settings, project: Project) -> None:
    home = settings.home
    write(home / "agents/db.md", "---\nmode: subagent\n---\nshared")
    write(home / "agents/web.md", "---\nmode: subagent\n---\nshared")
    write(ProjectStore(home).location(project) / "agents/db.md", "---\nmode: subagent\n---\nmine")
    agents = {agent.name: agent for agent in assignments.inventory(home, project, Setup(True))[0]}
    assert agents["web"].shared and not agents["db"].shared
    assert agents["db"].mine and "this project" in agents["db"].source
    other = Project.from_path(project.path.parent)
    agents = {agent.name: agent for agent in assignments.inventory(home, other, Setup(True))[0]}
    assert agents["db"].shared


def test_text_about_an_absent_tool_is_reported_and_kept(
    settings: Settings, project: Project
) -> None:
    text = "Ask Graphify first.\n"
    path = write(settings.home / "agents/mine.md", text)
    assert agent_files.write(settings.home, including(project, "both")) == []
    (note,) = agent_files.write(settings.home, including(project, "none"))
    assert str(path) in note and "{{ccx:graphify}}" in note and "customize mine" in note
    target = agent_files.folders(settings.home, project)[0]
    assert (target / "mine.md").read_text() == text


def test_agents_can_get_another_name(settings: Settings, project: Project) -> None:
    text = (
        '---\nname: "db"\ndescription: The db agent\n---\nI am db. Ask `test-writer` or `@db`, '
        'agent: "db", \'db\', `db-admin`, `db".\n'
    )
    write(settings.home / "agents/sql.md", text)
    renamed = {"db": "ccx-db", "test-writer": "ccx-test-writer"}
    files = agent_files.rendered(settings.home, project, Setup(True, renamed=renamed, own=True))
    assert {"ccx-sql.md", "ccx-test-writer.md", "orchestrator.md"} < files.keys()
    assert not {"sql.md", "test-writer.md"} & files.keys()
    assert files["ccx-sql.md"].decode() == (
        '---\nname: "ccx-db"\ndescription: The db agent\n---\nI am db. Ask `ccx-test-writer` or '
        '`@ccx-db`, agent: "ccx-db", \'ccx-db\', `db-admin`, `db".\n'
    )
    for name in ("orchestrator.md", "ultracode.md"):  # Every shipped mention has one of the forms.
        assert b"ccx-test-writer" in files[name]
        assert b"test-writer" not in files[name].replace(b"ccx-test-writer", b"")
    # The others call the repository's agents.
    files = agent_files.rendered(settings.home, project, Setup(True, renamed=renamed))
    assert (
        b"ccx-test" not in files["orchestrator.md"] and b"`test-writer`" in files["orchestrator.md"]
    )
    assert b"Ask `test-writer`" in files["ccx-sql.md"] and b'"ccx-db"' in files["ccx-sql.md"]
    files = agent_files.rendered(settings.home, project, Setup(True, left_out=frozenset(["db"])))
    assert not {"sql.md", "ccx-sql.md"} & files.keys()


def test_names_without_rules_are_left_out(settings: Settings, project: Project) -> None:
    write(settings.home / "agents/db expert.md", "---\nmode: subagent\n---\nx")
    write(settings.home / "agents/b.md", '---\nname: "x*"\n---\nx')
    notes = "\n".join(agent_files.write(settings.home, including(project, "both")))
    assert 'cannot limit an agent named "db expert"' in notes and '"x*"' in notes
    names = {path.name for path in agent_files.folders(settings.home, project)[0].iterdir()}
    assert "orchestrator.md" in names and not {"db expert.md", "b.md"} & names
