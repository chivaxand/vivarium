#!/bin/sh
# Vivarium for this computer only: http://127.0.0.1:8333/ (other devices cannot open it, so no password or HTTPS).
# Extra options go through, e.g. ./run.sh --port 8400 or ./run.sh --docker tcp://server:2375
cd "$(dirname "$0")" || exit 1
exec python3 vivarium.py "$@"

# From other devices on the network: a password and HTTPS (README, "Remote access").
# Once, as the user that runs Vivarium:
#   python3 vivarium.py --set-password     # asks for the password
#   python3 vivarium.py --make-cert        # certificate + a CA to trust on each device (Help > Download certificate)
# Then start with this line instead of the exec above; open https://<this machine>.local:8333/
# exec python3 vivarium.py --host 0.0.0.0 "$@"
