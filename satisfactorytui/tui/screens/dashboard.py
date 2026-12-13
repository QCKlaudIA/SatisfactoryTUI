"""Dashboard: service state, build/branch, session, players (n/limit), tick rate,
tech tier, paused, activity + crash log. Buttons: Start, Stop, Restart, Save now,
Backup (all quiet). Data from api.server_state when running.

The certificate fingerprint and token status are shown in Settings > API only."""

import logging
from collections.abc import Callable
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.markup import escape
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Static

from ... import api, installer, ops, service, system
from ..widgets.dialogs import ConfirmDialog

log = logging.getLogger(__name__)


def format_duration(seconds: int) -> str:
    hours, rest = divmod(max(int(seconds), 0), 3600)
    return f"{hours}h {rest // 60:02d}m"


class DashboardScreen(Screen):
    DEFAULT_CSS = """
    DashboardScreen #top { height: auto; }
    DashboardScreen .box { border: round $primary; padding: 0 1; height: auto; min-height: 8; width: 1fr; }
    DashboardScreen #activity { height: 1fr; min-height: 8; }
    DashboardScreen #buttons { height: auto; padding: 1 0; }
    DashboardScreen Button { margin-right: 2; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def __init__(self) -> None:
        super().__init__()
        self._players = 0
        self._running = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="top"):
            yield Static("loading...", id="status", classes="box")
            yield Static("", id="game", classes="box")
        yield Static("", id="activity", classes="box")
        with Horizontal(id="buttons"):
            yield Button("Start", id="start", variant="success")
            yield Button("Stop", id="stop", variant="error")
            yield Button("Restart", id="restart", variant="warning")
            yield Button("Save now", id="save")
            yield Button("Backup saves", id="backup")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#status").border_title = "Server"
        self.query_one("#game").border_title = "Game"
        self.query_one("#activity").border_title = "Recent activity and crashes (all users)"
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
        except Exception as exc:                      # keep the dashboard alive on any backend error
            log.exception("dashboard refresh failed")
            data["error"] = f"{type(exc).__name__}: {exc}"
        if data.get("status") is not None and data["status"].running:
            try:
                data["state"] = api.server_state(settings)
            except api.ApiError as exc:
                data["api_error"] = str(exc)
        data["activity"] = system.read_audit_tail(15)
        try:
            data["crashes"] = service.crash_events(settings)
        except Exception:                             # the journal is a bonus, never break the dashboard
            log.exception("reading restarts from the journal failed")
            data["crashes"] = []
        self.app.call_from_thread(self._apply, data)

    def _apply(self, data: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        if "error" in data:
            self.query_one("#status", Static).update(f"[red]{escape(data['error'])}[/red]")
        else:
            st, vi = data["status"], data["versions"]
            colour = {"active": "green", "failed": "red", "not-installed": "yellow"}.get(st.active_state, "yellow")
            lines = [f"Service  [{colour}]{st.active_state}/{st.sub_state}[/{colour}]"
                     + (f"  since {escape(st.since)}" if st.running and st.since else "")]
            target = f"{vi.target or '?'} ({'pinned' if settings.pinned_build else vi.branch})"
            lines.append(f"Build    {escape(vi.installed or '-')}   target {escape(target)}"
                         + ("   [b yellow]update available[/b yellow]" if vi.update_available else ""))
            lines.append(f"Ports    {settings.port} udp+tcp (game, API)   {settings.reliable_port} tcp")
            lines.append(f"Players  max {settings.max_players}"
                         + (f"   memory limit {settings.memory_limit_gb} GB" if settings.memory_limit_gb else ""))
            self.query_one("#status", Static).update("\n".join(lines))
            self._running = st.running
        game: list[str] = []
        state = data.get("state")
        self._players = state.num_players if state else 0
        if state:
            paused = "  [yellow]paused[/yellow]" if state.is_paused else ""
            game += [f"Session    {escape(state.active_session or '-')}{paused}",
                     f"Players    {state.num_players}/{state.player_limit}",
                     f"Tick rate  {state.average_tick_rate:.1f}",
                     f"Tech tier  {state.tech_tier}",
                     f"Played     {format_duration(state.total_duration)}"]
            if not state.is_running:
                game.append("[yellow]no world loaded[/yellow]")
        elif data.get("api_error"):
            game.append(f"[red]API: {escape(data['api_error'])}[/red]")
        else:
            game.append("[dim]server not running[/dim]" if not self._running else "[dim]loading...[/dim]")
        self.query_one("#game", Static).update("\n".join(game))
        entries = [(ln[:19], f"[red]{escape(ln)}[/red]") for ln in data.get("crashes", [])]
        entries += [(ln[:19], escape(ln)) for ln in data["activity"]]
        entries.sort(key=lambda e: e[0])                       # both logs start with an ISO timestamp
        self.query_one("#activity", Static).update(
            "\n".join(text for _, text in entries[-15:]) or "[dim]nothing logged yet[/dim]")

    def _confirm_if_players(self, what: str, action: Callable[[], None]) -> None:
        if not self._players:
            action()
            return
        self.app.push_screen(ConfirmDialog(f"{self._players} player(s) online.\n{what} anyway?"),
                             lambda ok: action() if ok else None)

    @on(Button.Pressed, "#start")
    def _start(self) -> None:
        self.app.run_operation("Start server", ops.start_server, self.app.settings, self.app.user, quiet=True)

    @on(Button.Pressed, "#stop")
    def _stop(self) -> None:
        self._confirm_if_players("Stop", lambda: self.app.run_operation(
            "Stop server", ops.stop_server, self.app.settings, self.app.user, quiet=True))

    @on(Button.Pressed, "#restart")
    def _restart(self) -> None:
        self._confirm_if_players("Restart", lambda: self.app.run_operation(
            "Restart server", ops.restart_server, self.app.settings, self.app.user, quiet=True))

    @on(Button.Pressed, "#save")
    def _save(self) -> None:
        self.app.run_operation("Save game", ops.save_now, self.app.settings, self.app.user, quiet=True)

    @on(Button.Pressed, "#backup")
    def _backup(self) -> None:
        self.app.run_operation("Backup saves", ops.backup_saves, self.app.settings, self.app.user, quiet=True)
