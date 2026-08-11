"""End-to-end smoke test of the manager: routes, validation, config round-trips.

Runs in-process against a temporary data directory and a real Steam library, so it
needs the game installed but no Docker and no running containers. Container
lifecycle is not covered here -- that is exercised by hand against a live daemon.

    pip install -r manager/requirements.txt httpx
    STEAM_LIBRARY_DIR=/path/to/library python3 tests/smoke_manager.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

_library = os.environ.get("STEAM_LIBRARY_DIR")
if not _library:
    # Fall back to .env so the test runs the same way the stack does.
    env_file = PROJECT / ".env"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            if line.startswith("STEAM_LIBRARY_DIR="):
                _library = line.split("=", 1)[1].strip()
if not _library:
    sys.exit("Set STEAM_LIBRARY_DIR (or put it in .env) to a library with the "
             "game installed.")

REAL_LIBRARY = Path(_library)
if not (REAL_LIBRARY / "steamapps" / "common").is_dir():
    sys.exit(f"No Steam library at {REAL_LIBRARY}; set STEAM_LIBRARY_DIR.")

tmp = Path(tempfile.mkdtemp(prefix="acevo-smoke-"))
(tmp / "data" / "instances").mkdir(parents=True)

os.environ.update(
    DATA_DIR=str(tmp / "data"),
    LIBRARY_DIR=str(REAL_LIBRARY),
    HOST_DATA_DIR=str(tmp / "data"),
    HOST_LIBRARY_DIR=str(REAL_LIBRARY),
    ADMIN_PASSWORD="hunter2",
    SESSION_SECRET="test-secret-not-random",
    STEAM_USER="", STEAM_PASS="",
)

sys.path.insert(0, str(PROJECT / "manager"))
sys.path.insert(0, str(PROJECT / "shared"))

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app, store  # noqa: E402

client = TestClient(app, follow_redirects=False)
failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"PASS {label}")
    else:
        failures.append(label)
        print(f"FAIL {label} {detail}")


# --- auth -------------------------------------------------------------------
r = client.get("/")
check("anonymous / redirects to login", r.status_code == 307, r.status_code)

r = client.post("/login", data={"password": "wrong"})
check("wrong password rejected", r.status_code == 200 and "Incorrect" in r.text)
check("no cookie on failed login", "acevo_session" not in r.cookies)

r = client.post("/login", data={"password": "hunter2"})
check("correct password accepted", r.status_code == 303, r.status_code)

r = client.get("/")
check("authenticated / renders", r.status_code == 200 and "Instances" in r.text,
      r.status_code)

# --- create -----------------------------------------------------------------
r = client.post("/instances/new", data={"name": "COTA Practice", "game": "acevo",
                                        "steam_library": ""})
check("create redirects to edit", r.status_code == 303, r.status_code)
location = r.headers.get("location", "")
instance_id = location.split("/")[2] if location else ""
check("id slugified", instance_id == "cota-practice", instance_id)

instance = store.get(instance_id)
cfg = store.load_config(instance)
check("seeded config has cars", len(cfg["Event"]["Cars"]) > 50,
      len(cfg["Event"]["Cars"]))
check("secrets cleared on seed", cfg["Server"]["AdminPassword"] == "")

r = client.get(f"/instances/{instance_id}/edit")
check("edit form renders", r.status_code == 200, r.status_code)
check("edit form lists real cars", "Abarth 695 Biposto" in r.text)
check("edit form lists real tracks", "Circuit Of The Americas" in r.text)
check("practice greys out race session",
      r.text.count('class="inactive"') == 3, r.text.count('class="inactive"'))

# --- save a valid edit ------------------------------------------------------
from app.games import get_adapter  # noqa: E402
adapter = get_adapter("acevo")
game_dir = store.game_dir(instance)
events = adapter.events_for(game_dir, "GameModeType_PRACTICE")
cota = next(e for e in events if e["track"] == "Circuit Of The Americas")

form = {
    "cars_present": "1",
    "display_name": "COTA Practice",
    "Server.ServerName": "COTA for the poors",
    "Server.MaxPlayers": "30",
    "Server.SelectedServerTypeValue": "MultiplayerServerListSessionType_RANKED",
    "Server.SelectedTuningTypeValue": "TuningAllowed",
    "Server.TcpPort": "9750", "Server.UdpPort": "9750", "Server.HttpPort": "8750",
    "Server.AdminPassword": "secret", "Server.DriverPassword": "",
    "Server.SpectatorPassword": "",
    "Event.SelectedSessionTypeValue": "GameModeType_PRACTICE",
    "Event.SelectedWeatherTypeValue": "GameModeSelectionWeatherType_SCATTERED_CLOUDS",
    "Event.SelectedWeatherBehaviorValue": "GameModeSelectionWeatherBehaviour_STATIC",
    "Event.SelectedInitialGripValue": "InitialGrip_GREEN",
    "Event.SelectedTrackValue": adapter.track_value(cota),
    "Sessions.PracticeSession.Length": "21600",
    "Sessions.PracticeSession.Hour": "10",
    "Sessions.PracticeSession.Minute": "0",
    "Sessions.PracticeSession.TimeMultiplier": "1",
    "Sessions.PracticeSession.MaxWaitToBox": "10",
    "Sessions.PracticeSession.OvertimeWaitingNextSession": "10",
    "Sessions.PracticeSession.forceTimeDuration": "on",
    "cars": ["preset_695b_mech_1", "preset_gtam_mech_1"],
    "ballast.preset_695b_mech_1": "25",
    "restrictor.preset_695b_mech_1": "0.1",
}
r = client.post(f"/instances/{instance_id}/edit", data=form)
check("valid save returns 200", r.status_code == 200, r.status_code)
check("valid save reports saved", "Saved." in r.text and "Not saved" not in r.text)

cfg = store.load_config(instance)
check("server name persisted", cfg["Server"]["ServerName"] == "COTA for the poors")
selected = [c["name"] for c in cfg["Event"]["Cars"] if c["is_selected"]]
check("only submitted cars selected", selected == ["preset_695b_mech_1",
                                                   "preset_gtam_mech_1"], selected)
car = next(c for c in cfg["Event"]["Cars"] if c["name"] == "preset_695b_mech_1")
check("ballast persisted", car["ballast"] == 25.0, car["ballast"])
check("PascalCase alias kept in sync",
      car["IsSelected"] is True and car["Ballast"] == 25.0,
      (car.get("IsSelected"), car.get("Ballast")))
unselected = next(c for c in cfg["Event"]["Cars"] if c["name"] == "preset_75t_mech_1")
check("deselected car alias synced", unselected["IsSelected"] is False)

# --- the config must actually encode ---------------------------------------
import acevo_args  # noqa: E402
argv = acevo_args.build_launch_args(cfg)
check("edited config produces 4 launch args", len(argv) == 4, len(argv))
season = acevo_args.build_season_definition(cfg)
check("track packed into season def",
      season["event"]["track"] == "Circuit Of The Americas",
      season["event"])

r = client.get(f"/instances/{instance_id}/preview")
check("preview renders both docs",
      "-serverconfig" in r.text and "-seasondefinition" in r.text)

# --- validation -------------------------------------------------------------
bad = dict(form, **{"Server.ServerName": "", "cars": []})
r = client.post(f"/instances/{instance_id}/edit", data=bad)
check("empty name rejected", "Server name must not be empty" in r.text)
check("no cars rejected", "At least one car must be selected" in r.text)
check("bad edit not persisted",
      store.load_config(instance)["Server"]["ServerName"] == "COTA for the poors")

bad_port = dict(form, **{"Server.TcpPort": "80"})
r = client.post(f"/instances/{instance_id}/edit", data=bad_port)
check("privileged port rejected", "between 1024 and 65535" in r.text)

over = dict(form, **{"Server.MaxPlayers": "99"})
r = client.post(f"/instances/{instance_id}/edit", data=over)
check("max players capped by pit slots", "pit slots" in r.text, r.text[-400:])

# --- race weekend switches the track list -----------------------------------
weekend = dict(form)
weekend["Event.SelectedSessionTypeValue"] = "GameModeType_RACE_WEEKEND"
rw_events = adapter.events_for(game_dir, "GameModeType_RACE_WEEKEND")
rw_cota = next(e for e in rw_events if e["track"] == "Circuit Of The Americas")
weekend["Event.SelectedTrackValue"] = adapter.track_value(rw_cota)
for key in ("QualifyingSession", "WarmupSession", "RaceSession"):
    weekend[f"Sessions.{key}.Length"] = "600"
    weekend[f"Sessions.{key}.Hour"] = "14"
    weekend[f"Sessions.{key}.Minute"] = "0"
    weekend[f"Sessions.{key}.TimeMultiplier"] = "1"
    weekend[f"Sessions.{key}.MaxWaitToBox"] = "10"
    weekend[f"Sessions.{key}.OvertimeWaitingNextSession"] = "10"
    weekend[f"Sessions.{key}.forceTimeDuration"] = "on"
r = client.post(f"/instances/{instance_id}/edit", data=weekend)
check("race weekend saves", "Saved." in r.text and "Not saved" not in r.text,
      r.text[-600:] if "Not saved" in r.text else "")

cfg = store.load_config(instance)
season = acevo_args.build_season_definition(cfg)
prefixes = sorted({k.split("_")[0] for k in season["game_config"]})
check("race weekend emits all four sessions",
      prefixes == ["practice", "qualify", "race", "warmup"], prefixes)
check("race weekend event name is a race",
      "Race" in season["event"]["event_name"], season["event"])

# --- a practice-only track must be rejected in weekend mode -----------------
mismatch = dict(weekend)
mismatch["Event.SelectedTrackValue"] = adapter.track_value(cota)  # time-attack event
r = client.post(f"/instances/{instance_id}/edit", data=mismatch)
check("cross-mode track rejected", "not in this build" in r.text)

# --- port conflicts ---------------------------------------------------------
r = client.post("/instances/new", data={"name": "Second", "game": "acevo",
                                        "steam_library": ""})
second_id = r.headers["location"].split("/")[2]
second = store.get(second_id)
second_cfg = store.load_config(second)
second_cfg["Server"]["TcpPort"] = 9750
second_cfg["Server"]["UdpPort"] = 9750
second_cfg["Server"]["HttpPort"] = 8750
conflicts = store.port_conflicts(second, second_cfg)
check("port conflict detected", len(conflicts) >= 1, conflicts)
check("conflict names the other instance",
      any("COTA Practice" in c for c in conflicts), conflicts)

second_cfg["Server"]["TcpPort"] = 9751
second_cfg["Server"]["UdpPort"] = 9751
second_cfg["Server"]["HttpPort"] = 8751
check("distinct ports do not conflict",
      store.port_conflicts(second, second_cfg) == [])

# --- ports() dedupe ---------------------------------------------------------
specs = adapter.ports({"Server": {"TcpPort": 9750, "UdpPort": 9750,
                                  "HttpPort": 8750}})
check("tcp+udp same number kept separate, http distinct",
      sorted(s.key for s in specs) == ["8750/tcp", "9750/tcp", "9750/udp"],
      [s.key for s in specs])

# --- list page --------------------------------------------------------------
r = client.get("/")
check("list shows both instances",
      "COTA Practice" in r.text and "Second" in r.text)
r = client.get("/instances/rows")
check("rows fragment renders", r.status_code == 200 and "COTA Practice" in r.text)

# --- delete -----------------------------------------------------------------
r = client.post(f"/instances/{second_id}/delete")
check("delete redirects", r.status_code == 303, r.status_code)
check("instance dir removed", not store.dir_for(second_id).exists())
check("game files untouched",
      (game_dir / "AssettoCorsaEVOServer.exe").is_file())

# --- logout -----------------------------------------------------------------
client.post("/logout")
r = client.get("/")
check("logout ends session", r.status_code == 307, r.status_code)

shutil.rmtree(tmp, ignore_errors=True)
print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    sys.exit(1)
print("all smoke checks passed")
