"""Assetto Corsa mod packages as the user handles them: upload and delete.

What a package holds is read off its files each time (`games.ac_content`), so there
is nothing to correct and no record to keep. A mod's version and names come from its
own UI files; where players can download it is a server's setting, not the mod's.
"""

from __future__ import annotations

from pathlib import Path

from .. import mods
from ..config import Settings
from ..games import ac, ac_content
from ..games.ac_content import Content
from ..instances import InstanceError, InstanceStore
from ..mods import ModError
from .mods import Outcome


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
            packages.append({
                "name": package.name,
                "cars": content.cars,
                "tracks": content.tracks,
                "size": package.size,
                "used_by": sorted(used.get(package.name, set())),
                "warnings": _warnings(content, stock),
            })
        return packages

    def upload(self, filename: str, staged: Path) -> Outcome:
        """Install an uploaded zip (already spooled to `staged`) as a package."""
        name = mods.package_name(filename)

        def choose(names: list[str]):
            files, folders = ac_content.plan_zip(names)
            self._refuse_repeats(name, folders)
            return files, folders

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

    def _used(self) -> dict[str, set[str]]:
        """Package name -> names of the servers using something in it."""
        used: dict[str, set[str]] = {}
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
            picked = [content.track(ac.value(cfg, "Event.Track")),
                      *(content.car(car_id) for car_id in ac.slots(cfg))]
            for item in picked:
                if item is not None and item.package:
                    used.setdefault(item.package, set()).add(instance.name)
        return used


def _warnings(content: Content, stock: Content) -> dict[str, list[str]]:
    """What is wrong with a package's cars and with its tracks: the page lists the two
    apart."""
    def replaced(item) -> str:
        return (f"{item.id} comes with the game, so servers use that instead of "
                "this one.")

    return {
        "cars": [
            *(replaced(car) for car in content.cars if stock.car(car.id) is not None),
            *(f"{car.id} has no data.acd, so players' copies of it cannot be checked. "
              "A server refuses it unless its settings allow that."
              for car in content.cars if car.data is None)],
        "tracks": [replaced(track) for track in content.tracks
                   if stock.track(track.id) is not None],
    }
