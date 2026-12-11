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

# --- freeroam ---------------------------------------------------------------
fr_events = adapter.events_for(game_dir, "GameModeType_FREEROAM")
if not fr_events:
    print("SKIP freeroam: this install has no events_freeroam.json")
else:
    S = "Sessions.FreeroamSession."

    def free():
        return store.load_config(instance)["Sessions"]["FreeroamSession"]

    # The mode and track dropdowns re-render the mode-dependent region live via
    # HTMX, so a mode switch must offer the right tracks without a save. The
    # request mimics what htmx sends: the picked mode plus the whole form, of
    # which cars_present is the marker.
    frag = f"/instances/{instance_id}/edit/mode-fragment"

    r = client.get(frag, params={"cars_present": "1",
                                 "Event.SelectedSessionTypeValue":
                                     "GameModeType_FREEROAM"})
    check("fragment offers the freeroam tracks",
          "Adenau" in r.text and "Müllenbach" in r.text, r.text[-300:])
    check("fragment shows the freeroam section",
          "Traffic quantity" in r.text and "freeroam_present" in r.text)
    check("fragment hides the sessions table",
          'class="sessions"' not in r.text)

    r = client.get(frag, params={"cars_present": "1",
                                 "Event.SelectedSessionTypeValue":
                                     "GameModeType_PRACTICE",
                                 "Event.SelectedTrackValue":
                                     adapter.track_value(cota),
                                 "Sessions.PracticeSession.Length": "1234"})
    check("fragment offers the practice tracks",
          "Circuit Of The Americas" in r.text)
    check("fragment shows the sessions table", 'class="sessions"' in r.text)
    check("fragment drops the freeroam section",
          "freeroam_present" not in r.text)
    check("fragment keeps the picked track",
          f'value="{adapter.track_value(cota)}" selected' in r.text,
          r.text[-300:])
    check("fragment keeps in-flight session edits",
          'name="Sessions.PracticeSession.Length" value="1234"' in r.text,
          r.text[-400:])

    r = client.get(frag)
    check("fragment falls back to the saved mode",
          'value="GameModeType_RACE_WEEKEND" selected' in r.text,
          r.text[-300:])

    # As a config saved before the mode existed.
    old = store.load_config(instance)
    old["Sessions"].pop("FreeroamSession", None)
    store.save_config(instance, old)

    # Step one of the switch: the mode changes but the track is still COTA.
    switch = dict(form, **{"Event.SelectedSessionTypeValue": "GameModeType_FREEROAM"})
    r = client.post(f"/instances/{instance_id}/edit", data=switch)
    check("freeroam rejects a practice track", "not in this build" in r.text)
    check("freeroam options offered on the rejected page",
          "Traffic quantity" in r.text and "Adenau" in r.text
          and "Müllenbach" in r.text)
    check("freeroam hides the sessions table", 'class="sessions"' not in r.text)
    check("freeroam options prefilled despite the old config",
          "Could not build" not in r.text and "valid traffic" not in r.text)

    fr = dict(switch, **{
        "freeroam_present": "1",
        "Event.SelectedTrackValue": adapter.track_value(fr_events[0]),
        S + "Hour": "9", S + "Minute": "30", S + "TimeMultiplier": "2",
        S + "SelectedTrafficModeValue": "FreeRoamTrafficMode_Realistic",
        S + "SelectedTrafficQuantityValue": "FreeRoamTrafficQuantity_High",
        S + "EnableTrafficCollisions": "on",
        S + "SelectedSpawnValue": "Adenau"})
    r = client.post(f"/instances/{instance_id}/edit", data=fr)
    check("freeroam saves", "Saved." in r.text and "Not saved" not in r.text,
          r.text[-600:])
    r = client.get(f"/instances/{instance_id}/preview")
    check("preview resolves the spawn index", '"freeroam_spawn_park": 2' in r.text)
    check("preview carries the freeroam options",
          '"hour": 9' in r.text and "FreeRoamTrafficQuantity_High" in r.text
          and '"freeroam_enable_traffic_collisions": true' in r.text)

    r = client.post(f"/instances/{instance_id}/edit",
                    data=dict(fr, **{S + "SelectedSpawnValue": "Atlantis"}))
    check("unknown spawn rejected", "Atlantis" in r.text and "Not saved" in r.text)
    r = client.post(f"/instances/{instance_id}/edit",
                    data=dict(fr, **{S + "SelectedTrafficQuantityValue": "Lots"}))
    check("unknown traffic quantity rejected", "valid traffic quantity" in r.text)

    off = {k: v for k, v in fr.items() if k != S + "EnableTrafficCollisions"}
    client.post(f"/instances/{instance_id}/edit", data=off)
    check("traffic collisions can be turned off",
          free()["EnableTrafficCollisions"] is False)
    client.post(f"/instances/{instance_id}/edit", data=fr)

    r = client.post(f"/instances/{instance_id}/edit", data=form)
    check("back to practice saves", "Saved." in r.text)
    check("practice keeps the freeroam options",
          free()["EnableTrafficCollisions"] is True
          and free()["SelectedSpawnValue"] == "Adenau" and not free()["IsVisible"],
          free())
    client.post(f"/instances/{instance_id}/edit", data=weekend)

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

# --- mods -------------------------------------------------------------------
# A synthetic package: enough to prove the store, the car table, the save path and
# the materialised subset all agree. Whether the game itself accepts this schema is
# the one thing only a real mod can answer.
import io  # noqa: E402
import json  # noqa: E402
import zipfile  # noqa: E402

buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zf:
    zf.writestr("smokecar/smokecar.json",
                json.dumps({"cars": [{"name": "smoke_car_1",
                                      "display_name": "Smoke Test Special"}]}))
    zf.writestr("smokecar/smokecar.kspkg", b"not really content")

r = client.post("/mods/upload",
                files={"archive": ("Smoke Car.zip", buf.getvalue(), "application/zip")})
check("mod upload accepted", r.status_code == 200 and "Uploaded" in r.text,
      r.text[-400:] if r.status_code == 200 else r.status_code)
check("package listed with its car",
      "Smoke-Car" in r.text and "smoke_car_1" in r.text)

r = client.get(f"/instances/{instance_id}/edit")
check("mod car offered in the car table", "Smoke Test Special" in r.text)

with_mod = dict(weekend)
with_mod["cars"] = ["preset_695b_mech_1", "smoke_car_1"]
with_mod["mod.smoke_car_1"] = "1"
with_mod["ballast.smoke_car_1"] = "25"
r = client.post(f"/instances/{instance_id}/edit", data=with_mod)
check("mod car selection saves", "Saved." in r.text and "Not saved" not in r.text)

cfg = store.load_config(instance)
entry = next((c for c in cfg["Event"]["Cars"] if c["name"] == "smoke_car_1"), None)
check("mod car appended to the config", entry is not None)
check("mod car flagged in both key casings",
      bool(entry) and entry.get("is_mod") and entry.get("IsMod"))

allowed = acevo_args.build_server_config(cfg)["allowed_cars_list_full"]
check("mod car reaches allowed_cars_list_full",
      any(c["car_name"] == "smoke_car_1" and c["ballast"] == 25 for c in allowed),
      allowed)

live = sorted(p.name for p in store.mods_dir_for(instance_id).iterdir())
check("mods materialised for this instance",
      live == ["smokecar.json", "smokecar.kspkg"], live)
check("materialised as hardlinks into the store",
      (store.mods_dir_for(instance_id) / "smokecar.kspkg").stat().st_nlink == 2)
check("other instance sees no mods",
      not list(store.mods_dir_for(second_id).iterdir()))

r = client.post("/mods/upload",
                files={"archive": ("Smoke Car.zip", buf.getvalue(), "application/zip")})
check("duplicate package refused", "already exists" in r.text)

# A .kspkg with no .json: the definition has to be generated from the packfile.
# The blob is hand-encoded here rather than shipped as a fixture -- a real packfile
# is hundreds of megabytes. tests/test_kspkg.py covers the decoder properly.
def _varint(v):
    out = bytearray()
    while True:
        b = v & 0x7F; v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return bytes(out)

def _str_field(n, s):
    raw = s.encode()
    return _varint(n << 3 | 2) + _varint(len(raw)) + raw

_subcat = _varint(1 << 3) + _varint(1)          # CarSubCategorizations{1: rwd}
packfile = (bytes(2048)
            + _str_field(4, "Smoke Generated GT") + _varint(5 << 3) + _varint(2024)
            + _str_field(10, "Smokewagen")
            + _varint(30 << 3 | 2) + _varint(len(_subcat)) + _subcat
            + _varint(41 << 3) + _varint(1) + _varint(42 << 3) + _varint(2)
            + _str_field(1, r"content\cars\genpack\textures\a.texture")
            + _str_field(1, r"content\cars\genpack\presets\preset_gen_mech_1.mechanicalcarpreset")
            + bytes(2048))
r = client.post("/mods/upload",
                files={"archive": ("genpack.kspkg", packfile,
                                   "application/octet-stream")})
check("bare kspkg upload generates a definition",
      r.status_code == 200 and "generated a definition" in r.text,
      r.text[-500:] if r.status_code == 200 else r.status_code)
check("car id taken from the mechanical preset",
      "preset_gen_mech_1" in r.text, r.text[-400:])
check("display name read from the packfile", "Smoke Generated GT" in r.text)
check("brand read from the packfile", "Smokewagen" in r.text)

generated = json.loads((tmp / "data" / "mods" / "genpack" / "genpack.json").read_text())
entry = generated["cars"][0]
check("generated json uses the preset id",
      entry["name"] == "preset_gen_mech_1", entry)
check("generated json carries the enums",
      (entry["property_1"], entry["property_2"]) == (1, 2), entry)
check("generated json marks the car as a mod", entry["is_mod"] is True)
check("generated json carries the recovered metadata",
      entry.get("brand") == "Smokewagen" and entry.get("year") == 2024
      and entry.get("sub_categories") == ["rwd"], entry)
check("categories shown on the mods page", "rwd" in r.text)

r = client.get(f"/instances/{instance_id}/edit")
check("generated car offered in the car table", "Smoke Generated GT" in r.text)

gen = dict(weekend)
gen["cars"] = ["preset_695b_mech_1", "preset_gen_mech_1"]
gen["mod.preset_gen_mech_1"] = "1"
r = client.post(f"/instances/{instance_id}/edit", data=gen)
check("generated car selection saves", "Saved." in r.text and "Not saved" not in r.text)
live = sorted(p.name for p in store.mods_dir_for(instance_id).iterdir())
check("only the packfile is delivered, not our sidecar",
      live == ["genpack.json", "genpack.kspkg"], live)

r = client.post("/mods/rescan", data={"name": "genpack"})
check("rescan re-reads the packfile",
      r.status_code == 200 and "Re-read" in r.text,
      r.text[-300:] if r.status_code == 200 else r.status_code)
regen = json.loads((tmp / "data" / "mods" / "genpack" / "genpack.json").read_text())
check("rescan re-derives the preset id",
      regen["cars"][0]["name"] == "preset_gen_mech_1", regen)
check("rescan restores the metadata",
      regen["cars"][0].get("sub_categories") == ["rwd"], regen)

r = client.post("/mods/edit", data={"name": "genpack", "car_id": "corrected_id",
                                    "display_name": "Corrected Name"})
check("generated definition is editable",
      r.status_code == 200 and "now declares" in r.text and "corrected_id" in r.text,
      r.text[-400:] if r.status_code == 200 else r.status_code)
files = sorted(p.name for p in (tmp / "data" / "mods" / "genpack").iterdir())
check("edited json replaces the old one",
      files == [".generated.json", "genpack.json", "genpack.kspkg"], files)
edited = json.loads((tmp / "data" / "mods" / "genpack" / "genpack.json").read_text())
check("edit applies the given id",
      edited["cars"][0]["name"] == "corrected_id", edited)
r = client.get(f"/instances/{instance_id}/edit")
check("the old id is now reported as missing",
      "preset_gen_mech_1" in r.text and "not in the mods folder" in r.text)

r = client.post(f"/instances/{instance_id}/edit", data=weekend)
check("deselecting the renamed car clears it", "Saved." in r.text)
r = client.post("/mods/delete", data={"name": "genpack"})
check("generated package deletes", "Deleted" in r.text)

# Put the uploaded mod back on the grid: the checks below are about what happens
# when a package is deleted out from under a server that still selects it.
r = client.post(f"/instances/{instance_id}/edit", data=with_mod)
check("mod car re-selected for the deletion checks", "Saved." in r.text)

r = client.post("/mods/delete", data={"name": "Smoke-Car"})
check("mod delete succeeds", r.status_code == 200 and "Deleted" in r.text)
r = client.get(f"/instances/{instance_id}/edit")
check("deleted mod still selected is reported",
      "smoke_car_1" in r.text and "not in the mods folder" in r.text)

r = client.post(f"/instances/{instance_id}/edit", data=weekend)
check("deselecting the missing mod clears the error",
      "Saved." in r.text and "not in the mods folder" not in r.text)
check("materialised mods removed with the selection",
      not list(store.mods_dir_for(instance_id).iterdir()))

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
