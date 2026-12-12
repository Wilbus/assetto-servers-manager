"""Dotted-path access into nested config dicts ("Server.TcpPort")."""

from __future__ import annotations

from typing import Any


def get_path(doc: dict, path: str, default: Any = None) -> Any:
    """The value at `path`, or `default` when any step is missing or not a dict."""
    node: Any = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def set_path(doc: dict, path: str, value: Any) -> None:
    """Set the value at `path`, creating intermediate dicts as needed."""
    *parents, leaf = path.split(".")
    node = doc
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value
