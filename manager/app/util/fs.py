"""Filesystem helpers: atomic writes, hardlinks and best-effort ownership."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path


def write_atomic(path: Path, text: str) -> None:
    """Write via a temp file so a crash mid-write cannot truncate a live config."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def link_or_copy(source: Path, target: Path) -> None:
    """Hardlink, falling back to a copy when the source is on another filesystem."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def chown_paths(paths: Iterable[Path], uid: int) -> None:
    """Hand paths to the uid the game runs as inside its container.

    Best effort: the manager runs as root in its image, but a rootless or
    userns-remapped daemon (or a test run as a normal user) may not allow it, and
    nothing here is worth failing a request over.
    """
    try:
        for path in paths:
            if os.path.lexists(path):
                os.chown(path, uid, uid)
    except OSError:
        pass


def chown_tree(root: Path, uid: int) -> None:
    """chown_paths over `root` and everything below it."""
    def walk():
        yield root
        for current, dirs, files in os.walk(root):
            for name in dirs + files:
                yield Path(current) / name
    chown_paths(walk(), uid)
