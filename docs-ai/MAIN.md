# Vivarium developer guide
Docker in the browser: a Python backend (stdlib only, Python 3.8+) talks to the Docker Engine API; one HTML page (vanilla JS, no build step, no dependencies) is the whole UI. For people and AI agents: read this first, then the docs matched in "Docs routing".

## Rules
- Every new request: read the docs matched in "Docs routing" before searching code.
- No dependencies: Python stdlib, plain JS / CSS. No npm, no CDN, no innerHTML (DOM only through UI.createNode).
- The Docker socket is root on the host. For every new endpoint: `check_access` (X-Vivarium header, session or localhost Host), ids / names into Docker URLs only through `url()` / `name_arg`, no shell (argument lists; exec runs `[shell, '-c', cmd]` inside the container only).
- Test against test/fake_docker.py, not a Docker engine with real data: actions remove and prune for real.
- Code changed something documented here → update the doc in the same change.

## index.html architecture
- Layers, in script order: `UI` (generic widgets, knows nothing about the app) → `Docker` (pure functions, no DOM, tested on load) → views (`createLogView`, same contract as a component) → `Api` (the only network code) → `App` (settings, state, commands) → `App.ui` (`init()` builds the shell once, then only `refresh()` touches it).
- Components return `{ node, ...methods }`; refreshed rows go through `UI.keyed`; components never read `App`.
- Every change of `App.state` / `App.settings` is an entry of `App.commands`, run by `App.run(id, ...args)`; menus, toolbar (`App.tools` + `ICONS`) and shortcuts come from the same table. Answers that arrive later are applied by commands too (`got`, `polled`, `logLines`, `execLines`, `taskLines`): every change is followed by one refresh per frame.
- `UserError` = expected failure (toast); anything else reaches the global error handler.
- Blocks marked `(SHARED)` are generic UI code: keep app code out of them.

## Files
- `vivarium.py` — backend; API summary in its module docstring. Docker client (`Docker.call` / `Docker.stream`, `Reply`: own HTTP/1.1 over unix or tcp with chunked / length / until-EOF bodies; `http.client` is not used because its buffered file breaks after a socket timeout on long streams; no named pipes, so on Windows it runs inside WSL), stream decoders (`frames` = 8-byte multiplexed log / exec frames, `text_lines` for a TTY), `Monitor`, `Auth`, read endpoints `api_*` (`API`), write actions `ACTIONS` (+ `PARALLEL`), `api_prune`, NDJSON streams `STREAMS`, routes, `run_tests()`.
- `server.py` — generic threaded HTTP server (routes, `Response.withJson` / `withFile` / `withStream`, TLS); answers only routed paths (no static fallback; `withFile` refuses `.py`, keys, hidden paths); `quiet` = polled paths, logged only when the answer is not 200; every request is its own connection, so `request_queue_size` must stay above the parallel ones (Python's 5 resets the rest). Not app-specific.
- `index.html` — all UI.
- `test/fake_docker.py` — fake engine on tcp: stacks shop / monitoring, a restarting and an exited container, dangling images, anonymous volumes, build cache, logs with ANSI, exec outputs, pull progress, events, churn. `--host-dir <dir>` writes a fake proc / sys for host stats.
- `run.sh` — starts the server for this computer only; the LAN variant (password, HTTPS) is in its comments.
- `install-service.sh` — systemd unit of this folder and user (POSIX sh; `--network` = password + certificate if missing, `--host 0.0.0.0`; `--remove`; the rest goes to vivarium.py). Arguments are quoted for systemd (`%%`, `$$`). Success = "Server started" in the journal of this start (printed by server.py: keep the words); a start that fails turns the service off.
- `README.md` — user docs: run, options, remote access, service; `docs/https.md` — password, certificate, trusting the CA. `docs/screenshot.png` — its picture (1280x900 at 2x), taken on the fake engine: never a real machine's data.

## Backend
- `Monitor` runs only while a page polls (`touch` on poll; stops `IDLE_STOP` s after the last one). Sampler: one-shot `/containers/{id}/stats` per running container every `INTERVAL` s through a thread pool; CPU from its own two samples (`counters`, `stats_point`: cores used, not %; the page shows docker-style % or % of the host, setting `cpuOfHost`); memory = usage − inactive_file, null when the kernel has no memory cgroup (the page shows –). Point = `[t, cores, mem, limit, rx/s, tx/s, read/s, write/s, pids]`. Ring buffers of `HISTORY` points per container and for the host. `points` keeps stopped containers (Stats charts); current numbers are only `current` (points of the last round), a failed reading keeps them for `STALE` s, and `api_poll` sends them only for containers that are up: never show the last point of `points` as a current value (charts: `live`).
- Host stats (`_host_sample`, `host_info`): `/proc/stat`, `meminfo`, `loadavg`, `uptime`, thermal_zone0, disk of the Docker root. Only when Docker is local and `--proc` exists (off for an engine in a VM or on a remote tcp endpoint). In a container: mount the host's /proc and /sys and pass `--proc` / `--sys`.
- Events: one `/events` stream into a ring (`EVENTS_MAX`); exec_*, top, resize, attach, detach dropped as noise; poll returns those after `cursor`; the page reloads images / volumes / networks on their events.
- `api_initial` = endpoint, interval, auth, compose version, `/info` + ApiVersion, or `{error}` when Docker is down (the page shows it and polls again). `api_df` (`/system/df`) is slow on a real engine: loaded at connect, for Volumes / Cleanup, after removals and by the side panel's ↻; never per poll.
- `api_prune` = build cache only; images, volumes, networks, containers are removed by id through `ACTIONS`. Never use `/volumes/prune`: before API 1.42 (Docker 23) it deletes named volumes too and refuses the filter `all`.
- `ACTIONS` lambdas `(id, body)`; container lifecycle verbs in `PARALLEL` (thread pool); result per id `{id, error?}`; Docker's own message through `docker_error`.
- Stacks (compose): `stream_compose` runs the `docker compose` CLI (`COMPOSE`, `compose_args` from labels `com.docker.compose.project`, `.working_dir`, `.config_files`); the folder must exist on this machine, else an error line. Stack start / stop / restart use the engine API on its containers.
- Streams: generator of messages → `ndjson()`; `None` = keepalive (empty line after `STREAM_IDLE` s); last message `{end}` / `{exit}` / `{error}`. A disconnect closes the Docker socket (generator `finally`).
- `Auth`: `CONFIG_DIR/auth.json` (`XDG_CONFIG_HOME` or ~/.config; 0600) holds the PBKDF2 hash, re-read when it changes (inode, mtime_ns, size). Sessions: random token in an HttpOnly SameSite=Strict cookie (Secure over HTTPS); `sessions.json` (0600) maps SHA-256(token) → expiry plus the salt of the password they belong to (another password = none valid). `session()` → '' / 'ok' / 'renewed' (once a day; `check_access` returns the token and the API answer sends the cookie again); `SESSION_DAYS` after the last use, at most `SESSIONS_MAX`; `logout` removes one; `--set-password` deletes the file. Failed logins per IP: 5 → blocked 30 s, doubling up to 1 h (behind a reverse proxy every client has the proxy's IP).
- HTTPS: `listen_problem` — a non-local `--host` needs a password and a certificate unless `--insecure`; `tls_files` — `--cert` / `--key`, else on a non-local host CONFIG_DIR/cert.pem + key.pem. `make_cert` (`--make-cert [NAME...]`) runs openssl with an own config: a one-off CA (key generated to stdout, passed on stdin, never written) signs a leaf (CA:FALSE, serverAuth, `CERT_DAYS` = 825 for Apple, SAN from `cert_names`: hostname, short name, short.local, localhost, extra NAMEs, `lan_addresses()` = source address of the default route, 127.0.0.1). `GET /ca.crt` serves the CA only when that leaf is in use (`ca_served`, also `ca` in initial). `fingerprint()` printed at start. No HSTS: it would bind every port of the host name to HTTPS (other web UIs on the same server).

## index.html layers
- `UI` — widgets, among them `createTable` (SHARED: columns with `cell` → `fillCell` or `actions` buttons, checks, sort, group rows, column widths), plus `createChart` (canvas, hover legend), `createPasswordInput`.
- Column widths: exactly one column (the first without `width`) stretches with the window; a dragged border trades px between its two columns, a double click fits them. The table never saves: `onResize(widths)` → command `columns` → `settings.columns[table id]` → `update(rows, { widths })`; a table with `onResize` must also get `widths` back, else the next refresh resets it. Ids: the four views, `layers`, `top`, `unused-<kind>`. Resizing the window never changes the saved widths; View → Reset column widths clears them all.
- Phones: CSS media queries at the end of `<style>` (touch sizes by `pointer:coarse`; layout; the views) and the same conditions in JS: `UI.narrow` (≤ 760 px wide), `UI.phone` (narrow or ≤ 500 px high = turned); change both together. A column with `wide: true` is left out on a narrow screen. On a phone the side panel covers the page (`App.sideShown`, `state.sideOpen`, not the saved setting), details show only for a picked row (a second tap = `deselect`), turned: beside the list. Fields stay ≥ 16 px on touch (else iOS zooms the page in); no right click there: every command in `rowMenu` must be in the menu bar too; "tap outside" = `pointerdown` (iOS sends no mouse events for a tap on an empty place).
- Tables that are only read (Processes, Layers) take `...App.ui.textTable(id)`: `selectText` (the mouse selects cell text) and a right click menu Copy selection / cell / row / table (`onContext(row, x, y, texts)`). In tables with picked rows text selection is off: copy items go into `rowMenu`. `copy` needs `navigator.clipboard` (HTTPS or localhost).
- `Docker` — formats (`size`, `rate`, `short`, `cpu`, `duration`, `ago`), `containerRows` (stack groups), `listRows` / `listSorts` / `listText`, `unused` + `totals` (Cleanup), `ansi`, `matcher` (log filter), `addLines` / `addPoints`, `pullLines`, `*Info` read-outs.
- `createLogView` — incremental log render; bump `log.rewritten` to force a full redraw (pull progress rewrites lines).
- `Api.call` / `Api.stream` (NDJSON) / `Api.post` — the only `fetch` in the page: header, JSON, failure → `UserError`, 401 → `Api.onUnauthorized` → command `needLogin`. The log download is a plain link (`/download/logs/<id>`).
- `App` — `settings` (localStorage key `vivarium`), `state`, `commands`. Reads go through `App.read(kind, name, body, apply, onError)` (a newer read of a kind drops the older answer; `App.load(name)` for lists and df). `pollLoop` → `applyPoll`; `afterChange` reloads lists after an action; `act(action, items, extra, label)` runs a write action (failures listed, then `afterChange`); `startTask` = task window for pull / compose output; logout reloads the page. Help → Download certificate (`downloadCa`, when `server.ca`); status item `plain` warns of HTTP on a non-local address.
- `App.ui` — views = tabs (`VIEWS`); each list view = `createTableView` + `createDetails` (tabs per `DETAILS`); Cleanup = `createCleanup`; side panel `createSide` (Host, Disk usage, Events, Docker). Context menus `rowMenu`. Windows in `createWindows` (settings, shortcuts, about, login, task) + `openRemove`, `openRename`, `openPolicy`, `openPull`.
- `App.commands` and `App.ui` are object literals: a duplicate key silently replaces the first. Grep a name before adding it. Every command id used in menus / tools must exist: a missing one throws when the menu opens.

## Adding things
- Read endpoint: `api_<name>` + entry in `API`; client `App.read(kind, name, body, apply)` (`apply` sets state; the command `got` runs it).
- Write action: lambda in `ACTIONS` (lifecycle verbs also in `PARALLEL`); client command calls `App.act(action, items, extra, label)`; ask first in a window for anything that deletes.
- Stream: generator in `STREAMS`; client `Api.stream` + a command that appends lines.
- New Docker field in a table: `container_row` (backend) → column `cell` (`containerColumns` etc.; the sum of the default px + 160 for Name decides when the table starts to scroll sideways) → sort key in `Docker.compare` / `listSorts`.

## Tests and checks
- Backend: `python3 -B vivarium.py --test` (add a `check` for new parsing / auth logic).
- UI logic: `runTests()` runs on every page load, results in the browser console.
- Without Docker: `python3 -B test/fake_docker.py --port 23750 --host-dir "$TMPDIR/fakehost"` and `python3 -B vivarium.py --docker tcp://127.0.0.1:23750 --port 8334 --proc "$TMPDIR/fakehost/proc" --sys "$TMPDIR/fakehost/sys"`, then open http://127.0.0.1:8334/; state in `App.state`. Login check: the same `XDG_CONFIG_HOME` for `--set-password` (reads stdin when piped), `--make-cert` and the server. HTTPS check: `--host 0.0.0.0` with a certificate, `curl --cacert <config>/vivarium/ca.crt https://127.0.0.1:<port>/` (a browser refuses the page until the CA is trusted).

## Docs routing (tags → doc). Match words of the request, file and function names; read every matching doc
stats, CPU, memory, sampler, Monitor, history, charts, host, temperature, /proc, events, poll → MAIN.md (Backend, index.html layers)
login, password, session, cookie, Auth, rate limit, TLS, HTTPS, certificate, --make-cert, CA, --cert, LAN, --insecure, Host header → MAIN.md (Backend, Rules), README.md, docs/https.md
compose, stack, docker compose, pull, up, down → MAIN.md (Backend)
service, systemd, install-service, autostart, run.sh → MAIN.md (Files), README.md (Run as a service)
phone, mobile, touch, narrow, iOS, table, columns, column width, resize, copy, clipboard, processes, layers, createTable, chart, createChart, logs, createLogView, exec, cleanup, prune, side panel, Api, fetch → MAIN.md (index.html layers)
fake engine, fake_docker, test, check → MAIN.md (Tests and checks)

## Docs format (for editing docs-ai/)
- Audience: developers and AI agents. English only. Every line must save a code search or prevent a mistake; otherwise cut it.
- Terse fragments. Format: `Name` (path) — what it does, 1-2 sentences.
- Allowed markdown: #/## headings, "-" lists, `code`. No tables, bold, emoji, diagrams, nesting deeper than 1.
- One topic = one place; MAIN.md is the index. Each file ≤ 100 lines.
- Current facts only: no plans, status, dates, history ("was", "once", "old"), local paths or personal data.
