#!/bin/sh
# Container start script. Environment from the Quadlet unit:
#   HOME=/satisfactory  saves/config end up in the data volume
#   MAX_PLAYERS         written to Game.ini ([/Script/Engine.GameSession] MaxPlayers)
#   PORT, RELIABLE_PORT game port (udp + https api) and reliable messaging port
#   SERVER_CMD          (optional, tests only) replaces the server start script
set -eu

die() { echo "entrypoint: $*" >&2; exit 1; }

is_number() { case "${1:-}" in ''|*[!0-9]*) return 1 ;; *) return 0 ;; esac; }

validate_env() {
    for name in MAX_PLAYERS PORT RELIABLE_PORT; do
        eval "value=\${$name:-}"
        is_number "$value" || die "$name must be a number (got '$value')"
    done
    [ -n "${HOME:-}" ] && [ -d "$HOME" ] || die "HOME must be the mounted data directory"
}

# Only the MaxPlayers line is managed; everything else in Game.ini stays.
write_game_ini() {
    dir="$HOME/.config/Epic/FactoryGame/Saved/Config/LinuxServer"   # VERIFY path on a real server
    ini="$dir/Game.ini"
    mkdir -p "$dir"
    [ -f "$ini" ] || : > "$ini"
    tmp="$ini.tmp.$$"
    awk -v max="$MAX_PLAYERS" '
        BEGIN { sec = "[/Script/Engine.GameSession]"; insec = 0; seen = 0; done = 0 }
        function flush() { if (insec && !done) { print "MaxPlayers=" max; done = 1 } }
        /^[ \t]*\[.*\][ \t]*\r?$/ {
            flush()
            line = $0; gsub(/[ \t\r]/, "", line)
            insec = (line == sec); if (insec) seen = 1
            print; next
        }
        insec && /^[ \t]*MaxPlayers[ \t]*=/ { if (!done) { print "MaxPlayers=" max; done = 1 } ; next }
        { print }
        END {
            flush()
            if (!seen) { print ""; print sec; print "MaxPlayers=" max }
        }' "$ini" > "$tmp"
    mv "$tmp" "$ini"
}

start_server() {
    # VERIFY flags on a real server (docs list -Port and -ReliablePort)
    exec "${SERVER_CMD:-/opt/satisfactory/FactoryServer.sh}" \
        -Port="$PORT" -ReliablePort="$RELIABLE_PORT" -log -unattended
}

validate_env
write_game_ini
start_server
