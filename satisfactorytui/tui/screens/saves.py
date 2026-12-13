"""Saves: grouped by session, newest first. Load, save now, new game
(session name), upload from / download to your home, backup, restore backup, delete.

Load, Save now and New game need the running server (they use the API). Uploads
work either way (API when running, plain file copy when stopped).
"""

import logging
from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Static

from ... import api, config, ops, saves, service
from ..util import human_size, human_time
from ..widgets.dialogs import ChoiceDialog, ConfirmDialog, InputDialog
from ..widgets.file_picker import FilePickerScreen

log = logging.getLogger(__name__)

STARTING_CHOICES = [(api.RANDOM_LOCATION, "Random (picked when the world is created)")] + \
    [(name, f"{name}  -  {text}") for name, text in api.STARTING_LOCATIONS]


class SavesScreen(Screen):
    DEFAULT_CSS = """
    SavesScreen #hint { height: auto; padding: 0 1; }
    SavesScreen DataTable { height: 1fr; border: round $primary; }
    SavesScreen #buttons { height: auto; padding: 1 0; }
    SavesScreen Button { margin-right: 2; margin-bottom: 1; }
    """
    BINDINGS = [("r", "refresh", "Refresh")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="hint")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="buttons"):
            yield Button("Load", id="load", variant="primary")
            yield Button("Save now", id="save")
            yield Button("New game", id="newgame")
            yield Button("Upload", id="upload", variant="success")
            yield Button("Download", id="download")
            yield Button("Backup all", id="backup")
            yield Button("Restore backup", id="restore", variant="warning")
            yield Button("Delete", id="delete", variant="error")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#table", DataTable).add_columns("Session", "Save", "Size", "Modified", "Type")
        self.refresh_data()
        self.set_interval(5, self.refresh_data)       # autosaves appear while the server runs

    def action_refresh(self) -> None:
        self.refresh_data()

    def refresh_data(self) -> None:
        if not self.is_attached:
            return
        settings = self.app.settings
        table = self.query_one("#table", DataTable)
        keep = self._selected()
        table.clear()
        count = 0
        for session, group in saves.sessions(settings).items():
            for s in group:
                table.add_row(session, s.name, human_size(s.size), human_time(s.modified),
                              "autosave" if s.autosave else "save", key=s.name)
                count += 1
        if keep:
            for i, row_key in enumerate(table.rows):
                if row_key.value == keep:
                    table.move_cursor(row=i)
        self.query_one("#hint", Static).update(f"{count} save(s) in {settings.saves_dir}")

    def _selected(self) -> str | None:
        table = self.query_one("#table", DataTable)
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
        except Exception:
            return None

    def _need_selection(self) -> str | None:
        name = self._selected()
        if name is None:
            self.notify("Select a save first.", severity="warning")
        return name

    @on(Button.Pressed, "#load")
    def _load(self) -> None:
        name = self._need_selection()
        if name:
            app = self.app
            app.push_screen(
                ConfirmDialog(f"Load '{name}'?\nPlayers are disconnected while the world loads."),
                lambda yes: app.run_operation("Load save", ops.load_save, app.settings, app.user, name,
                                              quiet=True) if yes else None)

    @on(Button.Pressed, "#save")
    def _save_now(self) -> None:
        def got(name: str | None) -> None:
            if name is not None:
                self.app.run_operation("Save game", ops.save_now, self.app.settings, self.app.user, name, quiet=True)
        self.app.push_screen(InputDialog("Save name (empty = session name + time):",
                                         validator=lambda v: None if v == "" or config.is_valid_save_name(v)
                                         else "letters, digits, space, _ - . only"), got)

    @on(Button.Pressed, "#newgame")
    def _new_game(self) -> None:
        app = self.app

        def located(session: str, location: str | None) -> None:
            if location is None:
                return
            shown = "a random starting area" if location == api.RANDOM_LOCATION else location
            app.push_screen(
                ConfirmDialog(f"Create the new world '{session}' ({shown})?\nThe current game is saved first and "
                              "players are disconnected."),
                lambda yes: app.run_operation("New game", ops.new_game, app.settings, app.user, session, location)
                if yes else None)

        def named(session: str | None) -> None:
            if session:
                app.push_screen(ChoiceDialog("Starting area:", STARTING_CHOICES, selected=api.RANDOM_LOCATION),
                                lambda location: located(session, location))

        app.push_screen(InputDialog("Name of the new world (session):",
                                    validator=lambda v: None if config.is_valid_session_name(v)
                                    else "letters, digits, space, _ - (max 64)"), named)

    @on(Button.Pressed, "#upload")
    def _upload(self) -> None:
        app = self.app

        def picked(path: Path | None) -> None:
            if path is None:
                return
            app.last_dir = path.parent

            def run(load: bool) -> None:
                app.run_operation("Upload save", ops.upload_save, app.settings, app.user, path, load)

            if service.is_active(app.settings):
                app.push_screen(ConfirmDialog(f"Load '{path.stem}' right after uploading?"), lambda yes: run(bool(yes)))
            else:
                run(False)

        app.push_screen(FilePickerScreen(app.user, app.last_dir, (".sav",), title="Select a save file (.sav)"), picked)

    @on(Button.Pressed, "#download")
    def _download(self) -> None:
        name = self._need_selection()
        if name:
            def op():
                yield f"Saved to {ops.download_save(self.app.settings, self.app.user, name)}"
            self.app.run_operation("Download save", op, quiet=True)

    @on(Button.Pressed, "#backup")
    def _backup(self) -> None:
        self.app.run_operation("Backup saves", ops.backup_saves, self.app.settings, self.app.user, quiet=True)

    @on(Button.Pressed, "#restore")
    def _restore(self) -> None:
        app = self.app
        backups = {p.name: p for p in saves.list_backups(app.settings)}
        if not backups:
            self.notify("No backups yet.", severity="warning")
            return

        def got(name: str | None) -> None:
            if name:
                app.push_screen(
                    ConfirmDialog(f"Restore {name}?\nThe server is stopped for this; the current saves are "
                                  "backed up first."),
                    lambda yes: app.run_operation("Restore backup", ops.restore_backup, app.settings, app.user,
                                                  backups[name]) if yes else None)

        newest = list(backups)[:8]
        app.push_screen(InputDialog("Backup to restore (newest first):\n" + "\n".join(newest), default=newest[0],
                                    validator=lambda v: None if v in backups else "unknown backup"), got)

    @on(Button.Pressed, "#delete")
    def _delete(self) -> None:
        name = self._need_selection()
        if not name:
            return
        app = self.app

        def op():
            backup = ops.delete_save(app.settings, app.user, name)
            yield f"Deleted {name}; a backup is kept as {backup.name}"

        app.push_screen(ConfirmDialog(f"Delete the save '{name}'?\n(all saves are backed up first)"),
                        lambda yes: app.run_operation("Delete save", op, quiet=True) if yes else None)
