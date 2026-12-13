import os

import pytest

from satisfactorytui import api, config, installer, ops, podman, service, steam, system, users


@pytest.fixture
def fakes(settings, env, monkeypatch):
    """Everything that would touch podman/systemd/the network, recorded in `calls`."""
    calls: list = []
    monkeypatch.setattr(config, "API_CERT_FILE", env / "etc/cert.pem")
    monkeypatch.setattr(installer, "check_prerequisites",
                        lambda: installer.PrereqReport(True, "5.0", True, True, True, 100, 16, ["note"]))
    monkeypatch.setattr(users, "create_service_user", lambda n, d: users.ServiceAccount(n, os.getuid(), os.getgid()))
    monkeypatch.setattr(users, "get_service_account", lambda n: users.ServiceAccount(n, os.getuid(), os.getgid()))
    monkeypatch.setattr(installer, "prepare_data_dir", lambda s, u, g: calls.append("dirs"))
    monkeypatch.setattr(podman, "ensure_helper_images", lambda: iter(["helpers"]))
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    monkeypatch.setattr(podman, "build_image", lambda name, b, force=False: iter([f"build {b.build_id}"]))
    monkeypatch.setattr(steam, "latest_build", lambda branch="public": steam.BuildInfo(branch, "17900000", 1))
    monkeypatch.setattr(service, "install_unit", lambda s, u, g: calls.append("unit") or True)
    monkeypatch.setattr(service, "start", lambda s: calls.append("start"))
    monkeypatch.setattr(service, "wait_ready", lambda s, **kw: True)
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(api, "fetch_and_pin_certificate", lambda port, f, replace=False: "AA:BB")
    monkeypatch.setattr(api, "enumerate_sessions", lambda s: [])
    monkeypatch.setattr(api, "create_new_game",
                        lambda s, name, loc="random", **k: calls.append(("world", name, loc)) or "Rocky Desert")
    monkeypatch.setattr(api, "claim_server", lambda s, n, p: calls.append(("claim", n)) or "login-token")
    monkeypatch.setattr(api, "generate_api_token",
                        lambda s: calls.append(("gen", s.api_token)) or "app-token.0abc")
    settings.installed_build = ""
    return calls


def test_install_flow_stores_only_app_token(settings, user, fakes):
    out = list(installer.install(settings, user, "My Server!", "correct horse"))
    assert fakes == ["dirs", "unit", "start", ("claim", "My Server!"), ("gen", "login-token"), ("world", "My Server", "random")]
    assert settings.api_token == "app-token.0abc" and settings.installed_build == "17900000"
    assert config.load_settings(config.CONFIG_FILE).api_token == "app-token.0abc"
    text = "\n".join(out)
    assert "correct horse" not in text and "login-token" not in text and "app-token" not in text
    assert "AA:BB" in text
    audit = config.LOG_FILE.read_text()
    assert "correct horse" not in audit and "app-token" not in audit and "install" in audit


def test_install_already_claimed_logs_in(settings, user, fakes, monkeypatch):
    def claimed(s, n, p):
        raise api.ApiError("claimed", "server_claimed")
    monkeypatch.setattr(api, "claim_server", claimed)
    monkeypatch.setattr(api, "password_login", lambda s, p: "pw-login-token")
    list(installer.install(settings, user, "S", "correct horse"))
    assert ("gen", "pw-login-token") in fakes


def test_install_does_not_recreate_existing_world(settings, user, fakes, monkeypatch):
    monkeypatch.setattr(api, "enumerate_sessions", lambda s: [api.SaveInfo("S", "S_autosave_0", "", 1)])
    list(installer.install(settings, user, "S", "correct horse"))
    assert not any(isinstance(c, tuple) and c[0] == "world" for c in fakes)


@pytest.mark.parametrize("name,pw", [("", "longenough"), ("S", "short")])
def test_install_validates_input(settings, user, fakes, name, pw):
    with pytest.raises(ValueError):
        list(installer.install(settings, user, name, pw))


def test_install_stops_when_prerequisites_fail(settings, user, fakes, monkeypatch):
    monkeypatch.setattr(installer, "check_prerequisites",
                        lambda: installer.PrereqReport(False, "", False, True, True, 100, 16, ["no podman"]))
    gen = installer.install(settings, user, "S", "correct horse")
    with pytest.raises(system.CommandError):
        list(gen)
    assert "start" not in fakes


def test_version_info(settings, monkeypatch):
    monkeypatch.setattr(steam, "latest_build", lambda b="public": steam.BuildInfo(b, "17900000", 1))
    monkeypatch.setattr(podman, "list_images", lambda n: [])
    assert installer.version_info(settings).update_available            # 17839201 -> 17900000
    settings.installed_build = "17900000"
    assert not installer.version_info(settings).update_available
    settings.pinned_build = "17000000"
    assert installer.version_info(settings).target == "17000000"

    def down(b="public"):
        raise steam.SteamError("offline")
    monkeypatch.setattr(steam, "latest_build", down)
    settings.pinned_build = ""
    vi = installer.version_info(settings)
    assert vi.target == "" and not vi.update_available


def test_pinned_build_without_image_is_refused(settings, monkeypatch):
    monkeypatch.setattr(steam, "latest_build", lambda b="public": steam.BuildInfo(b, "17900000", 1))
    monkeypatch.setattr(podman, "image_exists", lambda ref: False)
    settings.pinned_build = "17000000"
    with pytest.raises(system.CommandError, match="pinned"):
        installer._resolve_build(settings)


def test_update_up_to_date_and_players_skip(settings, user, fakes, monkeypatch):
    service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
    service.quadlet_path(settings).write_text("x")
    settings.installed_build = "17900000"
    config.save_settings(settings)
    assert list(installer.update(settings, user))[-1].startswith("Already up to date")
    settings.installed_build = "17839201"
    config.save_settings(settings)
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(api, "server_state", lambda s: api.ServerState("S", 2, 4, 1, True, False, 30.0, 1))
    out = list(installer.update(settings, user, only_if_no_players=True))
    assert any("2 player(s) online" in line for line in out)
    assert settings.installed_build == "17839201"                      # untouched


def test_update_full_run(settings, user, fakes, monkeypatch):
    settings.installed_build = "17839201"
    service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
    service.quadlet_path(settings).write_text("x")
    config.save_settings(settings)
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(service, "stop", lambda s, save_first=True: fakes.append("stop"))
    monkeypatch.setattr(api, "server_state", lambda s: api.ServerState("S", 0, 4, 1, True, False, 30.0, 1))
    monkeypatch.setattr(podman, "prune_old_images", lambda *a: [])
    out = list(installer.update(settings, user))
    assert fakes[-3:] == ["stop", "unit", "start"] and settings.installed_build == "17900000"
    assert out[-1] == "Server is running build 17900000"


def test_update_failure_points_to_rollback(settings, user, fakes, monkeypatch):
    settings.installed_build = "17839201"
    service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
    service.quadlet_path(settings).write_text("x")
    config.save_settings(settings)
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(service, "stop", lambda s, save_first=True: None)
    monkeypatch.setattr(service, "wait_ready", lambda s, **kw: False)
    monkeypatch.setattr(api, "server_state", lambda s: api.ServerState("S", 0, 4, 1, True, False, 30.0, 1))
    with pytest.raises(system.CommandError, match="Rollback"):
        list(installer.update(settings, user))


def test_set_version_policy(settings, user):
    config.save_settings(settings)
    assert installer.set_version_policy(settings, user, "experimental", "")
    assert config.load_settings().branch == "experimental"
    with pytest.raises(ValueError):
        installer.set_version_policy(settings, user, "beta", "")
    with pytest.raises(ValueError):
        installer.set_version_policy(settings, user, "public", "12x")


def test_prereq_memory_warning_and_reboot_check(monkeypatch):
    monkeypatch.setattr(podman, "podman_available", lambda: True)
    monkeypatch.setattr(podman, "podman_version", lambda: "5.0.0")
    monkeypatch.setattr(system, "command_exists", lambda n: True)
    monkeypatch.setattr(installer, "_memory_gb", lambda: 8.0)
    monkeypatch.setattr(installer, "_kernel_modules_present", lambda: False)
    monkeypatch.setattr(podman, "_free_gb", lambda p: 100.0)
    report = installer.check_prerequisites()
    assert not report.ok and not report.bridge_ok
    assert any("Reboot" in m for m in report.messages)
    assert any("memory limit" in m for m in report.messages)


# --- ops -----------------------------------------------------------------------------------
def test_update_tool_settings(settings, user, fakes):
    config.save_settings(settings)
    service.quadlet_path(settings).parent.mkdir(parents=True, exist_ok=True)
    service.quadlet_path(settings).write_text("x")
    notes = ops.update_tool_settings(settings, user, {"port": 7788, "memory_limit_gb": 16})
    assert "unit" in fakes and any("Restart" in n for n in notes) and any("firewall" in n for n in notes)
    assert config.load_settings().port == 7788
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"api_token": "x"})
    with pytest.raises(ValueError):
        ops.update_tool_settings(settings, user, {"port": 80})
    assert config.load_settings().port == 7788 and settings.port == 7788          # rolled back


def test_set_admin_password_stores_fresh_token(settings, user, fakes, monkeypatch):
    config.save_settings(settings)
    monkeypatch.setattr(service, "is_active", lambda s: True)
    monkeypatch.setattr(api, "set_admin_password", lambda s, p: "old-token")
    monkeypatch.setattr(api, "password_login", lambda s, p: "new-login")
    ops.set_admin_password(settings, user, "a-new-password")
    assert ("gen", "new-login") in fakes and settings.api_token == "app-token.0abc"
    with pytest.raises(ValueError):
        ops.set_admin_password(settings, user, "short")
    assert "a-new-password" not in config.LOG_FILE.read_text()


def test_ops_need_running_server(settings, user, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: False)
    with pytest.raises(system.CommandError, match="running"):
        ops.save_now(settings, user)
    with pytest.raises(system.CommandError, match="running"):
        ops.console_command(settings, user, "x")


def test_mod_ops_say_not_implemented(settings, user):
    with pytest.raises(system.CommandError, match="phase 5"):
        ops.install_mod(settings, user, "X")
