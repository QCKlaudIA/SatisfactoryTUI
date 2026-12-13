# Open questions for SatisfactoryTUI

Blocking the next step (installer.py, ops.py, dashboard):

1. **Admin token type.** The API docs recommend application tokens
   (`server.GenerateAPIToken`, never expire) for third-party tools; PasswordLogin
   tokens may expire. Plan says "token from ClaimServer". Keep that, or switch
   to RunCommand `server.GenerateAPIToken` right after claiming and store that one
2. **Same ports inside and outside.** service.py publishes host:container with the
   same numbers and starts the server with `-Port`/`-ReliablePort` of that number.
   OK, or do you want a fixed 7777/8888 inside and a free host mapping? (The latter
   can break clients, because the server advertises its own port.)
3. **Memory.** `memory_limit_gb=0` (no limit) is the default. A hard limit makes the
   kernel OOM-kill the server (it then restarts). Keep no limit by default, and only warn
   below 12 GB RAM in the prerequisite check?
4. **Stop save.** stop() saves as `<session>_stop` through the API, which leaves one extra
   save per session in the list. Fine, or save under the session's current autosave name?
5. **Python version.** The project venv is 3.14, the machine I ran the tests on has 3.10.
   Code uses 3.10+ syntax only. Is 3.10 the minimum for the Arch server?
6. **Install flow.** install() asks for server name + admin password. Should the first
   world be created by the tool (CreateNewGame) or left to the first player's game client?
7. **Dashboard scope.** Besides players/tick rate/tech tier: also show the pinned
   certificate fingerprint and token status, or only in Settings > API?

# answers

1. use the recommended version
2. keep inside and outside port numbers identical
3. just warn as default, recommend setting it when below 12GB
4. one additional save is fine.
5. keep 3.10 as minimum when possible, when >3.10 features are beneficial ask again
6. have the server create the world
7. display that only in settings


# To verify on a real server (cannot be done here):

- Request key casing: requests use the documented PascalCase, responses are read
  case-insensitively. Docs and server disagree in places.
- UploadSaveGame multipart: is the `data` part the full `{"function": ..., "data": ...}`
  envelope (what the client sends now) or only the inner fields?
- SetAdminPassword: does it return a new token, or keep the one passed in `AuthenticationToken`?
- CreateNewGame: field `bSkipOnboarding`, optional `MapName`.
- Does `Shutdown` exit with code 0 (so `Restart=on-failure` does not restart it)?
- Entry point flags, Game.ini path, runtime libraries (Debian slim may need extra
  packages; the smoke test only checks that the files are there).
- Port 8888 protocol.


# Next round (not blocking)

- Screens: build Server, Saves, Settings first (phase 4), Mods last (phase 5)? Mods need
  ficsit-cli details that only a real server can settle.
- The install CLI prompts for server name and admin password; the session (world) name defaults
  to the server name without special characters. Add a third prompt for it?
- Backups are .tar.gz (stdlib), not .tar.zst as PLAN.md said, to avoid a zstd dependency. OK?

# answers

- do mods last, mod support is entirely optional for this game.
- if the server name is set by the user it's fine to use as world name too
- tar.gz is fine maybe add a selector in the settings for tar.zst
