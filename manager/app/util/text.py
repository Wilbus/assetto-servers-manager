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
