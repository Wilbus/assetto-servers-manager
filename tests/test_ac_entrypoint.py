"""The Assetto Corsa image's entrypoint, run with a stand-in for the server."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.games import ac, ac_content

ENTRYPOINT = Path(__file__).parents[1] / "images/ac-server/entrypoint.sh"
# Works out the lanes only when there are none, as the real one does.
SERVER = """#!/bin/sh
mkdir -p cache
[ -f cache/ABC.aic1 ] || echo "worked out" | tee cache/ABC.aic1
"""


@pytest.fixture
def start(tmp_path):
    """Start a server with these AiParams; whether it worked out the lanes."""
    config, data, server = (tmp_path / name for name in ("config", "data", "server"))
    config.mkdir()
    data.mkdir()
    server.write_text(SERVER)
    server.chmod(0o755)

    def run(**params) -> bool:
        cfg = ac.default_config()
        cfg["Extra"] = {"AiParams": params}
        for name, text in ac.config_files(cfg, ac_content.Content()).items():
            (config / name).write_text(text)
        done = subprocess.run(["bash", ENTRYPOINT], cwd=data, text=True, timeout=30,
                              capture_output=True,
                              env={"PATH": "/usr/bin:/bin", "SERVER_BIN": str(server),
                                   "CONFIG_DIR": str(config)})
        assert "server exited with status 0" in done.stdout, done
        return "worked out" in done.stdout

    run.data = data
    return run


def test_lanes_are_worked_out_again_when_their_settings_change(start) -> None:
    assert start() is True
    assert start() is False
    assert start(LaneWidthMeters=5.61) is True
    assert start(LaneWidthMeters=5.61, MaxSpeedKph=117) is False    # not in the cache
    assert start(LaneWidthMeters=5.61, TwoWayTraffic=True) is True
    assert start(TwoWayTraffic=True, LaneWidthMeters=5.61) is False
    assert start(SmoothCamber=True) is True


def test_lanes_from_before_this_was_tracked_are_not_trusted(start) -> None:
    (start.data / "cache").mkdir()
    (start.data / "cache/ABC.aic1").write_text("made with who knows what")
    assert start() is True
