# SatisfactoryTUI

A terminal UI to install, update and manage a Satisfactory dedicated server on Linux.
Several admins can use it over SSH at the same time.

- Builds its own Podman image (Debian) with the server downloaded by SteamCMD
  (app 1690800, anonymous). Branches: **public** and **experimental**.
- Runs the server as a systemd service (Podman Quadlet) under a dedicated `satisfactory` user.
- Talks to the server through its HTTPS API: players, tick rate, saves, server options,
  passwords. There is no RCON in Satisfactory.
- Upload and download saves, back up and restore them, update with rollback.
- Uploads and downloads only touch files in **your own home directory**.
- Access is limited to the group `satisfactorytui` and to `sudo` / `wheel` members.

> **The TUI runs as root.** `satisfactorytui` starts itself through `sudo`, so everything you
> do in it (install, build the image, start / stop the service, read and write server files,
> copy files to and from home directories) is done with root rights. Treat membership of the
> group `satisfactorytui` like sudo access to this tool: anyone in it can change the server and
> read the saves. Only the game process itself runs as the unprivileged `satisfactory` user,
> inside the container (all capabilities dropped, no new privileges). Actions are logged to
> `/var/log/satisfactorytui/audit.log`.

## Status

All screens except **Mods** are written and covered by tests, but nothing has been run against
a real Podman host and a real Satisfactory server yet. See [Not verified yet](#not-verified-yet).
Mod support (ficsit-cli) is optional and comes last; the `m` key only shows a notice for now.

## Requirements

- Linux with systemd, root access (sudo), **x86_64** (the server has no arm64 build)
- Podman 4.4 or newer (needed for Quadlet)
- Python 3.10 or newer, with `venv`
- **8 GB RAM at the very least, 12-16 GB recommended**, and about 10 GB free under
  `/var/lib/containers` (the image is about 8 GB) plus space for saves and backups
- Internet access to Steam (to download the server)

```sh
# Debian / Ubuntu
sudo apt install python3 python3-venv podman sudo
# Fedora / RHEL
sudo dnf install python3 podman sudo
# Arch
sudo pacman -S python podman sudo
```

If you upgraded the kernel without rebooting, reboot first: container networking needs the
modules of the running kernel. The install checks this and says so.

## Install

```sh
git clone https://github.com/QCKlaudIA/SatisfactoryTUI.git
cd SatisfactoryTUI
sudo ./scripts/install.sh
```

The script is safe to run again; it updates the program and keeps your settings and data.
It installs into `/opt/satisfactoryTUI/`, creates the group `satisfactorytui`, adds the
command `satisfactorytui` for all users and adds a sudoers rule so group members can start
it without a password.

## Give people access

```sh
sudo usermod -aG satisfactorytui alice
```

Alice has to log in again. After that she types `satisfactorytui`. You can also add and remove
people in the TUI under Settings (`c`), tab **Access**. Members of `sudo` or `wheel` can always
use it.

## First start

1. Open the game ports in your firewall (see [Ports](#ports)).
2. Run the install **in a terminal**, not in the TUI:

   ```sh
   sudo satisfactorytui install
   ```

   It asks for a **server name** and an **admin password** (at least 8 characters, input is
   hidden and pasting works). The API port is reachable from the internet, so choose a strong
   password. The install then:

   - checks Podman, Quadlet, systemd, kernel modules, disk space and RAM,
   - creates the `satisfactory` user and `/opt/satisfactory`,
   - builds the helper images and the server image for the current build of the branch,
   - writes the systemd unit and starts the server (the first start takes a few minutes),
   - pins the server's self-signed certificate and shows its SHA-256 fingerprint,
   - claims the server with your name and admin password,
   - stores a permanent API token (never shown, the admin password is not stored),
   - creates the first world, named after the server (special characters removed).

3. Run `satisfactorytui` and open the Dashboard.
4. In the game: Server Manager, add a server, enter `<server address>:7777`, and log in with
   the admin password to claim or manage it. Players join with the same address, plus the join
   password if you set one.

## Ports

Open these on the host and in your router. The same numbers are used inside and outside the
container; change them in Settings, tab **Container**, not by remapping.

| Port | Protocol | Use |
|------|----------|-----|
| 7777 | UDP | game traffic |
| 7777 | TCP | HTTPS API (the game client uses it too, so it is not limited to localhost) |
| 8888 | TCP | reliable messaging |

## Keys

| Key | Screen |
|-----|--------|
| `d` | Dashboard: status, players, tick rate, tech tier, recent activity and crashes |
| `s` | Server: update, rebuild, branch / pin, rollback, auto-update, uninstall, log, console |
| `w` | Saves: load, save now, new game, upload, download, backups, delete |
| `m` | Mods (not implemented yet) |
| `c` | Settings |
| `q` | Quit |

Arrow keys move the focus, `r` refreshes a screen. Simple actions (start, save, ...) show a
notification; a dialog only opens if something fails. Several admins can work at once: while
one runs an operation the others see who is busy and wait.

## Dashboard

Service state, session name, players (online / limit), average tick rate, tech tier and
whether the game is paused. Buttons: **Start**, **Stop**, **Restart**, **Save now**,
**Backup saves**. Stop and Restart ask first if players are online, and always save through
the API before the server shuts down. The activity box lists crashes and restarts from the
journal with the reason, from all users.

If the server fails five times within five minutes systemd stops restarting it
(`StartLimitBurst=5`, `StartLimitIntervalSec=300`). **Start** clears that state.

## Saves

Saves live in `/opt/satisfactory/home/.config/Epic/FactoryGame/Saved/SaveGames/server`.

| Button | What it does |
|--------|--------------|
| Load | load the selected save in the running server |
| Save now | save the running game |
| New game | create a new world |
| Upload | pick a `.sav` from your home directory; the file is checked before it is accepted |
| Download | copies the save to `~/satisfactory-saves/` |
| Backup all | `.tar.gz` of all saves in `/opt/satisfactory/backups` (root only), oldest pruned |
| Restore backup | restore from one of those archives |
| Delete | backs up all saves first, then removes the selected save |

An update and a stop also save first. Stopping saves as `<session>_stop`, so every session has
one extra save in the list.

## Settings

- **Server**: rename the server, set or remove the join password, set the admin password.
- **Game**: server options and the advanced game settings, read from and written to the
  server through the API.
- **Container**: game / API port, reliable port, max players, memory limit (GB, 0 = none),
  backups to keep, images to keep. Most changes restart the server.
- **API**: token and certificate status, **Log in again**, **Accept new certificate**.
- **Access**: add and remove TUI users.

Satisfactory itself only wants 8-16 GB. Without a memory limit a server on a small host can
push it into swap; with a hard limit the kernel kills the server and systemd restarts it. The
install only warns below 12 GB, it sets nothing.

## Token and certificate

The server uses a self-signed certificate. The tool saves it on first use
(`/etc/satisfactorytui/server-cert.pem`) and checks it right after every TLS handshake, before
the token is sent. A **changed certificate is an error**, never accepted silently. If you
rebuilt the server on purpose, use Settings, tab **API**, **Accept new certificate**.

The API token is stored in `/etc/satisfactorytui/config.json` (root only) and is never written
to the audit log. If it stops working, use **Log in again** in Settings, or in a terminal:

```sh
sudo satisfactorytui login        # asks for the admin password, hidden, pasting works
```

## Updating Satisfactory

Server screen, **Update**. The tool builds a new image for the newest build of your branch
while the server keeps running, backs up the saves, saves through the API, restarts on the new
image and asks first if players are online. Old images stay for **Rollback** (Settings: images
to keep). **Branch / pin** switches between public and experimental or pins a build.

Optional: **Auto-update** installs a systemd timer that runs
`satisfactorytui update --if-no-players` every day at 04:30.

## Command line

```
satisfactorytui                       open the TUI
satisfactorytui status                service, build, players, tick rate
satisfactorytui start|stop|restart
satisfactorytui install               asks for server name and admin password (hidden)
satisfactorytui update [--if-no-players] [--rebuild]
satisfactorytui backup                back up all saves
satisfactorytui save [NAME]           save the running game now
satisfactorytui set-password admin|client     hidden prompt
satisfactorytui login                 store a new API token (hidden prompt)
```

`status` and `update --if-no-players` are meant for scripts and cron. If another operation
holds the lock, commands exit with code 75.

## Files and logs

| Path | What |
|------|------|
| `/opt/satisfactoryTUI/` | the program |
| `/opt/satisfactory/home/` | the game's HOME: saves and config |
| `/opt/satisfactory/mods/` | mods (for later) |
| `/opt/satisfactory/backups/` | save backups (root only) |
| `/etc/satisfactorytui/config.json` | tool settings and API token (root only) |
| `/etc/satisfactorytui/server-cert.pem` | pinned server certificate |
| `/etc/containers/systemd/satisfactory.container` | the generated Quadlet unit |
| `/var/log/satisfactorytui/audit.log` | who did what and when |
| `/var/log/satisfactorytui/app.log` | errors of the tool itself |

Server logs: `journalctl -u satisfactory` or the Server screen.

## Uninstall

In the TUI use **Uninstall** on the Server screen first if you also want the server and its
image removed, then:

```sh
sudo ./scripts/uninstall.sh          # keeps settings, logs and the group
sudo ./scripts/uninstall.sh --purge  # removes those too (including the API token)
```

## Not verified yet

Written and tested without a real Podman host or Satisfactory server (the API client is tested
against a local fake HTTPS server). Check these on the first run; the open points are also
listed in `PLAN.md` and `QUESTIONS.md`:

- the server start flags (`-Port`, `-ReliablePort`) and what port 8888 speaks,
- the Linux config path of `Game.ini` and the save path with `HOME=/satisfactory`,
- the exact API field names, `UploadSaveGame`, `SetAdminPassword` and `CreateNewGame`,
- whether `Shutdown` exits with code 0 (so `Restart=on-failure` does not restart it),
- extra runtime libraries on Debian slim,
- the `.sav` header check on newer game versions.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Sister projects: [factorioTUI](https://github.com/QCKlaudIA/factorioTUI) (the original),
AvorionTUI and MineCraftTUI. The reused modules (`system`, `access`, `users`, `files`, the
dialogs) are the same code in all of them.
