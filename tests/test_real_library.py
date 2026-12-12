"""The same routes against a real game install, to catch a game update changing
the files the fixture install imitates.

Skipped unless you ask for it by setting STEAM_LIBRARY_DIR, so a normal run never
depends on a game being installed:
    STEAM_LIBRARY_DIR=/path/to/library scripts/test.sh -m real_library
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.games import get_adapter, resolve_game_dir
from app.main import create_app
from fakes import FakeDocker
from helpers import login, make_settings

pytestmark = pytest.mark.real_library


def _real_library() -> Path | None:
    value = os.environ.get("STEAM_LIBRARY_DIR")
    if not value:
        return None
    adapter = get_adapter("acevo")
    game = resolve_game_dir(value, adapter)
    return Path(value) if (game / adapter.executable).is_file() else None


@pytest.fixture
def real_client(tmp_path):
    library = _real_library()
    if library is None:
        pytest.skip("set STEAM_LIBRARY_DIR to a library with the game installed")
    settings = make_settings(tmp_path, library_dir=library,
                             host_library_dir=str(library))
    app = create_app(settings, docker=FakeDocker(settings))
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        yield client, app.state.services


def test_real_catalog_renders_and_freeroam_resolves(real_client) -> None:
    client, services = real_client
    r = client.post("/instances/new", data={"name": "Real", "game": "acevo"})
    instance_id = r.headers["location"].split("/")[2]
    page = client.get(f"/instances/{instance_id}/edit").text
    assert "Abarth 695 Biposto" in page and "Circuit Of The Americas" in page
    frag = client.get(f"/instances/{instance_id}/edit/mode-fragment",
                      params={"cars_present": "1",
                              "Event.SelectedSessionTypeValue": "GameModeType_FREEROAM"})
    assert "Adenau" in frag.text
