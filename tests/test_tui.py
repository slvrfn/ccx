"""The menus, the table and the fields, with real key presses. Other tests type their answers."""

import io
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import click
import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output

from ccx.app.model_limits import ContextSize, OutputLimit
from ccx.app.service import Removal
from ccx.app.updates import Updates
from ccx.cli import agent_editor, questions, tui
from ccx.cli.tui import Back, Option
from ccx.config import LEVELS
from ccx.errors import CcxError
from ccx.opencode import assignments
from ccx.opencode.conflicts import Choice, Conflicts
from ccx.opencode.overrides import Overrides
from ccx.project import Project

AVAILABLE = tui.available  # Before the fixture in conftest.py replaces it.
UP, DOWN, ENTER, ESC, CTRL_C = "\x1b[A", "\x1b[B", "\r", "\x1b", "\x03"
PAGE_UP, PAGE_DOWN, BACKSPACE, CLEAR = "\x1b[5~", "\x1b[6~", "\x7f", "\x15"
ALT_S, ALT_DOWN, ALT_BACKSPACE = "\x1bs", "\x1b" + DOWN, "\x1b\x7f"
HOME, END, LEFT, F5 = "\x1b[H", "\x1b[F", "\x1b[D", "\x1b[15~"
OPTIONS = [Option("one", "First"), Option("two", "Second"), Option("three")]


@pytest.fixture(autouse=True)
def menus(typed_questions: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ccx.cli.tui.available", lambda: True)
    monkeypatch.setattr("ccx.cli.tui.ESCAPE_SECONDS", 0.01)


@contextmanager
def keys(*pressed: str, columns: int = 80, rows: int = 24) -> Iterator[io.StringIO]:
    """Press keys. Too few of them end the input, which cancels like Ctrl+C."""
    written = io.StringIO()
    output = Vt100_Output(written, lambda: Size(rows, columns), enable_cpr=False)
    with create_pipe_input() as pipe, create_app_session(pipe, output):
        questions = iter(pressed)

        def feed() -> None:
            # One group for each question: what is left over would be lost between them.
            pipe.send_text(next(questions, CTRL_C))

        original = {"_pick": tui._pick}

        def pick(*args: Any, **kwargs: Any) -> Any:
            feed()
            return original["_pick"](*args, **kwargs)

        text = tui.text

        def field(*args: Any, **kwargs: Any) -> Any:
            feed()
            return text(*args, **kwargs)

        with patch("ccx.cli.tui._pick", pick), patch("ccx.cli.tui.text", field):
            yield written
        assert next(questions, None) is None, "a question was not asked"


# --- Menus ---


@pytest.mark.parametrize(
    ("pressed", "default", "expected"),
    [
        (ENTER + ENTER + DOWN + ENTER, None, "one"),  # Enter alone chooses nothing.
        (UP + ENTER, None, "three"),
        (DOWN + DOWN + ENTER, None, "two"),
        (DOWN * 4 + ENTER, None, "one"),
        (ENTER, "two", "two"),
        (UP + ENTER, "two", "one"),
        (PAGE_DOWN + ENTER, "one", "three"),
        (HOME + ENTER, None, "one"),
        (PAGE_UP + ENTER, None, "one"),
        (END + ENTER, None, "three"),
        (DOWN + "\n", None, "one"),  # Some terminals send a line feed for Enter.
        ("x3" + DOWN + ENTER, None, "one"),  # Other keys do nothing.
    ],
)
def test_choose(
    pressed: str, default: str | None, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with keys(pressed):
        assert tui.choose("Number", OPTIONS, default) == expected
    assert capsys.readouterr().out == f"Number: {expected}\n"


def test_esc_is_not_ctrl_c() -> None:
    with keys(ESC), pytest.raises(Back):
        tui.choose("Number", OPTIONS)
    with keys(ESC), pytest.raises(Back):
        tui.text("Name", str)
    for question in (lambda: tui.choose("Number", OPTIONS), lambda: tui.text("Name", str)):
        with keys(CTRL_C), pytest.raises(click.Abort) as raised:
            question()
        assert not isinstance(raised.value, Back)


@pytest.mark.parametrize(
    "ask",
    [
        lambda: tui.choose("Number", OPTIONS, "one"),
        lambda: tui.choose("Number", OPTIONS, "one", filterable=True),
        lambda: tui.table(("A",), [("x",)], {"s": "save"}),
        lambda: tui.text("Name", str),
    ],
)
def test_esc_and_alt(ask: Callable[[], Any]) -> None:
    """Terminals send Alt with a key as Esc and that key."""
    for pressed, expected in ((ESC, Back), (ESC + ESC, Back), (ESC + CTRL_C, click.Abort)):
        with keys(pressed), pytest.raises(click.Abort) as raised:
            ask()
        assert raised.type is expected
    for pressed in (ALT_S, ALT_DOWN, ALT_BACKSPACE, "\x1b[1;3B"):
        with keys(pressed + ENTER):
            assert ask() in ("one", (tui.ENTER, 0), "")


@pytest.mark.parametrize(
    ("pressed", "expected"),
    [
        ("7" + ENTER, "m7"),
        ("M1" + DOWN + ENTER, "m10"),
        ("zz" + ENTER + BACKSPACE * 2 + "9" + ENTER, "m9"),  # Nothing to choose at first.
        ("\x1b[200~m1\n1\x1b[201~" + ENTER, "m11"),  # Pasted.
        (ENTER, "m5"),
        (LEFT + F5 + "\x1b[3~" + ENTER, "m5"),  # Special keys are not text.
        ("zz" + BACKSPACE * 2 + ENTER, "m5"),  # Back to the current one, not to the first.
        ("7" + BACKSPACE + ENTER, "m5"),
        (DOWN + BACKSPACE + ENTER, "m6"),  # There was no filter to erase.
        ("m1" + ALT_BACKSPACE + ENTER, "m5"),
        ("m1" + ALT_BACKSPACE + "12" + ENTER, "m12"),
    ],
)
def test_filter(pressed: str, expected: str) -> None:
    models = [Option(f"m{number}") for number in range(30)]
    with keys(pressed):
        assert tui.choose("Model", models, "m5", filterable=True) == expected


@pytest.mark.parametrize("columns", [30, 80])
def test_small_terminal(columns: int) -> None:
    options = [Option(f"option-{n}", f"help {n} " * 12) for n in range(40)]
    with keys(DOWN * 30 + ENTER, columns=columns, rows=8) as screen:
        assert tui.choose("Number", options) == "option-29"
    assert "too small" not in screen.getvalue()


def test_names_cannot_control_the_terminal() -> None:
    name = "a\x1b[2J\x07<b>x</b>"
    with keys(DOWN + ENTER) as screen:
        tui.choose("Agent", [Option("1", name, label=name)], keep=False)
    assert "\x1b[2J" not in screen.getvalue() and "\x07" not in screen.getvalue()
    assert "<b>x</b>" in screen.getvalue()


def test_text() -> None:
    def parse(text: str) -> int:
        if not text.isdigit():
            raise click.UsageError("Enter a number.")
        return int(text)

    with keys("x" + ENTER + BACKSPACE + "12" + ENTER):  # The rejected text stays.
        assert tui.text("Size", parse) == 12
    with keys(ENTER):
        assert tui.text("Size", parse, "500") == 500


@pytest.mark.parametrize(
    ("pressed", "expected"),
    [
        ("\x1bbX" + ENTER, "abc Xdef"),  # Alt+B, which many terminals send for Alt+Left.
        ("\x1b\x7f" + ENTER, "abc "),
        ("\x1bq" + ENTER, "abc def"),  # Does nothing, but is not Esc.
        ("\x01\x04" + ENTER, "bc def"),  # Ctrl+D deletes, as in a shell.
    ],
)
def test_editing_keys_do_not_cancel(pressed: str, expected: str) -> None:
    with keys(pressed):
        assert tui.text("Name", str, "abc def") == expected


def test_ctrl_d_cancels_an_empty_field() -> None:
    with keys("\x04"), pytest.raises(click.Abort):
        tui.text("Name", str)


@pytest.mark.parametrize("menu", [True, False])
def test_blank_help(monkeypatch: pytest.MonkeyPatch, menu: bool) -> None:
    # The name of an agent can come from a repository.
    monkeypatch.setattr("ccx.cli.tui.available", lambda: menu)
    monkeypatch.setattr("click.prompt", Mock(return_value="ccx"))
    found = Conflicts(("x",), (), "orchestrator", " ")
    with keys(*([DOWN + ENTER] if menu else [])):
        assert questions.ask_conflicts(found, Choice()) == Choice("both", "ccx")


def test_table() -> None:
    rows = [("a", "x"), ("b", "y"), ("c", "z")]
    for pressed, expected in (("m", ("m", 1)), (DOWN + ENTER, (tui.ENTER, 2)), ("qs", ("s", 1))):
        with keys(pressed):
            assert tui.table(("A", "B"), rows, {"m": "x", "s": "x", tui.ENTER: "x"}, 1) == expected


def test_table_in_a_narrow_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "20")
    with keys(ENTER, columns=20) as screen:
        tui.table(("Agent", "Role"), [("explore", "a-long-role-name")], {})
    # Below the name. The renderer writes the last column on its own.
    assert "    a-long-role-nam" in screen.getvalue()


@pytest.fixture
def last_screen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The lines that were on the screen when the last question was answered."""
    shown: list[str] = []
    leave = Application.exit

    def exit(app: Any, **kwargs: Any) -> None:
        screen = app.renderer.last_rendered_screen
        columns = range(app.output.get_size().columns)
        rows = [screen.data_buffer[y] for y in range(screen.height)]
        shown[:] = ["".join(row[x].char for x in columns).rstrip() for row in rows]
        leave(app, **kwargs)

    monkeypatch.setattr(Application, "exit", exit)
    return shown


@pytest.mark.parametrize("problem", ["Not saved: Stop the watcher.", ""])
@pytest.mark.parametrize(("columns", "rows"), [(60, 14), (80, 12), (60, 10), (40, 12), (80, 30)])
def test_a_message_fits_in_a_short_terminal(
    monkeypatch: pytest.MonkeyPatch, last_screen: list[str], columns: int, rows: int, problem: str
) -> None:
    monkeypatch.setenv("COLUMNS", str(columns))
    problem = problem or assignments.undecided_message("code-reviewer")
    status = "\n".join([problem, *(f"{mark}: what this means in the table" for mark in "abc")])
    agents = [(f"agent-{number}", "reviewer", "session") for number in range(14)]
    with keys(ENTER, columns=columns, rows=rows):
        tui.table(("Agent", "Role", "Model"), agents, agent_editor.AGENT_KEYS, 9, status)
    text = " ".join(" ".join(last_screen).split())
    assert len(last_screen) <= rows and "too small" not in text
    assert problem in text and "> agent-9" in text and text.endswith("esc cancel")


def test_a_tiny_terminal_still_shows_the_list(last_screen: list[str]) -> None:
    with keys(ENTER, columns=80, rows=6):
        tui.table(("A",), [("x",), ("y",)], {}, 1, "Long. " * 200)
    assert "> y" in last_screen


@pytest.mark.parametrize(
    ("stdin", "stdout", "term", "expected"),
    [
        (True, True, "xterm", True),
        (False, True, "xterm", False),
        (True, False, "xterm", False),
        (True, True, "dumb", False),
        (True, True, None, False),
    ],
)
def test_available(
    monkeypatch: pytest.MonkeyPatch, stdin: bool, stdout: bool, term: str | None, expected: bool
) -> None:
    monkeypatch.setattr(sys, "stdin", Mock(isatty=lambda: stdin))
    monkeypatch.setattr(sys, "stdout", Mock(isatty=lambda: stdout))
    monkeypatch.delenv("TERM", raising=False)
    if term:
        monkeypatch.setenv("TERM", term)
    assert AVAILABLE() is expected


# --- The questions of ccx open ---

CONFLICTS = Conflicts(("x",), (("reviewer", "ccx-reviewer"),))
REMOVAL = Removal(Mock(), {"graphify": "the graph"})


@pytest.mark.parametrize(
    ("ask", "answers"),
    [
        (questions.ask_tools, ["both", "claude-context", "graphify", "none", None]),
        (lambda: questions.ask_remove_tools(REMOVAL), ["keep", "delete", "cancel"]),
        (lambda: questions.ask_embedding_change("Changed."), ["rebuild", "skip", "cancel"]),
        (lambda: questions.ask_update(Updates("Old.")), [True, False]),
        (
            lambda: questions.ask_repo_permissions(Mock(spec=Overrides)),
            ["enforce", "allow", "cancel"],
        ),
        (lambda: questions.ask_context_size(ContextSize("m", 200, 100)), [100, 200, None]),
        (
            lambda: questions.ask_conflicts(CONFLICTS, Choice()),
            [Choice("both", name) for name in ("ccx", "repository", "skip")],
        ),
    ],
)
def test_open_questions(ask: Callable[[], Any], answers: Sequence[Any]) -> None:
    for number, answer in enumerate(answers, 1):
        with keys(ENTER + DOWN * number + ENTER):
            assert ask() == answer
    for leave in (ENTER + ESC, ENTER + CTRL_C):  # Enter alone never decides.
        with keys(leave):
            assert ask() in (None, False, "cancel")


def test_conflicts_and_numbers() -> None:
    with keys(DOWN + ENTER, UP + ENTER):
        assert questions.ask_conflicts(CONFLICTS, None) == Choice("both", "skip")
    with keys(DOWN * 4 + ENTER):
        assert questions.ask_conflicts(CONFLICTS, None) is None
    with keys("0" + ENTER + CLEAR + "5000" + ENTER):
        assert questions.ask_context_size(ContextSize("m", None, None)) == 5000
    with keys(ENTER):
        assert questions.ask_output_limit(OutputLimit("m", 1000, 500)) == 500
    with keys(CLEAR + "1000" + ENTER + BACKSPACE + ENTER):
        assert questions.ask_output_limit(OutputLimit("m", 1000, 500)) == 100
    with keys(ESC):
        assert questions.ask_output_limit(OutputLimit("m", 1000, 500)) is None


def test_permissions(settings: Any, project: Project) -> None:
    folder = project.path / ".opencode/agents"
    folder.mkdir(parents=True)
    (folder / "db.md").write_text("---\nmode: subagent\n---\nx")
    home = settings.home
    proposal = assignments.propose(home, project, home / "none", attended=True)
    change, accept = DOWN * 2 + ENTER, DOWN + ENTER
    with keys(accept):
        assert questions.ask_permissions(proposal) == proposal
    with keys(change, UP + ENTER, ENTER, accept):
        changed = questions.ask_permissions(proposal)
    assert changed is not None and changed.level == LEVELS[LEVELS.index(proposal.level) - 1]
    assert changed.agents == proposal.agents
    # Esc undoes only this change.
    with keys(change, UP + ENTER, ESC, accept):
        assert questions.ask_permissions(proposal) == proposal
    with keys(change, UP + ENTER, CTRL_C):
        assert questions.ask_permissions(proposal) is None


# --- ccx agents ---


@pytest.fixture
def agents(
    settings: Any, project: Project, listed_models: list[str], capsys: pytest.CaptureFixture[str]
) -> Callable[..., str]:
    settings.initialize()
    listed_models[:] = ["small", "large"]

    def run(*pressed: str) -> str:
        """Every group of keys answers one question. The table is one each time that it appears."""
        capsys.readouterr()
        with keys(*pressed) as screen:
            agent_editor.ask_agents(settings.home, assignments.desk(settings.home, project.path))
        return capsys.readouterr().out + screen.getvalue()

    return run


def saved(settings: Any, project: Project) -> assignments.Choices:
    return assignments.load_choices(settings.home / "projects" / project.slug)


def at(settings: Any, project: Project, name: str) -> str:
    """The keys that move from the first agent to this one."""
    rows = assignments.listing(settings.home, project.path)["agents"]
    return DOWN * [row["name"] for row in rows].index(name)


def test_agents_are_saved(agents: Callable[..., str], settings: Any, project: Project) -> None:
    explore = at(settings, project, "explore")
    tester = list(assignments.load_roles(settings.home)).index("tester")
    now = list(assignments.load_roles(settings.home)).index("reviewer")
    role = (DOWN * (tester - now) if tester > now else UP * (now - tester)) + ENTER
    output = agents(explore + "m", "large" + ENTER, "r", role, "s")
    assert "explore uses large, in this project" in output
    assert "explore has the role tester, in this project" in output
    choices = saved(settings, project)
    assert choices.models == {"explore": "large"} and choices.roles["explore"][0] == "tester"
    # Enter asks for both. Esc in the second question keeps the first answer.
    output = agents(explore + ENTER, UP * 2 + ENTER, ESC, "s")
    assert "explore uses the model of the session" in output
    assert not saved(settings, project).models


@pytest.mark.parametrize(
    "leave",
    [
        (ESC, DOWN + ENTER),
        (CTRL_C,),
        ("m", CTRL_C),
        (ESC, ESC, ESC, CTRL_C),
        ("m", ALT_S + ESC, ALT_S + CTRL_C),  # Alt+S is not "save".
    ],
)
def test_agents_are_not_saved(
    agents: Callable[..., str], settings: Any, project: Project, leave: tuple[str, ...]
) -> None:
    before = {path: path.read_bytes() for path in settings.home.rglob("*") if path.is_file()}
    output = agents("m", "large" + ENTER, *leave)
    assert "Nothing was changed." in output and "Saved" not in output
    assert "changed, but not saved yet" in output
    assert before == {p: p.read_bytes() for p in settings.home.rglob("*") if p.is_file()}


def test_nothing_to_discard(agents: Callable[..., str]) -> None:
    assert "Nothing was changed." in agents(ESC)
    assert "Nothing was changed." in agents("m", ESC, "s")


def test_agents_with_a_problem(
    agents: Callable[..., str], settings: Any, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder: Path = project.path / ".opencode/agents"
    folder.mkdir(parents=True)
    (folder / "code-reviewer.md").write_text("---\nmode: subagent\n---\nx")
    reviewer = at(settings, project, "code-reviewer")
    assert "First choose which to use" in agents(reviewer + ENTER, ESC)

    monkeypatch.setattr("ccx.opencode.plugins.is_running", Mock(side_effect=[True, False]))
    output = agents("m", "large" + ENTER, "s", "s")
    assert "Not saved: Stop the watcher" in output and "Saved:" in output
    assert set(saved(settings, project).models.values()) == {"large"}

    monkeypatch.setattr(
        "ccx.network.models.fetch_models", Mock(side_effect=CcxError("No connection."))
    )
    explore = at(settings, project, "explore")
    assert "you cannot choose a model now" in agents(explore + "m", ESC)


def test_a_suggested_role_needs_a_choice(
    agents: Callable[..., str], settings: Any, project: Project
) -> None:
    folder: Path = project.path / ".opencode/agents"
    folder.mkdir(parents=True)
    (folder / "db.md").write_text("---\nmode: subagent\n---\nx")
    database = at(settings, project, "db")
    assert "Nothing was changed." in agents(database + "r", ENTER + ESC, "s")
    assert "db has the role" in agents(database + "r", DOWN + ENTER, "s")
    assert "db" in saved(settings, project).roles
