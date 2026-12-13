"""Images (rootful Podman), adapted from factorioTUI/AvorionTUI podman.py.

  localhost/satisfactorytui/steamcmd                      build-id lookups
  localhost/satisfactorytui/satisfactory:<branch>-<id>    the server, game baked in
  localhost/satisfactorytui/ficsit-cli                    mod tool (see mods.py)
"""

import json
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import config, system
from .steam import BuildInfo

LABEL_MANAGED = "org.satisfactorytui.managed"
LABEL_BRANCH = "org.satisfactorytui.branch"
LABEL_BUILD = "org.satisfactorytui.build"
MIN_FREE_GB = 14.0                      # image ~8 GB, plus build layers
_TAG_RE = re.compile(r"^(public|experimental)-(\d{1,12})\Z")
_BUILD_RE = re.compile(r"^\d{1,12}\Z")


@dataclass
class ImageInfo:
    ref: str
    branch: str
    build_id: str
    created: str
    size: int


def version_tuple(text: str) -> tuple[int, ...]:
    """'5.3.1' / 'podman version 4.9.3-dev' -> (5, 3, 1); () if unparsable."""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def podman_available() -> bool:
    return system.command_exists("podman") and system.call(["podman", "info"], timeout=60) == 0


def podman_version() -> str:
    return system.run(["podman", "version", "--format", "{{.Client.Version}}"], timeout=30).stdout.strip()


def build_context() -> Path:
    """config.CONTAINER_BUILD_DIR, or ./container in a development checkout."""
    if config.CONTAINER_BUILD_DIR.is_dir():
        return config.CONTAINER_BUILD_DIR
    return Path(__file__).resolve().parent.parent / "container"


def image_ref(image_name: str, branch: str, build_id: str) -> str:
    if branch not in config.BRANCHES:
        raise ValueError(f"unknown branch {branch!r}")
    if not _BUILD_RE.match(build_id):
        raise ValueError(f"invalid build id {build_id!r}")
    return f"{image_name}:{branch}-{build_id}"


def image_exists(ref: str) -> bool:
    return system.call(["podman", "image", "exists", ref], timeout=30) == 0


def _build_helper(target: str, ref: str) -> Iterator[str]:
    yield f"Building helper image {ref}"
    yield from system.stream(["podman", "build", "--pull=newer", "--target", target,
                              "--tag", ref, "--file", str(build_context() / "Containerfile"),
                              str(build_context())])


def ensure_helper_images(include_ficsit: bool = False) -> Iterator[str]:
    """Build the steamcmd helper image if missing; the ficsit-cli one only when asked
    (mods, phase 5: its Containerfile stage is still a placeholder)."""
    wanted = [("steamcmd", config.STEAMCMD_IMAGE)]
    if include_ficsit:
        wanted.append(("ficsit", config.FICSIT_IMAGE))
    for target, ref in wanted:
        if image_exists(ref):
            yield f"Helper image {ref} present"
        else:
            yield from _build_helper(target, ref)


def _free_gb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / 1024 ** 3


def build_image(image_name: str, build: BuildInfo, force: bool = False) -> Iterator[str]:
    """--target server --build-arg BRANCH --build-arg BUILD_ID; the image is
    about 8 GB, so check free disk first. Failure hints: network bridge,
    steamcmd, smoke test."""
    ref = image_ref(image_name, build.branch, build.build_id)
    if image_exists(ref) and not force:
        yield f"Image {ref} already exists, skipping build"
        return
    free = _free_gb(Path("/var/lib/containers"))
    if free < MIN_FREE_GB:
        raise system.CommandError(f"only {free:.1f} GB free under /var/lib/containers; "
                                  f"the image build needs about {MIN_FREE_GB:.0f} GB")
    yield f"Build files: {build_context() / 'Containerfile'}"
    yield f"Building {ref} (downloads the server from Steam, about 8 GB)"
    cmd = ["podman", "build", "--pull=newer", "--target", "server",
           "--build-arg", f"BRANCH={build.branch}", "--build-arg", f"BUILD_ID={build.build_id}",
           "--tag", ref, "--file", str(build_context() / "Containerfile"), str(build_context())]
    try:
        yield from system.stream(cmd)
    except system.CommandError as exc:
        raise system.CommandError(
            f"{exc}\nHints: 'create bridge: Operation not supported' = the kernel was upgraded without a reboot; "
            "'expected build' = Steam published a newer build while downloading, try again; "
            "a failed smoke test = the download is incomplete, rebuild with force.") from exc
    yield f"Built {ref}"


def _label(data: dict, key: str) -> str:
    labels = data.get("Labels") or (data.get("Config") or {}).get("Labels") or {}
    return labels.get(key, "")


def list_images(image_name: str) -> list[ImageInfo]:
    """Local server images, newest first (by creation time)."""
    res = system.run(["podman", "images", "--filter", f"label={LABEL_MANAGED}=true", "--format", "json"],
                     check=False, timeout=60)
    if res.returncode != 0:
        return []
    try:
        rows = json.loads(res.stdout or "[]") or []
    except ValueError:
        return []
    found: dict[str, ImageInfo] = {}
    for row in rows:
        for name in row.get("Names") or []:
            if not name.startswith(image_name + ":"):
                continue
            m = _TAG_RE.match(name.split(":", 1)[1])
            if not m:
                continue
            created = row.get("Created", row.get("CreatedAt", ""))
            found[name] = ImageInfo(ref=name, branch=m.group(1), build_id=m.group(2),
                                    created=str(created), size=int(row.get("Size", 0) or 0))
    return sorted(found.values(), key=lambda i: (i.created, int(i.build_id)), reverse=True)


def prune_old_images(image_name: str, keep: int, in_use: str) -> list[str]:
    """Remove all but the newest `keep` images (the one in use counts and is never removed)."""
    others = [i for i in list_images(image_name) if i.ref != in_use]
    removed: list[str] = []
    for info in others[max(keep - 1, 0):]:
        if system.call(["podman", "rmi", info.ref], timeout=120) == 0:
            removed.append(info.ref)
    system.call(["podman", "image", "prune", "-f"], timeout=60)         # dangling build layers
    return removed


def remove_all_images(image_name: str) -> None:
    for info in list_images(image_name):
        system.call(["podman", "rmi", "-f", info.ref], timeout=120)
