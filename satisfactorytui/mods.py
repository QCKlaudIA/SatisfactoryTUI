"""Mods via ficsit-cli (the Satisfactory Modding project's CLI) in a helper container.

The game files are read-only in the image, so FactoryGame/Mods is a separate
volume (settings.mods_dir). ficsit-cli runs as
    podman run --rm -v <image game files>:ro -v mods_dir:.../Mods \
        -v <ficsit profile dir>:/ficsit localhost/satisfactorytui/ficsit-cli ...
against a combined view of the installed game build (it needs the game version
to pick compatible mods and the mod loader SML). PLAN/VERIFY: how ficsit-cli
reads the game version from a read-only install, and its non-interactive
commands (`ficsit help`).

Mod list data comes from the public ficsit.app GraphQL API (no login).
Only mods marked as dedicated-server compatible are offered. Changes need a
server restart, and players must have the same mods (SMM syncs them on join).
"""

from collections.abc import Iterator
from dataclasses import dataclass

from .config import Settings


@dataclass
class ModInfo:
    reference: str            # mod reference, e.g. "SmartFoundations"
    name: str
    version: str
    enabled: bool
    server_compatible: bool
    latest: str


def installed(settings: Settings) -> list[ModInfo]: ...
def search(query: str, limit: int = 30) -> list[ModInfo]:
    """ficsit.app GraphQL search, server-compatible only."""
    ...
def install(settings: Settings, reference: str, version: str = "") -> Iterator[str]: ...
def remove(settings: Settings, reference: str) -> Iterator[str]: ...
def set_enabled(settings: Settings, reference: str, enabled: bool) -> list[str]: ...
def update_all(settings: Settings) -> Iterator[str]: ...
def check_compatible(settings: Settings, build_id: str) -> list[str]:
    """Before a game update: warn which mods/SML have no release for the new version."""
    ...
