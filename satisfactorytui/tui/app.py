"""Textual application root (adapted from factorioTUI/tui/app.py).

Keys: d Dashboard, s Server, w Saves, m Mods, c Settings, q Quit; arrows move focus.
run_operation(..., quiet=True) for simple actions (toast, dialog only on failure).

Screens that are not written yet answer with a notice instead of crashing.
"""

import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App
from textual.binding import Binding
from textual.screen import ModalScreen

from .. import config, installer, system
from ..access import InvokingUser
from ..config import Settings
from .screens.dashboard import DashboardScreen
from .screens.saves import SavesScreen
from .screens.server import ServerScreen
from .screens.settings import SettingsScreen
from .widgets.dialogs import ProgressLogDialog

log = logging.getLogger(__name__)


class SatisfactoryTUI(App):
    TITLE = "satisfactorytui"
    SCREENS = {"dashboard": DashboardScreen, "server": ServerScreen, "saves": SavesScreen,
               "settings": SettingsScreen}                     # mods follows in phase 5
    NOT_READY = {"mods": "Mods"}
    BINDINGS = [
        ("d", "show('dashboard')", "Dashboard"),
        ("s", "show('server')", "Server"),
        ("w", "show('saves')", "Saves"),
        ("m", "show('mods')", "Mods"),
        ("c", "show('settings')", "Settings"),
        ("q", "quit", "Quit"),
        # arrow keys move focus; widgets that use arrows themselves handle them first
        Binding("down", "focus_next", show=False),
        Binding("right", "focus_next", show=False),
        Binding("up", "focus_previous", show=False),
        Binding("left", "focus_previous", show=False),
    ]

    def __init__(self, settings: Settings, user: InvokingUser):
        super().__init__()
        self.settings = settings
        self.user = user
        self.sub_title = user.name
        self._config_mtime = self._mtime()
        self.last_dir: Path | None = None         # remembered by the file picker

    def on_mount(self) -> None:
        installed = installer.is_installed(self.settings)
        self.push_screen("dashboard" if installed else "server")
        if not installed:
            self.notify("Not installed yet. Run 'sudo satisfactorytui install' in a terminal.",
                        severity="warning", timeout=10)
        self.set_interval(5, self.refresh_shared_state)

    def action_show(self, name: str) -> None:
        if isinstance(self.screen, ModalScreen):         # don't navigate away from a dialog
            return
        if name not in self.SCREENS:
            self.notify(f"The {self.NOT_READY.get(name, name)} screen is not implemented yet.", severity="warning")
            return
        if self.screen.__class__ is self.SCREENS[name]:
            return
        self.switch_screen(name)

    @staticmethod
    def _mtime() -> float:
        try:
            return config.CONFIG_FILE.stat().st_mtime
        except OSError:
            return 0.0

    def refresh_shared_state(self) -> None:
        """Reload settings other sessions changed, show who is busy."""
        mtime = self._mtime()
        if mtime != self._config_mtime:
            self._config_mtime = mtime
            fresh = config.load_settings()
            for f in dataclasses.fields(self.settings):
                setattr(self.settings, f.name, getattr(fresh, f.name))
            self._refresh_screen()
        holder = system.lock_holder()
        self.sub_title = f"{self.user.name}  |  busy: {holder}" if holder else self.user.name

    def _refresh_screen(self) -> None:
        for screen in reversed(self.screen_stack):
            if not isinstance(screen, ModalScreen):
                refresh = getattr(screen, "refresh_data", None)
                if callable(refresh):
                    refresh()
                return

    def run_operation(self, title: str, func: Callable[..., Any], *args: Any, quiet: bool = False) -> None:
        """Run a blocking function or generator in a worker with a live log dialog.

        quiet=True is for simple actions: no dialog while it runs or when it succeeds, only a
        notification with the last messages. If it fails, the dialog opens with the error.
        """
        dialog = None if quiet else ProgressLogDialog(title)
        if dialog is not None:
            self.push_screen(dialog)

        def work() -> None:
            if dialog is not None:
                dialog.ready.wait(5)
            ok, message = True, ""
            lines: list[str] = []
            try:
                result = func(*args)
                if result is not None and hasattr(result, "__next__"):
                    for line in result:
                        lines.append(str(line))
                        if dialog is not None:
                            self.call_from_thread(dialog.write_line, str(line))
                elif isinstance(result, list):             # notes returned by settings operations
                    lines.extend(str(x) for x in result)
            except system.OperationLocked as exc:
                ok, message = False, f"Busy: {exc}"
            except Exception as exc:                      # shown to the user, details in the app log
                log.exception("operation %r failed", title)
                ok, message = False, f"{type(exc).__name__}: {exc}"
            if dialog is not None:
                self.call_from_thread(dialog.finish, ok, message)
                self.call_from_thread(self._operation_done, title, ok)
            else:
                self.call_from_thread(self._quiet_done, title, ok, lines, message)

        self.run_worker(work, thread=True, exit_on_error=False, name=title)

    def _quiet_done(self, title: str, ok: bool, lines: list[str], message: str) -> None:
        if not ok:
            self.push_screen(ProgressLogDialog(title, lines, (False, message)))
            self._operation_done(title, False)
            return
        self._config_mtime = self._mtime()
        self._refresh_screen()
        if lines:
            self.notify("\n".join(lines[-4:]), title=title, timeout=10)
        else:
            self.notify(f"{title}: done")

    def _operation_done(self, title: str, ok: bool) -> None:
        self._config_mtime = self._mtime()
        self._refresh_screen()
        self.notify(f"{title}: {'done' if ok else 'failed'}", severity="information" if ok else "error")


def main(settings: Settings, user: InvokingUser) -> None:
    SatisfactoryTUI(settings, user).run()
