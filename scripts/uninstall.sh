#!/usr/bin/env bash
# Remove satisfactorytui itself. Does NOT touch the satisfactory server/container or
# its data: use "Uninstall" in the TUI first if you want that gone as well.
# Usage: sudo ./uninstall.sh [--purge]    (--purge also removes settings, logs and the group)
set -euo pipefail

PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

main() {
    [[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
    rm -f /usr/local/bin/satisfactorytui /etc/sudoers.d/satisfactorytui /etc/tmpfiles.d/satisfactorytui.conf
    rm -f /etc/systemd/system/satisfactorytui-update.service /etc/systemd/system/satisfactorytui-update.timer
    systemctl disable --now satisfactorytui-update.timer 2>/dev/null || true
    systemctl daemon-reload 2>/dev/null || true
    rm -rf /opt/satisfactoryTUI
    echo "removed program files"
    if ((PURGE)); then
        # /etc/satisfactorytui holds the server API token
        rm -rf /etc/satisfactorytui /var/log/satisfactorytui
        getent group satisfactorytui >/dev/null && groupdel satisfactorytui
        echo "removed settings, logs and group"
    else
        echo "kept /etc/satisfactorytui, /var/log/satisfactorytui and group satisfactorytui (use --purge to remove)"
    fi
    echo "satisfactory server unit and data were not touched"
}

main "$@"
