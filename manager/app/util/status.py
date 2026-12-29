"""Asking a running game server how many players it has."""

from __future__ import annotations

import http.client
import json
import urllib.request

# Never routed through a proxy: the target is always local.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def connected_clients(host: str, port, path: str, timeout: float,
                      max_bytes: int = 4096) -> int | None:
    """`clients` from the JSON object a server answers with, or None if it did not
    answer with one: starting up, crashed, or something else on that port."""
    try:
        port = int(port or 0)
    except (TypeError, ValueError):
        return None
    if not port:
        return None
    try:
        with _OPENER.open(f"http://{host}:{port}{path}", timeout=timeout) as response:
            doc = json.loads(response.read(max_bytes))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    clients = doc.get("clients") if isinstance(doc, dict) else None
    if isinstance(clients, bool) or not isinstance(clients, int) or clients < 0:
        return None
    return clients
