"""Install / update / rollback / uninstall (adapted from factorioTUI/AvorionTUI).

The mutating functions are generators yielding progress lines, take the
operation lock and write to the audit log. Passwords and tokens are never
yielded, logged or audited.

Update model:
    Steam build of the branch (or the pinned build)  !=  settings.installed_build
      -> build localhost/.../satisfactory:<branch>-<build>  (server keeps running)
      -> back up saves, save via API, stop, rewrite unit with the new tag, start
      -> old images stay for rollback (settings.keep_images)
"""

import dataclasses
import os
import re
import shutil
import tarfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import api, config, mods, podman, saves, service, steam, system, users
from .access import InvokingUser
from .config import Settings

_QUADLET_GENERATORS = (
    "/usr/lib/systemd/system-generators/podman-system-generator",
    "/usr/libexec/podman/quadlet",
    "/usr/lib/podman/quadlet",
)
MIN_DISK_GB = podman.MIN_FREE_GB
RECOMMENDED_MEMORY_GB = 12.0
MIN_ADMIN_PASSWORD = 8


@dataclass
class PrereqReport:
    ok: bool
    podman_version: str
    quadlet: bool
    systemd: bool
    bridge_ok: bool           # kernel modules for the running kernel present (reboot check)
    disk_free_gb: float       # image ~8 GB + saves
    memory_gb: float          # warn below 12 GB
    messages: list[str]


@dataclass
class VersionInfo:
    installed: str
    branch: str
    target: str               # pinned or latest build id of the branch, "" if Steam is unreachable
    update_available: bool
    local_builds: list[str]


def _reload(settings: Settings) -> None:
    """Pick up changes other sessions saved, in place (shared Settings object)."""
    if config.CONFIG_FILE.exists():
        fresh = config.load_settings()
        for f in dataclasses.fields(settings):
            setattr(settings, f.name, getattr(fresh, f.name))


def _kernel_modules_present() -> bool:
    release = os.uname().release
    return any(Path(base, release).is_dir() for base in ("/lib/modules", "/usr/lib/modules"))


def _memory_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024 ** 2
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def check_prerequisites() -> PrereqReport:
    msgs: list[str] = []
    have = system.command_exists("podman")
    podman_ok = have and podman.podman_available()
    version = ""
    if not have:
        msgs.append("podman is not installed (e.g. 'apt install podman' or 'pacman -S podman')")
    elif not podman_ok:
        msgs.append("podman is installed but 'podman info' fails; check storage / permissions")
    else:
        try:
            version = podman.podman_version()
        except system.CommandError:
            pass
    quadlet = bool(version) and podman.version_tuple(version) >= (4, 4) \
        and any(Path(p).exists() for p in _QUADLET_GENERATORS)
    if podman_ok and not quadlet:
        msgs.append(f"podman {version or '?'} has no Quadlet support (need >= 4.4 with the systemd generator)")
    systemd = Path("/run/systemd/system").is_dir()
    if not systemd:
        msgs.append("systemd is not running as init on this host")
    bridge = _kernel_modules_present()
    if not bridge:
        msgs.append(f"no kernel modules for the running kernel {os.uname().release}: the kernel was probably "
                    "upgraded without a reboot, container networking would fail. Reboot first.")
    disk = podman._free_gb(Path("/var/lib/containers"))
    if disk < MIN_DISK_GB:
        msgs.append(f"only {disk:.1f} GB free under /var/lib/containers; the server image needs about "
                    f"{MIN_DISK_GB:.0f} GB")
    mem = _memory_gb()
    if 0 < mem < RECOMMENDED_MEMORY_GB:
        msgs.append(f"WARNING: {mem:.1f} GB RAM; Satisfactory servers want 12-16 GB. Without a memory limit the "
                    "host may start swapping or the kernel kills random processes; consider setting a memory "
                    "limit in Settings > Container (the server then restarts if it hits it).")
    ok = podman_ok and quadlet and systemd and bridge and disk >= MIN_DISK_GB
    return PrereqReport(ok, version, quadlet, systemd, bridge, disk, mem, msgs)


def is_installed(settings: Settings) -> bool:
    return bool(settings.installed_build) and service.quadlet_path(settings).exists()


def prepare_data_dir(settings: Settings, uid: int, gid: int) -> None:
    """Create <data_dir>/{home,mods,backups} with correct owner (re-run safe)."""
    data = Path(settings.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    os.chown(data, uid, gid)
    os.chmod(data, 0o750)
    for sub in (settings.home_dir, settings.mods_dir, settings.saves_dir):
        sub.mkdir(parents=True, exist_ok=True)
    # parents of saves_dir below home_dir are created root-owned by mkdir(parents): fix ownership
    for sub in (settings.home_dir, settings.mods_dir):
        for path in [sub, *sub.rglob("*")]:
            os.chown(path, uid, gid, follow_symlinks=False)
    os.chmod(settings.home_dir, 0o750)
    os.chmod(settings.mods_dir, 0o750)
    settings.backup_dir.mkdir(exist_ok=True)
    os.chmod(settings.backup_dir, 0o700)             # root only: the game process can't touch backups


def _newer(a: str, b: str) -> bool:
    return bool(a) and (not b or (a.isdigit() and b.isdigit() and int(a) > int(b)))


def version_info(settings: Settings) -> VersionInfo:
    target = settings.pinned_build
    if not target:
        try:
            target = steam.latest_build(settings.branch).build_id
        except steam.SteamError:
            target = ""
    try:
        local = [i.build_id for i in podman.list_images(settings.image_name) if i.branch == settings.branch]
    except system.CommandError:
        local = []
    return VersionInfo(settings.installed_build, settings.branch, target,
                       _newer(target, settings.installed_build), local)


def _resolve_build(settings: Settings) -> steam.BuildInfo:
    latest = steam.latest_build(settings.branch)
    if settings.pinned_build and settings.pinned_build != latest.build_id:
        # the pinned build is only usable if its image exists locally (Steam downloads give the newest build)
        ref = podman.image_ref(settings.image_name, settings.branch, settings.pinned_build)
        if not podman.image_exists(ref):
            raise system.CommandError(
                f"build {settings.pinned_build} is pinned but no local image exists, and Steam only serves the "
                f"newest build ({latest.build_id}). Unpin it or roll back to a build you already have.")
        return steam.BuildInfo(settings.branch, settings.pinned_build, 0)
    return latest


def _default_session(server_name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_ -]+", "", server_name).strip()[:64]
    return name or "Satisfactory"


def install(settings: Settings, user: InvokingUser, server_name: str, admin_password: str,
            session_name: str = "", starting_location: str = api.RANDOM_LOCATION) -> Iterator[str]:
    """Prereqs -> service user -> dirs -> helper images -> resolve build -> server
    image -> unit -> start -> wait healthy -> pin certificate (show fingerprint)
    -> claim server (name + admin password) -> application token -> create the world.
    The admin password is not stored."""
    server_name = server_name.strip()
    session_name = session_name.strip() or _default_session(server_name)
    if not server_name:
        raise ValueError("the server needs a name")
    if len(admin_password) < MIN_ADMIN_PASSWORD:
        raise ValueError(f"the admin password needs at least {MIN_ADMIN_PASSWORD} characters "
                         "(the API port is reachable from the internet)")
    if not config.is_valid_session_name(session_name):
        raise ValueError("session name: letters, digits, space, - and _ (max 64)")
    api.resolve_starting_location(starting_location)         # reject typos before anything is built
    with system.operation_lock(user.name, "install"):
        _reload(settings)
        problems = config.validate_settings(settings)
        if problems:
            raise ValueError("invalid settings: " + "; ".join(problems))
        yield "Checking prerequisites"
        report = check_prerequisites()
        yield from report.messages
        if not report.ok:
            raise system.CommandError("prerequisites not met, see messages above")
        yield f"Creating service user '{settings.service_user}'"
        acct = users.create_service_user(settings.service_user, settings.data_dir)
        prepare_data_dir(settings, acct.uid, acct.gid)
        yield from podman.ensure_helper_images()
        yield f"Looking up the current Steam build ({settings.branch})"
        build = _resolve_build(settings)
        yield f"Selected build {build.build_id}"
        yield from podman.build_image(settings.image_name, build)
        settings.installed_build = build.build_id
        config.save_settings(settings)
        yield "Writing systemd unit"
        service.install_unit(settings, acct.uid, acct.gid)
        yield "Starting the server (the first start takes a few minutes)"
        service.start(settings)
        if not service.wait_ready(settings):
            raise system.CommandError("the server did not become healthy; check the log on the Server screen")
        fp = api.fetch_and_pin_certificate(settings.port, config.API_CERT_FILE)
        yield f"Pinned the server certificate, SHA-256 {fp}"
        try:
            login = api.claim_server(settings, server_name, admin_password)
            yield f"Claimed the server as '{server_name}'"
        except api.ApiError as exc:
            if exc.code != "server_claimed":
                raise
            yield "The server is already claimed; logging in with the admin password"
            login = api.password_login(settings, admin_password)
        # the login token expires; ask for a permanent application token and keep only that
        settings.api_token = api.generate_api_token(dataclasses.replace(settings, api_token=login))
        config.save_settings(settings)
        yield "Stored an application token (never shown)"
        if any(s.session == session_name for s in api.enumerate_sessions(settings)):
            yield f"The world '{session_name}' exists already"
        else:
            yield f"Creating the world '{session_name}'"
            yield f"Starting area: {api.create_new_game(settings, session_name, starting_location)}"
        system.audit(user.name, "install", f"build {build.build_id} branch={settings.branch} server={server_name}")
        yield "Done. Players can join once the world has loaded."


def update(settings: Settings, user: InvokingUser, force_rebuild: bool = False,
           only_if_no_players: bool = False, warn_seconds: int = 30) -> Iterator[str]:
    """New build -> mods.check_compatible warning -> image -> backup saves ->
    save via API -> stop -> unit -> start -> wait healthy -> prune images."""
    with system.operation_lock(user.name, "update"):
        _reload(settings)
        if not is_installed(settings):
            raise system.CommandError("server is not installed yet")
        acct = users.get_service_account(settings.service_user)
        yield f"Looking up the current Steam build ({settings.branch})"
        build = _resolve_build(settings)
        old = settings.installed_build
        if build.build_id == old and not force_rebuild:
            yield f"Already up to date (build {old})"
            return
        if old and build.build_id.isdigit() and old.isdigit() and int(build.build_id) < int(old):
            yield f"WARNING: build {build.build_id} is older than {old}; saves written by {old} may not load"
        for line in mods.check_compatible(settings, build.build_id) or []:
            yield f"WARNING: {line}"
        yield from podman.build_image(settings.image_name, build, force=force_rebuild)

        running = service.is_active(settings)
        if running:
            try:
                players = api.server_state(settings).num_players
            except api.ApiError:
                players = 0
            if players and only_if_no_players:
                yield f"{players} player(s) online; image is built, switching at the next run"
                return
            if players:
                remaining = warn_seconds
                while remaining > 0:
                    yield f"{players} player(s) online, restarting in {remaining}s"
                    step = min(10, remaining)
                    time.sleep(step)
                    remaining -= step
        yield "Backing up saves"
        yield f"  {saves.backup_all(settings).name}"
        if running:
            yield "Saving and stopping the server"
            service.stop(settings)
        settings.installed_build = build.build_id
        config.save_settings(settings)
        service.install_unit(settings, acct.uid, acct.gid)
        system.audit(user.name, "update", f"{old} -> {build.build_id}" + (" (rebuild)" if build.build_id == old else ""))
        if not running:
            yield f"Updated to build {build.build_id}; the server was stopped and stays stopped"
            return
        yield "Starting server"
        service.start(settings)
        yield "Waiting for the server to come up"
        if not service.wait_ready(settings):
            raise system.CommandError(
                f"build {build.build_id} did not start cleanly. Check the log; use Rollback to return to {old} "
                f"(saves were backed up to {settings.backup_dir}).")
        for ref in podman.prune_old_images(settings.image_name, settings.keep_images, settings.image_ref):
            yield f"Removed old image {ref}"
        yield f"Server is running build {build.build_id}"


def rollback(settings: Settings, user: InvokingUser, build_id: str) -> Iterator[str]:
    """Switch back to a previously built image."""
    with system.operation_lock(user.name, "rollback"):
        _reload(settings)
        ref = podman.image_ref(settings.image_name, settings.branch, build_id)
        if not podman.image_exists(ref):
            raise system.CommandError(f"image {ref} does not exist locally")
        acct = users.get_service_account(settings.service_user)
        running = service.is_active(settings)
        old = settings.installed_build
        yield "Backing up saves"
        saves.backup_all(settings)
        if running:
            yield "Saving and stopping the server"
            service.stop(settings)
        settings.installed_build = build_id
        settings.pinned_build = build_id         # otherwise the next update jumps forward again
        config.save_settings(settings)
        service.install_unit(settings, acct.uid, acct.gid)
        system.audit(user.name, "rollback", f"{old} -> {build_id}")
        if running:
            yield "Starting server"
            service.start(settings)
            if not service.wait_ready(settings):
                raise system.CommandError(f"build {build_id} did not start cleanly; check the log")
        yield f"Rolled back to build {build_id} (pinned; unpin in the version settings to follow updates)"
        yield f"If the newer build already converted your save, restore a backup from {settings.backup_dir}"


def set_version_policy(settings: Settings, user: InvokingUser, branch: str, pinned_build: str) -> list[str]:
    """Change branch or pin a build; doesn't update yet. Returns warnings."""
    if branch not in config.BRANCHES:
        raise ValueError(f"branch must be one of {config.BRANCHES}")
    if pinned_build and not pinned_build.isdigit():
        raise ValueError("a pinned build is a Steam build id (digits)")
    warnings: list[str] = []
    if branch == "experimental":
        warnings.append("Experimental builds need players on the experimental game branch.")
    if branch != settings.branch:
        warnings.append("Switching branches can make existing saves unloadable on the other branch.")
    with system.operation_lock(user.name, "change version policy"):
        _reload(settings)
        settings.branch, settings.pinned_build = branch, pinned_build
        config.save_settings(settings)
        system.audit(user.name, "version-policy", f"branch={branch} pinned={pinned_build or '-'}")
    return warnings


def uninstall(settings: Settings, user: InvokingUser, delete_data: bool) -> Iterator[str]:
    with system.operation_lock(user.name, "uninstall"):
        _reload(settings)
        data = Path(settings.data_dir)
        if delete_data and len(data.parts) < 3:
            raise system.CommandError(f"refusing to delete {data}")
        yield "Stopping and removing the service"
        service.remove_unit(settings)
        for info in podman.list_images(settings.image_name):
            if system.call(["podman", "rmi", "-f", info.ref], timeout=120) == 0:
                yield f"Removed image {info.ref}"
        settings.installed_build = ""
        settings.api_token = ""
        config.save_settings(settings)
        config.API_CERT_FILE.unlink(missing_ok=True)
        if delete_data and data.exists():
            archive = user.home / f"satisfactory-final-backup-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
            yield f"Writing final backup of the saves to {archive}"
            with tarfile.open(archive, "w:gz") as tar:
                if settings.saves_dir.exists():
                    tar.add(settings.saves_dir, arcname="saves")
            os.chown(archive, user.uid, user.gid)
            os.chmod(archive, 0o600)
            shutil.rmtree(data)
            yield f"Deleted {data}"
        system.audit(user.name, "uninstall", f"delete_data={delete_data}")
        yield f"Done. The user '{settings.service_user}' was kept."


_TIMER_SERVICE = """[Unit]
Description=Update the Satisfactory server (satisfactorytui)

[Service]
Type=oneshot
ExecStart={exe} update --if-no-players
"""

_TIMER = """[Unit]
Description=Daily Satisfactory update check (satisfactorytui)

[Timer]
OnCalendar=*-*-* 04:30:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
"""


def install_auto_update_timer(settings: Settings, enabled: bool) -> None:
    """Optional: daily systemd timer running `satisfactorytui update --if-no-players`."""
    svc = config.SYSTEMD_DIR / "satisfactorytui-update.service"
    tmr = config.SYSTEMD_DIR / "satisfactorytui-update.timer"
    if enabled:
        exe = config.APP_INSTALL_DIR / "bin" / "satisfactorytui"
        service._atomic_write(svc, _TIMER_SERVICE.format(exe=exe))
        service._atomic_write(tmr, _TIMER)
        service.daemon_reload()
        system.run(["systemctl", "enable", "--now", tmr.name], timeout=60)
    else:
        system.run(["systemctl", "disable", "--now", tmr.name], check=False, timeout=60)
        for p in (svc, tmr):
            p.unlink(missing_ok=True)
        service.daemon_reload()
    settings.auto_update = enabled
    config.save_settings(settings)
