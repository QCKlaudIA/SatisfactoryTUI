"""Which Steam build is current (same approach as AvorionTUI/steam.py).

SteamCMD runs inside the steamcmd helper image, never on the host:
    podman run --rm localhost/satisfactorytui/steamcmd \
        +login anonymous +app_info_update 1 +app_info_print 1690800 +quit
and the VDF output gives depots/branches/<branch>/buildid.
"""

import re
from dataclasses import dataclass

from . import config
from .system import CommandError, run


class SteamError(RuntimeError):
    pass


@dataclass
class BuildInfo:
    branch: str
    build_id: str
    time_updated: int


_TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|([{}])')


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), text)


def parse_vdf(text: str) -> dict:
    """Minimal Valve KeyValues parser: quoted keys/values, nested braces.

    Text before the first quoted token (SteamCMD banner) is skipped; parsing
    stops after the first complete top-level pair. Raises ValueError on
    malformed input.
    """
    tokens = [(m.group(2) or "", _unescape(m.group(1)) if m.group(2) is None else "") for m in _TOKEN_RE.finditer(text)]
    # token = (brace, string); brace is "{" / "}" or "" for a string
    pos = 0

    def parse_block() -> dict:
        nonlocal pos
        result: dict = {}
        while pos < len(tokens):
            brace, key = tokens[pos]
            if brace == "}":
                pos += 1
                return result
            if brace == "{":
                raise ValueError("unexpected '{'")
            pos += 1
            if pos >= len(tokens):
                raise ValueError(f"missing value for key {key!r}")
            brace, value = tokens[pos]
            if brace == "{":
                pos += 1
                result[key] = parse_block()
            elif brace == "}":
                raise ValueError(f"missing value for key {key!r}")
            else:
                pos += 1
                result[key] = value
        raise ValueError("unbalanced braces: missing '}'")

    if not tokens:
        raise ValueError("no VDF data found")
    brace, key = tokens[0]
    if brace or len(tokens) < 2 or tokens[1][0] != "{":
        raise ValueError("expected a top-level block")
    pos = 2
    return {key: parse_block()}


def _app_info() -> dict:
    cmd = ["podman", "run", "--rm", config.STEAMCMD_IMAGE,
           "+login", "anonymous", "+app_info_update", "1",
           "+app_info_print", str(config.STEAM_APP_ID), "+quit"]
    try:
        out = run(cmd, timeout=180).stdout
    except CommandError as exc:
        raise SteamError(f"SteamCMD lookup failed: {exc}") from exc
    marker = re.search(rf'^\s*"{config.STEAM_APP_ID}"\s*$', out, re.M)
    if not marker:
        raise SteamError("SteamCMD output has no app info (network, or the steamcmd image is missing)")
    try:
        return parse_vdf(out[marker.start():])[str(config.STEAM_APP_ID)]
    except ValueError as exc:
        raise SteamError(f"cannot parse SteamCMD output: {exc}") from exc


def _branches(info: dict) -> list[BuildInfo]:
    branches = info.get("depots", {}).get("branches", {})
    found: list[BuildInfo] = []
    for name, entry in branches.items():
        if not isinstance(entry, dict) or not str(entry.get("buildid", "")).isdigit():
            continue
        # password-protected branches are of no use to an anonymous login
        if str(entry.get("pwdrequired", "0")) == "1":
            continue
        updated = str(entry.get("timeupdated", "0"))
        found.append(BuildInfo(name, str(entry["buildid"]), int(updated) if updated.isdigit() else 0))
    return found


def latest_build(branch: str = "public") -> BuildInfo:
    if branch not in config.BRANCHES:
        raise SteamError(f"unknown branch {branch!r}")
    for info in _branches(_app_info()):
        if info.branch == branch:
            return info
    raise SteamError(f"Steam lists no build for branch {branch!r}")


def list_branches() -> list[BuildInfo]:
    return sorted(_branches(_app_info()), key=lambda b: b.branch)
