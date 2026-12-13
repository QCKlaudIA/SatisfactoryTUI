"""api.py against a local fake HTTPS server (self-signed cert, JSON envelope like the real one)."""

import json
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from satisfactorytui import api, config

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl needed for a test certificate")


def make_cert(directory, name="server"):
    cert, key = directory / f"{name}.pem", directory / f"{name}.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


class Fake:
    def __init__(self, tmp_path, name="server"):
        self.cert, self.key = make_cert(tmp_path, name)
        self.requests: list[dict] = []
        self.responses: dict[str, tuple[int, dict | bytes, dict]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                ctype = self.headers.get("Content-Type", "")
                doc = json.loads(body) if ctype.startswith("application/json") else {"raw": body}
                fake.requests.append({"doc": doc, "auth": self.headers.get("Authorization"), "ctype": ctype})
                function = doc.get("function", "multipart")
                status, payload, headers = fake.responses.get(function, (200, {"data": {}}, {}))
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.key)
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake(tmp_path):
    f = Fake(tmp_path)
    yield f
    f.close()


@pytest.fixture
def pinned(fake, settings, env, monkeypatch):
    monkeypatch.setattr(config, "API_CERT_FILE", env / "etc/server-cert.pem")
    settings.port = fake.port
    settings.api_token = "secret-token"
    api.fetch_and_pin_certificate(fake.port, config.API_CERT_FILE)
    return settings


def test_pin_returns_fingerprint_and_writes_pem(fake, env):
    path = env / "etc/cert.pem"
    fp = api.fetch_and_pin_certificate(fake.port, path)
    assert len(fp.split(":")) == 32
    assert path.read_text().startswith("-----BEGIN CERTIFICATE-----")
    assert api.pinned_fingerprint(path) == fp
    assert api.fetch_and_pin_certificate(fake.port, path) == fp          # same cert again: fine


def test_changed_certificate_is_refused_before_anything_is_sent(fake, pinned, tmp_path):
    other = Fake(tmp_path, "other")
    try:
        pinned.port = other.port
        with pytest.raises(api.CertificateChanged):
            api.server_state(pinned)
        assert other.requests == []                                       # token never left the machine
        with pytest.raises(api.CertificateChanged):
            api.fetch_and_pin_certificate(other.port, config.API_CERT_FILE)
        api.fetch_and_pin_certificate(other.port, config.API_CERT_FILE, replace=True)
        other.responses["QueryServerState"] = (200, {"data": {"serverGameState": {}}}, {})
        api.server_state(pinned)                                          # accepted after explicit re-pin
    finally:
        other.close()


def test_missing_pin_is_an_error(fake, settings, env, monkeypatch):
    monkeypatch.setattr(config, "API_CERT_FILE", env / "nope.pem")
    settings.port = fake.port
    with pytest.raises(api.ApiError, match="pinned"):
        api.server_state(settings)


def test_health_check_needs_no_pin_and_never_raises(fake, settings, env, monkeypatch):
    monkeypatch.setattr(config, "API_CERT_FILE", env / "nope.pem")
    settings.port = fake.port
    fake.responses["HealthCheck"] = (200, {"data": {"health": "healthy", "serverCustomData": ""}}, {})
    assert api.health_check(settings)
    assert fake.requests[0]["auth"] is None
    fake.responses["HealthCheck"] = (200, {"data": {"Health": "slow"}}, {})
    assert not api.health_check(settings)
    fake.close()
    assert not api.health_check(settings)


def test_server_state_parses_both_casings(fake, pinned):
    fake.responses["QueryServerState"] = (200, {"data": {"serverGameState": {
        "activeSessionName": "Base", "numConnectedPlayers": 2, "playerLimit": 4, "techTier": 5,
        "isGameRunning": True, "totalGameDuration": 3600, "isGamePaused": False, "averageTickRate": 29.5}}}, {})
    st = api.server_state(pinned)
    assert (st.active_session, st.num_players, st.player_limit, st.tech_tier) == ("Base", 2, 4, 5)
    assert st.is_running and not st.is_paused and st.average_tick_rate == 29.5 and st.total_duration == 3600
    assert fake.requests[-1]["auth"] == "Bearer secret-token"
    fake.responses["QueryServerState"] = (200, {"Data": {"ServerGameState": {"ActiveSessionName": "X"}}}, {})
    assert api.server_state(pinned).active_session == "X"


def test_error_response_and_stale_token(fake, pinned):
    fake.responses["SaveGame"] = (400, {"errorCode": "save_game_failed", "errorMessage": "disk full"}, {})
    with pytest.raises(api.ApiError, match="disk full") as exc:
        api.save_game(pinned, "snapshot")
    assert exc.value.code == "save_game_failed"
    fake.responses["SaveGame"] = (401, {"errorCode": "insufficient_scope"}, {})
    with pytest.raises(api.ApiError, match="log in again"):
        api.save_game(pinned, "snapshot")


def test_token_never_in_error_or_repr(fake, pinned):
    fake.responses["Shutdown"] = (500, b"<html>boom</html>", {})
    with pytest.raises(api.ApiError) as exc:
        api.shutdown(pinned)
    assert "secret-token" not in str(exc.value) and "secret-token" not in repr(api.client(pinned))


def test_claim_server_flow(fake, pinned):
    fake.responses["PasswordlessLogin"] = (200, {"data": {"authenticationToken": "initial"}}, {})
    fake.responses["ClaimServer"] = (200, {"data": {"authenticationToken": "admin-tok"}}, {})
    assert api.claim_server(pinned, " My Server ", "hunter2") == "admin-tok"
    first, second = fake.requests[-2:]
    assert first["doc"]["data"] == {"MinimumPrivilegeLevel": "InitialAdmin"} and first["auth"] is None
    assert second["auth"] == "Bearer initial"
    assert second["doc"]["data"] == {"ServerName": "My Server", "AdminPassword": "hunter2"}
    with pytest.raises(ValueError):
        api.claim_server(pinned, "x", "")


def test_password_login(fake, pinned):
    fake.responses["PasswordLogin"] = (200, {"data": {"AuthenticationToken": "t2"}}, {})
    assert api.password_login(pinned, "pw") == "t2"
    assert fake.requests[-1]["doc"]["data"] == {"MinimumPrivilegeLevel": "Administrator", "Password": "pw"}


def test_enumerate_sessions(fake, pinned):
    fake.responses["EnumerateSessions"] = (200, {"data": {"sessions": [
        {"sessionName": "A", "saveHeaders": [{"saveName": "A_autosave_0", "saveDateTime": "2026.12.01-10.00.00",
                                              "playDurationSeconds": 120}]},
        {"sessionName": "B", "saveHeaders": []}], "currentSessionIndex": 0}}, {})
    saves = api.enumerate_sessions(pinned)
    assert [(s.session, s.save_name, s.play_duration) for s in saves] == [("A", "A_autosave_0", 120)]


def test_options_merge_pending_and_stringify(fake, pinned):
    fake.responses["GetServerOptions"] = (200, {"data": {"ServerOptions": {"FG.AutosaveInterval": "300"},
                                                         "PendingServerOptions": {"FG.AutosaveInterval": "600"}}}, {})
    assert api.get_server_options(pinned) == {"FG.AutosaveInterval": "600"}
    api.apply_server_options(pinned, {"FG.DisableSeasonalEvents": True})
    assert fake.requests[-1]["doc"]["data"] == {"UpdatedServerOptions": {"FG.DisableSeasonalEvents": "True"}}


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", "", "a" * 200, "x\n"])
def test_save_names_are_validated(pinned, name):
    with pytest.raises(ValueError):
        api.delete_save(pinned, name)


def test_new_game_and_console(fake, pinned):
    import random
    used = api.create_new_game(pinned, "Fresh Start", skip_onboarding=True, rng=random.Random(1))
    assert used in [n for n, _ in api.STARTING_LOCATIONS]
    assert fake.requests[-1]["doc"]["data"] == {"NewGameData": {
        "SessionName": "Fresh Start", "MapName": api.DEFAULT_MAP_NAME, "StartingLocation": used, "bSkipOnboarding": True, "SkipOnboarding": True,
        "AdvancedGameSettings": {}, "GameModeSettings": {}, "CustomOptionsOnlyForModding": {}}}
    fake.responses["RunCommand"] = (200, {"data": {"CommandResult": "ok\n"}}, {})
    assert api.run_command(pinned, " server.x ") == "ok\n"
    with pytest.raises(ValueError):
        api.run_command(pinned, "a\nb")
    with pytest.raises(ValueError):
        api.create_new_game(pinned, "bad/name")


def test_empty_204_response(fake, pinned):
    fake.responses["Shutdown"] = (204, b"", {})
    api.shutdown(pinned)


def test_download_and_upload(fake, pinned, tmp_path):
    fake.responses["DownloadSaveGame"] = (200, b"SAVEDATA", {"Content-Disposition": 'attachment; filename="x.sav"'})
    dest = tmp_path / "x.sav"
    assert api.client(pinned).download("DownloadSaveGame", {"SaveName": "x"}, dest).read_bytes() == b"SAVEDATA"
    fake.responses["DownloadSaveGame"] = (400, {"errorCode": "file_not_found"}, {})
    with pytest.raises(api.ApiError):
        api.client(pinned).download("DownloadSaveGame", {"SaveName": "y"}, tmp_path / "y.sav")
    assert not (tmp_path / "y.sav").exists() and not list(tmp_path.glob(".y.sav*"))

    src = tmp_path / "up.sav"
    src.write_bytes(b"\x00" * 200_000)
    api.client(pinned).upload("UploadSaveGame", {"SaveName": "up", "LoadSaveGame": False}, src)
    req = fake.requests[-1]
    assert req["ctype"].startswith("multipart/form-data; boundary=")
    raw = req["doc"]["raw"]
    assert b'name="data"' in raw and b'"SaveName": "up"' in raw and b'name="saveGameFile"; filename="up.sav"' in raw
    assert len(raw) > 200_000


def test_generate_api_token(fake, pinned):
    fake.responses["RunCommand"] = (200, {"data": {"CommandResult": "Token generated:\neyJwbCI6IkFQSVRva2VuIn0=.0A1b2C3d\n"}}, {})
    assert api.generate_api_token(pinned) == "eyJwbCI6IkFQSVRva2VuIn0=.0A1b2C3d"
    assert fake.requests[-1]["doc"]["data"] == {"Command": "server.GenerateAPIToken"}
    fake.responses["RunCommand"] = (200, {"data": {"CommandResult": "no token here"}}, {})
    with pytest.raises(api.ApiError):
        api.generate_api_token(pinned)


def test_random_starting_location_is_picked_in_python(fake, pinned):
    import random
    names = {n for n, _ in api.STARTING_LOCATIONS}
    assert api.resolve_starting_location("Rocky Desert") == "Rocky Desert"
    assert api.resolve_starting_location("random", random.Random(3)) in names
    assert {api.resolve_starting_location("", random.Random(i)) for i in range(40)} == names
    with pytest.raises(ValueError):
        api.resolve_starting_location("Atlantis")
    api.create_new_game(pinned, "A", "Dune Desert")
    assert fake.requests[-1]["doc"]["data"]["NewGameData"]["StartingLocation"] == "Dune Desert"
    api.create_new_game(pinned, "B", "random")
    assert fake.requests[-1]["doc"]["data"]["NewGameData"]["StartingLocation"] in names
    with pytest.raises(ValueError):
        api.create_new_game(pinned, "C", "Atlantis")


def test_error_shows_request_response_and_hides_secrets(fake, pinned, caplog):
    fake.responses["CreateNewGame"] = (400, {"errorCode": "bad_request",
                                              "errorMessage": "unable to import json object into FGServerNewGame",
                                              "errorData": {"property": "NewGameData"}}, {})
    with caplog.at_level("WARNING", logger="satisfactorytui.api"):
        with pytest.raises(api.ApiError) as exc:
            api.create_new_game(pinned, "Fresh", "Rocky Desert")
    text = str(exc.value)
    assert "CreateNewGame: unable to import json object" in text and "bad_request, HTTP 400" in text
    assert '"property": "NewGameData"' in text                      # errorData
    assert '"SessionName": "Fresh"' in text and '"StartingLocation": "Rocky Desert"' in text   # what we sent
    assert "response (HTTP 400)" in text and exc.value.status == 400
    assert "SessionName" in exc.value.detail and "SessionName" in caplog.text
    # secrets never appear in output or logs
    fake.responses["PasswordLogin"] = (400, {"errorCode": "wrong_password"}, {})
    with caplog.at_level("WARNING", logger="satisfactorytui.api"):
        with pytest.raises(api.ApiError) as exc2:
            api.password_login(pinned, "hunter2-secret")
    assert "hunter2-secret" not in str(exc2.value) and "hunter2-secret" not in caplog.text
    assert "secret-token" not in str(exc2.value) and "secret-token" not in caplog.text
    assert '"Password": "***"' in str(exc2.value)


def test_redact():
    assert api.redact({"a": {"AdminPassword": "x", "n": [{"password": "y", "k": 1}]}}) == \
        {"a": {"AdminPassword": "***", "n": [{"password": "***", "k": 1}]}}


def test_new_game_adds_fields_the_server_asks_for(fake, pinned):
    fake.responses["CreateNewGame"] = (400, {"errorCode": "bad_request", "errorMessage": 'missing value "FutureThing"'}, {})
    original = fake.responses

    # first call fails, then the fake accepts: flip the response after the first request
    class Flip(dict):
        def get(self, key, default=None):
            value = dict.get(self, key, default)
            if key == "CreateNewGame" and any(r["doc"].get("function") == "CreateNewGame" for r in fake.requests[:-1]):
                return (200, {"data": {}}, {})
            return value
    fake.responses = Flip(original)
    api.create_new_game(pinned, "Retry")
    calls = [r["doc"]["data"]["NewGameData"] for r in fake.requests if r["doc"].get("function") == "CreateNewGame"]
    assert len(calls) == 2 and "FutureThing" not in calls[0] and calls[1]["FutureThing"] == {}


def test_new_game_gives_up_on_repeated_or_other_errors(fake, pinned):
    fake.responses["CreateNewGame"] = (400, {"errorCode": "bad_request", "errorMessage": 'missing value "GameModeSettings"'}, {})
    with pytest.raises(api.ApiError, match="GameModeSettings"):          # already sent: no endless loop
        api.create_new_game(pinned, "X")
    n = len([r for r in fake.requests if r["doc"].get("function") == "CreateNewGame"])
    assert n == 1
    fake.responses["CreateNewGame"] = (400, {"errorCode": "bad_request", "errorMessage": "something else"}, {})
    with pytest.raises(api.ApiError, match="something else"):
        api.create_new_game(pinned, "X")
