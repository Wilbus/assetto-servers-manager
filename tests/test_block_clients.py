"""BLOCK_SERVER_CLIENTS: the manager refuses the address game servers come from."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import default_gateway, load_settings
from app.main import create_app
from helpers import make_settings

ROUTES = (
    "Iface\tDestination\tGateway\tFlags\n"
    "eth0\t000014AC\t00000000\t0001\n"
    "eth0\t00000000\t010014AC\t0003\n"
)


@pytest.mark.parametrize("address, status", [("172.20.0.1", 403),
                                             ("192.168.10.143", 200),
                                             ("127.0.0.1", 200)])
def test_only_the_blocked_address_is_refused(tmp_path, docker, steam, players,
                                             avatars, address, status) -> None:
    app = create_app(make_settings(tmp_path, blocked_client="172.20.0.1"),
                     docker=docker, steam=steam, players=players, avatars=avatars)

    async def from_address(scope, receive, send):
        # The pinned TestClient cannot choose the caller's address itself.
        if scope["type"] == "http":
            scope = {**scope, "client": (address, 50000)}
        await app(scope, receive, send)

    with TestClient(from_address) as client:
        for path in ("/healthz", "/login"):
            assert client.get(path).status_code == status, path


def test_the_gateway_is_read_from_the_routing_table(tmp_path) -> None:
    table = tmp_path / "route"
    table.write_text(ROUTES)
    assert default_gateway(table) == "172.20.0.1"


def test_no_default_route_stops_the_manager(tmp_path) -> None:
    table = tmp_path / "route"
    table.write_text(ROUTES.splitlines()[0])
    with pytest.raises(RuntimeError, match="no default route"):
        default_gateway(table)


def test_the_block_is_off_unless_asked_for(monkeypatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "x")
    monkeypatch.delenv("BLOCK_SERVER_CLIENTS", raising=False)
    assert load_settings().blocked_client == ""
    monkeypatch.setenv("BLOCK_SERVER_CLIENTS", "ture")
    with pytest.raises(RuntimeError, match="yes or no"):
        load_settings()
