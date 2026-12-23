# Vivarium

Web UI for Docker. One Python script and one HTML page, no dependencies.

![Vivarium](docs/screenshot.png)

## Features

- Containers grouped by Compose project, with live CPU, memory, network and disk usage
- Start, stop, restart, pause, kill, rename and remove, one or several at a time
- Logs with follow, filter and download
- Charts, processes, exec and inspect for each container
- Compose projects: start, stop, restart, pull, up, down
- Images, volumes and networks
- Cleanup of unused images, containers, volumes, networks and build cache
- Host CPU, memory, temperature and disk, Docker events
- Optional password and HTTPS

## Requirements

- Python 3.8+
- Access to the Docker socket (on Linux, a user in the `docker` group)
- `docker compose` for pull, up and down

## Quick start

```bash
git clone https://github.com/chivaxand/vivarium.git
cd vivarium
./run.sh
```

Open http://127.0.0.1:8333. By default the page is available only on the same machine.

## Options

`./run.sh` passes its arguments to `vivarium.py`.

| Option | Description |
| --- | --- |
| `--port 8333` | Port |
| `--host 0.0.0.0` | Listen on the network, needs a password and HTTPS |
| `--docker URL` | `unix:///path/docker.sock` or `tcp://host:2375`. Default: `DOCKER_HOST`, then the usual sockets of Docker Engine, Docker Desktop, Colima, OrbStack and Rancher Desktop |
| `--set-password`, `--remove-password` | Turn the login on or off |
| `--make-cert` | Create an HTTPS certificate |
| `--cert`, `--key` | Use your own certificate |

## Remote access

> [!WARNING]
> Access to Docker is root access to the host. Do not expose Vivarium to the internet.

The simplest way is an SSH tunnel. Run this on your computer, then open http://127.0.0.1:8333:

```bash
ssh -L 8333:127.0.0.1:8333 user@server
```

To open Vivarium directly from other devices on the network, set a password and create a certificate:

```bash
python3 vivarium.py --set-password
python3 vivarium.py --make-cert
python3 vivarium.py --host 0.0.0.0
```

Then open `https://<server name>:8333`. The certificate is self-made, so each device has to trust it once: see [docs/https.md](docs/https.md).

## Run as a service

On Linux with systemd, as a user in the `docker` group:

```bash
./install-service.sh
```

Vivarium then starts with the machine and is available only on it. To open it from other devices on the network, use `--network`: the script asks for a password and creates a certificate.

```bash
./install-service.sh --network
```

To change the options, run the script again. After an update run `sudo systemctl restart vivarium`. `./install-service.sh --remove` removes the service.

## Notes

- Host stats are read from `/proc`, so they are shown only when Docker runs directly on the same Linux machine.
- No memory numbers for containers? `docker info` then says `No memory limit support`: the kernel does not count it. On Debian and Ubuntu based systems add `cgroup_enable=memory` to the kernel command line and reboot.
- Compose pull, up and down need the project folder on the same machine.
- Pulling from private registries is not supported.
- On Windows run Vivarium inside WSL 2 with the WSL integration of Docker Desktop turned on.

## Development

```bash
python3 vivarium.py --test
```

To try things without real containers, start a fake Docker engine and connect to it from a second terminal:

```bash
python3 test/fake_docker.py --port 23750
```

```bash
python3 vivarium.py --docker tcp://127.0.0.1:23750
```

The code is described in [docs-ai/MAIN.md](docs-ai/MAIN.md).
