"""Read car metadata out of an AC EVO packfile.

A `.kspkg` is a run of protobuf-serialized assets followed by an index. Two ways in,
and this module uses both:

`read_table` reads the index -- a fixed-size, XOR-obfuscated array of 0x100-byte
entries at the end of the file, naming every asset and where it lives. That gives the
`ModdedCarContentData` blob exactly: it is the `<car>.moddedcarcontent` asset, and the
car's mechanical presets are the `<name>.mechanicalcarpreset` assets. Both are then
facts rather than inferences, and reading them costs a couple of hundred KiB instead
of a pass over the whole file.

`_scan_bytes` is the fallback for when there is no readable index -- a truncated
download, or a build whose layout we do not recognise. It finds the same message by
scanning for it, which works because the message is distinctive enough, and it is
what this module did before the index was understood.

The field numbers and enum members below are not guesses. They are the schema, read
out of the `LogicScene.proto` `FileDescriptorProto` compiled into the SDK's
AssettoCorsaEVOEditor.exe -- the editor that writes these files:

    message ModdedCarContentData {          // proto3
        string       display_name         =  4;
        int32        year                 =  5;
        bool         is_track_restricted  =  8;
        bool         is_ai_drivable       =  9;
        string       brand                = 10;
        repeated string sub_tags          = 17;
        repeated CarSubCategorizations sub_categories = 30;
        Property1    property_1           = 41;  // Road=0 Race=1 Track=2
        Property2    property_2           = 42;  // Modern=0 Vintage=1 YoungTimer=2
        Property3    property_3           = 43;  // ICE=0 EV=1 Hybrid=2
    }
    message CarSubCategorizations {
        repeated CarSubCategoryEnum categories = 1;   // see SUB_CATEGORIES
    }

Those ten fields are the whole message -- there is no eleventh, so FIELDS below is
complete and the strict decoder cannot be tripped by a field it has never seen.
SUB_CATEGORIES is likewise the whole of `CarSubCategoryEnum`, all 39 members.

The asset is a *bare* serialized message: a real 55-byte `.moddedcarcontent` parses
with 55 of 55 bytes consumed, no header, no footer, and re-serializes
byte-identically. So `decode(blob, 0)` on an asset read out of the index is the whole
job. Note also how the editor writes a repeated enum -- several separate
`CarSubCategorizations`, each holding one value, rather than one packed run. Both
encodings are handled, because both occur.

Note what is *absent* from the message: the car's id. Nothing in `ModdedCarContentData`
declares it. It is only implied by the `content\\cars\\<id>\\` asset paths, which is
another reason to prefer the index -- those paths are what the index is made of.

Measured on a real 771 MiB mod: the index read takes ~0.05 s and names one car and one
mechanical preset; the byte scan takes ~14 s and, because a mod references stock
content it borrows from, offers seven candidate ids for the caller to choose between.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path

CHUNK = 8 << 20
# Enough to cover the longest message we decode, so a blob spanning a chunk boundary
# is still seen whole on the next iteration.
OVERLAP = 4096

# --- The file table ---------------------------------------------------------------
# A packfile ends with a fixed-size array of 0x100-byte entries, XOR-obfuscated with a
# repeating 8-byte key, ordered by path hash (the game bsearches it) and terminated by
# a zero hash. The array is sized for a whole game, so a car mod uses a few hundred of
# its 0x20000 slots and the rest is zero padding.
TABLE_SIZES = (0x4000000, 0x2000000)   # 64 MiB from game build 0.7, 32 MiB before it
ENTRY = 0x100
NAME_SIZE = 0xE0
# 0x9F9721A97D1135C1, little-endian. The game reads it from a ResourceManager field at
# runtime, so it is not guaranteed forever -- see _table_key for what happens if it
# changes.
KEY = b"\xc1\x35\x11\x7d\xa9\x21\x97\x9f"
# Decrypt the table this much at a time and stop at the terminator. A car mod's
# entries fit in the first block, so we touch 1 MiB of the 64 MiB rather than all of it.
BLOCK = 1 << 20

FLAG_DIRECTORY = 1 << 0
FLAG_ENCRYPTED = 1 << 8

# The two assets worth finding by name.
MODDED_CAR_SUFFIX = ".moddedcarcontent"
MECH_PRESET_SUFFIX = ".mechanicalcarpreset"

# Tags, as they appear on the wire (field << 3 | wire_type).
T_DISPLAY_NAME = b"\x22"        # 4, length-delimited
T_BRAND = b"\x52"               # 10, length-delimited
T_PROPERTY_1 = b"\xc8\x02"      # 41, varint

# The candidate filter. Cheap, and deliberately loose -- decode() is what decides.
SIGNATURE = re.compile(
    rb"\x22([\x01-\x40])([\x20-\x7e]{1,64})", re.DOTALL)

# Every field we are prepared to see inside a ModdedCarContentData, as
# field number -> wire type. Decoding stops at anything else, which is what keeps a
# chance byte sequence from being read as a car.
FIELDS = {4: 2, 5: 0, 8: 0, 9: 0, 10: 2, 17: 2, 30: 2, 41: 0, 42: 0, 43: 0}

CAR_PATH = re.compile(rb"content\\cars\\([A-Za-z0-9_]+)\\")
# Structural directories, not cars.
NOT_A_CAR = ("common_",)

# What a server actually allows is a *mechanical preset*, not a content folder: every
# one of the 97 ids in the game's own cars.json ends `_mech_<n>`, and the field the
# client sends at handshake is `choosen_car_mech`. A mod declares its presets as
# `<name>.mechanicalcarpreset` assets, so this is where a car id really comes from.
MECH_PRESET = re.compile(rb"([A-Za-z0-9_]+)\.mechanicalcarpreset")

# CarSubCategoryEnum, with the `CarCategoryEnum_` prefix dropped. The numbering is
# sparse and grouped -- drivetrain, engine placement, body, discipline, aspiration --
# which is why it is written out rather than derived from an index.
SUB_CATEGORIES = {
    0: "fwd", 1: "rwd", 2: "awd",
    10: "mid_engine", 11: "front_engine", 12: "rear_engine",
    13: "battery", 14: "hydrogen",
    19: "concept", 20: "coupe", 21: "hatchback", 22: "sedan", 23: "suv",
    24: "estate", 25: "convertible", 26: "cabriolet", 27: "open_wheel",
    28: "no_assists", 29: "drift", 30: "time_attack",
    40: "cup", 41: "gt2", 42: "gt3", 43: "gt4", 44: "tcx",
    50: "rally", 51: "prototype", 52: "formula", 53: "drag", 54: "touring",
    55: "hillclimb", 56: "stock", 57: "dirt", 58: "legends",
    70: "na", 71: "turbo", 72: "supercharger", 73: "three_wheeler",
    74: "lm_prototype",
}


@dataclass(frozen=True)
class CarBlob:
    """One `ModdedCarContentData` recovered from a packfile."""

    display_name: str
    brand: str = ""
    year: int | None = None
    property_1: int = 0
    property_2: int = 0
    property_3: int = 0
    # Readable CarSubCategoryEnum members, e.g. ("rwd", "front_engine", "estate",
    # "turbo"). A number we do not have a name for is kept as its decimal string
    # rather than dropped.
    sub_categories: tuple[str, ...] = ()
    sub_tags: tuple[str, ...] = ()
    is_track_restricted: bool = False
    is_ai_drivable: bool = False
    offset: int = 0


@dataclass(frozen=True)
class Entry:
    """One asset named by the packfile's index."""

    path: str          # as stored: `content\cars\...`, backslash-separated
    flags: int
    size: int
    offset: int

    @property
    def is_directory(self) -> bool:
        return bool(self.flags & FLAG_DIRECTORY)

    @property
    def is_encrypted(self) -> bool:
        return bool(self.flags & FLAG_ENCRYPTED)

    @property
    def name(self) -> str:
        return self.path.rsplit("\\", 1)[-1]


@dataclass(frozen=True)
class Scan:
    cars: list[CarBlob] = field(default_factory=list)
    # car id -> how many assets are under `content\cars\<id>\`. From the index these
    # are the ids the packfile actually *contains*; from a byte scan they are every id
    # it *mentions*, which includes stock content it borrows from. Evidence either
    # way, but far sharper when `indexed` is true.
    car_ids: dict[str, int] = field(default_factory=dict)
    # The ids a server can actually allow.
    mech_presets: list[str] = field(default_factory=list)
    # Whether the above came from the file table rather than a byte scan.
    indexed: bool = False


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Returns (value, new_pos). Raises ValueError on a truncated or absurd run."""
    value = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise ValueError("bad varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _sub_categories(raw: bytes) -> list[str]:
    """Read a CarSubCategorizations message into readable member names.

    Its single field is a *repeated* enum, so the encoder may pack several values
    into one length-delimited run or emit them one varint at a time. Both shapes
    appear in the wild; handle either and ignore anything else in the message.
    """
    out: list[str] = []
    pos = 0
    while pos < len(raw):
        try:
            tag, pos = _varint(raw, pos)
        except ValueError:
            break
        number, wire = tag >> 3, tag & 7
        if number != 1:
            break
        if wire == 0:                     # one value
            try:
                value, pos = _varint(raw, pos)
            except ValueError:
                break
            out.append(SUB_CATEGORIES.get(value, str(value)))
        elif wire == 2:                   # packed run
            try:
                length, pos = _varint(raw, pos)
            except ValueError:
                break
            end = min(pos + length, len(raw))
            while pos < end:
                try:
                    value, pos = _varint(raw, pos)
                except ValueError:
                    break
                out.append(SUB_CATEGORIES.get(value, str(value)))
        else:
            break
    return out


def decode(buf: bytes, start: int, *, strict: bool = True) -> CarBlob | None:
    """Read a ModdedCarContentData beginning at `start`, or None if it isn't one.

    Strict on purpose: any tag outside FIELDS, any malformed length and any
    non-decodable string ends the attempt. That strictness is what earns the zero
    false positives over the stock packfile.

    `strict` additionally demands brand and property_1, and is right only when we are
    *guessing* -- scanning raw bytes, where a lone display_name is not evidence of a
    car. It is wrong when the bytes are known to be a `.moddedcarcontent` asset,
    because the message is **proto3**: a scalar left at its default is not written to
    the wire at all. A car whose property_1 is Road (0) therefore has no field 41, and
    demanding one rejects it. That is not hypothetical -- it is most of the ordinary
    road cars, and one such mod is what turned this up.
    """
    pos = start
    seen: dict[int, object] = {}
    tags: list[str] = []
    categories: list[str] = []
    while pos < len(buf):
        try:
            tag, pos = _varint(buf, pos)
        except ValueError:
            break
        number, wire = tag >> 3, tag & 7
        if FIELDS.get(number) != wire:
            break
        if wire == 0:
            try:
                value, pos = _varint(buf, pos)
            except ValueError:
                return None
            seen.setdefault(number, value)
        elif wire == 2:
            try:
                length, pos = _varint(buf, pos)
            except ValueError:
                return None
            if length > 4096 or pos + length > len(buf):
                return None
            raw = buf[pos:pos + length]
            pos += length
            if number in (4, 10, 17):
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    return None
                if any(c < " " for c in text):
                    return None
                if number == 17:
                    tags.append(text)      # repeated
                else:
                    seen.setdefault(number, text)
            elif number == 30:
                categories.extend(_sub_categories(raw))
        else:
            break

    display_name = seen.get(4)
    if not isinstance(display_name, str):
        display_name = ""
    if strict:
        # A name is the signature the scan matches on, so while guessing it has to be
        # there and has to be real. brand and property_1 are the corroboration --
        # what separates a car from an arbitrary string sitting at field 4 of
        # something else. None of this applies once the index has named the asset:
        # see the note on proto3 defaults above.
        if not display_name.strip() or 10 not in seen or 41 not in seen:
            return None
    elif not (seen or tags or categories):
        # display_name is a proto3 string, so a car that has none writes no field 4
        # -- the same trap as property_1, and the caller already falls back to the
        # preset id for a name. But an asset that decoded to *nothing* is empty or
        # corrupt, and inventing a blank car from it helps no one.
        return None
    return CarBlob(
        display_name=display_name,
        brand=str(seen.get(10, "")),
        year=seen.get(5) if isinstance(seen.get(5), int) else None,
        property_1=int(seen.get(41, 0) or 0),
        property_2=int(seen.get(42, 0) or 0),
        property_3=int(seen.get(43, 0) or 0),
        # Order is the mod's own; dedupe without sorting so it stays meaningful.
        sub_categories=tuple(dict.fromkeys(categories)),
        sub_tags=tuple(dict.fromkeys(tags)),
        is_track_restricted=bool(seen.get(8, 0)),
        is_ai_drivable=bool(seen.get(9, 0)),
        offset=start,
    )


def _unxor(data: bytes, key: bytes) -> bytes:
    """XOR `data` against the repeating 8-byte `key`.

    Done as one big-integer XOR. A Python-level byte loop is ~60x slower and shows up
    plainly in the runtime once you are decrypting megabytes of table.
    """
    whole = len(data) // 8 * 8
    if whole:
        mask = int.from_bytes(key * (whole // 8), "little")
        head = (int.from_bytes(data[:whole], "little") ^ mask).to_bytes(whole, "little")
    else:
        head = b""
    return head + bytes(b ^ k for b, k in zip(data[whole:], key))


def _path_hash(path: str) -> int:
    """FNV1A-64 of the lowercased path as UTF-16LE bytes, separators backslashed.

    This is what the game stores in each entry and bsearches the table on. Note the
    UTF-16: hashing the UTF-8 bytes instead gets a different number for every path,
    which is a mistake other readers of this format have made.
    """
    digest = 0xCBF29CE484222325
    for byte in path.lower().replace("/", "\\").encode("utf-16-le"):
        digest = ((digest ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return digest


def _entry(buf: bytes, pos: int, data_end: int) -> Entry | None:
    """One 0x100-byte table entry, or None at the terminator or on anything malformed.

    Malformed and terminator are deliberately the same answer. The table is a plain
    array, so an entry we cannot read does not mean one bad row -- it means we are not
    reading a table, and the honest thing is to stop rather than emit guesses.

    Structural checks only, and deliberately loose about what a path looks like. A
    shipped packfile carries `editor\\` and `system\\` trees besides `content\\`, and
    its top-level directory entries are a bare word with no separator at all
    (`system`). Requiring either shape truncates the read at the first one. What makes
    that safe is _table_key, which has already proved the layout by hash.
    """
    if pos + ENTRY > len(buf):
        return None                       # a short read at the end of a truncated file
    flags, length = struct.unpack_from("<Hh", buf, pos + 0xE4)
    path_hash, size, offset = struct.unpack_from("<Qqq", buf, pos + 0xE8)
    if path_hash == 0:
        return None                       # end of table
    if not 0 < length <= NAME_SIZE:
        return None
    if size < 0 or offset < 0 or offset + size > data_end:
        return None
    try:
        path = buf[pos:pos + length].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(c < " " for c in path):
        return None
    return Entry(path=path, flags=flags, size=size, offset=offset)


def _table_key(head: bytes, tail: bytes, data_end: int) -> bytes | None:
    """The key that makes `head` decode as a file table entry, or None if neither does.

    The entry has to parse *and* its stored hash has to be the hash of its own path.
    That second half is what makes this safe to decide on one entry: a 64-bit hash
    agreeing by chance is not something to design around, so there is no need for a
    weaker guess like "the path starts with `content\\`".

    KEY is what every build has shipped. The fallback recovers the key from the
    table's own zero padding instead -- `0 ^ key == key`, so the last 8 bytes of a
    table that is not completely full *are* the key. That is worth the two lines: the
    game reads the key from a runtime field, so it can change, and this notices.
    """
    for key in (KEY, tail):
        entry = _entry(_unxor(head, key), 0, data_end)
        if entry is None:
            continue
        stored = struct.unpack_from("<Q", _unxor(head, key), 0xE8)[0]
        if _path_hash(entry.path) == stored:
            return key
    return None


def _read_table(path: Path) -> tuple[list[Entry], bytes] | None:
    """The index and the key that decrypted it, or None if there is no readable index.

    The key comes back because asset payloads are obfuscated with the same one, so
    reading a file out of the pack needs whatever _table_key settled on.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None

    with path.open("rb") as handle:
        for table_size in TABLE_SIZES:
            if size < table_size:
                continue                  # too small to hold a table this size
            data_end = size - table_size

            handle.seek(data_end)
            head = handle.read(ENTRY)
            handle.seek(-8, 2)
            key = _table_key(head, handle.read(8), data_end)
            if key is None:
                continue                  # not a table of this size; try the next

            entries: list[Entry] = []
            for start in range(0, table_size, BLOCK):
                handle.seek(data_end + start)
                block = _unxor(handle.read(min(BLOCK, table_size - start)), key)
                for pos in range(0, len(block) - ENTRY + 1, ENTRY):
                    entry = _entry(block, pos, data_end)
                    if entry is None:
                        return entries, key
                    entries.append(entry)
            return entries, key
    return None


def read_table(path: Path) -> list[Entry] | None:
    """Every asset the packfile's index names, or None if it has no readable index.

    None is not an error. A truncated download has no index, and neither does the few
    KiB of synthetic bytes the tests are built from; callers fall back to scanning.
    """
    read = _read_table(Path(path))
    return read[0] if read is not None else None


def _read_asset(handle, entry: Entry, key: bytes) -> bytes:
    handle.seek(entry.offset)
    data = handle.read(entry.size)
    return _unxor(data, key) if entry.is_encrypted else data


def _from_table(path: Path, entries: list[Entry], key: bytes) -> tuple[list[CarBlob],
                                                                      dict[str, int],
                                                                      list[str]]:
    """What the index alone says: the decoded cars, the car ids, the preset ids."""
    files = [e for e in entries if not e.is_directory]

    ids: dict[str, int] = {}
    for entry in files:
        parts = entry.path.split("\\")
        # `content\cars\<id>\...` specifically -- a packfile also carries `editor\`
        # trees, and the SDK's own has a `content\tracks\` one.
        if len(parts) > 3 and parts[0].lower() == "content" and parts[1].lower() == "cars":
            car_id = parts[2]
            if not car_id.startswith(NOT_A_CAR):
                ids[car_id] = ids.get(car_id, 0) + 1

    # Sorted, because the table is ordered by path hash -- which is to say, not
    # ordered at all as far as a reader is concerned.
    presets = sorted(e.name[:-len(MECH_PRESET_SUFFIX)] for e in files
                     if e.name.lower().endswith(MECH_PRESET_SUFFIX))

    cars: list[CarBlob] = []
    blobs = [e for e in files
             if e.name.lower().endswith(MODDED_CAR_SUFFIX) and 0 < e.size <= 1 << 20]
    if blobs:
        with path.open("rb") as handle:
            for entry in sorted(blobs, key=lambda e: e.offset):
                # Not strict: the index already told us this is a car.
                car = decode(_read_asset(handle, entry, key), 0, strict=False)
                if car is not None:
                    # Restate the offset against the file, as _scan_bytes does, so a
                    # caller can still point at where this came from.
                    cars.append(replace(car, offset=entry.offset))
    return cars, ids, presets


def scan(path: Path) -> Scan:
    """What a packfile says about the cars it carries.

    Reads the index when there is one, and falls back to a byte scan when there is
    not. The fallback is also used for the cars alone when the index turns out to name
    no `.moddedcarcontent` asset -- an older or unusual mod may still carry the message
    under a name we do not recognise -- while keeping the ids and presets the index
    gave us, which are exact regardless.
    """
    path = Path(path)
    read = _read_table(path)
    if read is None or not read[0]:
        return _scan_bytes(path)

    cars, ids, presets = _from_table(path, *read)
    if not cars:
        cars = _scan_bytes(path).cars
    return Scan(cars=cars, car_ids=ids, mech_presets=presets, indexed=True)


def _scan_bytes(path: Path) -> Scan:
    """One streaming pass over a packfile. Never loads it whole -- these run to
    hundreds of megabytes."""
    cars: list[CarBlob] = []
    ids: dict[str, int] = {}
    presets: dict[str, None] = {}   # ordered set
    seen_offsets: set[int] = set()

    with Path(path).open("rb") as handle:
        carry = b""
        consumed = 0  # file offset of carry[0]
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            buf = carry + block

            for match in CAR_PATH.finditer(buf):
                name = match.group(1).decode("ascii")
                if not name.startswith(NOT_A_CAR):
                    ids[name] = ids.get(name, 0) + 1

            for match in MECH_PRESET.finditer(buf):
                presets.setdefault(match.group(1).decode("ascii"), None)

            for match in SIGNATURE.finditer(buf):
                absolute = consumed + match.start()
                if absolute in seen_offsets:
                    continue  # already decoded from the previous chunk's overlap
                blob = decode(buf, match.start())
                if blob is not None:
                    seen_offsets.add(absolute)
                    # decode() reports an offset within the buffer; restate it
                    # against the file so callers can point at it.
                    cars.append(replace(blob, offset=absolute))

            keep = min(OVERLAP, len(buf))
            consumed += len(buf) - keep
            carry = buf[len(buf) - keep:]

    return Scan(cars=cars, car_ids=ids, mech_presets=list(presets))


def find_packfile(package_dir: Path) -> Path | None:
    """The `.kspkg` in a mod package, largest first if a package ships several."""
    packs = sorted((p for p in Path(package_dir).rglob("*.kspkg") if p.is_file()),
                   key=lambda p: p.stat().st_size, reverse=True)
    return packs[0] if packs else None
