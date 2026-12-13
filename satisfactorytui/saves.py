"""Save games (.sav files under settings.saves_dir).

Two ways to change saves, picked automatically:
- server running: through the API (UploadSaveGame / LoadGame /
  DownloadSaveGame / DeleteSaveFile), so the server knows about it,
- server stopped: directly on disk (copy, chown to the service user).

The file header holds the session name and save version; check_save reads
just enough of it to refuse files that are not Satisfactory saves.
Header layout (VERIFY on real files): int32 header version, int32 save
version, int32 build version, then three Unreal strings (int32 length incl.
terminator, negative = UTF-16): map name, map options, session name.
"""

import os
import re
import shutil
import struct
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from . import api, config, files, service, system, users
from .access import InvokingUser
from .config import Settings

_AUTOSAVE_RE = re.compile(r"_autosave_\d+$")
_BACKUP_RE = re.compile(r"^saves-\d{8}-\d{6}(-\d+)?\.tar\.gz\Z")
HEADER_VERSION_RANGE = (5, 100)
MAX_STRING = 1024


@dataclass
class SaveFile:
    name: str                 # file name without .sav
    session: str
    path: Path
    size: int
    modified: float
    autosave: bool            # *_autosave_N.sav


def _read_int(fh: IO[bytes]) -> int:
    raw = fh.read(4)
    if len(raw) != 4:
        raise ValueError("file too short for a Satisfactory save")
    return struct.unpack("<i", raw)[0]


def _read_string(fh: IO[bytes]) -> str:
    length = _read_int(fh)
    if length == 0:
        return ""
    wide = length < 0
    count = -length if wide else length
    if count > MAX_STRING:
        raise ValueError("not a Satisfactory save (implausible header)")
    raw = fh.read(count * (2 if wide else 1))
    if len(raw) != count * (2 if wide else 1):
        raise ValueError("file too short for a Satisfactory save")
    return raw.decode("utf-16-le" if wide else "utf-8", "replace").rstrip("\0")


def check_save(fh: IO[bytes]) -> str:
    """Validate a .sav header; returns the session name, ValueError otherwise."""
    header = _read_int(fh)
    save_version = _read_int(fh)
    build = _read_int(fh)
    lo, hi = HEADER_VERSION_RANGE
    if not lo <= header <= hi or not 1 <= save_version <= 1000 or build < 0:
        raise ValueError("not a Satisfactory save file")
    _read_string(fh)                     # map name
    _read_string(fh)                     # map options
    session = _read_string(fh)
    if not config.is_valid_session_name(session):
        raise ValueError("save has an unusable session name")
    return session


def _session_of(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            return check_save(fh)
    except (OSError, ValueError):
        return ""


def list_saves(settings: Settings) -> list[SaveFile]:
    """All .sav files, newest first."""
    found: list[SaveFile] = []
    try:
        entries = list(os.scandir(settings.saves_dir))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.endswith(".sav") or not entry.is_file(follow_symlinks=False):
            continue
        st = entry.stat(follow_symlinks=False)
        name = entry.name[:-4]
        found.append(SaveFile(name=name, session=_session_of(Path(entry.path)), path=Path(entry.path),
                              size=st.st_size, modified=st.st_mtime,
                              autosave=bool(_AUTOSAVE_RE.search(name))))
    return sorted(found, key=lambda s: s.modified, reverse=True)


def sessions(settings: Settings) -> dict[str, list[SaveFile]]:
    grouped: dict[str, list[SaveFile]] = {}
    for save in list_saves(settings):                   # already newest first
        grouped.setdefault(save.session or "(unknown)", []).append(save)
    return grouped


# --- backups -----------------------------------------------------------------------

def backup_all(settings: Settings) -> Path:
    """tar.gz of saves_dir into backup_dir, pruned to keep_backups."""
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.backup_dir, 0o700)
    base = time.strftime("saves-%Y%m%d-%H%M%S")
    dest = settings.backup_dir / f"{base}.tar.gz"
    n = 1
    while dest.exists():
        n += 1
        dest = settings.backup_dir / f"{base}-{n}.tar.gz"
    fd, tmp = tempfile.mkstemp(dir=settings.backup_dir, prefix=".backup-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, tarfile.open(fileobj=out, mode="w:gz") as tar:
            if settings.saves_dir.exists():
                tar.add(settings.saves_dir, arcname="saves", recursive=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    for old in list_backups(settings)[settings.keep_backups:]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def list_backups(settings: Settings) -> list[Path]:
    """Newest first."""
    try:
        names = [p for p in settings.backup_dir.iterdir() if p.is_file() and _BACKUP_RE.match(p.name)]
    except OSError:
        return []
    return sorted(names, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


def restore_backup(settings: Settings, archive: Path) -> None:
    """Replace the saves with the archive's content; the server must be stopped.

    Only plain files under saves/ are extracted (no links, no '..'), owned by the
    service user. The current saves are backed up first.
    """
    archive = Path(archive)
    if archive.parent != settings.backup_dir or not _BACKUP_RE.match(archive.name):
        raise ValueError("not one of this tool's backups")
    if service.is_active(settings):
        raise system.CommandError("stop the server before restoring a backup")
    acct = users.get_service_account(settings.service_user)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            parts = Path(m.name).parts
            if not parts or parts[0] != "saves" or ".." in parts or Path(m.name).is_absolute():
                raise ValueError(f"unsafe path in backup: {m.name!r}")
            if not (m.isfile() or m.isdir()):
                raise ValueError(f"unsupported entry in backup: {m.name!r}")
        backup_all(settings)
        staging = Path(tempfile.mkdtemp(dir=settings.backup_dir, prefix=".restore-"))
        try:
            for m in members:
                rel = Path(*Path(m.name).parts[1:])
                if not rel.parts:
                    continue
                target = staging / rel
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                if src is None:
                    continue
                with src, open(target, "wb") as out:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
            for path in [staging, *staging.rglob("*")]:
                os.chown(path, acct.uid, acct.gid)
                os.chmod(path, 0o750 if path.is_dir() else 0o640)
            old = settings.saves_dir.with_name(settings.saves_dir.name + ".old")
            if old.exists():
                _rmtree(old)
            if settings.saves_dir.exists():
                os.replace(settings.saves_dir, old)
            settings.saves_dir.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging, settings.saves_dir)
            staging = None
            if old.exists():
                _rmtree(old)
        finally:
            if staging is not None:
                _rmtree(staging)


def _rmtree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


# --- upload / download / delete ---------------------------------------------------------

def upload(settings: Settings, user: InvokingUser, src: Path, uid: int, gid: int, load: bool) -> Path:
    """Copy a .sav from the user's home to the server.

    Server running: through the API (the file is read as the user first, validated, then sent).
    Server stopped: written to saves_dir owned by the service user. Never overwrites a save
    on disk; returns the destination (or the would-be path when the API did the work).
    """
    if not service.is_active(settings):
        if load:
            raise ValueError("loading a save needs the running server; start it and use Load")
        settings.saves_dir.mkdir(parents=True, exist_ok=True)
        dest, _ = files.copy_into_server(user, src, settings.saves_dir, uid, gid, check_save)
        return dest
    fd = files.open_user_file(user, src)
    with os.fdopen(fd, "rb") as fh:
        check_save(fh)
        name = Path(str(src)).name
        if not name.endswith(".sav") or not config.is_valid_save_name(name[:-4]):
            raise ValueError(f"unsupported file name {name!r}")
        fh.seek(0)
        # hand the verified bytes over via a private temp copy, so the API client never
        # opens a path the user controls
        with tempfile.TemporaryDirectory(prefix="upload-") as tmp:
            copy = Path(tmp) / name
            with open(copy, "wb") as out:
                while chunk := fh.read(1 << 20):
                    out.write(chunk)
            api.client(settings, timeout=300).upload(
                "UploadSaveGame", {"SaveName": name[:-4], "LoadSaveGame": bool(load),
                                   "EnableAdvancedGameSettings": False}, copy)
    return settings.saves_dir / name


def download(settings: Settings, user: InvokingUser, name: str) -> Path:
    """Copy to ~/satisfactory-saves/ owned by the user."""
    if not config.is_valid_save_name(name):
        raise ValueError(f"invalid save name {name!r}")
    src = settings.saves_dir / f"{name}.sav"
    if not src.is_file() or src.is_symlink():
        raise FileNotFoundError(f"no save named {name!r}")
    return files.copy_to_home(user, src, "satisfactory-saves", f"{name}.sav")


def delete(settings: Settings, name: str) -> Path:
    """Backs the whole save folder up first, then deletes (API when running, else the file)."""
    if not config.is_valid_save_name(name):
        raise ValueError(f"invalid save name {name!r}")
    path = settings.saves_dir / f"{name}.sav"
    if not path.is_file():
        raise FileNotFoundError(f"no save named {name!r}")
    backup = backup_all(settings)
    if service.is_active(settings):
        api.delete_save(settings, name)
    else:
        path.unlink()
    return backup
