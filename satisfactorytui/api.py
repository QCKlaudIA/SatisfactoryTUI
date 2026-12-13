"""Client for the Satisfactory Dedicated Server HTTPS API (replaces RCON).

POST https://127.0.0.1:<port>/api/v1  {"function": "...", "data": {...}}
Authorization: Bearer <token>. The server uses a self-signed certificate:
on first contact its certificate is saved to config.API_CERT_FILE and every
later connection must present the same one (trust on first use; a changed
cert is reported, never silently accepted). The comparison happens right
after the TLS handshake, before any request (and so any token) is sent.

Token handling:
- A fresh server is unclaimed. install() calls PasswordlessLogin with
  privilege InitialAdmin, then ClaimServer(name, admin password) which
  returns an admin token -> settings.api_token (config.json, mode 0600).
- If the token stops working (server re-claimed, token revoked), the
  Settings screen offers "log in with admin password" (PasswordLogin),
  password asked with hidden input and never stored.
- The token is never logged or shown.

Function names and field names follow the official docs
(CommunityResources/DedicatedServerAPIDocs.md, mirrored on the Satisfactory
wiki "Dedicated servers/HTTPS API"). The docs and the real server disagree
on key casing in places, so responses are read case-insensitively and
requests use the documented PascalCase. VERIFY against a real server.
"""

import hashlib
import http.client
import json
import logging
import os
import random
import re
import socket
import ssl
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config
from .config import Settings

log = logging.getLogger(__name__)

API_PATH = "/api/v1"
MAX_MISSING_FIELD_RETRIES = 4
_MISSING_FIELD_RE = re.compile(r'missing (?:value|parameter|field|property)\D{0,12}"([A-Za-z_][A-Za-z0-9_]*)"', re.I)
_SECRET_KEYS = {"password", "adminpassword", "authenticationtoken", "token"}

# Starting areas of the base map (display name used as the API value; VERIFY the exact strings
# the server accepts, the docs list no allowed values). RANDOM_LOCATION is resolved in Python.
RANDOM_LOCATION = "random"
# MapName must be present (leaving the key out gives "missing MapName"). An empty string means
# "the default level": the community OpenAPI sample (satisfactory-oas) sends "" for it, and a
# guessed package path would fail if wrong. VERIFY; if the server wants a path, set it here.
DEFAULT_MAP_NAME = ""
STARTING_LOCATIONS: tuple[tuple[str, str], ...] = (
    ("Grass Fields", "Ideal for first-time pioneers"),
    ("Rocky Desert", "Suitable for first-time pioneers"),
    ("Northern Forest", "Good for more experienced pioneers"),
    ("Dune Desert", "Recommended for advanced pioneers"),
)


def resolve_starting_location(choice: str, rng: random.Random | None = None) -> str:
    """'' or 'random' -> one of the known areas picked here; a known name is kept as is."""
    names = [name for name, _ in STARTING_LOCATIONS]
    if choice in ("", RANDOM_LOCATION):
        return (rng or random.SystemRandom()).choice(names)
    if choice not in names:
        raise ValueError(f"unknown starting location {choice!r}")
    return choice
_CHUNK = 64 * 1024


class ApiError(RuntimeError):
    """errorCode/errorMessage from the server, or a transport problem."""
    def __init__(self, message: str, code: str = "", status: int = 0, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.status = status          # HTTP status, 0 for transport problems
        self.detail = detail          # request and raw response (secrets removed), also in the app log


class CertificateChanged(ApiError):
    """The server presented a different certificate than the pinned one."""


@dataclass
class ServerState:
    active_session: str
    num_players: int
    player_limit: int
    tech_tier: int
    is_running: bool
    is_paused: bool
    average_tick_rate: float
    total_duration: int


@dataclass
class SaveInfo:
    session: str
    save_name: str
    save_time: str
    play_duration: int


# --- response helpers --------------------------------------------------------
def pick(data: Any, *names: str, default: Any = None) -> Any:
    """Case-insensitive dict lookup (the docs and the server disagree on key casing)."""
    if not isinstance(data, dict):
        return default
    lowered = {str(k).lower(): v for k, v in data.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def redact(value: Any) -> Any:
    """Copy of a request payload without passwords and tokens (for error output and logs)."""
    if isinstance(value, dict):
        return {k: "***" if str(k).lower() in _SECRET_KEYS else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def fingerprint(der: bytes) -> str:
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


# --- certificate -------------------------------------------------------------
def _unverified_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE         # trust is decided by comparing with the pinned cert
    return ctx


def _fetch_der(port: int, timeout: float = 10.0) -> bytes:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
            with _unverified_context().wrap_socket(raw) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError) as exc:
        raise ApiError(f"cannot reach the server on port {port}: {exc}") from exc
    if not der:
        raise ApiError("the server presented no certificate")
    return der


def _read_pinned_der(cert_file: Path) -> bytes:
    try:
        return ssl.PEM_cert_to_DER_cert(Path(cert_file).read_text())
    except (OSError, ValueError) as exc:
        raise ApiError(f"no pinned server certificate ({cert_file}); "
                       "the certificate is pinned during install, or in Settings > API") from exc


def _atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cert-", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch_and_pin_certificate(port: int, cert_file: Path, replace: bool = False) -> str:
    """Save the server's certificate on first use; returns its SHA-256 fingerprint for the user.

    A different certificate than the pinned one raises CertificateChanged unless
    replace=True (an admin confirmed, e.g. after the data directory was wiped).
    """
    der = _fetch_der(port)
    cert_file = Path(cert_file)
    if cert_file.exists() and not replace:
        try:
            pinned = _read_pinned_der(cert_file)
        except ApiError:
            pinned = b""
        if pinned and pinned != der:
            raise CertificateChanged(
                f"the server certificate changed (pinned {fingerprint(pinned)[:23]}..., "
                f"now {fingerprint(der)[:23]}...); accept it only if you reinstalled the server")
    _atomic_write(cert_file, ssl.DER_cert_to_PEM_cert(der), 0o644)
    return fingerprint(der)


def pinned_fingerprint(cert_file: Path | None = None) -> str:
    """Fingerprint of the pinned certificate, '' if none."""
    try:
        return fingerprint(_read_pinned_der(cert_file or config.API_CERT_FILE))
    except ApiError:
        return ""


# --- client ------------------------------------------------------------------
class ApiClient:
    """cert_file=None means unpinned: only for HealthCheck and for fetching the
    certificate (nothing secret is sent). Everything else uses a pinned client."""

    def __init__(self, port: int, token: str = "", cert_file: Path | None = None, timeout: float = 10.0):
        self.port = port
        self._token = token
        self.cert_file = Path(cert_file) if cert_file else None
        self.timeout = timeout

    def __repr__(self) -> str:                          # never leak the token into logs/tracebacks
        return f"ApiClient(port={self.port}, token={'set' if self._token else 'none'})"

    def _connect(self) -> http.client.HTTPSConnection:
        pinned = _read_pinned_der(self.cert_file) if self.cert_file else None
        conn = None
        # The server can be slow to answer the TLS handshake (right after start, during a save or a
        # busy tick): retry once on a timeout before giving up.
        for attempt in (1, 2):
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=self.timeout,
                                               context=_unverified_context())
            try:
                conn.connect()
                break
            except (OSError, ssl.SSLError) as exc:
                conn.close()
                if attempt == 1 and "timed out" in str(exc):
                    log.warning("API connect on port %s timed out after %ss; retrying once", self.port, self.timeout)
                    continue
                raise ApiError(f"cannot reach the server on port {self.port}: {exc}") from exc
        if pinned is not None:
            der = conn.sock.getpeercert(binary_form=True) if conn.sock else None
            if der != pinned:
                conn.close()
                raise CertificateChanged(
                    "the server certificate changed since it was pinned; nothing was sent. "
                    "Check Settings > API (accept the new certificate only after a reinstall)")
        return conn

    def _headers(self, content_type: str) -> dict[str, str]:
        headers = {"Content-Type": content_type, "Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _raise_for(self, status: int, body: bytes, function: str = "", data: dict | None = None) -> None:
        """Turn an error response into an ApiError that shows everything the server said, and what we sent."""
        text = body.decode("utf-8", "replace").strip()
        try:
            doc = json.loads(text or "{}")
        except ValueError:
            doc = {}
        code = str(pick(doc, "errorCode", default=""))
        message = str(pick(doc, "errorMessage", default="")) or code or f"HTTP {status}"
        error_data = pick(doc, "errorData")
        request = json.dumps({"function": function, "data": redact(data or {})}, ensure_ascii=False)
        detail = f"request: {request}\nresponse (HTTP {status}): {text[:1500] or '(empty)'}"
        log.warning("API call %s failed: %s [%s, HTTP %s]\n%s", function or "?", message, code, status, detail)
        full = f"{function + ': ' if function else ''}{message}"
        full += f" [{code or 'no error code'}, HTTP {status}]"
        if error_data:
            full += f"\nserver data: {json.dumps(error_data, ensure_ascii=False)[:600]}"
        full += f"\n{detail[:1200]}"
        if status == 401 or code in ("invalid_token", "insufficient_scope"):
            full += "\n(admin token invalid or too weak: log in again with the admin password)"
        raise ApiError(full, code or str(status), status, detail)

    def _request(self, body: bytes | Iterator[bytes], content_type: str, length: int | None = None
                 ) -> tuple[http.client.HTTPSConnection, http.client.HTTPResponse]:
        conn = self._connect()
        try:
            headers = self._headers(content_type)
            if length is not None:
                headers["Content-Length"] = str(length)
            conn.request("POST", API_PATH, body=body, headers=headers)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise ApiError(f"request failed: {exc}") from exc

    def call(self, function: str, data: dict | None = None) -> dict:
        """One JSON call; raises ApiError. Returns the 'data' object ({} if none)."""
        payload = json.dumps({"function": function, "data": data or {}}).encode()
        conn, resp = self._request(payload, "application/json")
        try:
            body = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise ApiError(f"reading the response failed: {exc}") from exc
        finally:
            conn.close()
        if resp.status >= 400:
            self._raise_for(resp.status, body, function, data)
        if not body.strip():
            return {}
        try:
            doc = json.loads(body.decode("utf-8", "replace"))
        except ValueError as exc:
            raise ApiError("the server sent a response that is not JSON") from exc
        if isinstance(doc, dict) and pick(doc, "errorCode"):
            self._raise_for(resp.status, body, function, data)
        result = pick(doc, "data", default={})
        return result if isinstance(result, dict) else {}

    def upload(self, function: str, data: dict, file_path: Path) -> dict:
        """multipart/form-data upload (UploadSaveGame): parts 'data' (JSON envelope; VERIFY that the
        envelope with 'function' is expected, the docs only list the inner fields) and 'saveGameFile'."""
        file_path = Path(file_path)
        boundary = uuid.uuid4().hex
        head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"\r\n"
                f"Content-Type: application/json\r\n\r\n{json.dumps({'function': function, 'data': data})}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"saveGameFile\"; "
                f"filename=\"{file_path.name.replace(chr(34), '')}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        size = file_path.stat().st_size

        def body() -> Iterator[bytes]:
            yield head
            with open(file_path, "rb") as fh:
                while chunk := fh.read(_CHUNK):
                    yield chunk
            yield tail

        conn, resp = self._request(body(), f"multipart/form-data; boundary={boundary}",
                                   length=len(head) + size + len(tail))
        try:
            payload = resp.read()
        finally:
            conn.close()
        if resp.status >= 400:
            self._raise_for(resp.status, payload, function, data)
        return {}

    def download(self, function: str, data: dict, dest: Path) -> Path:
        """Binary response streamed to a file (DownloadSaveGame)."""
        dest = Path(dest)
        conn, resp = self._request(json.dumps({"function": function, "data": data}).encode(),
                                   "application/json")
        tmp = None
        try:
            if resp.status >= 400 or "attachment" not in (resp.getheader("Content-Disposition") or "").lower():
                self._raise_for(resp.status if resp.status >= 400 else 500, resp.read(), function, data)
            fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
            with os.fdopen(fd, "wb") as fh:
                while chunk := resp.read(_CHUNK):
                    fh.write(chunk)
            os.replace(tmp, dest)
            tmp = None
            return dest
        except (OSError, http.client.HTTPException) as exc:
            raise ApiError(f"download failed: {exc}") from exc
        finally:
            conn.close()
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def client(settings: Settings, timeout: float = 30.0) -> ApiClient:
    """Pinned, authenticated client for the configured port."""
    return ApiClient(settings.port, settings.api_token, config.API_CERT_FILE, timeout)


def _need_name(value: str, what: str) -> str:
    if not config.is_valid_save_name(value):
        raise ValueError(f"invalid {what} {value!r}")
    return value


def _token_from(data: dict) -> str:
    token = str(pick(data, "authenticationToken", default=""))
    if not token:
        raise ApiError("the server returned no token")
    return token


# --- calls used by the tool ------------------------------------------------
def health_check(settings: Settings) -> bool:
    """HealthCheck needs no auth; True if 'healthy'. Never raises (used for polling)."""
    try:
        data = ApiClient(settings.port, timeout=5.0).call("HealthCheck", {"ClientCustomData": ""})
    except ApiError:
        return False
    return str(pick(data, "health", default="")).lower() == "healthy"


def server_state(settings: Settings) -> ServerState:
    data = client(settings).call("QueryServerState")
    st = pick(data, "serverGameState", default={})
    return ServerState(
        active_session=str(pick(st, "activeSessionName", default="")),
        num_players=_as_int(pick(st, "numConnectedPlayers")),
        player_limit=_as_int(pick(st, "playerLimit")),
        tech_tier=_as_int(pick(st, "techTier")),
        is_running=_as_bool(pick(st, "isGameRunning")),
        is_paused=_as_bool(pick(st, "isGamePaused")),
        average_tick_rate=float(pick(st, "averageTickRate", default=0) or 0),
        total_duration=_as_int(pick(st, "totalGameDuration")))


def claim_server(settings: Settings, server_name: str, admin_password: str) -> str:
    """PasswordlessLogin(InitialAdmin) + ClaimServer; returns the admin token."""
    if not server_name.strip() or not admin_password:
        raise ValueError("server name and admin password are required")
    first = ApiClient(settings.port, cert_file=config.API_CERT_FILE)
    token = _token_from(first.call("PasswordlessLogin", {"MinimumPrivilegeLevel": "InitialAdmin"}))
    claimed = ApiClient(settings.port, token, config.API_CERT_FILE).call(
        "ClaimServer", {"ServerName": server_name.strip(), "AdminPassword": admin_password})
    return _token_from(claimed)


def password_login(settings: Settings, admin_password: str) -> str:
    data = ApiClient(settings.port, cert_file=config.API_CERT_FILE).call(
        "PasswordLogin", {"MinimumPrivilegeLevel": "Administrator", "Password": admin_password})
    return _token_from(data)


def set_admin_password(settings: Settings, password: str) -> str:
    """SetAdminPassword; returns the token to use afterwards (old tokens may become invalid).

    VERIFY: the docs list an AuthenticationToken field in the request; we pass the
    current token and use a token from the response if there is one."""
    if not password:
        raise ValueError("password must not be empty")
    api = client(settings)
    data = api.call("SetAdminPassword", {"Password": password, "AuthenticationToken": settings.api_token})
    return str(pick(data, "authenticationToken", default="")) or settings.api_token


def set_client_password(settings: Settings, password: str) -> None:
    """Join password for players; empty string removes it."""
    client(settings).call("SetClientPassword", {"Password": password})


def rename_server(settings: Settings, name: str) -> None:
    if not name.strip():
        raise ValueError("server name must not be empty")
    client(settings).call("RenameServer", {"ServerName": name.strip()})


def get_server_options(settings: Settings) -> dict:
    data = client(settings).call("GetServerOptions")
    options = dict(pick(data, "serverOptions", default={}) or {})
    pending = pick(data, "pendingServerOptions", default={}) or {}
    options.update({k: v for k, v in pending.items()})         # pending values show what applies after restart
    return options


def apply_server_options(settings: Settings, options: dict[str, str]) -> None:
    client(settings).call("ApplyServerOptions", {"UpdatedServerOptions": {str(k): str(v) for k, v in options.items()}})


def get_advanced_game_settings(settings: Settings) -> dict:
    data = client(settings).call("GetAdvancedGameSettings")
    return dict(pick(data, "advancedGameSettings", default={}) or {})


def apply_advanced_game_settings(settings: Settings, values: dict[str, str]) -> None:
    client(settings).call("ApplyAdvancedGameSettings",
                          {"AppliedAdvancedGameSettings": {str(k): str(v) for k, v in values.items()}})


def save_game(settings: Settings, save_name: str) -> None:
    client(settings, timeout=120).call("SaveGame", {"SaveName": _need_name(save_name, "save name")})


def load_game(settings: Settings, save_name: str, enable_advanced: bool = False) -> None:
    client(settings, timeout=120).call("LoadGame", {"SaveName": _need_name(save_name, "save name"),
                                                    "EnableAdvancedGameSettings": bool(enable_advanced)})


def create_new_game(settings: Settings, session_name: str, starting_location: str = RANDOM_LOCATION,
                    skip_onboarding: bool = True, rng: random.Random | None = None) -> str:
    """CreateNewGame: creates the session and loads it (the API is unavailable while the map loads).

    The server's struct importer rejected a minimal NewGameData ("unable to import json object
    into FGServerNewGame property NewGameData"), so the complete documented structure is sent:
    every documented field, empty maps included (the server treats missing fields as errors, so
    nothing is left out in the hope of a default). The starting area is always sent explicitly: "random" (or
    empty) is replaced by a random pick from STARTING_LOCATIONS here, not left to the server.
    Returns the area that was used. The skip flag is sent under both names
    because the docs say the key must be 'bSkipOnboarding' while the field is listed as
    'SkipOnboarding'. VERIFY on a real server which of these the importer needs."""
    if not config.is_valid_session_name(session_name):
        raise ValueError(f"invalid session name {session_name!r}")
    location = resolve_starting_location(starting_location, rng)
    new_game: dict[str, Any] = {
        "SessionName": session_name,
        "MapName": DEFAULT_MAP_NAME,
        "StartingLocation": location,
        "bSkipOnboarding": bool(skip_onboarding),
        "SkipOnboarding": bool(skip_onboarding),
        "AdvancedGameSettings": {},
        "GameModeSettings": {},           # added with the 1.2 game modes; not in the public docs
        "CustomOptionsOnlyForModding": {},
    }
    api = client(settings, timeout=120)
    for _ in range(MAX_MISSING_FIELD_RETRIES + 1):
        try:
            api.call("CreateNewGame", {"NewGameData": new_game})
            return location
        except ApiError as exc:
            # The struct has fields newer than the public docs. The server names them one at a time
            # ('missing value "X"'): add each as an empty map and try again, so a new game-version
            # field does not need a new release of this tool.
            m = _MISSING_FIELD_RE.search(str(exc))
            if not m or m.group(1) in new_game or len(new_game) >= 16:
                raise
            log.warning("CreateNewGame: the server wants the field %s; retrying with an empty map", m.group(1))
            new_game[m.group(1)] = {}
    raise ApiError("CreateNewGame: the server keeps asking for more fields; see the app log")


def enumerate_sessions(settings: Settings) -> list[SaveInfo]:
    data = client(settings, timeout=60).call("EnumerateSessions")
    found: list[SaveInfo] = []
    for session in pick(data, "sessions", default=[]) or []:
        name = str(pick(session, "sessionName", default=""))
        for header in pick(session, "saveHeaders", default=[]) or []:
            found.append(SaveInfo(
                session=str(pick(header, "sessionName", default=name)) or name,
                save_name=str(pick(header, "saveName", default="")),
                save_time=str(pick(header, "saveDateTime", default="")),
                play_duration=_as_int(pick(header, "playDurationSeconds"))))
    return found


def delete_save(settings: Settings, save_name: str) -> None:
    client(settings).call("DeleteSaveFile", {"SaveName": _need_name(save_name, "save name")})


def shutdown(settings: Settings) -> None:
    """Shutdown; with Restart=on-failure systemd does not restart a clean exit."""
    client(settings).call("Shutdown")


def run_command(settings: Settings, command: str) -> str:
    """RunCommand (console command), used by the console box in the Server screen."""
    if not command.strip() or any(c in command for c in "\r\n\0"):
        raise ValueError("a console command must be one non-empty line")
    data = client(settings).call("RunCommand", {"Command": command.strip()})
    return str(pick(data, "commandResult", default=""))


_APP_TOKEN_RE = re.compile(r"^[A-Za-z0-9_=+/-]+\.[0-9A-Fa-f]+$")


def generate_api_token(settings: Settings) -> str:
    """Create a non-expiring application token (console command server.GenerateAPIToken).

    Application tokens are what the official docs recommend for third-party tools; the
    short-lived login token from ClaimServer/PasswordLogin is only used to get this one.
    Uses the token currently in `settings.api_token` (pass a copy with the login token set).
    VERIFY the output format of the command: the token is taken as the last word of the
    result that looks like '<base64>.<hex>'."""
    out = run_command(settings, "server.GenerateAPIToken")
    for word in reversed(out.split()):
        word = word.strip("\"'")
        if _APP_TOKEN_RE.match(word):
            return word
    raise ApiError("server.GenerateAPIToken returned no token")


def invalidate_api_tokens(settings: Settings) -> None:
    """Revoke all application tokens (server.InvalidateAPITokens)."""
    run_command(settings, "server.InvalidateAPITokens")
