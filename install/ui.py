# SPDX-License-Identifier: MIT
"""Terminal UI helpers for the Metnos installer.

Built on ``rich`` (installed by bootstrap.sh into the venv before this
module is imported). Provides:

- ``banner()`` — large phase heading with subtitle
- ``step()`` / ``ok()`` / ``warn()`` / ``fail()`` — single-line status
- ``progress()`` — context manager around ``rich.progress.Progress``
- ``ask()`` / ``confirm()`` / ``choice()`` — interactive prompts
- ``summary_panel()`` — final/intermediate phase status table

All output goes to stdout via the singleton ``Console`` so it composes
correctly with rich's progress bars. No global state beyond the console.
"""

from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from typing import Iterable

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TaskProgressColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from . import i18n

_ACCENT = "cyan"
_console = Console()


def use_plain_output() -> None:
    """Keep the caller's display mode across the service-account handoff."""
    global _console
    _console = Console(force_terminal=False, force_interactive=False, color_system=None,
                       width=shutil.get_terminal_size().columns)


if ("NO_COLOR" in os.environ or not sys.stdout.isatty()
        or os.environ.get("TERM") in ("dumb", "unknown")):
    use_plain_output()


def interactive() -> bool:
    return _console.is_interactive and sys.stdin.isatty() and _console.file.isatty()


def _card(title: str, *body, label: str = "METNOS   /   SETUP") -> None:
    """A stable heading that also reads well in monochrome and scrollback."""
    title_line = Text(title, style="bold")
    try:
        _console.print()
        _console.print(Panel(Group(title_line, *body), title=label, title_align="left",
                             border_style=_ACCENT, padding=(0, 1), width=min(_console.width, 92)))
    except Exception:
        _console.print(title_line, *body, sep="\n")


def banner(title: str, subtitle: str = "", *, phase: int | None = None) -> None:
    body = [Text(subtitle)] if subtitle else []
    if phase is not None:
        path = Text()
        for n in range(1, 7):
            name = f" {i18n.t(f'phase_{n}')}" if _console.width >= 79 else ""
            path.append((" " if n > 1 else "") + ("▸" if n == phase else " ") + str(n) + name,
                        style="bold cyan" if n == phase else "dim")
        body.append(path)
    _card(title, *body)


def plan(profile: str, tip: str, *, warning: bool, only: int | None) -> None:
    rows = [Text(i18n.t("only_phase", num=only), "bold") if only else
            Text(i18n.t("phase_plan"), _ACCENT)]
    for key, message, style in (("Services", profile, ""),
                                ("Paid AI" if warning else "Options", tip, "yellow" if warning else ""),
                                ("System access", i18n.t("system_effects"), "")):
        rows.append(Text.assemble(("\n" + key + "\n", "bold cyan"), (message, style)))
    _card(i18n.t("main_welcome_title"), *rows)
    info(i18n.t("main_welcome_intro"))


def checks(results) -> None:
    try:
        _check_table(results)
    except Exception:
        for check in results:
            if check.ok:
                ok(f"{check.name} · {check.detail}")
            else:
                level = i18n.t("required" if check.fatal else "advisory")
                warn(f"{level} · {check.name} · {check.detail}")


def _check_table(results) -> None:
    """Keep the check, result and any remedy together at narrow widths."""
    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(no_wrap=True)
    grid.add_column(ratio=2)
    if _console.width >= 68:
        grid.add_column(ratio=3)
    for check in results:
        flag = "✓" if check.ok else "!"
        level = "" if check.ok else i18n.t("required" if check.fatal else "advisory") + " · "
        detail = Text(level + check.detail)
        name = Text(check.name, style="bold")
        columns = (name, detail) if _console.width >= 68 else (Group(name, detail),)
        grid.add_row(Text(flag, "green" if check.ok else "bold yellow"), *columns)
    _console.print(grid)


def step(msg: str) -> None:
    _console.print(f"  [{_ACCENT}]›[/] [bold]{msg}[/bold]")


def ok(msg: str) -> None:
    _console.print(f"  [green]✓[/green] {msg}")


def warn(msg: str) -> None:
    _console.print(f"  [yellow]![/yellow] {msg}")


def fail(msg: str, *, exit_code: int = 1) -> None:
    _console.print(f"  [red]✗[/red] {msg}", style="red")
    sys.exit(exit_code)


def info(msg: str) -> None:
    """Indented secondary info (less prominent than step)."""
    _console.print(f"    [dim]{msg}[/dim]")


@contextmanager
def activity(label: str):
    """Show elapsed time for one long operation with no measurable total."""
    timer = None
    if interactive():
        try:
            timer = Progress(SpinnerColumn(), TextColumn("{task.description}"), TimeElapsedColumn(),
                             console=_console, transient=True, refresh_per_second=1,
                             redirect_stdout=False, redirect_stderr=False)
            timer.add_task(label, total=None)
            timer.start()
        except Exception:
            pass
    try:
        yield
    finally:
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass


@contextmanager
def progress(description: str = "", *, download: bool = True):
    """Context manager returning a rich ``Progress``.

    Use ``progress.add_task()`` inside the ``with`` block. Supports both
    indeterminate spinners and determinate bars (for downloads).

    Example::

        with progress() as p:
            tid = p.add_task("Downloading model", total=size_bytes)
            for chunk in stream:
                p.update(tid, advance=len(chunk))
    """
    cols = [
        SpinnerColumn(style="blue"),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=None),
        TaskProgressColumn(),
    ]
    if download:
        cols.append(DownloadColumn())
        if _console.width >= 85:
            cols.append(TransferSpeedColumn())
    if _console.width >= 70:
        cols.append(TimeRemainingColumn())
    with Progress(*cols, console=_console, transient=False) as p:
        yield p


def _select(question: str, options: list[str], default: str, label: str = "") -> str:
    """Only public choices use a live menu. Consent, free text and secrets never do."""
    prompt = f"{question} ({'/'.join(options)})"
    if not interactive() or _console.width < 42 or _console.height < 12:
        return ask(prompt, default=default)
    value = ""
    pos = options.index(default)
    escape = ""
    reply = None
    try:
        # Only the arrow-key menu needs a POSIX terminal.
        import termios
        import tty

        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)
            with Live(console=_console, auto_refresh=False, transient=True,
                      redirect_stdout=False, redirect_stderr=False) as live:
                while True:
                    line = Text()
                    for i, option in enumerate(options):
                        line.append(("▸ " if pos == i else "  ") + option + "   ",
                                    "bold cyan" if pos == i else "")
                    line.append(f"Default: {default}", "dim")
                    hint = Text("← → Move   Enter Choose   Or type: ", "dim")
                    hint.append(value[-min(24, _console.width - 39):], "bold")
                    body = Group(Text(question, "bold"), line, hint)
                    live.update(Panel(body, title=label or "YOUR CHOICE", title_align="left",
                                      border_style="cyan", width=min(92, _console.width)), refresh=True)
                    key = sys.stdin.read(1)
                    if key in ("", "\x04"):
                        raise EOFError
                    if key in ("\n", "\r"):
                        reply = "?" if escape else value or options[pos]
                        break
                    if key == "\x03":
                        raise KeyboardInterrupt
                    if key == "\x1b":
                        escape = key
                    elif escape == "\x1b" and key in "[O":
                        escape += key
                    elif escape:
                        if len(escape) == 2 and key in "ABCD":
                            pos = (pos + (1 if key in "BC" else -1)) % len(options)
                            value = ""
                        else:
                            value = "?"
                        escape = ""
                    elif key in ("\b", "\x7f"):
                        value = value[:-1]
                    elif key == "\x15":
                        value = ""
                    else:
                        value += key if key.isprintable() else "?"
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
    except EOFError:
        raise
    except Exception:
        # A display failure is not an answer. Keep any completed reply.
        use_plain_output()
        if reply is None:
            return ask(prompt, default=default)
    if not label and reply.strip().lower() in options + ["y", "n"]:
        _console.print(Text.assemble("  ", (question, "dim"), "  ", (reply.strip(), "bold cyan")))
    return reply


def confirm(question: str, *, default: bool = True, label: str = "") -> bool:
    """Yes/no prompt. Default is honored on empty Enter."""
    yes, no = i18n.t("yes"), i18n.t("no")
    while True:
        answer = _select(question, [yes, no], yes if default else no, label)
        value = answer.strip().casefold()
        if value in ("y", "yes"):
            return True
        if value in ("n", "no"):
            return False
        warn(i18n.t("invalid_answer"))


def ask(question: str, *, default: str | None = None, password: bool = False) -> str:
    """Free-form input. Returns the string the user typed (or default)."""
    return Prompt.ask(
        f"  [bold]{question}[/bold]",
        default=default or "",
        show_default=bool(default),
        password=password,
        console=_console,
    )


def choice(question: str, options: Iterable[str], *, default: str | None = None) -> str:
    """Single-choice prompt with rich-validated input."""
    opts = list(options)
    while True:
        answer = _select(question, opts, default or opts[0])
        if answer.strip().lower() in opts:
            return answer.strip().lower()
        warn(i18n.t("invalid_choice", choices=", ".join(opts)))


def summary_panel(rows: list[dict]) -> None:
    """One line of saved progress, including gaps on a partial resume."""
    try:
        done = sum(row["done"] for row in rows)
        bar = "".join("━━━" if row["done"] else "···" for row in rows)
        _console.print(f"  [{_ACCENT}]{bar}[/]  [bold]{done}/{len(rows)}[/] "
                       + i18n.t("saved_phases"))
    except Exception:
        # A closed display must not invalidate an already committed phase.
        pass


def console() -> Console:
    """Access the singleton console (for advanced use)."""
    return _console
