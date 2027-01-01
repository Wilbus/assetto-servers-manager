"""Assetto Corsa mod packages as the user handles them: upload and delete.

What a package holds is read off its files each time (`games.ac_content`), so there
is nothing to correct and no record to keep. A mod's version and names come from its
own UI files; where players can download it is a server's setting, not the mod's.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from .. import mods
from ..config import Settings
from ..games import ac, ac_content
from ..games.ac_content import Car, Content, Details, Track
from ..instances import InstanceError, InstanceStore
from ..mods import ModError
from .mods import Outcome


@dataclass(frozen=True)
class Entry:
    """One car or track on the Mods page."""

    item: Car | Track
    package: dict                   # the package it is from, as in packages()
    used_by: list[str]
    warnings: list[str]
    details: Details
    picture: str | None             # a URL
    layout_pictures: dict[str, str]     # a track's: layout id -> URL

    @property
    def name(self) -> str:
        return self.item.name


class AcModService:
    def __init__(self, settings: Settings, store: InstanceStore) -> None:
        self.settings = settings
        self.store = store

    @property
    def store_dir(self) -> str:
        """The store as the host sees it, for display."""
        return (f"{self.settings.host_data_dir.rstrip('/')}/"
                f"{self.settings.ac_mods_dir.name}")

    def packages(self) -> list[dict]:
        """One entry per installed package, with what is in it and who uses it."""
        stock = self._stock()
        used = self._used()
        packages = []
        for package in mods.iter_packages(self.settings.ac_mods_dir):
            content = ac_content.scan_package(package.path, package.name)
            listed: dict = {"name": package.name, "size": package.size}
            for kind, items in (("cars", content.cars), ("tracks", content.tracks)):
                listed[kind] = [_entry(kind, item, listed, stock,
                                       used.get((kind, item.id), set()))
                                for item in items]
            listed["used_by"] = sorted({name for entry in listed["cars"] + listed["tracks"]
                                        for name in entry.used_by})
            packages.append(listed)
        return packages

    def picture(self, package: str, kind: str, item_id: str,
                layout: str) -> tuple[bytes, str] | None:
        """A stored picture and its content type. Every part of the name is looked up
        by listing, so none of it reaches a path."""
        try:
            found = mods.get_package(self.settings.ac_mods_dir, package)
        except ModError:
            return None
        content = ac_content.scan_package(found.path, package)
        path = None
        if kind == "cars" and (car := content.car(item_id)):
            path = car.picture
        elif kind == "tracks" and (track := content.track(item_id)) and (
                track.layout(layout)):
            path = track.picture(layout)
        content_type = ac_content.picture_type(path) if path else None
        return (path.read_bytes(), content_type) if content_type else None

    def upload(self, filename: str, staged: Path) -> Outcome:
        """Install an uploaded zip (already spooled to `staged`) as a package."""
        name = mods.package_name(filename)

        def choose(names: list[str]):
            files, folders = ac_content.plan_zip(names)
            self._refuse_repeats(name, folders)
            return files, folders

        if (stored := self.settings.ac_mods_dir / name).is_dir() and (
                Path(filename).suffix.lower() == ".zip"):
            # Mods uploaded before pictures were kept have none. The same zip again
            # adds them, without a moment in which servers miss the mod.
            with mods.unpacked(self.settings.ac_mods_dir, name, staged, choose) as copy:
                added = ac_content.add_pictures(stored, copy)
            if added:
                return Outcome(f"{name!r} was already here. Added its "
                               f"picture{'' if added == 1 else 's'}.")
        package = mods.install_zip(self.settings.ac_mods_dir, filename, staged, choose)
        content = ac_content.scan_package(package.path, package.name)
        found = " and ".join(
            f"{len(items)} {word}{'' if len(items) == 1 else 's'}"
            for items, word in ((content.cars, "car"), (content.tracks, "track"))
            if items)
        return Outcome(
            f"Uploaded {package.name!r}: {found}. Pick what a server should use on "
            "its settings page, and give players a download link there.")

    def delete(self, name: str) -> Outcome:
        mods.delete(self.settings.ac_mods_dir, name)
        return Outcome(f"Deleted {name!r}. A server still set to use it will refuse to "
                       "start until something else is picked.")

    # -- internals -----------------------------------------------------------

    def _refuse_repeats(self, name: str, folders: set[Path]) -> None:
        """A car or track can be in one package only: which copy a server got would
        otherwise depend on the packages' names."""
        for package in mods.iter_packages(self.settings.ac_mods_dir):
            if package.name == name:
                continue    # install_zip says that one already exists
            content = ac_content.scan_package(package.path, package.name)
            for kind, items in (("cars", content.cars), ("tracks", content.tracks)):
                for item in items:
                    if Path("content", kind, item.id) in folders:
                        raise ModError(
                            f"{item.id!r} is already in the package {package.name!r}. "
                            "Delete that one first to replace it.")

    def _stock(self) -> Content:
        return ac_content.scan(
            ac.game_dir_in(self.settings.library_dir) / "content")

    def _used(self) -> dict[tuple[str, str], set[str]]:
        """(cars | tracks, id) -> names of the servers using that one, from a mod."""
        used: dict[tuple[str, str], set[str]] = {}
        available: dict[Path, Content] = {}     # per library: servers can differ
        for instance in self.store.list():
            if instance.game != ac.KEY:
                continue
            try:
                cfg = self.store.load_config(instance)
            except InstanceError:
                continue
            game_dir = self.store.game_dir(instance)
            if game_dir not in available:
                available[game_dir] = ac_content.available(
                    game_dir, self.settings.ac_mods_dir)
            content = available[game_dir]
            picked = [("tracks", content.track(ac.value(cfg, "Event.Track"))),
                      *(("cars", content.car(car_id)) for car_id in ac.slots(cfg))]
            for kind, item in picked:
                if item is not None and item.package:
                    used.setdefault((kind, item.id), set()).add(instance.name)
        return used


def _entry(kind: str, item: Car | Track, package: dict, stock: Content,
           used_by: set[str]) -> Entry:
    def url(path: Path | None, layout: str = "") -> str | None:
        if path is None:
            return None
        # The time in the URL lets a browser keep the picture for good.
        return "/mods/picture?" + urlencode({
            "package": package["name"], "kind": kind, "id": item.id,
            "layout": layout, "v": int(path.stat().st_mtime)})

    warnings = []
    layouts: dict[str, str] = {}
    if isinstance(item, Car):
        original = stock.car(item.id)
        picture = url(item.picture)
        if item.data is None:
            warnings.append(
                f"{item.id} has no data.acd, so players' copies of it cannot be "
                "checked. A server refuses it unless its settings allow that.")
    else:
        original = stock.track(item.id)
        layouts = {one.id: found for one in item.layouts
                   if (found := url(item.picture(one.id), one.id))}
        picture = next(iter(layouts.values()), None)
    if original is not None:
        warnings.insert(0, f"{item.id} comes with the game, so servers use that "
                           "instead of this one.")
    return Entry(item=item, package=package, used_by=sorted(used_by),
                 warnings=warnings, details=ac_content.details(item),
                 picture=picture, layout_pictures=layouts)
