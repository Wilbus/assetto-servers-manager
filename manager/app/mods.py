"""The central mod store: one directory per mod package under `data/mods`.

This module deliberately knows nothing about cars. A package is a named directory
of files; what those files *declare* is the adapter's business (`adapter.mod_cars`).
That split is what keeps the store reusable if a second game ever needs one.

The store is not what any server reads. Each instance materialises its own flat
subset of it -- see `InstanceStore.sync_mods`. Two reasons the runtime layout is
flat while the store is foldered:

* ServerLauncher.dll scans the mods folder with a non-recursive `*.json` glob, so
  the files the server sees have to sit at the top level;
* grouping by filename stem instead of by directory would collide as soon as two
  unrelated mods shipped a `car.json`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

# Our own bookkeeping inside a package: what was generated, from what, and any
# warnings raised at install time. Dot-prefixed so it never reaches the game.
PROVENANCE = ".generated.json"

# A zip bomb is a plausible accident with car models, not just an attack: cap both
# the total inflated size and the member count rather than trusting the header.
MAX_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
MAX_MEMBERS = 10_000

UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class ModError(Exception):
    """A problem the user can fix, safe to render in the UI."""


@dataclass(frozen=True)
class Package:
    """One installed mod, as it sits in the store."""

    name: str
    path: Path

    @property
    def files(self) -> list[Path]:
        """Every regular file the *game* should see, at any depth.

        Depth is tolerated because archives routinely wrap their real content in a
        redundant top-level folder -- the "copy the inner folder" trap every AC EVO
        mod guide warns about. Materialising flat makes that difference disappear.

        Dot-prefixed files are ours, not the mod's (see PROVENANCE). They must not
        appear here: sync_mods links everything this returns straight into the
        folder the server reads.
        """
        return sorted(p for p in self.path.rglob("*")
                      if p.is_file() and not p.name.startswith("."))

    @property
    def provenance(self) -> dict:
        """What we recorded when this package was installed, or {} for a package
        that predates the sidecar or was not generated."""
        path = self.path / PROVENANCE
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def write_provenance(self, data: dict) -> None:
        (self.path / PROVENANCE).write_text(json.dumps(data, indent=2))

    @property
    def car_json(self) -> Path | None:
        """The car definition, if this package has one."""
        for candidate in self.files:
            if candidate.suffix.lower() == ".json":
                return candidate
        return None

    @property
    def size(self) -> int:
        return sum(p.stat().st_size for p in self.files)


def package_name(raw: str) -> str:
    """A store-safe directory name derived from an uploaded filename."""
    stem = Path(raw.replace("\\", "/")).name
    for suffix in (".zip", ".json", ".kspkg"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    cleaned = UNSAFE.sub("-", stem).strip("-._")
    if not cleaned:
        raise ModError(f"Cannot derive a package name from {raw!r}")
    return cleaned[:64]


def iter_packages(mods_dir: Path) -> list[Package]:
    if not mods_dir.is_dir():
        return []
    return [Package(entry.name, entry)
            for entry in sorted(mods_dir.iterdir())
            if entry.is_dir() and not entry.name.startswith(".")]


def get_package(mods_dir: Path, name: str) -> Package:
    """Look a package up *by listing*, so user input never reaches a path join."""
    for package in iter_packages(mods_dir):
        if package.name == name:
            return package
    raise ModError(f"No such mod package: {name!r}")


def install(mods_dir: Path, filename: str, source: Path) -> Package:
    """Add `source` to the store as a new package. Never merges into an existing one.

    Merging would make an upload's effect depend on what was already there, and the
    fix for a bad upload ("delete and re-upload") would stop working.
    """
    name = package_name(filename)
    target = mods_dir / name
    if target.exists():
        # Do not suggest renaming: a mod's .json and .kspkg share a stem, and
        # splitting them into two packages would leave the content in a package
        # that declares no cars and is therefore never delivered to any server.
        raise ModError(
            f"A mod package called {name!r} already exists. If this is the other "
            "half of that mod, upload both files together in one zip instead — a "
            "car's .json and .kspkg have to end up in the same package. Otherwise "
            "delete the existing one first.")

    suffix = Path(filename).suffix.lower()
    if suffix not in (".zip", ".json", ".kspkg"):
        raise ModError(
            f"Unsupported file type {suffix or '(none)'} — upload a .zip, .json "
            "or .kspkg.")

    mods_dir.mkdir(parents=True, exist_ok=True)
    target.mkdir()
    try:
        if suffix == ".zip":
            extract_zip(source, target)
        else:
            # Strip any directory part the client sent: only the basename is ours
            # to keep, and a Windows browser may send a backslash-separated path.
            landing = target / Path(filename.replace("\\", "/")).name
            # Move rather than copy where the filesystem allows it. A car packfile
            # runs to hundreds of megabytes and the upload has already been written
            # once to spool it; a second full copy is worth avoiding.
            try:
                os.replace(source, landing)
            except OSError:
                shutil.copyfile(source, landing)
        if not any(target.rglob("*")):
            raise ModError("The upload contained no files.")
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return Package(name, target)


def extract_zip(archive: Path, target: Path) -> None:
    """Extract with the checks zipfile does not do for us.

    `extractall` alone is not enough: it sanitises absolute paths and `..` but
    happily writes symlinks, and it has no size ceiling.
    """
    try:
        with zipfile.ZipFile(archive) as zf:
            members = zf.infolist()
            if len(members) > MAX_MEMBERS:
                raise ModError(f"Archive has more than {MAX_MEMBERS} entries.")

            total = 0
            for member in members:
                name = member.filename
                if member.is_dir():
                    continue
                mode = (member.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ModError(f"Archive contains a symlink ({name!r}).")
                if mode and mode != 0o100000:
                    raise ModError(f"Archive contains a special file ({name!r}).")

                parts = Path(name.replace("\\", "/")).parts
                if Path(name).is_absolute() or ".." in parts or any(
                        p.startswith("/") for p in parts):
                    raise ModError(f"Archive contains an unsafe path ({name!r}).")

                total += member.file_size
                if total > MAX_TOTAL_BYTES:
                    raise ModError("Archive expands to more than "
                                   f"{MAX_TOTAL_BYTES // (1024 ** 3)} GB.")

            written = 0
            for member in members:
                if member.is_dir():
                    continue
                out = target / Path(member.filename.replace("\\", "/"))
                # Re-check after resolving: belt and braces against odd encodings.
                if not str(out.resolve()).startswith(str(target.resolve()) + os.sep):
                    raise ModError(
                        f"Archive entry escapes the package ({member.filename!r}).")
                out.parent.mkdir(parents=True, exist_ok=True)
                # Count what is actually written, not what the header claims: the
                # size field above is attacker-controlled and the ceiling has to
                # hold whether or not it was honest.
                with zf.open(member) as src, open(out, "wb") as dst:
                    while chunk := src.read(1024 * 1024):
                        written += len(chunk)
                        if written > MAX_TOTAL_BYTES:
                            raise ModError("Archive expands to more than "
                                           f"{MAX_TOTAL_BYTES // (1024 ** 3)} GB.")
                        dst.write(chunk)
    except zipfile.BadZipFile as exc:
        raise ModError(f"Not a readable zip archive: {exc}") from exc


def delete(mods_dir: Path, name: str) -> None:
    shutil.rmtree(get_package(mods_dir, name).path)


def chown_tree(path: Path, uid: int) -> None:
    """Hand a tree to the uid the game runs as inside its container.

    Best effort, like InstanceStore.grant_server_access: a rootless or
    userns-remapped daemon may not allow it, and the mount is read-only anyway.
    """
    try:
        for current, dirs, files in os.walk(path):
            for entry in (current, *(os.path.join(current, n) for n in dirs + files)):
                os.chown(entry, uid, uid)
    except (PermissionError, OSError):
        pass
