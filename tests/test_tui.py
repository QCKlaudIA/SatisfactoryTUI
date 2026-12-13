"""Headless smoke test of the TUI shell and the dashboard (Textual's test pilot)."""

import asyncio

from satisfactorytui import api, installer, service
from satisfactorytui.tui import app as tui_app
from satisfactorytui.tui.screens import dashboard


def _patch(monkeypatch, running=True, state=None, calls=None):
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus(
        "loaded", "active" if running else "inactive", "running" if running else "dead", "today", 1))
    monkeypatch.setattr(installer, "version_info", lambda s: installer.VersionInfo("17839201", "public", "17900000", True, []))
    monkeypatch.setattr(installer, "is_installed", lambda s: True)
    monkeypatch.setattr(service, "crash_events", lambda s: ["2026-12-01T10:00:00 server crashed: exit status 137"])
    monkeypatch.setattr(api, "server_state", lambda s: state or api.ServerState("Base One", 3, 4, 5, True, False, 29.5, 7380))


def _text(widget) -> str:
    return str(widget.render())


def test_dashboard_shows_state(settings, user, env, monkeypatch):
    _patch(monkeypatch)

    async def go():
        app = tui_app.SatisfactoryTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.5)
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen
            game, status, activity = (_text(screen.query_one(i)) for i in ("#game", "#status", "#activity"))
            assert "Base One" in game and "3/4" in game and "29.5" in game and "2h 03m" in game
            assert "update available" in status and "17839201" in status
            assert "exit status 137" in activity
            await pilot.press("m")                                  # not written yet: a notice, no crash
            assert isinstance(app.screen, dashboard.DashboardScreen)
    asyncio.run(go())


def test_dashboard_when_stopped_and_api_error(settings, user, env, monkeypatch):
    _patch(monkeypatch, running=False)

    async def go():
        app = tui_app.SatisfactoryTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.5)
            await app.workers.wait_for_complete()
            assert "server not running" in _text(app.screen.query_one("#game"))
    asyncio.run(go())
    _patch(monkeypatch, running=True)

    def boom(s):
        raise api.ApiError("admin token invalid")
    monkeypatch.setattr(api, "server_state", boom)

    async def go2():
        app = tui_app.SatisfactoryTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.5)
            await app.workers.wait_for_complete()
            assert "admin token invalid" in _text(app.screen.query_one("#game"))
    asyncio.run(go2())


def test_quiet_operation_toasts_and_failure_opens_dialog(settings, user, env, monkeypatch):
    _patch(monkeypatch)

    async def go():
        app = tui_app.SatisfactoryTUI(settings, user)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.3)
            app.run_operation("Ok op", lambda: ["note one"], quiet=True)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert any("note one" in n.message for n in app._notifications)

            def fail():
                raise RuntimeError("kaboom")
            app.run_operation("Bad op", fail, quiet=True)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert type(app.screen).__name__ == "ProgressLogDialog"
    asyncio.run(go())


# --- the other screens -------------------------------------------------------------------------
import struct

from satisfactorytui import ops, podman, users
from satisfactorytui.tui.screens import saves as saves_screen, server as server_screen, settings as settings_screen


def _sav(session):
    def fs(t):
        return struct.pack("<i", len(t) + 1) + t.encode() + b"\0"
    return struct.pack("<iii", 14, 46, 1) + fs("Persistent_Level") + fs("") + fs(session)


def _run(app_factory, body):
    async def go():
        app = app_factory()
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.3)
            await body(app, pilot)
    asyncio.run(go())


def test_navigation_and_saves_screen(settings, user, env, monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(podman, "list_images", lambda n: [])
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: ["2026-12-01T10:00:00 host x: started"])
    monkeypatch.setattr(api, "get_server_options", lambda s: {"FG.AutosaveInterval": "300"})
    monkeypatch.setattr(users, "list_tui_users", lambda: ["jay"])
    (settings.saves_dir / "Base_autosave_0.sav").write_bytes(_sav("Base"))
    (settings.saves_dir / "Base_manual.sav").write_bytes(_sav("Base"))

    async def body(app, pilot):
        await pilot.press("w")
        await pilot.pause(0.3)
        assert isinstance(app.screen, saves_screen.SavesScreen)
        table = app.screen.query_one("#table")
        assert table.row_count == 2 and app.screen._selected() in ("Base_autosave_0", "Base_manual")
        await pilot.press("s")
        await pilot.pause(0.5)
        await app.workers.wait_for_complete()
        assert isinstance(app.screen, server_screen.ServerScreen)
        assert "17839201" in _text(app.screen.query_one("#info"))
        await pilot.press("c")
        await pilot.pause(0.5)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, settings_screen.SettingsScreen)
        assert app.screen.query_one("#f-port").value == "7777"
        assert app.screen.query_one("#options").row_count == 1
        await pilot.press("m")
        assert isinstance(app.screen, settings_screen.SettingsScreen)       # mods: only a notice
    _run(lambda: tui_app.SatisfactoryTUI(settings, user), body)


def test_settings_container_save_validates(settings, user, env, monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(api, "get_server_options", lambda s: {})
    monkeypatch.setattr(users, "list_tui_users", lambda: [])
    seen = {}
    monkeypatch.setattr(ops, "update_tool_settings", lambda s, u, ch: seen.update(ch) or [])

    async def body(app, pilot):
        await pilot.press("c")
        await pilot.pause(0.5)
        screen = app.screen
        screen.query_one("#f-max_players").value = "16"
        screen.query_one("#f-port").value = "x"
        screen.query_one("#save-container").press()
        await pilot.pause()
        assert "enter a number" in _text(screen.query_one("#container-error")) and not seen
        screen.query_one("#f-port").value = "7777"
        screen.query_one("#save-container").press()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert seen == {"max_players": 16}
    _run(lambda: tui_app.SatisfactoryTUI(settings, user), body)


def test_set_password_cli(settings, user, env, monkeypatch):
    from satisfactorytui import __main__ as cli
    got = {}
    monkeypatch.setattr(cli, "_prompt", lambda label, hidden=False: "client-pw")
    monkeypatch.setattr(ops, "set_client_password", lambda s, u, pw: got.update(pw=pw))
    args = cli._build_parser().parse_args(["set-password", "client"])
    cli._cmd_set_password(settings, user, args)
    assert got == {"pw": "client-pw"}


def test_new_game_asks_for_starting_area(settings, user, env, monkeypatch):
    _patch(monkeypatch)
    seen = {}
    monkeypatch.setattr(ops, "new_game", lambda s, u, session, loc: seen.update(session=session, loc=loc) or iter([]))

    async def body(app, pilot):
        await pilot.press("w")
        await pilot.pause(0.3)
        app.screen.query_one("#newgame").press()
        await pilot.pause()
        app.screen.query_one("#value").value = "Fresh"
        await pilot.press("enter")
        await pilot.pause()
        assert type(app.screen).__name__ == "ChoiceDialog"
        options = app.screen.query_one("#choices")
        assert options.option_count == 5 and options.highlighted == 0        # random first and preselected
        await pilot.press("down", "down", "enter")                           # Rocky Desert
        await pilot.pause()
        app.screen.query_one("#yes").press()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert seen == {"session": "Fresh", "loc": "Rocky Desert"}
    _run(lambda: tui_app.SatisfactoryTUI(settings, user), body)
