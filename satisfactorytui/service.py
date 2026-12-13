"""systemd integration via Podman Quadlet (adapted from factorioTUI/AvorionTUI).

Rendered unit (example):

    [Unit]
    Description=Satisfactory server (managed by satisfactorytui)
    After=network-online.target
    StartLimitIntervalSec=300
    StartLimitBurst=5
    [Container]
    ContainerName=satisfactory
    Image=localhost/satisfactorytui/satisfactory:public-12345678
    Pull=never
    User=992:992
    Volume=/opt/satisfactory/home:/satisfactory:Z
    Volume=/opt/satisfactory/mods:/opt/satisfactory/FactoryGame/Mods:Z
    Environment="HOME=/satisfactory"
    Environment="MAX_PLAYERS=4" "PORT=7777" "RELIABLE_PORT=8888"
    PublishPort=7777:7777/udp
    PublishPort=7777:7777/tcp          # HTTPS API: clients need it too, so not loopback
    PublishPort=8888:8888/tcp          # reliable messaging (VERIFY protocol)
    PodmanArgs=--memory=16g            # only if memory_limit_gb > 0
    NoNewPrivileges=true
    DropCapability=ALL
    StopTimeout=120
    [Service]
    Restart=on-failure
    RestartSec=15
    TimeoutStartSec=600
    [Install]
    WantedBy=multi-user.target

Host and container ports are identical (the server is started with -Port and
-ReliablePort of the same numbers), so what the server advertises to clients
is what is reachable.

The API port is public (the game client talks to it), so the admin token is
the only protection for admin functions: keep it secret, use a strong admin
password.
"""

import os
import re
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import api, config, system
from .config import Settings

START_LIMIT_INTERVAL = 300
START_LIMIT_BURST = 5


@dataclass
class ServiceStatus:
    load_state: str
    active_state: str
    sub_state: str
    since: str
    main_pid: int | None

    @property
    def installed(self) -> bool:
        return self.load_state != "not-found"

    @property
    def running(self) -> bool:
        return self.active_state == "active"


def quadlet_path(settings: Settings) -> Path:
    return config.QUADLET_DIR / f"{settings.service_name}.container"


def _env_line(*pairs: tuple[str, str]) -> str:
    parts = []
    for key, value in pairs:
        if any(c in value for c in "\n\r\0"):
            raise ValueError(f"illegal character in value of {key}")
        parts.append('"' + f"{key}={value}".replace("\\", "\\\\").replace('"', '\\"') + '"')
    return "Environment=" + " ".join(parts)


def render_quadlet(settings: Settings, puid: int, pgid: int) -> str:
    problems = config.validate_settings(settings)
    if problems:
        raise ValueError("; ".join(problems))
    if not settings.installed_build:
        raise ValueError("no server build installed yet (build an image first)")
    if puid <= 0 or pgid <= 0:
        raise ValueError("refusing to run the game as root (uid/gid must be > 0)")

    lines = [
        "# Managed by satisfactorytui - manual changes will be overwritten.",
        "[Unit]",
        "Description=Satisfactory server (managed by satisfactorytui)",
        "After=network-online.target",
        "Wants=network-online.target",
        # give up after 5 crashes in 5 minutes instead of restarting forever
        f"StartLimitIntervalSec={START_LIMIT_INTERVAL}",
        f"StartLimitBurst={START_LIMIT_BURST}",
        "",
        "[Container]",
        f"ContainerName={settings.service_name}",
        f"Image={settings.image_ref}",
        "Pull=never",
        f"User={puid}:{pgid}",
        # :Z relabels for SELinux hosts (Fedora/RHEL), harmless elsewhere
        f"Volume={settings.home_dir}:{config.CONTAINER_DATA_MOUNT}:Z",
        f"Volume={settings.mods_dir}:{config.CONTAINER_MODS_MOUNT}:Z",
        _env_line(("HOME", config.CONTAINER_DATA_MOUNT)),
        _env_line(("MAX_PLAYERS", str(settings.max_players)), ("PORT", str(settings.port)),
                  ("RELIABLE_PORT", str(settings.reliable_port))),
        f"PublishPort={settings.port}:{settings.port}/udp",
        # the API shares the game port over TCP; clients use it, so it is not loopback-only
        f"PublishPort={settings.port}:{settings.port}/tcp",
        f"PublishPort={settings.reliable_port}:{settings.reliable_port}/tcp",
    ]
    if settings.memory_limit_gb > 0:
        lines.append(f"PodmanArgs=--memory={settings.memory_limit_gb}g")
    lines += [
        "NoNewPrivileges=true",
        "DropCapability=ALL",
        "StopTimeout=120",
        "",
        "[Service]",
        "Restart=on-failure",
        "RestartSec=15",
        "TimeoutStartSec=600",
        "TimeoutStopSec=150",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def daemon_reload() -> None:
    system.run(["systemctl", "daemon-reload"], timeout=60)


def install_unit(settings: Settings, puid: int, pgid: int) -> bool:
    """Write the quadlet and reload systemd. Returns True if the content changed."""
    text = render_quadlet(settings, puid, pgid)
    path = quadlet_path(settings)
    try:
        changed = path.read_text() != text
    except OSError:
        changed = True
    if changed:
        _atomic_write(path, text)
    daemon_reload()
    res = system.run(["systemctl", "cat", settings.unit_name], check=False, timeout=30)
    if res.returncode != 0:
        dry = system.run(["/usr/libexec/podman/quadlet", "-dryrun"], check=False, timeout=30)
        raise system.CommandError(
            f"systemd did not generate {settings.unit_name} from {path}:\n"
            f"{(dry.stderr or dry.stdout or res.stderr).strip()[-600:]}")
    return changed


def remove_unit(settings: Settings) -> None:
    """Stop the service and delete the quadlet (keeps the data dir!)."""
    if status(settings).installed:
        system.run(["systemctl", "stop", settings.unit_name], check=False, timeout=180)
    try:
        quadlet_path(settings).unlink()
    except FileNotFoundError:
        pass
    daemon_reload()


def start(settings: Settings) -> None:
    """reset-failed (clears a start-limit state), then systemctl start."""
    system.call(["systemctl", "reset-failed", settings.unit_name], timeout=30)
    res = system.run(["systemctl", "start", settings.unit_name], check=False, timeout=660)
    if res.returncode != 0:
        tail = "\n".join(journal(settings, lines=15))
        raise system.CommandError(f"starting {settings.unit_name} failed: {res.stderr.strip()}\n{tail}")


def _stop_save_name(session: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", session).strip("_")[:64]
    return f"{base or 'session'}_stop"


def stop(settings: Settings, save_first: bool = True) -> None:
    """API SaveGame (named '<session>_stop'), API Shutdown, wait; systemctl stop as fallback.
    VERIFY whether SIGTERM alone saves."""
    if is_active(settings) and settings.api_token:
        try:
            if save_first:
                state = api.server_state(settings)
                if state.is_running and state.active_session:
                    api.save_game(settings, _stop_save_name(state.active_session))
            api.shutdown(settings)
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and is_active(settings):
                time.sleep(2)
        except (api.ApiError, ValueError, OSError):
            pass          # the API may be down or the token stale: systemd stops the container anyway
    system.run(["systemctl", "stop", settings.unit_name], timeout=180)


def restart(settings: Settings) -> None:
    """Stop (with save) and start again; not `systemctl restart`, so we get the save."""
    stop(settings, save_first=True)
    start(settings)


def status(settings: Settings) -> ServiceStatus:
    res = system.run(["systemctl", "show", settings.unit_name, "-p",
                      "LoadState,ActiveState,SubState,ActiveEnterTimestamp,MainPID"],
                     check=False, timeout=30)
    props = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    load = props.get("LoadState", "not-found")
    if res.returncode != 0 or load == "not-found":
        return ServiceStatus("not-found", "not-installed", "dead", "", None)
    pid = int(props.get("MainPID", "0") or 0)
    return ServiceStatus(load, props.get("ActiveState", "unknown"), props.get("SubState", ""),
                         props.get("ActiveEnterTimestamp", ""), pid or None)


def is_active(settings: Settings) -> bool:
    return system.call(["systemctl", "is-active", "--quiet", settings.unit_name], timeout=30) == 0


def journal(settings: Settings, lines: int = 200, since: str | None = None) -> list[str]:
    cmd = ["journalctl", "-u", settings.unit_name, "-n", str(int(lines)), "--no-pager", "-o", "short-iso"]
    if since:
        cmd += ["--since", since]
    return system.run(cmd, check=False, timeout=30).stdout.splitlines()


def journal_follow(settings: Settings, lines: int = 50) -> Iterator[str]:
    yield from system.stream(["journalctl", "-u", settings.unit_name, "-n", str(int(lines)),
                              "-f", "--no-pager", "-o", "short-iso"])


_EXIT_RE = re.compile(r"Main process exited, code=(\w+), status=(\S+)")
_RESULT_RE = re.compile(r"Failed with result '([^']+)'")
_RESTART_RE = re.compile(r"restart counter is at (\d+)")
_ERROR_WORDS = ("error", "fatal", "failed", "cannot", "can't", "denied", "not found", "no such", "unable")


def crash_events(settings: Settings, limit: int = 8, scan: int = 800) -> list[str]:
    """Automatic restarts / crashes of the service, newest last, with the reason.

    Read from the journal: systemd logs "Main process exited, code=..., status=..."
    for every crash, followed by "Failed with result ..." and the restart counter.
    Each entry starts with a timestamp (YYYY-MM-DDTHH:MM:SS) so the dashboard can
    merge it with the audit log. Copied from factorioTUI.
    """
    events: list[dict] = []
    recent: list[str] = []
    for line in journal(settings, scan):
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        ts, tag, msg = parts[0], parts[2], parts[3]
        if tag.startswith("systemd["):
            m = _EXIT_RE.search(msg)
            if "Start request repeated too quickly" in msg:
                events.append({"ts": ts[:19], "gave_up": True})
            elif m:
                detail = next((ln for ln in reversed(recent) if any(w in ln.lower() for w in _ERROR_WORDS)),
                              recent[-1] if recent else "")
                events.append({"ts": ts[:19], "code": m.group(1), "status": m.group(2), "detail": detail})
                recent = []
            elif events:
                r, n = _RESULT_RE.search(msg), _RESTART_RE.search(msg)
                if r and r.group(1) != "start-limit-hit" and not events[-1].get("gave_up"):
                    events[-1]["result"] = r.group(1)
                if n:
                    events[-1]["n"] = n.group(1)
        else:
            recent = (recent + [msg.strip()])[-30:]
    out = []
    for e in events[-limit:]:
        if e.get("gave_up"):
            out.append(f"{e['ts']} too many crashes ({START_LIMIT_BURST} in {START_LIMIT_INTERVAL // 60} min): "
                       "automatic restarts stopped. Fix the cause, then press Start")
            continue
        how = (f"exit status {e['status']}" if e["code"] == "exited" else f"{e['code']} ({e['status']})")
        text = f"{e['ts']} server crashed: {how}"
        if e.get("result"):
            text += f", {e['result']}"
        if e.get("n"):
            text += f"; automatic restart #{e['n']}"
        if e["detail"]:
            text += f" - {' '.join(e['detail'].split())[:110]}"
        out.append(text)
    return out


def wait_ready(settings: Settings, timeout: float = 600.0, poll: float = 5.0) -> bool:
    """Poll api.health_check until healthy, or the unit failed / timed out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if status(settings).active_state == "failed":
            return False
        if api.health_check(settings):
            return True
        time.sleep(poll)
    return False


def now_stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
