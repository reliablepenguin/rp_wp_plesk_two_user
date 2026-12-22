#!/bin/bash
# Run from a reviewed, root-controlled checkout.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
cd -- "$(dirname -- "$0")"
(( EUID == 0 )) || { echo "Run as root" >&2; exit 2; }
unit=rp-cagefs-guard
base=/etc/systemd/system
tool=/usr/local/sbin/$unit
config=/etc/$unit.conf
hook=50-rp-cagefs-guard.conf
usage() {
    echo "Usage: bash install.sh check | enable [plesk-php83-fpm.service ...] | remove" >&2
    exit 2
}
action=${1:-}
[[ $# -gt 0 ]] || usage
shift
case "$action" in
    check)
        [[ $# == 0 ]] || usage
        exec /usr/bin/python3 -I guard.py --check
        ;;
    remove)
        [[ $# == 0 ]] || usage
        if [[ -f "$base/$unit.timer" ]]; then
            systemctl disable --now "$unit.timer"
        fi
        if systemctl is-active --quiet "$unit.service"; then
            echo "Guard still active. Wait for completion and rerun remove." >&2
            exit 1
        fi
        rm -f -- "$base"/plesk-php[0-9][0-9]-fpm.service.d/"$hook"
        rm -f -- "$base/$unit.service" "$base/$unit.timer" "$tool"
        systemctl daemon-reload
        echo "Removed automation. Retained $config and existing ownership."
        exit 0
        ;;
    enable) ;;
    *) usage ;;
esac
for pool in "$@"; do
    [[ "$pool" =~ ^plesk-php[0-9][0-9]-fpm\.service$ ]] || usage
    [[ $(systemctl show -p LoadState --value "$pool") == loaded ]] ||
        { echo "Unknown unit $pool" >&2; exit 2; }
done
# Require a clean baseline. Repair known drift explicitly before enabling automation.
/usr/bin/python3 -I guard.py --check
for file in "$tool" "$base/$unit.service" "$base/$unit.timer" "$base"/plesk-php[0-9][0-9]-fpm.service.d/"$hook"; do
    if [[ -e "$file" || -L "$file" ]]; then
        echo "Existing installation or conflict at $file. Inspect before replacing." >&2
        exit 2
    fi
done
install -o root -g root -m 0755 guard.py "$tool"
install -o root -g root -m 0644 "$unit.service" "$unit.timer" "$base/"
for pool in "$@"; do
    mkdir -p -- "$base/$pool.d"
    install -o root -g root -m 0644 "$hook" "$base/$pool.d/$hook"
done
if ! systemd-analyze verify "$unit.service" "$unit.timer" "$@"; then
    echo "Verification failed. Removing staged guard files." >&2
    rm -f -- "$tool" "$base/$unit.service" "$base/$unit.timer"
    for pool in "$@"; do rm -f -- "$base/$pool.d/$hook"; done
    exit 1
fi
systemctl daemon-reload
systemctl start "$unit.service"
systemctl enable --now "$unit.timer"
systemctl list-timers "$unit.timer" --no-pager
