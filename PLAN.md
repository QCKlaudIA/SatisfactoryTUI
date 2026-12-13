# SatisfactoryTUI - plan

Same setup as factorioTUI and AvorionTUI: rootful Podman + Quadlet systemd
unit, own Debian image with the game baked in (rollback = older image), TUI
runs as root via sudo, limited to group `satisfactorytui` (or sudo/wheel).

## What is different

| Topic | Avorion | Satisfactory |
|---|---|---|
| Download | SteamCMD app 565060 | SteamCMD app **1690800**, anonymous; branches public / experimental |
| Remote control | RCON | **HTTPS API** on the game port (TCP 7777, JSON POST /api/v1, bearer token, self-signed cert). No RCON |
| Ports | 27000 + fixed 27003/27020/27021 | 7777 udp+tcp (game + API), 8888 reliable messaging (since 1.1) |
| API exposure | RCON on loopback | API port must be public (clients use it); admin functions protected only by the token |
| First start | - | server must be **claimed**: name + admin password; the tool does it and keeps the admin token |
| World | galaxy folder | .sav files per session in $HOME/.config/Epic/FactoryGame/Saved/SaveGames/server |
| Settings | server.ini | mostly through the API (server options, advanced game settings); MaxPlayers in Game.ini |
| Mods | Workshop ids in modconfig.lua | ficsit.app mods + SML via **ficsit-cli** in a helper container; Mods folder is its own volume |
| Resources | small | 8-16 GB RAM, ~8 GB image: checked in prerequisites, optional memory limit |

## Token and certificate

- install(): start, wait for HealthCheck, save the server certificate
  (trust on first use, fingerprint shown), PasswordlessLogin as InitialAdmin,
  ClaimServer(name, admin password) -> admin token stored in
  /etc/satisfactorytui/config.json (0600). The admin password is not stored.
- Token invalid later -> Settings > API "log in with admin password", or
  `satisfactorytui login` (hidden prompt, paste works - lesson from the Factorio token field).
- A changed certificate is an error, never silently accepted.

## Modules

REUSE = copied from AvorionTUI (which copied factorioTUI), renamed, tests copied.

| Module | Status | Job |
|---|---|---|
| config.py | implemented | Settings, paths, validation |
| system.py, access.py, users.py, files.py | REUSE | subprocess/lock/audit, sudo access, users, safe home-dir copies (.sav allowed) |
| tui/util.py, tui/widgets/* | REUSE | helpers, dialogs, file picker |
| scripts/install.sh, uninstall.sh | REUSE | install to /opt/satisfactoryTUI, launcher, sudoers |
| api.py | new | HTTPS API client, cert pinning, claim/login, options, saves, shutdown |
| steam.py | adapted | build id lookup via SteamCMD helper container |
| podman.py | adapted | server + steamcmd + ficsit-cli images |
| service.py | adapted | Quadlet (3 ports, mods volume, memory), stop via API, crash log, restart limit |
| saves.py | new | list/backup/restore/upload/download/delete, through API when running |
| game_ini.py | new | read MaxPlayers (entrypoint writes it) |
| mods.py | new | ficsit-cli wrapper, ficsit.app search, compatibility check before game updates |
| installer.py, ops.py, __main__.py | adapted | install/update/rollback, locked+audited actions, CLI |
| tui/app.py, tui/screens/* | adapted | Dashboard, Server (+console), Saves, Mods, Settings |

## To verify on a real server

1. Does SIGTERM save, or only SaveGame+Shutdown through the API?
2. Exact API data field names (docs ship with the server: CommunityResources/DedicatedServerAPIDocs.md).
3. Protocol of port 8888 and the command-line flags for both ports.
4. Linux config path (LinuxServer vs other) for Game.ini; save path with HOME=/satisfactory.
5. ficsit-cli non-interactive commands and how it reads the game version from a read-only install.
6. .sav header layout for check_save.

## Phase 1 status (done)

Reused modules copied and renamed, config.py implemented, files.py accepts
.sav uploads. Tests copied: test_system, test_access, test_files.

## Phase 2/3 status (done, untested on a real server)

- steam.py: VDF parser, build lookup via the steamcmd helper container.
- podman.py, container/Containerfile, container/entrypoint.sh (writes MaxPlayers
  to Game.ini; tested with sh), config.is_valid_save_name.
- api.py: HTTPS client with certificate pinning checked right after the TLS
  handshake (token never sent to a different cert), claim/login, options,
  saves, upload/download, console. Tested against a local fake HTTPS server.
- service.py: Quadlet rendering, stop via API (save, Shutdown) with systemctl
  fallback, crash events, wait_ready via HealthCheck.
- game_ini.py. 78 tests pass (python 3.10 and up).
- saves.py (header check, tar.gz backups, safe restore, API or disk upload),
  installer.py (prereqs incl. reboot and RAM warning, install/update/rollback/
  uninstall, auto-update timer), ops.py, __main__.py (CLI incl. hidden prompts),
  tui/app.py + dashboard (headless smoke tests). 112+ tests.
- Decisions (QUESTIONS.md answers): permanent application token via
  server.GenerateAPIToken, identical host/container ports, memory limit only
  warned about, one extra "<session>_stop" save, Python 3.10 minimum, install
  creates the world, certificate/token status only in Settings > API.
- Screens done: Dashboard, Server (info, update, rebuild, branch/pin, rollback,
  auto-update, uninstall, journal, console), Saves, Settings (server, game options,
  container, API, access). Install stays a terminal command (hidden prompts).
- Still stubs: mods.py and the Mods screen (the app answers with a notice).

## Phases

1. Reuse copied (done).
2. steam.py + Containerfile + image build (shared approach with AvorionTUI).
3. api.py with cert pinning and claim, service.py, dashboard.
4. Saves, settings through the API.
5. Mods via ficsit-cli.
6. README with install/setup, test on the Arch server.
