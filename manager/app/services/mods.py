"""AC EVO mod packages as the user handles them: upload, correct, re-read, delete.

`app.mods` is the content-agnostic store (directories, safe extraction). This layer
is where a package meets the game: `games.acevo` reads what cars it declares, this
writes a definition for a mod that shipped without one, and every instance using it
is re-synced after a change.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import mods
from ..config import Settings
from ..games import acevo
from ..instances import Instance, InstanceError, InstanceStore
from ..mods import ModError, Package
from ..util.fs import chown_tree

CAR_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")


@dataclass(frozen=True)
class Outcome:
    """What to tell the user after an action: a message and how to show it."""

    message: str
    kind: str = "success"  # success | error


class ModService:
    def __init__(self, settings: Settings, store: InstanceStore) -> None:
        self.settings = settings
        self.store = store

    @property
    def store_dir(self) -> str:
        """The store as the host sees it, for display."""
        return f"{self.settings.host_data_dir.rstrip('/')}/mods"

    # -- reading -------------------------------------------------------------

    def packages(self) -> list[dict]:
        """One entry per installed package, with its cars and who uses it.

        Usage is derived rather than stored: a package is in play for an instance
        when that instance has selected one of its cars.
        """
        selections: list[tuple[str, set[str]]] = []  # names can repeat
        for instance in self._instances():
            try:
                cfg = self.store.load_config(instance)
            except InstanceError:
                continue
            selections.append((instance.name, acevo.selected_cars(cfg)))

        packages = []
        for package in mods.iter_packages(self.settings.mods_dir):
            cars = acevo.mod_cars(package.path)
            names = {car["name"] for car in cars}
            # Read back what install time recorded rather than rescanning: a
            # packfile is hundreds of megabytes and this page is not worth that.
            record = package.provenance
            packages.append({
                "name": package.name,
                "cars": cars,
                "files": len(package.files),
                "size": package.size,
                "used_by": sorted(n for n, sel in selections if names & sel),
                "generated": record.get("generated", False),
                "warnings": record.get("warnings", []),
                "brand": record.get("brand"),
                "year": record.get("year"),
                # Read off the definition itself, so a hand-edited or SDK-supplied
                # file shows what it actually says rather than what we recorded.
                "categories": (cars[0].get("sub_categories") if cars else None) or [],
            })
        return packages

    # -- actions -------------------------------------------------------------

    def upload(self, filename: str, staged: Path) -> Outcome:
        """Install an uploaded file (already spooled to `staged`) as a package."""
        package = mods.install(self.settings.mods_dir, filename, staged)
        record = self._prepare(package, mods.package_name(filename))
        self._finish(package, record)

        cars = acevo.mod_cars(package.path)
        if not cars:
            return Outcome(
                f"Uploaded {package.name!r}, but it declares no cars and none could "
                "be read from its content, so no server can use it.", "error")
        if record.get("generated"):
            listed = ", ".join(car["name"] for car in cars)
            return Outcome(
                f"Uploaded {package.name!r} and generated a definition for it: "
                f"{cars[0]['display_name']} ({listed}). Select it on an instance "
                "and restart that server.")
        return Outcome(
            f"Uploaded {package.name!r} ({len(cars)} car(s)). Select its cars on "
            "an instance, then restart that server.")

    def rescan(self, name: str) -> Outcome:
        """Re-read a generated definition from its packfile.

        Worth having because the decoder learns: a definition written by an
        earlier version records less -- and may name the car wrongly, which is the
        difference between a joinable server and "Wrong car selected". Only
        generated definitions are touched; one supplied with the mod is
        authoritative.
        """
        package = mods.get_package(self.settings.mods_dir, name)
        # `generated` is false in two situations: the mod shipped its own `.json`,
        # which must not be clobbered, or generation was attempted and failed. Only
        # the first is a reason to refuse -- a package with no `.json` at all is
        # exactly the one worth retrying, and refusing it means re-uploading
        # hundreds of megabytes to pick up a decoder fix.
        if not package.provenance.get("generated") and package.car_json is not None:
            raise ModError(f"{name!r} has a car definition supplied with the mod, "
                           "so there is nothing to regenerate.")

        # Confirm there is something to replace it with before removing what works.
        if not acevo.describe_packfile(package.path).get("cars"):
            raise ModError(f"No car could be read from {name!r}'s packfile, so its "
                           "existing definition was left alone.")

        if (existing := package.car_json) is not None:
            existing.unlink()
        # Ids are re-derived, not carried over: a rescan exists to pick up what the
        # decoder has since learned, and the ids are the main thing it learned.
        self._finish(package, self._prepare(package, name))
        self.resync_all()

        cars = acevo.mod_cars(package.path)
        found = cars[0]["display_name"] if cars else "no car found"
        return Outcome(f"Re-read {name!r} from its packfile: {found}.")

    def edit(self, name: str, car_id: str, display_name: str = "") -> Outcome:
        """Correct a generated car definition's ids and display name.

        Only generated definitions are editable: a .json the mod author shipped is
        authoritative and is left alone.
        """
        package = mods.get_package(self.settings.mods_dir, name)
        record = package.provenance
        if not record.get("generated"):
            raise ModError(
                f"{name!r} has a car definition supplied with the mod, so it is not "
                "edited here. Delete the package and re-upload it to change it.")

        # Several ids may be given, comma separated: one mod can ship several
        # mechanical presets and each is a separately selectable car.
        ids = [part.strip() for part in car_id.split(",") if part.strip()]
        if not ids or any(not CAR_ID.fullmatch(one) for one in ids):
            raise ModError(
                "A car id must be 1-80 characters of letters, digits, underscore, "
                "dot or dash. Separate several with commas.")

        found = (record.get("found_cars") or [{}])[0]
        if display_name.strip():
            found = {**found, "display_name": display_name.strip()}

        if (old := package.car_json) is not None:
            old.unlink()
        self._write_definition(package, ids, found)
        self._finish(package, {**record, "car_ids": ids,
                               "display_name": found.get("display_name")})
        # The materialised copies key off which cars an instance selects, so a
        # renamed car has to be re-derived everywhere. An instance still selecting
        # the old id now fails validation, which is the report the user needs.
        self.resync_all()
        return Outcome(
            f"{name!r} now declares {', '.join(ids)}. Any server that had selected "
            "the previous id must select this one and be restarted.")

    def delete(self, name: str) -> Outcome:
        mods.delete(self.settings.mods_dir, name)
        return Outcome(
            f"Deleted {name!r}. Any server still selecting its cars will refuse to "
            "start until those cars are deselected.")

    def resync_all(self) -> None:
        """Re-materialise every instance's mod folder from the current store."""
        for instance in self._instances():
            try:
                self.store.sync_files(instance, self.store.load_config(instance))
            except InstanceError:
                continue  # its edit page reports why on the next visit

    # -- internals -----------------------------------------------------------

    def _instances(self) -> list[Instance]:
        """The servers this store is for."""
        return [one for one in self.store.list() if one.game == acevo.KEY]

    def _finish(self, package: Package, record: dict) -> None:
        package.write_provenance(record)
        chown_tree(package.path, self.settings.server_uid)

    def _write_definition(self, package: Package, ids: list[str], car: dict) -> None:
        (package.path / f"{package.name}.json").write_text(
            json.dumps(acevo.mod_json_for(ids, car), indent=2,
                       ensure_ascii=False))

    def _prepare(self, package: Package, fallback_id: str,
                 car_ids: list[str] | None = None) -> dict:
        """Inspect a freshly installed package and, if it needs one, give it a
        car definition. Returns the provenance record to store with it.

        A mod's `.json` is produced by the SDK and plenty of mods circulate
        without it, even though the server -- which reads only the `.kspkg` --
        would load them perfectly well. Rather than leave such a package inert,
        read the car straight out of the packfile and write the definition.

        The ids come from the packfile's `.mechanicalcarpreset` assets. That is
        what a server allows and what a client sends as `choosen_car_mech`: every
        id in the game's own cars.json ends `_mech_<n>`. The content folder name
        is *not* a car id, and offering one gets the joining player "Wrong car
        selected".
        """
        record: dict = {
            "generated": False,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "warnings": [],
        }

        described = acevo.describe_packfile(package.path)
        if not described:
            record["car_ids"] = car_ids or [fallback_id]
            return record  # a .json-only package: nothing to read, nothing to check

        found = described.get("cars") or []
        ids = described.get("car_ids") or {}
        presets = described.get("mech_presets") or []
        record["packfile"] = described.get("packfile")
        record["found_cars"] = found
        record["candidate_ids"] = sorted(ids, key=lambda k: -ids[k])[:8]
        record["mech_presets"] = presets

        chosen = car_ids or presets or [fallback_id]
        record["car_ids"] = chosen

        if package.car_json is None:
            if not found:
                record["warnings"].append(
                    "No car definition was found in the packfile, so none could be "
                    "generated. Upload the mod's SDK-generated .json alongside it.")
                return record
            self._write_definition(package, chosen, found[0])
            record["generated"] = True
            record["display_name"] = found[0].get("display_name")
            record["brand"] = found[0].get("brand")
            record["year"] = found[0].get("year")
            if not car_ids and not presets:
                record["warnings"].append(
                    "No mechanical preset was found in the packfile, so the car id "
                    f"fell back to the file name ({fallback_id!r}). A real id ends "
                    "'_mech_<n>' — expect \"Wrong car selected\" on joining until "
                    "it is corrected below.")
            if len(found) > 1:
                record["warnings"].append(
                    f"The packfile describes {len(found)} cars; the metadata of the "
                    "first was applied to every preset. Upload the mod's "
                    "SDK-generated .json if they should differ.")
        else:
            # Someone shipped a .json. Trust it, but check it belongs to this content.
            declared = {car["name"] for car in acevo.mod_cars(package.path)}
            if presets and declared and not (declared & set(presets)):
                record["warnings"].append(
                    f"The .json declares {', '.join(sorted(declared))}, but the "
                    f"packfile's mechanical presets are {', '.join(presets)}. A "
                    "server can only allow a preset id, so this mod is unlikely to "
                    "be joinable as it stands.")
            elif ids and declared and not (declared & set(ids)) and not presets:
                record["warnings"].append(
                    f"The .json declares {', '.join(sorted(declared))}, which the "
                    "packfile's own asset paths never mention — the .json and the "
                    ".kspkg may be from different mods.")
        return record
