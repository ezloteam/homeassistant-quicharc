"""QuicHarc updates itself: find, download, check and swap in a release.

The Ezlo apps install QuicHarc with Home Assistant's Downloader, which does
nothing after the first install. This finds the latest GitHub release (never
a pre-release or a draft), downloads that tag's source over HTTPS, checks it,
and swaps it in for custom_components/quicharc:

- Everything is written to custom_components/quicharc.staging first. The
  live folder is untouched until the new one is complete, checked and
  synced to disk, so a failed or interrupted download changes nothing.
- The swap is one atomic step on Linux (renameat2 RENAME_EXCHANGE): at no
  moment is there no quicharc folder. Where the kernel or filesystem can't
  exchange, it falls back to two renames, rolled back on failure.
- The version it replaces stays as quicharc.previous, for a rollback.
- The new code runs after a restart.

Names with a dot aren't Python packages, so Home Assistant never loads the
staging or previous folder as an integration.

The file functions are blocking; call them in the executor.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import errno
import io
import json
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import tarfile
from typing import Final
import zlib

from awesomeversion import AwesomeVersion

_LOGGER = logging.getLogger(__name__)

REPOSITORY: Final = "ezloteam/homeassistant-quicharc"
LATEST_URL: Final = f"https://github.com/{REPOSITORY}/releases/latest"
RELEASE_URL: Final = f"https://github.com/{REPOSITORY}/releases/tag/v{{version}}"
TARBALL_URL: Final = (
    f"https://codeload.github.com/{REPOSITORY}/tar.gz/refs/tags/v{{version}}"
)
MAX_DOWNLOAD: Final = 32 * 1024 * 1024
MAX_UNPACKED: Final = 64 * 1024 * 1024
COMPONENT: Final = "custom_components/quicharc/"
STAGING: Final = "quicharc.staging"
PREVIOUS: Final = "quicharc.previous"
_TAG = re.compile(r"/releases/tag/v(\d+\.\d+\.\d+)$")


class UpdateError(Exception):
    """An update can't be installed; nothing was changed."""


@dataclass(frozen=True)
class Release:
    """What a release's archive says about itself."""

    version: str
    min_homeassistant: str | None


def version_from_location(location: str | None) -> str | None:
    """The version in the redirect of /releases/latest, or None."""
    match = _TAG.search(location or "")
    return match.group(1) if match else None


def is_newer(candidate: str, installed: str) -> bool:
    """Whether candidate is a later version than installed."""
    return AwesomeVersion(candidate) > AwesomeVersion(installed)


# Who else may install QuicHarc, by the storage file that records it: Home
# Assistant's own Marketplace (2026.11 and later, which adopts HACS's file)
# and HACS. Both keep {"data": {id: {"full_name", "installed", ...}}}.
_MANAGERS: Final = (
    ("marketplace", "marketplace.repositories"),
    ("hacs", "hacs.repositories"),
)


def managed_elsewhere(config_dir: Path, component_dir: Path) -> str | None:
    """Who else updates this QuicHarc: "marketplace", "hacs", "git" or None."""
    # A git checkout of QuicHarc itself (a developer's), not a config folder
    # that its owner keeps in git.
    if (component_dir / ".git").exists():
        return "git"
    for manager, storage in _MANAGERS:
        if _installed_by(config_dir / ".storage" / storage):
            return manager
    return None


def _installed_by(storage: Path) -> bool:
    try:
        data = json.loads(storage.read_text("utf-8"))
    except OSError, ValueError:
        return False
    repositories = data.get("data") if isinstance(data, dict) else None
    if not isinstance(repositories, dict):
        return False
    return any(
        isinstance(repository, dict)
        and str(repository.get("full_name", "")).lower() == REPOSITORY
        and repository.get("installed")
        for repository in repositories.values()
    )


def stage(archive: bytes, version: str, custom_components: Path) -> Release:
    """Unpack a release archive into the staging folder and check it.

    Raises UpdateError, with the staging folder removed, if anything is
    wrong; the live folder is never touched here.
    """
    staging = custom_components / STAGING
    _remove(staging)
    try:
        release = _unpack(archive, staging)
        _check(staging, release, version)
        _sync_tree(staging)
    except BaseException:
        _remove(staging)
        raise
    return release


def swap_in(custom_components: Path) -> None:
    """Swap the checked staging folder in; the old one becomes quicharc.previous."""
    live = custom_components / "quicharc"
    staging = custom_components / STAGING
    previous = custom_components / PREVIOUS
    if not (staging / "manifest.json").is_file():
        raise UpdateError("nothing staged")
    _exchange_or_replace(staging, live)
    # The staging name now holds the version that was live.
    _remove(previous)
    os.rename(staging, previous)
    _sync_dir(custom_components)


def roll_back(custom_components: Path) -> str:
    """Put quicharc.previous back; the version it replaces becomes the previous.

    Returns the version now in place.
    """
    live = custom_components / "quicharc"
    previous = custom_components / PREVIOUS
    manifest = previous / "manifest.json"
    if not manifest.is_file():
        raise UpdateError("there's no previous version to go back to")
    version = json.loads(manifest.read_text("utf-8"))["version"]
    _exchange_or_replace(previous, live)
    _sync_dir(custom_components)
    return str(version)


def installed_on_disk(custom_components: Path) -> str | None:
    """The version of the quicharc folder on disk (it runs after a restart)."""
    try:
        return str(
            json.loads(
                (custom_components / "quicharc" / "manifest.json").read_text("utf-8")
            )["version"]
        )
    except OSError, ValueError, KeyError:
        return None


def clean_staging(custom_components: Path) -> None:
    """Remove a staging folder an interrupted update left behind."""
    _remove(custom_components / STAGING)


def _unpack(archive: bytes, staging: Path) -> Release:
    # A cut-off or corrupt download can fail anywhere while it's read, not
    # only when it's opened.
    try:
        return _unpack_archive(archive, staging)
    except (tarfile.TarError, EOFError, zlib.error) as err:
        raise UpdateError(
            f"the download isn't a complete release archive: {err}"
        ) from err


def _unpack_archive(archive: bytes, staging: Path) -> Release:
    min_homeassistant: str | None = None
    unpacked = 0
    found = False
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            # GitHub puts everything under one top folder, <repo>-<version>/.
            _, _, path = member.name.partition("/")
            if path == "hacs.json" and member.isfile():
                min_homeassistant = _read_min_homeassistant(tar, member)
                continue
            if not path.startswith(COMPONENT) or path == COMPONENT:
                continue
            relative = path[len(COMPONENT) :].rstrip("/")
            parts = Path(relative).parts
            if (
                not relative
                or Path(relative).is_absolute()
                or ".." in parts
                or "__pycache__" in parts
            ):
                raise UpdateError(f"unexpected path in the archive: {member.name}")
            target = staging / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise UpdateError(f"links aren't allowed in the archive: {member.name}")
            unpacked += member.size
            if unpacked > MAX_UNPACKED:
                raise UpdateError("the release is too large")
            source = tar.extractfile(member)
            if source is None:
                raise UpdateError(f"can't read {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, open(target, "wb") as out:
                shutil.copyfileobj(source, out)
            found = True
    if not found:
        raise UpdateError("the archive has no custom_components/quicharc")
    manifest = staging / "manifest.json"
    try:
        version = str(json.loads(manifest.read_text("utf-8"))["version"])
    except (OSError, ValueError, KeyError) as err:
        raise UpdateError("the release has no readable manifest.json") from err
    return Release(version=version, min_homeassistant=min_homeassistant)


def _read_min_homeassistant(
    tar: tarfile.TarFile, member: tarfile.TarInfo
) -> str | None:
    source = tar.extractfile(member)
    if source is None:
        return None
    try:
        value = json.loads(source.read(64 * 1024)).get("homeassistant")
    except ValueError, AttributeError:
        return None
    return str(value) if value else None


def _check(staging: Path, release: Release, version: str) -> None:
    manifest = json.loads((staging / "manifest.json").read_text("utf-8"))
    if manifest.get("domain") != "quicharc":
        raise UpdateError("the release isn't QuicHarc")
    if release.version != version:
        raise UpdateError(
            f"the release says version {release.version}, its tag {version}"
        )
    if not (staging / "__init__.py").is_file():
        raise UpdateError("the release has no __init__.py")
    for source in staging.rglob("*.py"):
        try:
            compile(source.read_bytes(), str(source), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as err:
            raise UpdateError(f"{source.name} doesn't compile: {err}") from err


def _exchange_or_replace(new: Path, live: Path) -> None:
    """Make new the live folder; afterwards new's name holds the old live one."""
    if _exchange(new, live):
        return
    # No atomic exchange here: two renames, the first undone if the second fails.
    parked = live.with_name("quicharc.swapping")
    _remove(parked)
    os.rename(live, parked)
    try:
        os.rename(new, live)
    except BaseException:
        os.rename(parked, live)
        raise
    os.rename(parked, new)


_RENAME_EXCHANGE: Final = 2
_AT_FDCWD: Final = -100
# renameat2's syscall number, where libc may not wrap it (musl).
_SYS_RENAMEAT2: Final = {
    "x86_64": 316,
    "amd64": 316,
    "aarch64": 276,
    "arm64": 276,
    "armv7l": 382,
    "armv6l": 382,
    "i386": 353,
    "i686": 353,
}


def _exchange(a: Path, b: Path) -> bool:
    """Atomically swap two paths (Linux renameat2); False if not possible here."""
    if platform.system() != "Linux":
        return False
    number = _SYS_RENAMEAT2.get(platform.machine().lower())
    if number is None:
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(
        ctypes.c_long(number),
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(a)),
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(b)),
        ctypes.c_uint(_RENAME_EXCHANGE),
    )
    if result == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM):
        _LOGGER.debug(
            "No atomic exchange here (%s); using two renames", os.strerror(err)
        )
        return False
    raise OSError(err, os.strerror(err), str(a))


def _sync_tree(root: Path) -> None:
    for directory, _, files in os.walk(root):
        for name in files:
            fd = os.open(os.path.join(directory, name), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        _sync_dir(Path(directory))


def _sync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
