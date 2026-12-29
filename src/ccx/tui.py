"""Questions in the terminal: menus, a table and text fields. Knows nothing about ccx.

Without a usable terminal the same questions are typed. Esc raises Back and Ctrl+C click.Abort.
prompt_toolkit is imported only for a question, because most commands ask nothing.
"""

import os
import shutil
import sys
import textwrap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

ENTER = "enter"
ESCAPE_SECONDS = 0.1  # Arrow keys also start with Esc, so wait for the rest of them.
NARROWEST_HELP = 24  # With less space beside the names, the help goes below them.
PAGE = 10
LEAST_ROWS = 3  # Of a list that shares a short terminal with a long message.


class Back(click.Abort):
    """The user left this question with Esc. Ctrl+C is a plain Abort."""


@dataclass(frozen=True)
class Option:
    value: str
    help: str = ""
    note: str = ""  # Such as "now".
    label: str = ""  # Shown instead of the value.

    @property
    def text(self) -> str:
        return (self.label or self.value) + (f" ({self.note})" if self.note else "")


@dataclass(frozen=True)
class _Row:
    text: str
    help: str = ""


def available() -> bool:
    """Whether the terminal can show menus. Otherwise the user types the answers."""
    usable = os.environ.get("TERM", "") not in ("", "dumb")
    return usable and sys.stdin.isatty() and sys.stdout.isatty()


def choose(
    label: str,
    options: Sequence[Option],
    default: str | None = None,
    filterable: bool = False,
    keep: bool = True,
) -> str:
    """The value of one option. Without a default, pressing Enter alone chooses nothing.

    The menu disappears, and with keep a line with the answer stays."""
    values = [option.value for option in options]
    if not available():
        width = shutil.get_terminal_size().columns
        for row in _aligned(options, len):
            click.echo("\n".join(f"  {line}" for line in _lines(row, width - 2)))
        kind = click.Choice(values)
        if default is None:
            return str(click.prompt(label, type=kind))
        return str(click.prompt(label, type=kind, default=default))
    from prompt_toolkit.utils import get_cwidth

    _, index = _pick(
        _aligned(options, get_cwidth),
        title=label,
        at=None if default is None else values.index(default),
        hint=f"{'type to filter   ' if filterable else ''}up/down move   enter choose   esc cancel",
        filterable=filterable,
    )
    chosen = options[index]
    if keep:
        click.echo(f"{label}: {chosen.label or chosen.value}")
    return chosen.value


def table(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    keys: Mapping[str, str],
    at: int = 0,
    status: str = "",
) -> tuple[str, int]:
    """The pressed key and the row it was pressed on. keys describes the letters that do something,
    and ENTER."""
    from prompt_toolkit.utils import get_cwidth

    columns = list(zip(header, *rows, strict=True))
    widths = [max(map(get_cwidth, column)) for column in columns]
    if sum(widths) + 2 * len(widths) <= shutil.get_terminal_size().columns:
        lines = [
            _Row("  ".join(map(_pad, row, widths, [get_cwidth] * len(widths))).rstrip())
            for row in (header, *rows)
        ]
    else:  # The other cells go below the first one.
        lines = [_Row(row[0], " / ".join(filter(None, row[1:]))) for row in (header, *rows)]
    hint = "   ".join(["up/down move", *(f"{key} {does}" for key, does in keys.items())])
    return _pick(
        lines[1:],
        header=lines[0],
        at=at,
        hint=f"{hint}   esc cancel",
        keys=[key for key in keys if key != ENTER],
        status=status,
    )


def text[T](label: str, parse: Callable[[str], T], default: str | None = None) -> T:
    """A line that parse accepts. It rejects one with a click.UsageError."""
    if not available():
        if default is None:
            typed: T = click.prompt(label, value_proc=parse)
        else:
            typed = click.prompt(label, value_proc=parse, default=default)
        return typed
    from prompt_toolkit import PromptSession
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.validation import ValidationError, Validator

    class Parses(Validator):
        def validate(self, document: Document) -> None:
            try:
                parse(document.text)
            except click.UsageError as exc:
                raise ValidationError(len(document.text), exc.message) from None

    bindings = KeyBindings()
    _bind_escape(bindings)
    session: PromptSession[str] = PromptSession(
        [("bold", f"{label}: ")],
        validator=Parses(),
        validate_while_typing=False,
        key_bindings=bindings,
        bottom_toolbar=[("noreverse", "enter accept   esc cancel")],
        reserve_space_for_menu=0,
    )
    session.app.ttimeoutlen = session.app.timeoutlen = ESCAPE_SECONDS
    try:
        return parse(session.prompt(default=default or ""))
    except (EOFError, KeyboardInterrupt):  # Ctrl+D in an empty field, or Ctrl+C.
        raise click.Abort from None


def _pad(text: str, width: int, measure: Callable[[str], int]) -> str:
    return text + " " * (width - measure(text))


def _aligned(options: Sequence[Option], measure: Callable[[str], int]) -> list[_Row]:
    if not any(option.help for option in options):
        return [_Row(option.text) for option in options]
    width = max(measure(option.text) for option in options)
    return [_Row(_pad(option.text, width, measure), option.help) for option in options]


def _lines(row: _Row, width: int) -> list[str]:
    """The row with its help beside it, or below it in a narrow terminal."""
    if not row.help.strip():  # It can be a name from a repository.
        return [row.text]
    indent = len(row.text) + 2
    below = width - indent < NARROWEST_HELP
    if below:
        indent = 2
    wrapped = textwrap.wrap(row.help, max(width - indent, 10), break_on_hyphens=False)
    helps = [" " * indent + line for line in wrapped]
    if below:
        return [row.text.rstrip(), *helps]
    return [f"{row.text}  {wrapped[0]}", *helps[1:]]


def _bind_escape(bindings: "KeyBindings") -> None:
    """Esc leaves the question. Terminals send Alt with a key as Esc and that key, so the bindings
    must not be eager, and the application needs ESCAPE_SECONDS as its timeoutlen."""

    @bindings.add("escape")
    @bindings.add("escape", "escape")
    def back(event: "KeyPressEvent") -> None:
        event.app.exit(exception=Back())

    @bindings.add("escape", "c-c")
    def abort(event: "KeyPressEvent") -> None:
        event.app.exit(exception=click.Abort())

    @bindings.add("escape", "<any>")
    def ignore(event: "KeyPressEvent") -> None:
        """Alt with a key that has no other binding. The key must not reach the next question."""


def _pick(
    rows: Sequence[_Row],
    *,
    at: int | None,
    hint: str,
    title: str = "",
    header: _Row | None = None,
    keys: Sequence[str] = (),
    filterable: bool = False,
    status: str = "",
) -> tuple[str, int]:
    """Show rows below the earlier output until a key chooses one, then remove them again."""
    from prompt_toolkit.application import Application, get_app
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.formatted_text import StyleAndTextTuples
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import Dimension, HSplit, Layout, ScrollOffsets, Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    shown = list(range(len(rows)))  # Those that match the filter.
    wanted = ""
    initial = at

    def lines(index: int) -> list[str]:
        return _lines(rows[index], get_app().output.get_size().columns - 2)

    def draw() -> StyleAndTextTuples:
        parts: StyleAndTextTuples = []
        for index in shown:
            first, *more = lines(index)
            here = index == at
            # Never parsed as markup: names can come from a repository or a server.
            parts.append(("bold" if here else "", f"{'>' if here else ' '} {first}\n"))
            parts += [("", f"  {line}\n") for line in more]
        return parts or [("", "  No match\n")]

    def cursor() -> Point:
        above = shown[: shown.index(at)] if at in shown else []
        return Point(0, sum(len(lines(index)) for index in above))

    def below() -> int:
        """Keeps the whole help of the row visible."""
        return len(lines(at)) - 1 if at is not None else 0

    def move(steps: int, wrap: bool = False) -> None:
        nonlocal at
        if not shown:
            return
        # Without a selection, start just outside the list: Down goes to the first row, Up to the last.
        here = shown.index(at) if at in shown else -1 if steps > 0 else 0
        target = here + steps
        at = shown[target % len(shown) if wrap else min(max(target, 0), len(shown) - 1)]

    def search(text: str) -> None:
        nonlocal wanted, shown, at
        cleared = bool(wanted) and not text
        wanted = text
        shown = [i for i, row in enumerate(rows) if text.lower() in row.text.lower()]
        if cleared:
            at = initial  # Enter must not choose a row that only the filter selected.
        elif at not in shown:
            at = shown[0] if shown else None

    bindings = KeyBindings()
    _bind_escape(bindings)

    @bindings.add("c-c")
    @bindings.add("c-d")
    @bindings.add("<sigint>")
    def abort(event: "KeyPressEvent") -> None:
        event.app.exit(exception=click.Abort())

    for names, steps, wrap in (
        (("up", "c-p"), -1, True),
        (("down", "c-n"), 1, True),
        (("pageup",), -PAGE, False),
        (("pagedown",), PAGE, False),
        (("home",), -len(rows), False),
        (("end",), len(rows), False),
    ):
        for name in names:
            bindings.add(name)(lambda event, steps=steps, wrap=wrap: move(steps, wrap))

    def press(event: "KeyPressEvent", key: str) -> None:
        if at is not None:
            event.app.exit(result=(key, at))

    for name in ("enter", "c-j"):  # Some terminals send a line feed for Enter.
        bindings.add(name)(lambda event: press(event, ENTER))
    for key in keys:
        bindings.add(key)(lambda event, key=key: press(event, key))
    if filterable:

        @bindings.add("<any>")
        def typed(event: "KeyPressEvent") -> None:
            if event.data.isprintable():  # Special keys send an escape sequence.
                search(wanted + event.data)

        @bindings.add(Keys.BracketedPaste)
        def pasted(event: "KeyPressEvent") -> None:
            search(wanted + "".join(filter(str.isprintable, event.data)))

        @bindings.add("backspace")
        def erase(event: "KeyPressEvent") -> None:
            search(wanted[:-1])

        @bindings.add("escape", "backspace")
        def erase_all(event: "KeyPressEvent") -> None:
            search("")

    def wrapped(content: str) -> str:
        width = get_app().output.get_size().columns
        # A name or an option such as --repo-config stays in one piece.
        texts = (textwrap.fill(row, width, break_on_hyphens=False) for row in content.split("\n"))
        return "\n".join(texts)

    def line(style: str, content: Callable[[], str]) -> Window:
        control = FormattedTextControl(lambda: [(style, wrapped(content()))])
        return Window(control, wrap_lines=True, dont_extend_height=True)

    def status_height() -> Dimension:
        """All of the status, so that only the list shrinks, but never more than fits."""
        others = 1 + LEAST_ROWS + len(wrapped(hint).split("\n"))  # One line for the header.
        room = max(get_app().output.get_size().rows - others, 1)
        return Dimension.exact(min(len(wrapped(f"{status}\n").split("\n")), room))

    if header:
        heading = f"  {header.text}" + (f": {header.help}" if header.help else "")
        parts = [Window(FormattedTextControl(heading, "bold"), dont_extend_height=True)]
    else:
        parts = [line("bold", lambda: title + (f"   filter: {wanted}" if wanted else ""))]
    control = FormattedTextControl(
        draw, focusable=True, show_cursor=False, get_cursor_position=cursor
    )
    parts.append(
        Window(
            control,
            wrap_lines=True,
            dont_extend_height=True,
            scroll_offsets=ScrollOffsets(bottom=below),
        )
    )
    if status:
        message = line("", lambda: f"{status}\n")
        message.height = status_height
        parts.append(message)
    parts.append(line("dim", lambda: hint))
    app: Application[tuple[str, int]] = Application(
        Layout(HSplit(parts), focused_element=control),
        key_bindings=bindings,
        erase_when_done=True,
    )
    app.ttimeoutlen = app.timeoutlen = ESCAPE_SECONDS
    try:
        return app.run()
    except (EOFError, KeyboardInterrupt):
        raise click.Abort from None
