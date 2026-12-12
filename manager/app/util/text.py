"""Terminal output cleanup shared by the steamcmd and container log streams."""

from __future__ import annotations

import re

# Colour codes and cursor movement: noise once the text is in a <pre>.
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text)


def visible_line(line: str) -> str:
    """What a terminal would show for one line.

    Progress bars redraw with a bare \\r, so only the text after the last one is
    still on screen; escape sequences are dropped.
    """
    line = strip_ansi(line).rstrip("\r")
    return line.rsplit("\r", 1)[-1]


def format_lap(ms: int | None) -> str:
    """A lap time as a timing screen shows it: 1:52.345, or 1:02:03.456 past
    an hour. None (no lap yet) is a dash."""
    if ms is None:
        return "—"
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{minutes}:{seconds:02d}.{millis:03d}"


def format_duration(seconds: float) -> str:
    """How long ago, coarsely: "just now", "12 min", "3 h 05 min"."""
    minutes = int(max(seconds, 0) // 60)
    if minutes < 1:
        return "just now"
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min"
