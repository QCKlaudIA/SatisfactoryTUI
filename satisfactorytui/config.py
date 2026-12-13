"""Paths, constants and the persisted tool settings (/etc/satisfactorytui/config.json).

Other modules must read paths as ``config.LOG_FILE`` (attribute access, not
``from .config import LOG_FILE``) so tests can redirect them.
Load/save/validation copied from factorioTUI/AvorionTUI and adapted.
"""

import dataclasses
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# --- fixed locations of the tool itself ------------------------------------
APP_NAME = "satisfactorytui"
APP_INSTALL_DIR = Path("/opt/satisfactoryTUI")
CONFIG_FILE = Path("/etc/satisfactorytui/config.json")     # holds the API token: mode 0600
LOG_FILE = Path("/var/log/satisfactorytui/audit.log")
APP_LOG_FILE = Path("/var/log/satisfactorytui/app.log")
LOCK_FILE = Path("/run/satisfactorytui/operation.lock")
API_CERT_FILE = Path("/etc/satisfactorytui/server-cert.pem")   # pinned self-signed cert (trust on first use)
ACCESS_GROUP = "satisfactorytui"
ADMIN_GROUPS = ("sudo", "wheel")

# --- container / systemd ---------------------------------------------------
DEFAULT_IMAGE_NAME = "localhost/satisfactorytui/satisfactory"   # tag = <branch>-<buildid>
STEAMCMD_IMAGE = "localhost/satisfactorytui/steamcmd"
FICSIT_IMAGE = "localhost/satisfactorytui/ficsit-cli"           # mod tool helper image
CONTAINER_BUILD_DIR = APP_INSTALL_DIR / "container"
QUADLET_DIR = Path("/etc/containers/systemd")
SYSTEMD_DIR = Path("/etc/systemd/system")
CONTAINER_DATA_MOUNT = "/satisfactory"          # HOME of the game inside the container (saves, config)
CONTAINER_GAME_DIR = "/opt/satisfactory"        # game files baked into the image
CONTAINER_MODS_MOUNT = CONTAINER_GAME_DIR + "/FactoryGame/Mods"   # host mods dir mounted here
CONTAINER_GAME_PORT = 7777                      # udp game + tcp HTTPS API (clients use both)
CONTAINER_RELIABLE_PORT = 8888                  # reliable messaging (since 1.1), VERIFY protocol

# --- steam -------------------------------------------------------------------
STEAM_APP_ID = 1690800                          # Satisfactory Dedicated Server
BRANCHES = ("public", "experimental")

_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
_BUILD_RE = re.compile(r"^\d{1,12}\Z")
_SESSION_RE = re.compile(r"^[A-Za-z0-9_ -]{1,64}\Z")
_SAVE_RE = re.compile(r"^(?!\.)[A-Za-z0-9_ .-]{1,128}\Z")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._=+/-]{0,2048}\Z")


@dataclass
class Settings:
    service_user: str = "satisfactory"
    service_name: str = "satisfactory"
    data_dir: Path = Path("/opt/satisfactory")
    image_name: str = DEFAULT_IMAGE_NAME
    branch: str = "public"
    pinned_build: str = ""
    installed_build: str = ""
    port: int = CONTAINER_GAME_PORT
    reliable_port: int = CONTAINER_RELIABLE_PORT
    max_players: int = 4                        # game default; written to Game.ini by the entrypoint
    memory_limit_gb: int = 0                    # 0 = no limit; Satisfactory needs 8-16 GB
    keep_backups: int = 10
    keep_images: int = 3
    auto_update: bool = False
    api_token: str = ""                         # admin token from ClaimServer/PasswordLogin (secret)

    @property
    def home_dir(self) -> Path:                 # mounted as the game's HOME
        return self.data_dir / "home"

    @property
    def saves_dir(self) -> Path:
        return self.home_dir / ".config/Epic/FactoryGame/Saved/SaveGames/server"

    @property
    def game_config_dir(self) -> Path:          # Game.ini / Engine.ini (VERIFY path on Linux)
        return self.home_dir / ".config/Epic/FactoryGame/Saved/Config/LinuxServer"

    @property
    def mods_dir(self) -> Path:
        return self.data_dir / "mods"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def image_ref(self) -> str:
        return f"{self.image_name}:{self.branch}-{self.installed_build}"

    @property
    def unit_name(self) -> str:
        return f"{self.service_name}.service"


def validate_settings(s: Settings) -> list[str]:
    """Return a list of problems (empty = valid). Values end up in unit files and paths."""
    problems: list[str] = []
    if not _NAME_RE.match(s.service_user):
        problems.append(f"service_user {s.service_user!r} is not a valid unix user name")
    if not _NAME_RE.match(s.service_name):
        problems.append(f"service_name {s.service_name!r} must match [a-z0-9_-], max 32 chars")
    if not Path(s.data_dir).is_absolute() or str(s.data_dir) in ("/", "/etc", "/usr", "/var", "/home"):
        problems.append(f"data_dir {str(s.data_dir)!r} must be a dedicated absolute directory")
    if not re.match(r"^[a-z0-9./:_-]+\Z", s.image_name):
        problems.append("image_name contains unsupported characters")
    if s.branch not in BRANCHES:
        problems.append(f"branch must be one of {BRANCHES}")
    for name in ("pinned_build", "installed_build"):
        if getattr(s, name) and not _BUILD_RE.match(getattr(s, name)):
            problems.append(f"{name} must be a Steam build id (digits)")
    for name in ("port", "reliable_port"):
        v = getattr(s, name)
        if isinstance(v, bool) or not isinstance(v, int) or not 1024 <= v <= 65535:
            problems.append(f"{name} must be 1024-65535")
    if s.port == s.reliable_port:
        problems.append("port and reliable_port must differ")
    if isinstance(s.max_players, bool) or not isinstance(s.max_players, int) or not 1 <= s.max_players <= 128:
        problems.append("max_players must be 1-128")
    if isinstance(s.memory_limit_gb, bool) or not isinstance(s.memory_limit_gb, int) or not 0 <= s.memory_limit_gb <= 1024:
        problems.append("memory_limit_gb must be 0-1024")
    if not _TOKEN_RE.match(s.api_token):
        problems.append("api_token contains unsupported characters")
    if s.keep_backups < 1 or s.keep_images < 1:
        problems.append("keep_backups and keep_images must be >= 1")
    return problems


def is_valid_session_name(name: str) -> bool:
    return bool(_SESSION_RE.match(name))


def is_valid_save_name(name: str) -> bool:
    """Save file name without .sav; it ends up in API calls and paths, so no separators or '..'."""
    return bool(_SAVE_RE.match(name)) and ".." not in name


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from JSON, falling back to defaults (unknown/wrong-typed keys are ignored)."""
    path = Path(path) if path else CONFIG_FILE
    defaults = Settings()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return defaults
    except (OSError, ValueError) as exc:
        log.error("cannot read %s (%s); using defaults", path, exc)
        return defaults
    if not isinstance(raw, dict):
        log.error("%s does not contain a JSON object; using defaults", path)
        return defaults
    known = {f.name for f in dataclasses.fields(Settings)}
    values: dict = {}
    for key, value in raw.items():
        if key not in known:
            log.warning("ignoring unknown setting %r in %s", key, path)
            continue
        default = getattr(defaults, key)
        if isinstance(default, Path):
            if isinstance(value, str):
                values[key] = Path(value)
            continue
        if isinstance(default, bool) != isinstance(value, bool) or not isinstance(value, type(default)):
            log.warning("ignoring setting %r with wrong type in %s", key, path)
            continue
        values[key] = value
    return Settings(**values)


def save_settings(settings: Settings, path: Path | None = None) -> None:
    """Persist settings atomically, mode 0600 (holds the API token)."""
    problems = validate_settings(settings)
    if problems:
        raise ValueError("; ".join(problems))
    path = Path(path) if path else CONFIG_FILE
    data = {k: (str(v) if isinstance(v, Path) else v) for k, v in dataclasses.asdict(settings).items()}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
