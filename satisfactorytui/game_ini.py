"""The few settings that live in ini files, not in the API.

MaxPlayers is in Game.ini:
    [/Script/Engine.GameSession]
    MaxPlayers=8
Everything else (server name, passwords, autosave, auto-pause, network
quality, advanced game settings) is changed through the API while the
server runs, so the TUI never edits those files. Written by the entrypoint
from MAX_PLAYERS on every start; this module only reads, for display.
"""

import re
from pathlib import Path

from .config import Settings

INI_FILES = ("Game.ini", "Engine.ini", "GameUserSettings.ini", "ServerSettings.ini")
_SECTION_RE = re.compile(r"^\s*\[(.+?)\]\s*$")
_MAXPLAYERS_RE = re.compile(r"^\s*MaxPlayers\s*=\s*(\d+)\s*$", re.I)


def ini_path(settings: Settings, name: str) -> Path:
    if name not in INI_FILES:
        raise ValueError(f"unknown ini file {name!r}")
    return settings.game_config_dir / name


def read_max_players(settings: Settings) -> int | None:
    """MaxPlayers from [/Script/Engine.GameSession] of Game.ini; None if absent/unreadable."""
    try:
        text = ini_path(settings, "Game.ini").read_text(errors="replace")
    except OSError:
        return None
    in_section = False
    for line in text.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            in_section = m.group(1) == "/Script/Engine.GameSession"
            continue
        if in_section:
            m = _MAXPLAYERS_RE.match(line)
            if m:
                return int(m.group(1))
    return None
