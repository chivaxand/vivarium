#!/bin/sh
# Vivarium as a systemd service of this machine. Run it here, as the user that may use Docker:
#   ./install-service.sh             only this machine: http://127.0.0.1:8333/
#   ./install-service.sh --network   also other devices: asks for a password, makes an HTTPS certificate
#   ./install-service.sh --remove    removes the service; this folder, the password and the certificate stay
# Options after these go to vivarium.py, e.g. --port 8400. To change them run it again: the last run counts.
set -e
cd "$(dirname "$0")"
UNIT=/etc/systemd/system/vivarium.service
unset XDG_CONFIG_HOME                          # the service has none: keep the password and the certificate in ~/.config

fail() { echo "$*" >&2; exit 1; }

case $1 in -h | --help) sed -n "2,6s/^# //p" "$0"; exit ;; esac

[ -d /run/systemd/system ] || fail "This machine does not run systemd. Start ./run.sh another way."
[ -z "$SUDO_USER" ] || fail "Run it without sudo: it asks for the password when it needs root."
SUDO=sudo
[ "$(id -u)" != 0 ] || SUDO=

if [ "$1" = --remove ]; then
    [ -f "$UNIT" ] || fail "There is no $UNIT"
    $SUDO systemctl disable --now vivarium
    $SUDO rm "$UNIT"
    $SUDO systemctl daemon-reload
    echo "Removed the service. Still here: $PWD and ~/.config/vivarium"
    exit
fi

PYTHON=$(command -v python3) || fail "python3 is not installed"
ME=$(id -un)
if [ -S /var/run/docker.sock ] && [ ! -w /var/run/docker.sock ] && ! id -nG "$ME" | grep -qw docker; then
    echo "Warning: $ME may not use Docker. Run: sudo usermod -aG docker $ME   and then this script again."
fi

if [ "$1" = --network ]; then
    shift
    set -- --host 0.0.0.0 "$@"
    if [ ! -s ~/.config/vivarium/auth.json ]; then
        echo "Password of the page. Whoever knows it controls Docker, which is root here: make it long."
        "$PYTHON" -B vivarium.py --set-password
    fi
    [ -s ~/.config/vivarium/cert.pem ] || "$PYTHON" -B vivarium.py --make-cert
fi

# systemd reads the command line itself: quotes for spaces, and \ " % $ have a meaning there.
COMMAND=$PYTHON
for arg in "$PWD/vivarium.py" "$@"; do
    COMMAND="$COMMAND \"$(printf %s "$arg" | sed 's/[\\"]/\\&/g; s/%/%%/g; s/\$/$$/g')\""
done

$SUDO tee "$UNIT" >/dev/null <<END
# Written by install-service.sh. Own additions: sudo systemctl edit vivarium
[Unit]
Description=Vivarium
After=docker.service
Wants=docker.service

[Service]
User=$ME
ExecStart=$COMMAND
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
END
$SUDO systemctl daemon-reload
$SUDO systemctl enable vivarium
$SUDO systemctl restart vivarium

# Works when the server says so in the log of this start.
for _ in $(seq 30); do
    sleep 1
    LOG=$($SUDO journalctl -q -o cat "_SYSTEMD_INVOCATION_ID=$(systemctl show -p InvocationID --value vivarium)") || true
    case $LOG in *"Server started"*)
        echo "$LOG"
        echo
        echo "Installed: starts with the machine. Stop: sudo systemctl stop vivarium. Log: journalctl -u vivarium"
        exit ;;
    esac
    systemctl is-active --quiet vivarium || break
done
$SUDO journalctl --no-pager -n 20 -u vivarium
$SUDO systemctl disable --now vivarium         # else it would be tried again every 5 s
fail "The service does not start (log above), so it is turned off."
