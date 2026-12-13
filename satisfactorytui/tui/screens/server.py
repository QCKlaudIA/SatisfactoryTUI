"""Server: install hint (the install asks for passwords, so it runs in a plain terminal), update,
rebuild, branch/pin, rollback, auto-update, uninstall, live journal, console command box."""

import logging
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.markup import escape
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Input, RichLog, Static

from ... import config, installer, ops, podman, service, system
from ..widgets.dialogs import ConfirmDialog, InputDialog

log = logging.getLogger(__name__)


class ServerScreen(Screen):
    DEFAULT_CSS = """
    ServerScreen #info { border: round $primary; padding: 0 1; height: auto; min-height: 6; }
    ServerScreen #buttons { height: auto; padding: 1 0; }
    ServerScreen Button { margin-right: 2; margin-bottom: 1; }
    ServerScreen #log { height: 1fr; border: round $panel; }
    ServerScreen #console { margin-top: 1; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("loading...", id="info")
        with Horizontal(id="buttons"):
            yield Button("Install", id="install", variant="success")
            yield Button("Update", id="update", variant="primary")
            yield Button("Rebuild", id="rebuild")
            yield Button("Branch / pin", id="policy")
            yield Button("Rollback", id="rollback", variant="warning")
            yield Button("Auto-update", id="auto")
            yield Button("Uninstall", id="uninstall", variant="error")
        yield RichLog(id="log", wrap=True, markup=False, max_lines=400)
        yield Input(placeholder="console command (e.g. help), Enter to run", id="console")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#info").border_title = "Installation"
        self.query_one("#log").border_title = "Server log"
        self.refresh_data()
        self.set_interval(5, self.refresh_data)

    def action_refresh(self) -> None:
        self.refresh_data()

    def refresh_data(self) -> None:
        if self.is_attached:
            self._load()

    @work(thread=True, exclusive=True, exit_on_error=False)
    def _load(self) -> None:
        settings = self.app.settings
        data: dict[str, Any] = {}
        try:
            data["status"] = service.status(settings)
            data["versions"] = installer.version_info(settings)
            data["journal"] = service.journal(settings, 60)
        except Exception as exc:
            log.exception("server screen refresh failed")
            data["error"] = f"{type(exc).__name__}: {exc}"
        self.app.call_from_thread(self._apply, data)

    def _apply(self, data: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        s = self.app.settings
        if "error" in data:
            self.query_one("#info", Static).update(f"[red]{escape(data['error'])}[/red]")
            return
        vi = data["versions"]
        lines = [f"Installed build  {escape(vi.installed or '-')}   branch {vi.branch}"
                 + (f"   pinned {s.pinned_build}" if s.pinned_build else ""),
                 f"Newest on Steam  {escape(vi.target or 'unknown')}"
                 + ("   [b yellow]update available[/b yellow]" if vi.update_available else ""),
                 f"Local images     {escape(', '.join(vi.local_builds) or '-')}",
                 f"Auto-update      {'on (daily 04:30, only without players)' if s.auto_update else 'off'}"]
        if not installer.is_installed(s):
            lines.append("[yellow]Not installed: run 'sudo satisfactorytui install' in a terminal "
                         "(it asks for the admin password).[/yellow]")
        self.query_one("#info", Static).update("\n".join(lines))
        log_widget = self.query_one("#log", RichLog)
        log_widget.clear()
        for line in data["journal"]:
            log_widget.write(line)

    # --- actions ---------------------------------------------------------------------
    @on(Button.Pressed, "#install")
    def _install(self) -> None:
        self.notify("Run 'sudo satisfactorytui install' in a terminal: it asks for the server name and the admin "
                    "password (hidden prompt; pasting does not work in these text fields over SSH).",
                    timeout=12)

    @on(Button.Pressed, "#update")
    def _update(self) -> None:
        app = self.app
        app.push_screen(ConfirmDialog("Update to the newest build?\nThe server is saved and restarted; "
                                      "players online are warned for 30 s."),
                        lambda yes: app.run_operation("Update", installer.update, app.settings, app.user)
                        if yes else None)

    @on(Button.Pressed, "#rebuild")
    def _rebuild(self) -> None:
        app = self.app
        app.push_screen(ConfirmDialog("Rebuild the current build from scratch (downloads about 8 GB again)?"),
                        lambda yes: app.run_operation("Rebuild", installer.update, app.settings, app.user, True)
                        if yes else None)

    @on(Button.Pressed, "#policy")
    def _policy(self) -> None:
        app = self.app

        def got(value: str | None) -> None:
            if value is None:
                return
            branch, _, pin = value.partition(" ")
            app.run_operation("Version policy", installer.set_version_policy, app.settings, app.user,
                              branch, pin.strip(), quiet=True)

        def check(v: str) -> str | None:
            branch, _, pin = v.partition(" ")
            if branch not in config.BRANCHES:
                return f"branch must be one of {', '.join(config.BRANCHES)}"
            return None if not pin.strip() or pin.strip().isdigit() else "a pinned build is digits only"

        app.push_screen(InputDialog("Branch and optional pinned build id, e.g. 'public' or 'public 17839201':",
                                    default=f"{app.settings.branch} {app.settings.pinned_build}".strip(),
                                    validator=check), got)

    @on(Button.Pressed, "#rollback")
    def _rollback(self) -> None:
        app = self.app
        builds = [i.build_id for i in podman.list_images(app.settings.image_name)
                  if i.branch == app.settings.branch and i.build_id != app.settings.installed_build]
        if not builds:
            self.notify("No older image is available locally.", severity="warning")
            return

        def got(build: str | None) -> None:
            if build:
                app.push_screen(ConfirmDialog(f"Roll back to build {build}?\nSaves are backed up first; a save "
                                              "converted by a newer build may not load."),
                                lambda yes: app.run_operation("Rollback", installer.rollback, app.settings,
                                                              app.user, build) if yes else None)

        app.push_screen(InputDialog("Build to roll back to:\n" + ", ".join(builds), default=builds[0],
                                    validator=lambda v: None if v in builds else "not a local image"), got)

    @on(Button.Pressed, "#auto")
    def _auto(self) -> None:
        app = self.app
        want = not app.settings.auto_update

        def op():
            with system.operation_lock(app.user.name, "auto update"):
                installer.install_auto_update_timer(app.settings, want)
                system.audit(app.user.name, "auto-update", "on" if want else "off")
            yield f"Auto-update {'enabled' if want else 'disabled'}"
        app.run_operation("Auto-update", op, quiet=True)

    @on(Button.Pressed, "#uninstall")
    def _uninstall(self) -> None:
        app = self.app

        def stage2(delete: bool) -> None:
            app.run_operation("Uninstall", installer.uninstall, app.settings, app.user, delete)

        def stage1(yes: bool | None) -> None:
            if yes:
                app.push_screen(ConfirmDialog("Also delete ALL server data (a final backup of the saves goes to "
                                              "your home directory)?", require_text="delete data"),
                                lambda yes2: stage2(True) if yes2 else stage2(False))

        app.push_screen(ConfirmDialog("Remove the service and all images?", require_text="uninstall"), stage1)

    @on(Input.Submitted, "#console")
    def _console(self, event: Input.Submitted) -> None:
        command = event.value.strip()
        if not command:
            return
        event.input.value = ""
        app = self.app

        def op():
            out = ops.console_command(app.settings, app.user, command)
            yield f"> {command}"
            yield from (out.splitlines() or ["(no output)"])
        app.run_operation("Console", op)
