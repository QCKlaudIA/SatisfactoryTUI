import pytest

from satisfactorytui import service
from satisfactorytui.system import CommandResult


def test_render_quadlet(settings):
    text = service.render_quadlet(settings, 992, 992)
    assert "Image=localhost/satisfactorytui/satisfactory:public-17839201" in text
    assert "User=992:992" in text and "Pull=never" in text
    assert f"Volume={settings.home_dir}:/satisfactory:Z" in text
    assert f"Volume={settings.mods_dir}:/opt/satisfactory/FactoryGame/Mods:Z" in text
    assert 'Environment="MAX_PLAYERS=4" "PORT=7777" "RELIABLE_PORT=8888"' in text
    for port in ("7777:7777/udp", "7777:7777/tcp", "8888:8888/tcp"):
        assert f"PublishPort={port}" in text
    assert "127.0.0.1" not in text                       # the API port is public on purpose
    assert "PodmanArgs" not in text
    assert "StartLimitBurst=5" in text and "Restart=on-failure" in text
    assert "DropCapability=ALL" in text and "NoNewPrivileges=true" in text


def test_render_quadlet_memory_limit_and_custom_ports(settings):
    settings.memory_limit_gb = 16
    settings.port, settings.reliable_port = 7788, 8899
    text = service.render_quadlet(settings, 992, 992)
    assert "PodmanArgs=--memory=16g" in text
    assert "PublishPort=7788:7788/udp" in text and "PublishPort=8899:8899/tcp" in text


def test_render_quadlet_refuses(settings):
    with pytest.raises(ValueError):
        service.render_quadlet(settings, 0, 0)
    settings.installed_build = ""
    with pytest.raises(ValueError):
        service.render_quadlet(settings, 992, 992)
    settings.installed_build = "1"
    settings.service_name = "bad name\n[Service]"
    with pytest.raises(ValueError):
        service.render_quadlet(settings, 992, 992)


def test_stop_save_name():
    assert service._stop_save_name("My Factory!") == "My_Factory_stop"
    assert service._stop_save_name("???") == "session_stop"


def test_stop_saves_then_shuts_down(settings, monkeypatch):
    settings.api_token = "tok"
    calls = []
    monkeypatch.setattr(service, "is_active", lambda s: not any(c[0] == "shutdown" for c in calls))
    monkeypatch.setattr(service.api, "server_state", lambda s: service.api.ServerState("Base One", 0, 4, 3, True, False, 30.0, 10))
    monkeypatch.setattr(service.api, "save_game", lambda s, name: calls.append(("save", name)))
    monkeypatch.setattr(service.api, "shutdown", lambda s: calls.append(("shutdown",)))
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    monkeypatch.setattr(service.system, "run", lambda cmd, **kw: calls.append(("systemctl-stop", cmd)) or CommandResult(0, "", ""))
    service.stop(settings)
    assert [c[0] for c in calls] == ["save", "shutdown", "systemctl-stop"]
    assert calls[0][1] == "Base_One_stop"


def test_stop_falls_back_to_systemctl_when_api_fails(settings, monkeypatch):
    settings.api_token = "tok"
    ran = []
    monkeypatch.setattr(service, "is_active", lambda s: True)
    def boom(s):
        raise service.api.ApiError("down")
    monkeypatch.setattr(service.api, "server_state", boom)
    monkeypatch.setattr(service.system, "run", lambda cmd, **kw: ran.append(cmd) or CommandResult(0, "", ""))
    service.stop(settings)
    assert ran == [["systemctl", "stop", settings.unit_name]]


def test_crash_events(settings, monkeypatch):
    lines = [
        "2026-12-01T10:00:00+0100 host satisfactory[1]: LogInit: Error: out of memory",
        "2026-12-01T10:00:01+0100 host systemd[1]: satisfactory.service: Main process exited, code=exited, status=137/n/a",
        "2026-12-01T10:00:01+0100 host systemd[1]: satisfactory.service: Failed with result 'exit-code'.",
        "2026-12-01T10:00:16+0100 host systemd[1]: satisfactory.service: Scheduled restart job, restart counter is at 1.",
    ]
    monkeypatch.setattr(service, "journal", lambda s, n=200, since=None: lines)
    out = service.crash_events(settings)
    assert len(out) == 1
    assert "exit status 137/n/a" in out[0] and "restart #1" in out[0] and "out of memory" in out[0]


def test_wait_ready(settings, monkeypatch):
    seq = iter([False, False, True])
    monkeypatch.setattr(service.api, "health_check", lambda s: next(seq))
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "active", "running", "", 1))
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    assert service.wait_ready(settings, timeout=60)
    monkeypatch.setattr(service, "status", lambda s: service.ServiceStatus("loaded", "failed", "failed", "", None))
    assert not service.wait_ready(settings, timeout=60)
