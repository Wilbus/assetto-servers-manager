#!/usr/bin/env python3
"""Recovering a car definition from a packfile.

The decoder finds a `ModdedCarContentData` in a sea of unrelated protobuf by
signature, so the two properties that matter are opposite ones: it must find a real
car wherever it sits, and it must not invent one out of arbitrary bytes. The real
proof of the second is that a scan of the game's own 249 MiB `content.kspkg` yields
nothing; these tests are the miniature of that.

Field numbers come from the LogicScene.proto FileDescriptorProto in the SDK's
AssettoCorsaEVOEditor.exe -- see
manager/app/games/kspkg.py.

Run:  python3 tests/test_kspkg.py
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "manager"))
sys.path.insert(0, str(ROOT / "shared"))

from app.games import kspkg  # noqa: E402


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def tag(number: int, wire: int) -> bytes:
    return varint(number << 3 | wire)


def string_field(number: int, text: str) -> bytes:
    raw = text.encode()
    return tag(number, 2) + varint(len(raw)) + raw


def varint_field(number: int, value: int) -> bytes:
    return tag(number, 0) + varint(value)


def modded_car(display="Example GT Coupe", brand="Examplecar", year=2026,
               p1=1, p2=0, p3=0, sub_categories=(1, 11), packed=False,
               sub_tags=(), track_restricted=None, ai_drivable=None) -> bytes:
    """A ModdedCarContentData shaped the way a real one is.

    `packed` switches CarSubCategorizations.categories between the two encodings
    protobuf allows for a repeated enum -- real mods use one message per value,
    but a packed run is equally legal.
    """
    out = string_field(4, display) + varint_field(5, year) + string_field(10, brand)
    if track_restricted is not None:
        out += varint_field(8, int(track_restricted))
    if ai_drivable is not None:
        out += varint_field(9, int(ai_drivable))
    for text in sub_tags:
        out += string_field(17, text)
    if packed:
        run = b"".join(varint(c) for c in sub_categories)
        nested = tag(1, 2) + varint(len(run)) + run
        out += tag(30, 2) + varint(len(nested)) + nested
    else:
        for cat in sub_categories:
            nested = varint_field(1, cat)
            out += tag(30, 2) + varint(len(nested)) + nested
    out += varint_field(41, p1) + varint_field(42, p2) + varint_field(43, p3)
    return out


def noise(size: int, seed: int = 7) -> bytes:
    """Plausible packfile filler: mesh floats, zero runs, asset paths."""
    rng = random.Random(seed)
    out = bytearray()
    while len(out) < size:
        pick = rng.random()
        if pick < 0.4:
            out += bytes(rng.randrange(64, 512))
        elif pick < 0.8:
            out += bytes(rng.randrange(256) for _ in range(128))
        else:
            out += string_field(1, r"content\cars\common_assets\textures\x.texture")
    return bytes(out[:size])


def write(tmp: Path, payload: bytes, name: str = "test.kspkg") -> Path:
    path = tmp / name
    path.write_bytes(payload)
    return path


# -- finding a car ---------------------------------------------------------- #


def test_recovers_every_field() -> None:
    tmp = Path(tempfile.mkdtemp())
    path = write(tmp, noise(4096) + modded_car() + noise(4096, seed=9))
    cars = kspkg.scan(path).cars
    assert len(cars) == 1, cars
    car = cars[0]
    assert car.display_name == "Example GT Coupe", car
    assert car.brand == "Examplecar" and car.year == 2026, car
    assert (car.property_1, car.property_2, car.property_3) == (1, 0, 0), car


def test_sub_categories_become_readable_names() -> None:
    """A real car's [1, 11, 24, 71] is rwd / front_engine / estate / turbo."""
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(sub_categories=(1, 11, 24, 71))
    car = kspkg.scan(write(tmp, noise(2048) + blob + noise(2048))).cars[0]
    assert car.sub_categories == ("rwd", "front_engine", "estate", "turbo"), car


def test_packed_sub_categories_decode_the_same() -> None:
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(sub_categories=(0, 42, 54), packed=True)
    car = kspkg.scan(write(tmp, noise(2048) + blob + noise(2048))).cars[0]
    assert car.sub_categories == ("fwd", "gt3", "touring"), car


def test_unknown_category_survives_as_its_number() -> None:
    """A future game build may add members; better to report 999 than lose it."""
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(sub_categories=(1, 999))
    car = kspkg.scan(write(tmp, noise(2048) + blob + noise(2048))).cars[0]
    assert car.sub_categories == ("rwd", "999"), car


def test_tags_and_flags_are_recovered() -> None:
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(sub_tags=("endurance", "24h"), track_restricted=True,
                      ai_drivable=True)
    car = kspkg.scan(write(tmp, noise(2048) + blob + noise(2048))).cars[0]
    assert car.sub_tags == ("endurance", "24h"), car
    assert car.is_track_restricted is True and car.is_ai_drivable is True, car


def test_absent_enums_default_to_zero() -> None:
    """Real cars routinely omit property_2 and property_3 entirely."""
    tmp = Path(tempfile.mkdtemp())
    body = (string_field(4, "Some Car") + string_field(10, "Marque")
            + varint_field(41, 2))
    car = kspkg.scan(write(tmp, noise(2048) + body + noise(2048))).cars[0]
    assert (car.property_1, car.property_2, car.property_3) == (2, 0, 0), car
    assert car.year is None, car


def test_found_across_a_chunk_boundary() -> None:
    """A blob straddling the read boundary must still be seen whole."""
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(display="Edge Case GT")
    for offset in (-len(blob) // 2, -8, 0, 8):
        head = kspkg.CHUNK + offset
        path = write(tmp, noise(head) + blob + noise(4096))
        cars = kspkg.scan(path).cars
        assert [c.display_name for c in cars] == ["Edge Case GT"], (offset, cars)


def test_multiple_cars_are_all_reported() -> None:
    tmp = Path(tempfile.mkdtemp())
    payload = (noise(2048) + modded_car(display="One", brand="A")
               + noise(2048) + modded_car(display="Two", brand="B") + noise(2048))
    names = sorted(c.display_name for c in kspkg.scan(write(tmp, payload)).cars)
    assert names == ["One", "Two"], names


def test_each_car_is_reported_once() -> None:
    """The chunk overlap must not yield the same blob twice."""
    tmp = Path(tempfile.mkdtemp())
    blob = modded_car(display="Only Once")
    path = write(tmp, noise(kspkg.CHUNK - 64) + blob + noise(kspkg.CHUNK))
    assert [c.display_name for c in kspkg.scan(path).cars] == ["Only Once"]


# -- not finding one -------------------------------------------------------- #


def test_noise_alone_yields_nothing() -> None:
    tmp = Path(tempfile.mkdtemp())
    for seed in range(6):
        cars = kspkg.scan(write(tmp, noise(2 << 20, seed=seed))).cars
        assert cars == [], (seed, cars)


def test_a_string_at_field_4_is_not_a_car() -> None:
    """Plenty of unrelated messages have a string at field 4; brand and property_1
    are what make it a car."""
    tmp = Path(tempfile.mkdtemp())
    body = string_field(4, "content\\cars\\x\\y.material") + string_field(2, "other")
    assert kspkg.scan(write(tmp, noise(1024) + body + noise(1024))).cars == []


def test_binary_display_name_is_rejected() -> None:
    tmp = Path(tempfile.mkdtemp())
    body = (tag(4, 2) + varint(4) + b"\x01\x02\x03\x04"
            + string_field(10, "Marque") + varint_field(41, 1))
    assert kspkg.scan(write(tmp, noise(1024) + body + noise(1024))).cars == []


# -- car ids ---------------------------------------------------------------- #


def test_collects_mechanical_presets() -> None:
    """These are the real car ids: what a server allows and a client sends as
    `choosen_car_mech`. Every id in the game's own cars.json ends `_mech_<n>`."""
    tmp = Path(tempfile.mkdtemp())
    payload = (
        string_field(1, r"content\cars\my_mod\presets\preset_gt3_mech_1.mechanicalcarpreset")
        + string_field(1, r"content\cars\my_mod\presets\preset_gt3_visual_1.visualcarpreset")
        + string_field(1, r"content\cars\my_mod\presets\preset_gt3_mech_1.mechanicalcarpreset")
        + string_field(1, r"content\cars\my_mod\presets\preset_gt3_mech_2.mechanicalcarpreset"))
    scan = kspkg.scan(write(tmp, payload))
    # deduped, ordered, and the visual preset is not a car
    assert scan.mech_presets == ["preset_gt3_mech_1", "preset_gt3_mech_2"], scan
    shutil.rmtree(tmp, ignore_errors=True)


def test_no_presets_is_reported_as_empty() -> None:
    tmp = Path(tempfile.mkdtemp())
    assert kspkg.scan(write(tmp, noise(4096))).mech_presets == []
    shutil.rmtree(tmp, ignore_errors=True)


def test_collects_car_ids_and_skips_common_dirs() -> None:
    tmp = Path(tempfile.mkdtemp())
    payload = (
        string_field(1, r"content\cars\my_mod_car\textures\a.texture")
        + string_field(1, r"content\cars\my_mod_car\materials\b.material")
        + string_field(1, r"content\cars\common_assets\textures\c.texture")
        + string_field(1, r"content\cars\common_phsx\d.physics")
        + string_field(1, r"content\cars\ks_borrowed\textures\e.texture"))
    ids = kspkg.scan(write(tmp, payload)).car_ids
    assert ids == {"my_mod_car": 2, "ks_borrowed": 1}, ids


def test_find_packfile_prefers_the_largest() -> None:
    tmp = Path(tempfile.mkdtemp())
    (tmp / "small.kspkg").write_bytes(b"x" * 10)
    (tmp / "big.kspkg").write_bytes(b"x" * 1000)
    (tmp / "note.json").write_text("{}")
    assert kspkg.find_packfile(tmp).name == "big.kspkg"
    assert kspkg.find_packfile(Path(tempfile.mkdtemp())) is None


# -- the file table --------------------------------------------------------- #


def fnv1a64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for byte in data:
        h = ((h ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def packfile(assets, table_size=kspkg.TABLE_SIZES[0], key=kspkg.KEY) -> bytes:
    """A packfile with a real file table. `assets` is (path, flags, payload).

    Built the way the game builds one: payloads first, then a fixed-size table of
    0x100-byte entries sorted by the FNV1A-64 of the lowercased UTF-16LE path, the
    whole table XOR'd with the repeating key.
    """
    import struct
    blob, rows = bytearray(), []
    for path, flags, payload in assets:
        offset = len(blob)
        if flags & kspkg.FLAG_ENCRYPTED:
            payload = kspkg._unxor(payload, key)
        blob += payload
        entry = bytearray(kspkg.ENTRY)
        raw = path.encode()
        entry[:len(raw)] = raw
        struct.pack_into("<Hh", entry, 0xE4, flags, len(raw))
        path_hash = fnv1a64(path.lower().encode("utf-16-le"))
        struct.pack_into("<Qqq", entry, 0xE8, path_hash, len(payload), offset)
        rows.append((path_hash, bytes(entry)))

    table = bytearray(table_size)
    for i, (_, entry) in enumerate(sorted(rows)):
        table[i * kspkg.ENTRY:(i + 1) * kspkg.ENTRY] = entry
    return bytes(blob) + kspkg._unxor(bytes(table), key)


CAR_ASSETS = [
    (r"content\cars\demo\demo.moddedcarcontent", 0, modded_car(display="Indexed")),
    (r"content\cars\demo\presets\preset_demo_mech_2.mechanicalcarpreset", 0, b"x"),
    (r"content\cars\demo\presets\preset_demo_mech_1.mechanicalcarpreset", 0, b"x"),
    (r"content\cars\demo\data", kspkg.FLAG_DIRECTORY, b""),
    (r"content\cars\common_shared\x.material", 0, b"y"),
]


def test_table_is_read_at_both_sizes() -> None:
    """64 MiB from game build 0.7, 32 MiB before it."""
    tmp = Path(tempfile.mkdtemp())
    for size in kspkg.TABLE_SIZES:
        scan = kspkg.scan(write(tmp, packfile(CAR_ASSETS, table_size=size),
                                name=f"{size}.kspkg"))
        assert scan.indexed, size
        assert [c.display_name for c in scan.cars] == ["Indexed"], size
        # Sorted, because the table is ordered by hash -- not an order a reader wants.
        assert scan.mech_presets == ["preset_demo_mech_1", "preset_demo_mech_2"], size
        # Only what the pack contains, and never a structural directory.
        assert scan.car_ids == {"demo": 3}, size


def test_table_reads_past_non_content_roots() -> None:
    """A shipped packfile is not all `content\\`.

    The SDK's own sdk.kspkg carries `editor\\` and `system\\` trees interleaved with
    `content\\` (the table is ordered by hash, so they are genuinely interleaved), and
    its top-level directory entries are a bare word with no separator. Rejecting
    either shape truncates the read -- against sdk.kspkg, at entry 3 of 2235.
    """
    tmp = Path(tempfile.mkdtemp())
    assets = CAR_ASSETS + [
        (r"editor\instance_painter\brushes\props\chain.instancebrush", 0, b"e"),
        (r"system", kspkg.FLAG_DIRECTORY, b""),
        (r"system\shaders\common.shader", 0, b"s"),
        (r"content\tracks\common_assets\tv1.postprocessing", 0, b"t"),
    ]
    path = write(tmp, packfile(assets))
    entries = kspkg.read_table(path)
    assert len(entries) == len(assets), f"{len(entries)} of {len(assets)} entries"
    assert {e.path.split("\\")[0] for e in entries} == {"content", "editor", "system"}

    scan = kspkg.scan(path)
    assert [c.display_name for c in scan.cars] == ["Indexed"]
    # Only `content\cars\<id>\` counts -- not the track or editor trees.
    assert scan.car_ids == {"demo": 3}, scan.car_ids


def test_indexed_car_with_proto3_defaults_omitted() -> None:
    """A road car writes no property_1 at all, and must still be read.

    ModdedCarContentData is proto3, so a scalar left at its default is not on the
    wire. Property1_Road is 0, so an ordinary road car's asset carries only
    display_name, year and brand -- which is all a real road-car mod's asset carried,
    in 47 bytes. Demanding property_1 rejects every such car.
    """
    body = (string_field(4, "Example Roadster Special Edition")
            + varint_field(5, 2026) + string_field(10, "Generico"))
    assert len(body) == 47, len(body)

    # Strict is for guessing, and still declines to call this a car.
    assert kspkg.decode(body, 0) is None
    # Read out of the index, where it is known to be one, it comes back whole.
    car = kspkg.decode(body, 0, strict=False)
    assert car is not None and car.display_name == "Example Roadster Special Edition"
    assert car.brand == "Generico" and car.year == 2026
    assert car.property_1 == 0, "absent field 41 means Road, not missing"

    tmp = Path(tempfile.mkdtemp())
    assets = [(r"content\cars\road\road.moddedcarcontent", 0, body),
              (r"content\cars\road\presets\preset_road_mech_1.mechanicalcarpreset",
               0, b"x")]
    scan = kspkg.scan(write(tmp, packfile(assets)))
    assert [c.display_name for c in scan.cars] == ["Example Roadster Special Edition"]
    assert scan.mech_presets == ["preset_road_mech_1"]


def test_indexed_car_needs_no_display_name_but_needs_something() -> None:
    """display_name is a proto3 string, so a car without one writes no field 4.

    Same trap as property_1. The caller names the car after its mechanical preset in
    that case, so an absent name costs nothing -- but an asset that decodes to no
    fields at all is empty or corrupt, and must not become a blank car.
    """
    body = varint_field(5, 2026) + string_field(10, "Generico")
    car = kspkg.decode(body, 0, strict=False)
    assert car is not None and car.display_name == "" and car.brand == "Generico"

    assert kspkg.decode(b"", 0, strict=False) is None
    assert kspkg.decode(b"\xff\xff\xff", 0, strict=False) is None
    # The scan is guessing, and a nameless car is not something it may guess at.
    assert kspkg.decode(body + varint_field(41, 1), 0) is None


def test_absent_fields_take_their_proto3_defaults() -> None:
    """Every field but the name may be missing, and each has a defined meaning."""
    body = string_field(4, "Bare")
    car = kspkg.decode(body, 0, strict=False)
    assert car is not None
    assert car.brand == ""                    # string  -> ""
    assert car.property_1 == 0                # enum    -> Road
    assert car.property_2 == 0                # enum    -> Modern
    assert car.property_3 == 0                # enum    -> ICE
    assert car.is_track_restricted is False   # bool    -> false
    assert car.is_ai_drivable is False        # bool    -> false
    assert car.sub_categories == ()           # repeated-> empty
    assert car.sub_tags == ()                 # repeated-> empty
    # year is the one deliberate departure: 0 is not a year anyone means, so an
    # absent one reads as "not stated" and is left out of a generated definition,
    # where an absent property_1 genuinely means Road and is written.
    assert car.year is None


def test_table_detection_checks_the_path_hash() -> None:
    """Detection is decided on one entry, so it verifies that entry's hash."""
    tmp = Path(tempfile.mkdtemp())
    raw = bytearray(packfile(CAR_ASSETS))
    table = len(raw) - kspkg.TABLE_SIZES[0]
    # Corrupt the first entry's stored hash; the layout no longer proves itself.
    first = bytearray(kspkg._unxor(bytes(raw[table:table + kspkg.ENTRY]), kspkg.KEY))
    first[0xE8] ^= 0xFF
    raw[table:table + kspkg.ENTRY] = kspkg._unxor(bytes(first), kspkg.KEY)
    assert kspkg.read_table(write(tmp, bytes(raw), name="bent.kspkg")) is None


def test_table_survives_a_rotated_xor_key() -> None:
    """The key is a runtime field in the game, so it is recovered, not assumed."""
    tmp = Path(tempfile.mkdtemp())
    odd = bytes.fromhex("0011223344556677")
    scan = kspkg.scan(write(tmp, packfile(CAR_ASSETS, key=odd)))
    assert scan.indexed
    assert [c.display_name for c in scan.cars] == ["Indexed"]


def test_table_reads_an_obfuscated_asset() -> None:
    """An entry can be XOR'd individually, in which case scanning cannot see it."""
    tmp = Path(tempfile.mkdtemp())
    assets = [(r"content\cars\demo\demo.moddedcarcontent", kspkg.FLAG_ENCRYPTED,
               modded_car(display="Hidden"))]
    path = write(tmp, packfile(assets))
    assert [c.display_name for c in kspkg.scan(path).cars] == ["Hidden"]
    assert kspkg._scan_bytes(path).cars == [], "should not be findable as plaintext"


def test_no_modded_asset_falls_back_but_keeps_the_index() -> None:
    """Ids and presets stay exact even when the car has to be found by scanning."""
    tmp = Path(tempfile.mkdtemp())
    assets = [
        (r"content\cars\demo\odd.blob", 0, noise(64) + modded_car(display="Odd")),
        (r"content\cars\demo\presets\preset_demo_mech_9.mechanicalcarpreset", 0, b"x"),
    ]
    scan = kspkg.scan(write(tmp, packfile(assets)))
    assert scan.indexed
    assert [c.display_name for c in scan.cars] == ["Odd"]
    assert scan.mech_presets == ["preset_demo_mech_9"]


def test_a_file_with_no_table_still_scans() -> None:
    """Truncated downloads and anything else we do not recognise."""
    tmp = Path(tempfile.mkdtemp())
    body = noise(2048) + modded_car(display="Scanned") + noise(2048)
    scan = kspkg.scan(write(tmp, body))
    assert not scan.indexed
    assert [c.display_name for c in scan.cars] == ["Scanned"]

    half = write(tmp, packfile(CAR_ASSETS)[:0x1800000], name="cut.kspkg")
    assert kspkg.read_table(half) is None


def test_a_table_sized_pile_of_noise_is_not_a_table() -> None:
    tmp = Path(tempfile.mkdtemp())
    path = write(tmp, noise(kspkg.TABLE_SIZES[1] + 512), name="noise.kspkg")
    assert kspkg.read_table(path) is None
    assert kspkg.scan(path).cars == []


def test_read_table_names_the_assets() -> None:
    tmp = Path(tempfile.mkdtemp())
    entries = kspkg.read_table(write(tmp, packfile(CAR_ASSETS)))
    assert len(entries) == len(CAR_ASSETS)
    assert sum(e.is_directory for e in entries) == 1
    blob = next(e for e in entries if e.name.endswith(".moddedcarcontent"))
    assert blob.path == r"content\cars\demo\demo.moddedcarcontent"
    assert blob.size == len(modded_car(display="Indexed"))


# -- the real thing --------------------------------------------------------- #


def test_real_mod_if_available() -> None:
    """Opt-in check against an actual packfile: KSPKG=/path/to/mod.kspkg

    Skipped by default -- these files run to hundreds of megabytes and do not belong
    in a repo. Against a real single-car mod this recovers exactly one car and the
    mechanical preset ids a server can allow.
    """
    real = os.environ.get("KSPKG")
    if not real or not Path(real).is_file():
        print("     (skipped: set KSPKG to a real packfile to run this)")
        return
    scan = kspkg.scan(Path(real))
    assert scan.cars, "no car recovered from the real packfile"
    print(f"     recovered {len(scan.cars)} car(s): "
          f"{[c.display_name for c in scan.cars]}")
    print(f"     indexed: {scan.indexed}, presets: {scan.mech_presets}")
    print(f"     top ids: {sorted(scan.car_ids.items(), key=lambda k: -k[1])[:3]}")

    # A shipped packfile has a file table; if this one did not, the numbers above
    # came from scanning and the ids are candidates rather than an answer.
    assert scan.indexed, "real packfile should have been read through its table"
    assert scan.mech_presets, "a mod with no mechanical preset cannot be selected"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
