"""Entry point: `python -m satisfactorytui` and the /usr/local/bin/satisfactorytui launcher.

    satisfactorytui                 start the TUI
    satisfactorytui status          one-shot status (scripts / cron)
    satisfactorytui start|stop|restart
    satisfactorytui install         headless install (asks server name + admin password, hidden)
    satisfactorytui update [--if-no-players] [--rebuild]
    satisfactorytui backup          back up all saves
    satisfactorytui save [NAME]     save the running game now
    satisfactorytui set-password admin|client   (hidden prompt)
    satisfactorytui login           enter the admin password (hidden prompt) to get a new API token

Structure copied from factorioTUI/__main__.py.
"""

import argparse
import getpass
import logging
import sys
from collections.abc import Callable, Iterator

from . import __version__, access, api, config, installer, ops, service, steam, system
from .access import InvokingUser
from .config import Settings

EX_TEMPFAIL = 75


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="satisfactorytui", description="Manage a containerised Satisfactory server.")
    p.add_argument("--version", action="version", version=f"satisfactorytui {__version__}")
    sub = p.add_subparsers(dest="command", metavar="command")
    sub.add_parser("status", help="show service and version status")
    sub.add_parser("start", help="start the server")
    sub.add_parser("stop", help="save and stop the server")
    sub.add_parser("restart", help="save, stop and start the server")
    sub.add_parser("install", help="install the server (asks for name and admin password, input hidden)")
    up = sub.add_parser("update", help="update to the newest build of the configured branch")
    up.add_argument("--if-no-players", action="store_true", help="skip the restart while players are online")
    up.add_argument("--rebuild", action="store_true", help="rebuild the current build")
    sub.add_parser("backup", help="back up all saves")
    sv = sub.add_parser("save", help="save the running game now")
    sv.add_argument("name", nargs="?", default="", help="save name (default: session + time)")
    pw = sub.add_parser("set-password", help="set the admin or join password (prompts, input hidden)")
    pw.add_argument("kind", choices=("admin", "client"))
    sub.add_parser("login", help="log in with the admin password and store a new API token (prompts, hidden)")
    return p


def _setup_logging() -> None:
    """Log to a file, never to the terminal (it would corrupt the TUI)."""
    handler: logging.Handler
    try:
        config.APP_LOG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        handler = logging.FileHandler(config.APP_LOG_FILE)
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _print_lines(lines: Iterator[str]) -> None:
    for line in lines:
        print(line, flush=True)


def _prompt(label: str, hidden: bool = False) -> str:
    """Plain terminal prompt: accepts pasting over SSH, unlike Textual's password fields."""
    if sys.stdin.isatty():
        return (getpass.getpass(label) if hidden else input(label)).strip()
    return sys.stdin.readline().rstrip("\n").strip()


def _cmd_status(settings: Settings, user: InvokingUser, args) -> None:
    st = service.status(settings)
    print(f"service   : {st.active_state}/{st.sub_state}" + (f" since {st.since}" if st.since and st.running else ""))
    vi = installer.version_info(settings)
    print(f"branch    : {vi.branch}" + (f" (pinned {settings.pinned_build})" if settings.pinned_build else ""))
    print(f"installed : {vi.installed or '-'}")
    print(f"target    : {vi.target or 'unknown (Steam unreachable)'}")
    print(f"update    : {'available' if vi.update_available else 'up to date'}")
    if st.running:
        try:
            state = api.server_state(settings)
            print(f"session   : {state.active_session or '-'}")
            print(f"players   : {state.num_players}/{state.player_limit}")
            print(f"tick rate : {state.average_tick_rate:.1f}")
        except api.ApiError as exc:
            print(f"api       : {exc}")
    holder = system.lock_holder()
    if holder:
        print(f"busy      : {holder}")


def _cmd_start(settings: Settings, user: InvokingUser, args) -> None:
    ops.start_server(settings, user)


def _cmd_stop(settings: Settings, user: InvokingUser, args) -> None:
    ops.stop_server(settings, user)


def _cmd_restart(settings: Settings, user: InvokingUser, args) -> None:
    ops.restart_server(settings, user)


def _cmd_install(settings: Settings, user: InvokingUser, args) -> None:
    name = _prompt("Server name: ")
    password = _prompt("Admin password (hidden, min 8 characters): ", hidden=True)
    if password != _prompt("Repeat admin password: ", hidden=True):
        raise ValueError("the passwords differ")
    print("Starting area for the new world:")
    for i, (area, text) in enumerate(api.STARTING_LOCATIONS, 1):
        print(f"  {i}  {area} - {text}")
    pick = _prompt("Number, or Enter for a random one: ")
    if pick and not (pick.isdigit() and 1 <= int(pick) <= len(api.STARTING_LOCATIONS)):
        raise ValueError("pick one of the listed numbers")
    location = api.STARTING_LOCATIONS[int(pick) - 1][0] if pick else api.RANDOM_LOCATION
    _print_lines(installer.install(settings, user, name, password, starting_location=location))


def _cmd_update(settings: Settings, user: InvokingUser, args) -> None:
    _print_lines(installer.update(settings, user, force_rebuild=args.rebuild,
                                  only_if_no_players=args.if_no_players))


def _cmd_backup(settings: Settings, user: InvokingUser, args) -> None:
    print(ops.backup_saves(settings, user))


def _cmd_save(settings: Settings, user: InvokingUser, args) -> None:
    ops.save_now(settings, user, args.name)


def _cmd_set_password(settings: Settings, user: InvokingUser, args) -> None:
    if args.kind == "admin":
        password = _prompt("New admin password (hidden, min 8 characters): ", hidden=True)
        if password != _prompt("Repeat: ", hidden=True):
            raise ValueError("the passwords differ")
        _print_lines(iter(ops.set_admin_password(settings, user, password)))
    else:
        password = _prompt("New join password (hidden, empty removes it): ", hidden=True)
        ops.set_client_password(settings, user, password)
    print("Done.")


def _cmd_login(settings: Settings, user: InvokingUser, args) -> None:
    password = _prompt("Admin password (hidden, paste works): ", hidden=True)
    if not password:
        raise ValueError("no password entered")
    ops.login_with_admin_password(settings, user, password)
    print("New API token stored.")


COMMANDS: dict[str, Callable] = {
    "status": _cmd_status, "start": _cmd_start, "stop": _cmd_stop, "restart": _cmd_restart,
    "install": _cmd_install, "update": _cmd_update, "backup": _cmd_backup, "save": _cmd_save,
    "login": _cmd_login, "set-password": _cmd_set_password,
}


def main(argv: list[str] | None = None) -> int:
    """Parse args, enforce access, then start TUI or run a CLI subcommand."""
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _build_parser().parse_args(argv)
    access.ensure_privileges(argv)                       # exits or re-execs via sudo unless root
    _setup_logging()
    settings = config.load_settings()
    user = access.get_invoking_user()

    if args.command is None:
        from .tui.app import main as tui_main            # imported late: textual is only needed here
        tui_main(settings, user)
        return 0
    try:
        COMMANDS[args.command](settings, user, args)
    except system.OperationLocked as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return EX_TEMPFAIL
    except (system.CommandError, steam.SteamError, api.ApiError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
