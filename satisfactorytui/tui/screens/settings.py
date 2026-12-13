"""Settings tabs:
  Server    - server name, client (join) password, admin password (never prefilled)
  Game      - server options (autosave interval, auto-pause, network quality ...) and advanced
              game settings, edited one value at a time through the API
  Container - ports, max players, memory limit, keep backups/images
  API       - certificate fingerprint, token status, log in again, accept a new certificate
  Access    - TUI users (group satisfactorytui)

Every secret can also be set with a CLI command (hidden prompt, pasting works there).
"""

import logging
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.markup import escape
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static, TabbedContent, TabPane

from ... import api, config, installer, ops, users
from ..widgets.dialogs import ConfirmDialog, InputDialog

log = logging.getLogger(__name__)

NUMBER_FIELDS = (("port", "Game + API port (udp+tcp)"), ("reliable_port", "Reliable messaging port (tcp)"),
                 ("max_players", "Max players"), ("memory_limit_gb", "Memory limit GB (0 = none; 12+ GB RAM advised)"),
                 ("keep_backups", "Backups to keep"), ("keep_images", "Images to keep"))


class SettingsScreen(Screen):
    DEFAULT_CSS = """
    SettingsScreen VerticalScroll { padding: 1 2; }
    SettingsScreen Button { margin: 1 2 0 0; }
    SettingsScreen DataTable { height: 14; border: round $primary; }
    SettingsScreen .row { height: auto; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def __init__(self) -> None:
        super().__init__()
        self._option_kind = "server"            # or "advanced"

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent():
            with TabPane("Server", id="tab-server"):
                with VerticalScroll():
                    yield Static("", id="server-info")
                    with Horizontal(classes="row"):
                        yield Button("Rename server", id="rename")
                        yield Button("Set join password", id="client-pw")
                        yield Button("Remove join password", id="client-pw-off")
                        yield Button("Set admin password", id="admin-pw", variant="warning")
                    yield Static("[dim]Same from a terminal: sudo satisfactorytui set-password admin|client[/dim]")
            with TabPane("Game", id="tab-game"):
                with VerticalScroll():
                    yield Static("", id="option-hint")
                    yield DataTable(id="options", cursor_type="row", zebra_stripes=True)
                    with Horizontal(classes="row"):
                        yield Button("Edit value", id="edit-option", variant="primary")
                        yield Button("Switch server / advanced", id="switch-options")
                        yield Button("Reload", id="reload-options")
            with TabPane("Container", id="tab-container"):
                with VerticalScroll():
                    for key, label in NUMBER_FIELDS:
                        yield Label(label)
                        yield Input(id=f"f-{key}", type="integer")
                    yield Static("", id="container-error")
                    yield Button("Save", id="save-container", variant="primary")
            with TabPane("API", id="tab-api"):
                with VerticalScroll():
                    yield Static("", id="api-info")
                    with Horizontal(classes="row"):
                        yield Button("Log in again", id="login")
                        yield Button("Accept new certificate", id="repin", variant="warning")
                    yield Static("[dim]Same from a terminal: sudo satisfactorytui login[/dim]")
            with TabPane("Access", id="tab-access"):
                with VerticalScroll():
                    yield Static("", id="users-info")
                    with Horizontal(classes="row"):
                        yield Button("Add user", id="add-user")
                        yield Button("Remove user", id="remove-user", variant="error")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#options", DataTable)
        table.add_columns("Option", "Value")
        self.refresh_data()
        self.reload_options()

    def action_refresh(self) -> None:
        self.refresh_data()
        self.reload_options()

    # --- data ------------------------------------------------------------------------
    def refresh_data(self) -> None:
        if not self.is_attached:
            return
        s = self.app.settings
        for key, _ in NUMBER_FIELDS:
            widget = self.query_one(f"#f-{key}", Input)
            if not widget.has_focus:
                widget.value = str(getattr(s, key))
        self.query_one("#server-info", Static).update(
            "Server name, join password and admin password are stored on the game server, not by this tool.\n"
            "The admin password is never stored; the tool keeps a permanent application token instead.")
        fp = api.pinned_fingerprint()
        self.query_one("#api-info", Static).update(
            f"Certificate (SHA-256)  {escape(fp) if fp else '[red]not pinned[/red]'}\n"
            f"API token              {'[green]stored[/green]' if s.api_token else '[red]missing[/red]'}"
            "  (never shown)\n"
            f"API address            https://127.0.0.1:{s.port}/api/v1")
        try:
            names = users.list_tui_users()
        except Exception as exc:
            names = []
            log.warning("cannot list tui users: %s", exc)
        self.query_one("#users-info", Static).update(
            f"Members of group '{config.ACCESS_GROUP}' (sudo/wheel members always have access):\n"
            + ("\n".join(f"  {escape(n)}" for n in names) or "  [dim]none[/dim]"))

    def reload_options(self) -> None:
        if self.is_attached:
            self._fetch_options()

    @work(thread=True, exclusive=True, exit_on_error=False, group="options")
    def _fetch_options(self) -> None:
        settings = self.app.settings
        try:
            fetch = api.get_server_options if self._option_kind == "server" else api.get_advanced_game_settings
            result: dict[str, Any] = {"values": fetch(settings)}
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"}
        self.app.call_from_thread(self._apply_options, result)

    def _apply_options(self, result: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        table = self.query_one("#options", DataTable)
        table.clear()
        title = "Server options" if self._option_kind == "server" else "Advanced game settings"
        if "error" in result:
            self.query_one("#option-hint", Static).update(
                f"{title}: [red]{escape(result['error'])}[/red]\n[dim]The server must be running.[/dim]")
            return
        for key, value in sorted(result["values"].items()):
            table.add_row(key, str(value), key=key)
        self.query_one("#option-hint", Static).update(f"{title} ({len(result['values'])})")

    # --- server tab ----------------------------------------------------------------------
    @on(Button.Pressed, "#rename")
    def _rename(self) -> None:
        def got(name: str | None) -> None:
            if name:
                self.app.run_operation("Rename server", ops.rename_server, self.app.settings, self.app.user, name,
                                       quiet=True)
        self.app.push_screen(InputDialog("New server name:", validator=lambda v: None if v else "empty"), got)

    def _ask_password(self, prompt: str, title: str, func, allow_empty: bool = False) -> None:
        app = self.app

        def got(pw: str | None) -> None:
            if pw is not None and (pw or allow_empty):
                app.run_operation(title, func, app.settings, app.user, pw, quiet=True)

        app.push_screen(InputDialog(prompt, password=True,
                                    validator=None if allow_empty else
                                    (lambda v: None if len(v) >= installer.MIN_ADMIN_PASSWORD
                                     else f"at least {installer.MIN_ADMIN_PASSWORD} characters")), got)

    @on(Button.Pressed, "#client-pw")
    def _client_pw(self) -> None:
        self._ask_password("New join password for players:", "Join password", ops.set_client_password)

    @on(Button.Pressed, "#client-pw-off")
    def _client_pw_off(self) -> None:
        app = self.app
        app.push_screen(ConfirmDialog("Remove the join password? Anyone who knows the address can join."),
                        lambda yes: app.run_operation("Join password", ops.set_client_password, app.settings,
                                                      app.user, "", quiet=True) if yes else None)

    @on(Button.Pressed, "#admin-pw")
    def _admin_pw(self) -> None:
        self._ask_password("New admin password (typing only; use the terminal command if pasting fails):",
                           "Admin password", ops.set_admin_password)

    # --- game tab -------------------------------------------------------------------------
    @on(Button.Pressed, "#switch-options")
    def _switch(self) -> None:
        self._option_kind = "advanced" if self._option_kind == "server" else "server"
        self.reload_options()

    @on(Button.Pressed, "#reload-options")
    def _reload(self) -> None:
        self.reload_options()

    @on(Button.Pressed, "#edit-option")
    def _edit_option(self) -> None:
        table = self.query_one("#options", DataTable)
        if table.row_count == 0:
            self.notify("Nothing to edit (is the server running?).", severity="warning")
            return
        row = table.get_row_at(table.cursor_row)
        key, value = str(row[0]), str(row[1])
        kind = self._option_kind
        app = self.app

        def got(new: str | None) -> None:
            if new is None or new == value:
                return
            func = ops.apply_server_options if kind == "server" else ops.apply_advanced_game_settings
            app.run_operation(f"Change {key}", func, app.settings, app.user, {key: new}, quiet=True)
            self.set_timer(2, self.reload_options)

        app.push_screen(InputDialog(f"{key}\nNew value:", default=value), got)

    # --- container tab -----------------------------------------------------------------------
    @on(Button.Pressed, "#save-container")
    def _save_container(self) -> None:
        changes: dict[str, Any] = {}
        for key, label in NUMBER_FIELDS:
            raw = self.query_one(f"#f-{key}", Input).value.strip()
            if not raw.lstrip("-").isdigit():
                self.query_one("#container-error", Static).update(f"[red]{escape(label)}: enter a number[/red]")
                return
            if int(raw) != getattr(self.app.settings, key):
                changes[key] = int(raw)
        self.query_one("#container-error", Static).update("")
        if not changes:
            self.notify("No changes.")
            return
        self.app.run_operation("Container settings", ops.update_tool_settings, self.app.settings, self.app.user,
                               changes, quiet=True)

    # --- API tab ------------------------------------------------------------------------------
    @on(Button.Pressed, "#login")
    def _login(self) -> None:
        self._ask_password("Admin password (a new token is stored; the password is not):", "Log in",
                           ops.login_with_admin_password)

    @on(Button.Pressed, "#repin")
    def _repin(self) -> None:
        app = self.app

        def op():
            yield f"Pinned certificate SHA-256 {ops.repin_certificate(app.settings, app.user)}"

        app.push_screen(ConfirmDialog("Accept the certificate the server presents now?\nOnly do this after you "
                                      "reinstalled or wiped the server; otherwise someone may be intercepting "
                                      "the connection.", require_text="accept"),
                        lambda yes: app.run_operation("Pin certificate", op, quiet=True) if yes else None)

    # --- access tab ------------------------------------------------------------------------------
    @on(Button.Pressed, "#add-user")
    def _add_user(self) -> None:
        def got(name: str | None) -> None:
            if name:
                self.app.run_operation("Add user", ops.add_tui_user, self.app.settings, self.app.user, name,
                                       quiet=True)
        self.app.push_screen(InputDialog("Unix user name to give access:",
                                         validator=lambda v: None if v else "empty"), got)

    @on(Button.Pressed, "#remove-user")
    def _remove_user(self) -> None:
        def got(name: str | None) -> None:
            if name:
                self.app.run_operation("Remove user", ops.remove_tui_user, self.app.settings, self.app.user, name,
                                       quiet=True)
        self.app.push_screen(InputDialog("Unix user name to remove:",
                                         validator=lambda v: None if v else "empty"), got)
