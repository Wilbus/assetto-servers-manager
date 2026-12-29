"""Assetto Corsa cars and tracks on disk: the stock install, an uploaded mod, and
which files of a mod's zip are worth keeping.

Both the dedicated server and a stored mod keep their content the way the game
does, `content/cars/<id>/` and `content/tracks/<id>/`, so one scanner reads either.
The folder name is the id: it is what a server offers and what a player's own copy
must be called.

A mod is mostly models and textures, which a server never opens. What is kept is
the little it does read, plus the names shown to the user; see `plan_zip`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath

from ..mods import ModError, iter_packages

STOCK_SKINS = Path(__file__).resolve().parent / "ac_stock_skins.json"

# An id ends up in the server's INI files, in form field names and in paths.
ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .+&'()!,@-]{0,79}(?<![ .])\Z")

# What makes AI traffic possible: the racing lines AssettoServer reads.
AI_LINE = re.compile(r"fast_lane.*\.ai\Z|fast_lane\.aip\Z")
AI_CONFIG = "config.yml"

# Folders of a track that are not layouts, whatever they contain.
NOT_LAYOUTS = {"ai", "data", "extension", "skins", "sfx", "texture", "ui"}

INFO_MAX_BYTES = 1024 * 1024
NAME_MAX = 100


@dataclass(frozen=True)
class Car:
    id: str
    name: str
    path: Path
    skins: tuple[str, ...] = ()
    version: str = ""
    package: str | None = None      # the mod package it is from; None is stock

    @property
    def data(self) -> Path | None:
        """The packed physics, which players' own copies are checked against."""
        return _child(self.path, "data.acd")


@dataclass(frozen=True)
class Layout:
    id: str                         # "" for a track with only one
    name: str
    pits: int | None                # None: the track does not say
    ai: bool                        # it has a line for AI traffic


@dataclass(frozen=True)
class Track:
    id: str
    name: str
    path: Path
    layouts: tuple[Layout, ...]
    version: str = ""
    package: str | None = None

    def layout(self, layout_id: str) -> Layout | None:
        return next((one for one in self.layouts if one.id == layout_id), None)


@dataclass(frozen=True)
class Content:
    cars: tuple[Car, ...] = ()
    tracks: tuple[Track, ...] = ()

    def car(self, car_id: str) -> Car | None:
        return next((one for one in self.cars if one.id == car_id), None)

    def track(self, track_id: str) -> Track | None:
        return next((one for one in self.tracks if one.id == track_id), None)


# -- reading ---------------------------------------------------------------


def available(game_dir: Path | None, mods_dir: Path | None) -> Content:
    """Everything a server can use: the stock content, then each mod's.

    A mod never replaces stock content, nor another mod's: every player has the
    stock files, and theirs would no longer match the server's.
    """
    cars: dict[str, Car] = {}
    tracks: dict[str, Track] = {}
    found = []
    if game_dir is not None:
        stock = scan(game_dir / "content")
        found.append(Content(tuple(
            car if car.skins else replace(car, skins=stock_skins().get(car.id, ()))
            for car in stock.cars), stock.tracks))
    found += [scan_package(package.path, package.name)
              for package in (iter_packages(mods_dir) if mods_dir else [])]
    for content in found:
        for car in content.cars:
            cars.setdefault(car.id, car)
        for track in content.tracks:
            tracks.setdefault(track.id, track)
    return Content(tuple(sorted(cars.values(), key=_by_name)),
                   tuple(sorted(tracks.values(), key=_by_name)))


def scan_package(path: Path, name: str) -> Content:
    return scan(path / "content", name)


def scan(content: Path, package: str | None = None) -> Content:
    """The cars and tracks under a `content` folder."""
    return Content(
        tuple(_car(path, package) for path in _folders(content / "cars")
              if ID_RE.match(path.name)),
        tuple(_track(path, package) for path in _folders(content / "tracks")
              if ID_RE.match(path.name)))


@lru_cache(maxsize=1)
def stock_skins() -> dict[str, tuple[str, ...]]:
    """Skin names of the stock cars, which the dedicated server ships without."""
    doc = json.loads(STOCK_SKINS.read_text(encoding="utf-8"))
    return {car: tuple(skins) for car, skins in doc["skins"].items()}


def _by_name(item: Car | Track) -> tuple[str, str]:
    return (item.name.lower(), item.id)


def _car(path: Path, package: str | None) -> Car:
    info = _info(path, "ui", "ui_car.json")
    return Car(id=path.name, name=info.get("name") or name_from_id(path.name),
               path=path, version=info.get("version", ""), package=package,
               skins=tuple(skin.name for skin in _folders(_child(path, "skins"))))


def _track(path: Path, package: str | None) -> Track:
    layouts = _layouts(path)
    default = next((one for one in layouts if not one.id), None)
    version = next((info["version"] for one in layouts
                    if (info := _info(path, "ui", one.id, "ui_track.json"))
                    .get("version")), "")
    return Track(id=path.name, path=path, layouts=layouts, version=version,
                 name=default.name if default else name_from_id(path.name),
                 package=package)


def _layouts(path: Path) -> tuple[Layout, ...]:
    """A track's layouts: those its UI files describe, which is what the game
    offers players. The dedicated server ships tracks without them, so there the
    files each layout has are what tells."""
    ui = _child(path, "ui")
    ids = [""] if _child(ui, "ui_track.json") else []
    ids += [one.name for one in _folders(ui) if _child(one, "ui_track.json")]
    if not ids:
        found = {one.name for one in _folders(path)
                 if one.name.lower() not in NOT_LAYOUTS and _child(one, "data")}
        for file in _files(path):
            if match := re.match(r"models(?:_(.+))?\.ini\Z", file.name, re.IGNORECASE):
                found.add(match[1] or "")
        if _child(path, "data"):
            found.add("")
        ids = sorted(found) or [""]

    layouts = []
    for layout in ids:
        info = _info(path, "ui", layout, "ui_track.json")
        pits = re.search(r"\d+", info.get("pitboxes", ""))
        layouts.append(Layout(
            id=layout,
            name=info.get("name") or (name_from_id(layout) if layout
                                      else name_from_id(path.name)),
            pits=int(pits[0]) or None if pits else None,
            ai=ai_folder(path, layout) is not None))
    return tuple(layouts)


def ai_folder(track: Path, layout: str) -> Path | None:
    """Where a layout's AI line is: its own folder, else the track's."""
    for base in ([_child(track, layout)] if layout else []) + [track]:
        folder = _child(base, "ai")
        if any(AI_LINE.match(file.name.lower()) for file in _files(folder)):
            return folder
    return None


def track_files(track: Path, layout: str) -> dict[str, Path]:
    """The files players' copies of this layout are checked against, by where the
    server looks for them inside the track's folder."""
    models = f"models_{layout}.ini" if layout else "models.ini"
    base = _child(track, layout) if layout else track
    prefix = f"{layout}/" if layout else ""
    found = {models: _child(track, models),
             f"{prefix}data/surfaces.ini":
                 _child(_child(base, "data"), "surfaces.ini")}
    return {where: path for where, path in found.items() if path is not None}


def ai_files(track: Path, layout: str) -> dict[str, Path]:
    """The files AI traffic needs. AssettoServer only looks in the track's own
    `ai` folder, never a layout's, so that is where the chosen layout's go."""
    return {f"ai/{file.name.lower()}": file
            for file in _files(ai_folder(track, layout))
            if AI_LINE.match(file.name.lower()) or file.name.lower() == AI_CONFIG}


def name_from_id(content_id: str) -> str:
    """Something readable for content that does not name itself."""
    words = content_id.removeprefix("ks_").replace("_", " ").split()
    return " ".join(word[:1].upper() + word[1:] for word in words) or content_id


# Lookups ignore case because the game does: it only runs on Windows, and mods are
# made there.


def _child(folder: Path | None, name: str) -> Path | None:
    if folder is None:
        return None
    if (exact := folder / name).exists():
        return exact
    try:
        return next((entry for entry in folder.iterdir()
                     if entry.name.lower() == name.lower()), None)
    except OSError:
        return None


def _entries(folder: Path | None) -> list[Path]:
    try:
        return sorted(folder.iterdir()) if folder is not None else []
    except OSError:
        return []


def _folders(folder: Path | None) -> list[Path]:
    return [entry for entry in _entries(folder)
            if entry.is_dir() and not entry.name.startswith(".")]


def _files(folder: Path | None) -> list[Path]:
    return [entry for entry in _entries(folder) if entry.is_file()]


def _info(base: Path, *names: str) -> dict[str, str]:
    """What a ui_car.json or ui_track.json says, as short one-line strings."""
    path: Path | None = base
    for name in names:
        path = _child(path, name) if name else path
    if path is None or not path.is_file():
        return {}
    try:
        with open(path, "rb") as file:
            raw = file.read(INFO_MAX_BYTES)
    except OSError:
        return {}
    return parse_info(raw)


def parse_info(raw: bytes) -> dict[str, str]:
    """The name, version and pit count in a UI file.

    The game reads these leniently, so mods ship them with a byte order mark, line
    breaks inside strings, Windows encodings and stray commas. One that is not JSON
    at all still gives up its fields to a search.
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    keys = ("name", "version", "pitboxes")
    try:
        doc = json.loads(text, strict=False)
    except (ValueError, RecursionError):
        doc = {}
        for key in keys:
            if match := re.search(rf'"{key}"\s*:\s*"?([^"\r\n,}}]*)', text):
                doc[key] = match[1]
    if not isinstance(doc, dict):
        return {}
    info = {}
    for key in keys:
        value = doc.get(key)
        if isinstance(value, str | int | float) and not isinstance(value, bool):
            printable = "".join(c if c.isprintable() else " " for c in str(value))
            info[key] = " ".join(printable.split())[:NAME_MAX]
    return info


# -- an uploaded zip -------------------------------------------------------


@dataclass(frozen=True)
class _Root:
    kind: str                       # cars | tracks
    parts: tuple[str, ...]          # where the zip has it

    @property
    def id(self) -> str:
        return self.parts[-1]


def plan_zip(names: Iterable[str]) -> tuple[dict[str, Path], set[Path]]:
    """Which files of a mod's zip to keep, and where: (name in the zip -> path in
    the package, folders to make).

    Mods are zipped at every depth, so cars and tracks are found by their files
    rather than by where they are. Skins are kept as empty folders, because only
    their names matter here. Raises ModError for a zip that cannot be used.
    """
    paths = {name: PurePosixPath(name.replace("\\", "/")).parts for name in names}
    roots = _roots(paths.values())
    if not roots:
        raise ModError(_nothing_found(paths.values()))

    files: dict[str, Path] = {}
    folders: set[Path] = set()
    for root in roots:
        home = Path("content", root.kind, root.id)
        folders.add(home)
        for name, parts in paths.items():
            if parts[:len(root.parts)] != root.parts:
                continue
            rest = parts[len(root.parts):]
            if root.kind == "cars" and len(rest) > 2 and rest[0].lower() == "skins":
                folders.add(home / "skins" / rest[1])
            elif (kept := _keep(root.kind, rest)) is not None:
                files[name] = home / kept
    return files, folders


def _roots(paths: Iterable[tuple[str, ...]]) -> list[_Root]:
    found = {root for parts in paths if (root := _root(parts))}
    # A folder inside a car or track is part of it: a spare data.acd, say.
    outer = [root for root in found
             if not any(len(other.parts) < len(root.parts)
                        and root.parts[:len(other.parts)] == other.parts
                        for other in found)]

    for root in outer:
        if not root.parts or root.id.lower() in ("cars", "tracks", "content"):
            what = "car" if root.kind == "cars" else "track"
            raise ModError(
                f"This zip has a {what}'s files but not the folder they belong in. "
                f"The folder's name is the {what}'s id, which players' own copies "
                "must match: zip the folder itself, not what is inside it.")
        if not ID_RE.match(root.id):
            raise ModError(f"{root.id!r} cannot be used as an id: a server's files "
                           "take letters, digits and simple punctuation.")
    seen: dict[tuple[str, str], _Root] = {}
    for root in sorted(outer, key=lambda one: (one.kind, one.parts)):
        key = (root.kind, root.id.lower())
        if key in seen:
            raise ModError(
                f"This zip has {root.id!r} twice, in {'/'.join(seen[key].parts)!r} "
                f"and {'/'.join(root.parts)!r}. Zip just the one you want.")
        seen[key] = root
    return list(seen.values())


def _root(parts: tuple[str, ...]) -> _Root | None:
    """The car or track a file shows to exist, if it is one of the telling ones."""
    low = tuple(part.lower() for part in parts)
    if low[-1:] == ("data.acd",):
        return _Root("cars", parts[:-1])
    if low[-2:] in (("ui", "ui_car.json"), ("data", "car.ini")):
        return _Root("cars", parts[:-2])
    if low[-2:] == ("ui", "ui_track.json"):
        return _Root("tracks", parts[:-2])
    if low[-1:] == ("ui_track.json",) and low[-3:-2] == ("ui",):
        return _Root("tracks", parts[:-3])
    if low and re.match(r"models(_.+)?\.ini\Z", low[-1]):
        return _Root("tracks", parts[:-1])
    return None


def _keep(kind: str, rest: tuple[str, ...]) -> Path | None:
    """Where a file of a car or track goes in the package, or None to leave it
    out. Known names are stored as the server spells them: it runs on Linux."""
    low = tuple(part.lower() for part in rest)
    if kind == "cars":
        return Path(*low) if low in (("data.acd",), ("ui", "ui_car.json")) else None

    if low == ("ui", "ui_track.json"):
        return Path(*low)
    if len(low) == 3 and low[0] == "ui" and low[2] == "ui_track.json":
        return Path("ui", rest[1], "ui_track.json")
    if len(low) == 1 and (match := re.match(r"models(?:_(.+))?\.ini\Z", rest[0],
                                            re.IGNORECASE)):
        return Path(f"models_{match[1]}.ini" if match[1] else "models.ini")

    # What is left belongs to the track or to one of its layouts.
    if len(low) == 3 and low[0] not in NOT_LAYOUTS:
        layout, tail = Path(rest[0]), low[1:]
    else:
        layout, tail = Path(), low
    if tail == ("data", "surfaces.ini") or (
            len(tail) == 2 and tail[0] == "ai"
            and (AI_LINE.match(tail[1]) or tail[1] == AI_CONFIG)):
        return layout.joinpath(*tail)
    return None


def _nothing_found(paths: Iterable[tuple[str, ...]]) -> str:
    inner = [parts[-1] for parts in paths
             if parts and parts[-1].lower().endswith((".zip", ".7z", ".rar"))]
    if inner:
        return (f"This zip holds another archive ({inner[0]}), not a car or track. "
                "Unpack that, and upload its car or track folder as a .zip.")
    return ("No car or track was found in this zip. A car's folder has a data.acd or "
            "a ui/ui_car.json, and a track's has a ui/ui_track.json.")
