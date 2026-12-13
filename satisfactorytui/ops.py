"""Locked + audited actions used by the TUI screens and the CLI (pattern from factorioTUI).

Each function takes the operation lock (two SSH sessions can't e.g. stop and update at
once) and writes an audit line. Secrets (token, passwords) are never written to the
audit log. Raises system.OperationLocked when another session is busy.
"""

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import api, config, installer, saves, service, system, users
from .access import InvokingUser
from .config import Settings

TOOL_SETTINGS = ("port", "reliable_port", "max_players", "memory_limit_gb", "keep_backups", "keep_images")
_UNIT_SETTINGS = {"port", "reliable_port", "max_players", "memory_limit_gb"}
_MODS_TODO = "mods are not implemented yet (phase 5)"


def _fresh(settings: Settings) -> None:
    installer._reload(settings)


def _need_running(settings: Settings, what: str) -> None:
    if not service.is_active(settings):
        raise system.CommandError(f"the server must be running to {what}")


def _unit_account(settings: Settings):
    return users.get_service_account(settings.service_user)


# --- server -------------------------------------------------------------------------
def start_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "start"):
        service.start(settings)
        system.audit(user.name, "start")


def stop_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "stop"):
        service.stop(settings, save_first=True)
        system.audit(user.name, "stop")


def restart_server(settings: Settings, user: InvokingUser) -> None:
    with system.operation_lock(user.name, "restart"):
        service.restart(settings)
        system.audit(user.name, "restart")


def save_now(settings: Settings, user: InvokingUser, name: str = "") -> None:
    """Save the running game; without a name the session name + timestamp is used."""
    with system.operation_lock(user.name, "save"):
        _need_running(settings, "save")
        if not name:
            session = api.server_state(settings).active_session or "manual"
            base = "".join(c if c.isalnum() or c in "_-" else "_" for c in session)[:50]
            name = f"{base}_{service.now_stamp().replace(' ', '_').replace(':', '-')}"
        api.save_game(settings, name)
        system.audit(user.name, "save", name)


def console_command(settings: Settings, user: InvokingUser, command: str) -> str:
    with system.operation_lock(user.name, "console"):
        _need_running(settings, "run console commands")
        out = api.run_command(settings, command)
        system.audit(user.name, "console", command)
        return out


# --- saves / sessions -------------------------------------------------------------------
def load_save(settings: Settings, user: InvokingUser, name: str) -> list[str]:
    with system.operation_lock(user.name, "load save"):
        _need_running(settings, "load a save")
        api.load_game(settings, name)
        system.audit(user.name, "load-save", name)
        return ["Loading; players are disconnected while the world loads."]


def new_game(settings: Settings, user: InvokingUser, session: str, starting_location: str) -> Iterator[str]:
    with system.operation_lock(user.name, "new game"):
        _need_running(settings, "create a new game")
        yield f"Saving the current game before starting '{session}'"
        state = api.server_state(settings)
        if state.is_running and state.active_session:
            backup_name = service._stop_save_name(state.active_session).replace("_stop", "_before_new_game")
            api.save_game(settings, backup_name)
        used = api.create_new_game(settings, session, starting_location or api.RANDOM_LOCATION)
        system.audit(user.name, "new-game", f"{session} start={used}")
        yield f"Created '{session}' starting in {used}"


def backup_saves(settings: Settings, user: InvokingUser) -> Path:
    with system.operation_lock(user.name, "backup"):
        path = saves.backup_all(settings)
        system.audit(user.name, "backup", path.name)
        return path


def restore_backup(settings: Settings, user: InvokingUser, archive: Path) -> Iterator[str]:
    with system.operation_lock(user.name, "restore backup"):
        running = service.is_active(settings)
        if running:
            yield "Saving and stopping the server"
            service.stop(settings)
        yield f"Restoring {Path(archive).name} (current saves are backed up first)"
        saves.restore_backup(settings, Path(archive))
        system.audit(user.name, "restore-backup", Path(archive).name)
        if running:
            yield "Starting the server"
            service.start(settings)
        yield "Done"


def upload_save(settings: Settings, user: InvokingUser, src: Path, load: bool) -> Iterator[str]:
    with system.operation_lock(user.name, "upload save"):
        acct = _unit_account(settings)
        yield f"Uploading {Path(src).name}"
        dest = saves.upload(settings, user, Path(src), acct.uid, acct.gid, load)
        system.audit(user.name, "upload-save", f"{dest.name} load={load}")
        yield "Uploaded and loading" if load else "Uploaded"


def download_save(settings: Settings, user: InvokingUser, name: str) -> Path:
    with system.operation_lock(user.name, "download save"):
        path = saves.download(settings, user, name)
        system.audit(user.name, "download-save", f"{name} -> {path}")
        return path


def delete_save(settings: Settings, user: InvokingUser, name: str) -> Path:
    with system.operation_lock(user.name, "delete save"):
        backup = saves.delete(settings, name)
        system.audit(user.name, "delete-save", f"{name} (backup {backup.name})")
        return backup


# --- mods (phase 5) -------------------------------------------------------------------------
def install_mod(settings: Settings, user: InvokingUser, reference: str) -> Iterator[str]:
    raise system.CommandError(_MODS_TODO)


def remove_mod(settings: Settings, user: InvokingUser, reference: str) -> Iterator[str]:
    raise system.CommandError(_MODS_TODO)


def set_mod_enabled(settings: Settings, user: InvokingUser, reference: str, enabled: bool) -> list[str]:
    raise system.CommandError(_MODS_TODO)


def update_mods(settings: Settings, user: InvokingUser) -> Iterator[str]:
    raise system.CommandError(_MODS_TODO)


# --- settings ------------------------------------------------------------------------------
def update_tool_settings(settings: Settings, user: InvokingUser, changes: dict[str, Any]) -> list[str]:
    """Change tool settings (ports, players, memory ...). Returns notes for the user."""
    unknown = set(changes) - set(TOOL_SETTINGS)
    if unknown:
        raise ValueError(f"cannot change: {', '.join(sorted(unknown))}")
    with system.operation_lock(user.name, "change settings"):
        _fresh(settings)
        before = dataclasses.replace(settings)
        for key, value in changes.items():
            setattr(settings, key, value)
        try:
            config.save_settings(settings)
        except ValueError:
            for key in changes:
                setattr(settings, key, getattr(before, key))
            raise
        changed = [k for k in changes if getattr(before, k) != getattr(settings, k)]
        notes: list[str] = []
        if _UNIT_SETTINGS & set(changed) and service.quadlet_path(settings).exists():
            acct = _unit_account(settings)
            service.install_unit(settings, acct.uid, acct.gid)
            notes.append("Restart the server to apply this.")
            if {"port", "reliable_port"} & set(changed):
                notes.append("Open the new ports in your firewall (UDP + TCP for the game port, TCP for the "
                             "reliable port) and tell players the new address.")
        if "memory_limit_gb" in changed and settings.memory_limit_gb:
            notes.append("A memory limit makes the kernel kill the server when it is exceeded; "
                         "it then restarts automatically.")
        system.audit(user.name, "settings", ",".join(f"{k}={getattr(settings, k)}" for k in changed) or "no changes")
        return notes


def apply_server_options(settings: Settings, user: InvokingUser, options: dict[str, str]) -> list[str]:
    with system.operation_lock(user.name, "server options"):
        _need_running(settings, "change server options")
        api.apply_server_options(settings, options)
        system.audit(user.name, "server-options", ",".join(sorted(options)))
        return ["Some options only apply after a restart."]


def apply_advanced_game_settings(settings: Settings, user: InvokingUser, values: dict[str, str]) -> list[str]:
    with system.operation_lock(user.name, "advanced game settings"):
        _need_running(settings, "change game settings")
        api.apply_advanced_game_settings(settings, values)
        system.audit(user.name, "advanced-game-settings", ",".join(sorted(values)))
        return ["Advanced settings apply to the current session; some need loading the save again."]


def rename_server(settings: Settings, user: InvokingUser, name: str) -> None:
    with system.operation_lock(user.name, "rename server"):
        _need_running(settings, "rename the server")
        api.rename_server(settings, name)
        system.audit(user.name, "rename-server", name)


def _store_app_token(settings: Settings, login_token: str) -> None:
    settings.api_token = api.generate_api_token(dataclasses.replace(settings, api_token=login_token))
    config.save_settings(settings)


def set_admin_password(settings: Settings, user: InvokingUser, password: str) -> list[str]:
    """Change the admin password. The old application token may stop working, so the tool logs in
    again with the new password and stores a fresh application token."""
    if len(password) < installer.MIN_ADMIN_PASSWORD:
        raise ValueError(f"the admin password needs at least {installer.MIN_ADMIN_PASSWORD} characters")
    with system.operation_lock(user.name, "admin password"):
        _fresh(settings)
        _need_running(settings, "change the admin password")
        login = api.set_admin_password(settings, password)
        try:
            _store_app_token(settings, api.password_login(settings, password))
        except api.ApiError:
            _store_app_token(settings, login)
        system.audit(user.name, "admin-password", "changed")
        return ["Other tools using the old tokens must log in again."]


def set_client_password(settings: Settings, user: InvokingUser, password: str) -> None:
    """Join password for players; empty removes it."""
    with system.operation_lock(user.name, "client password"):
        _need_running(settings, "change the join password")
        api.set_client_password(settings, password)
        system.audit(user.name, "client-password", "set" if password else "removed")


def login_with_admin_password(settings: Settings, user: InvokingUser, password: str) -> None:
    """Recover a lost/invalid token: log in, store a fresh application token."""
    with system.operation_lock(user.name, "admin login"):
        _fresh(settings)
        _need_running(settings, "log in")
        _store_app_token(settings, api.password_login(settings, password))
        system.audit(user.name, "admin-login", "new token stored")


def repin_certificate(settings: Settings, user: InvokingUser) -> str:
    """Accept the server's current certificate (after a reinstall). Returns the fingerprint."""
    with system.operation_lock(user.name, "pin certificate"):
        _need_running(settings, "pin the certificate")
        fp = api.fetch_and_pin_certificate(settings.port, config.API_CERT_FILE, replace=True)
        system.audit(user.name, "pin-certificate", fp)
        return fp


def add_tui_user(settings: Settings, user: InvokingUser, name: str) -> None:
    with system.operation_lock(user.name, "add tui user"):
        users.add_tui_user(name)
        system.audit(user.name, "tui-access-add", name)


def remove_tui_user(settings: Settings, user: InvokingUser, name: str) -> None:
    with system.operation_lock(user.name, "remove tui user"):
        users.remove_tui_user(name, acting_user=user.name)
        system.audit(user.name, "tui-access-remove", name)
