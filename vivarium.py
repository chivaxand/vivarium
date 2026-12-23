#!/usr/bin/env python3
"""Vivarium: a Docker UI in the browser (containers, load graphs, logs, exec, images, volumes, networks, cleanup).
Stdlib only, Python 3.8+. Talks to the Docker Engine API (unix socket or tcp://); the docker command line tool is
needed only for the stack (compose) actions pull / up / down.

    python3 vivarium.py [--host 127.0.0.1] [--port 8333] [--docker unix:///var/run/docker.sock]
    python3 vivarium.py --set-password       # turn the login on (asks for the password; reads stdin when piped)
    python3 vivarium.py --remove-password    # turn it off
    python3 vivarium.py --make-cert [NAME...] # HTTPS certificate for the LAN (a one-off CA to trust on each device)
    python3 vivarium.py --test               # self-tests

API: POST /api/<name>, JSON body -> JSON; an expected failure -> 400 {error}; no or expired session -> 401.
  read:   initial, poll {cursor}, history {id ('' = host)}, images, volumes, networks, df, inspect {kind, id},
          top {id}, layers {id}
  write:  action {action, ids, ...} -> {ok, results: [{id, error?}]} (ACTIONS); prune {all, until} (build cache) -> {count, freed}
  stream: logs {id, tail, follow}, exec {id, cmd, shell}, pull {image}, compose {project, command}: NDJSON, one
          message per line, an empty line is a keepalive; the last message is {end} / {exit} / {error}
  auth:   login {password}, logout
  GET /download/logs/<id>: the whole log as a text file. GET /ca.crt: the CA of --make-cert (public).
Safety: the Docker socket gives root on the host. Without a password the server listens on 127.0.0.1 only, and every
request needs a localhost Host header (DNS rebinding). A LAN --host needs a password and HTTPS (the --make-cert
certificate is used by default), unless --insecure. Every /api request needs the X-Vivarium header (a cross-site page
cannot send it without a CORS preflight, which is never allowed). Sessions: random tokens in an HttpOnly SameSite=Strict
cookie (Secure over HTTPS), kept by the server (logout ends one); logins limited per address. Ids and names go into
Docker URLs only through name_arg.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import sys
import threading
import time
import traceback
import urllib.parse
from collections import deque

sys.dont_write_bytecode = True  # no __pycache__ next to the script
from server import HttpError, Request, Response, Server

ROOT = os.path.dirname(os.path.realpath(__file__))
HOST, PORT = '127.0.0.1', 8333
INTERVAL = 2.0            # seconds between two stats samples
STALE = 10                # seconds the numbers of a running container stay when its stats cannot be read
HISTORY = 900             # samples kept per container and for the host: 30 min
IDLE_STOP = 60            # the sampler and the events reader stop this long after the last poll
EVENTS_MAX = 300          # Docker events kept for the pages
STREAM_IDLE = 10          # a stream sends an empty keepalive line after this many seconds without data
LOG_TAIL_MAX = 20000      # lines of one logs request (the download takes all)
EXEC_MAX = 4000           # characters of an exec command
SESSION_DAYS = 7          # a session ends this long after its last use
SESSIONS_MAX = 50
CERT_DAYS = 825           # longest validity Apple devices accept for a trusted TLS certificate
PBKDF2_ROUNDS = 300_000
CONFIG_DIR = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'), 'vivarium')
SOCKETS = ('/var/run/docker.sock', '$XDG_RUNTIME_DIR/docker.sock', '~/.docker/run/docker.sock',
           '~/.colima/default/docker.sock', '~/.orbstack/run/docker.sock', '~/.rd/docker.sock')
LOCAL_HOSTS = ('127.0.0.1', 'localhost', '[::1]', '::1')
COMPOSE = {'pull': ['pull'], 'up': ['up', '-d', '--remove-orphans'], 'down': ['down'], 'restart': ['restart']}
SECURITY_HEADERS = {
    'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer'}


class ApiError(Exception):
    """Expected failure with a message for the user (bad input, Docker refused, Docker not reachable)."""


NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,254}')
IMAGE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,254}')


def name_arg(value, what='name'):
    """An id or a name that goes into a Docker URL path: no '/', no '..', no leading '-' or '.'."""
    if not isinstance(value, str) or not NAME.fullmatch(value) or '..' in value:
        raise ApiError(f'Bad {what}: {value!r}')
    return value


def url(template, *names):
    return template.format(*(urllib.parse.quote(name_arg(n), safe=':@') for n in names))


def image_ref(value):
    """'nginx', 'ghcr.io/x/y:1.2', 'localhost:5000/app', 'nginx@sha256:...' -> (fromImage, tag) of POST /images/create."""
    if not isinstance(value, str) or not IMAGE.fullmatch(value.strip()) or '..' in value:
        raise ApiError(f'Bad image name: {value!r}')
    value = value.strip()
    if '@' in value:
        return value, None
    if ':' in value.rsplit('/', 1)[-1]:
        name, tag = value.rsplit(':', 1)
        return name, tag
    return value, 'latest'


# **************************************** Docker Engine API client ****************************************

def find_docker(arg=None):
    """Endpoint URL: --docker, DOCKER_HOST, else the first Docker socket that exists."""
    if arg or os.environ.get('DOCKER_HOST'):
        return arg or os.environ['DOCKER_HOST']
    for path in SOCKETS:
        path = os.path.expanduser(os.path.expandvars(path))
        if '$' not in path and os.path.exists(path):
            return 'unix://' + path
    return 'unix://' + SOCKETS[0]


def docker_error(data, status):
    try:
        message = json.loads(data).get('message')
    except (ValueError, AttributeError):
        message = None
    return message or data.decode('utf-8', 'replace').strip() or f'Docker answered {status}'


class Reply:
    """An HTTP/1.x answer read straight from the socket: status, headers, then the body by Content-Length, by chunks
    or up to EOF (exec start). Not http.client: a stream read here may time out (keepalive) and go on, which the
    buffered socket file of http.client does not survive."""

    def __init__(self, sock):
        self.sock, self.buf = sock, b''
        while b'\r\n\r\n' not in self.buf:
            if not self._recv():
                raise ApiError('Docker closed the connection')
        head, self.buf = self.buf.split(b'\r\n\r\n', 1)
        lines = head.decode('latin-1').split('\r\n')
        self.status = int(lines[0].split(' ', 2)[1])
        self.headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(':')
            self.headers[name.strip().lower()] = value.strip()
        self.chunked = 'chunked' in self.headers.get('transfer-encoding', '').lower()
        length = self.headers.get('content-length')
        self.left = 0 if self.status in (204, 304) else int(length) if length and not self.chunked else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.sock.close()

    def _recv(self):
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            raise
        except OSError as e:
            raise ApiError(f'Docker connection lost: {e}') from None
        self.buf += data
        return bool(data)

    def body(self, idle=None):
        """Body bytes as they arrive. idle: seconds without data after which it yields b'' (a keepalive that lets a
        streaming caller notice that its own client has gone) and waits on; without it a silence is an error."""
        if idle:
            self.sock.settimeout(idle)
        size = 0          # chunked: bytes left in the current chunk
        while True:
            if self.chunked and size == 0:
                end = self.buf.find(b'\r\n')
                if end >= 0:
                    line, self.buf = self.buf[:end], self.buf[end + 2:]
                    if line.strip():                  # empty: the CRLF after a chunk's data
                        size = int(line.split(b';')[0], 16)
                        if not size:
                            return
                    continue
            elif not self.chunked and self.left == 0:
                return
            elif self.buf:
                limit = size if self.chunked else self.left           # None: up to EOF
                data = self.buf if limit is None else self.buf[:limit]
                self.buf = self.buf[len(data):]
                if self.chunked:
                    size -= len(data)
                elif self.left is not None:
                    self.left -= len(data)
                yield data
                continue
            try:
                more = self._recv()
            except socket.timeout:
                if not idle:
                    raise ApiError('Docker did not answer in time') from None
                yield b''
                continue
            if not more:
                if self.chunked or self.left:
                    raise ApiError('Docker closed the connection')
                return

    def read(self):
        return b''.join(self.body())


class Docker:
    def __init__(self, endpoint):
        self.url = endpoint
        parts = urllib.parse.urlsplit(endpoint)
        if parts.scheme == 'unix':
            self.unix, self.address = parts.path, None
        elif parts.scheme in ('tcp', 'http'):
            self.unix, self.address = None, (parts.hostname or '127.0.0.1', parts.port or 2375)
        else:
            raise SystemExit(f'Unsupported Docker endpoint {endpoint!r}: use unix:///path or tcp://host:port')

    @property
    def local(self):
        """The engine runs on this machine (its /proc is the Docker host's)."""
        return bool(self.unix) or self.address[0] in LOCAL_HOSTS

    def open(self, method, path, query=None, body=None, timeout=30):
        """Sends a request -> Reply with the status and headers read. ApiError when Docker is not reachable."""
        if query:
            path += '?' + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = b'' if body is None else json.dumps(body).encode()
        head = (f'{method} {path} HTTP/1.1\r\nHost: docker\r\nUser-Agent: vivarium\r\nConnection: close\r\n'
                f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n')
        if self.unix and not hasattr(socket, 'AF_UNIX'):
            raise ApiError('Python on Windows has no unix sockets: run Vivarium inside WSL, or give it an engine with '
                           '--docker tcp://host:2375')
        sock = None
        try:
            if self.unix:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(self.unix)
            else:
                sock = socket.create_connection(self.address, timeout)
            sock.sendall(head.encode('latin-1') + data)
            return Reply(sock)
        except BaseException as e:
            if sock:
                sock.close()
            if isinstance(e, PermissionError) and self.unix:
                raise ApiError(f'No permission for {self.unix}: add the user to the docker group '
                               '(sudo usermod -aG docker $USER, then log in again)') from None
            if isinstance(e, socket.timeout):
                raise ApiError('Docker did not answer in time') from None
            if isinstance(e, (OSError, ValueError)):
                raise ApiError(f'Docker is not reachable at {self.url}: {getattr(e, "strerror", None) or e}') from None
            raise

    def call(self, method, path, query=None, body=None, timeout=30, raw=False):
        """The whole answer: parsed JSON (raw: bytes). Docker's own error message -> ApiError."""
        with self.open(method, path, query, body, timeout) as reply:
            data = reply.read()
        if reply.status >= 400:
            raise ApiError(docker_error(data, reply.status))
        if raw:
            return data
        return json.loads(data) if data.strip() else None

    def stream(self, method, path, query=None, body=None):
        """Reply of a streaming request (logs, events, pull, exec); an error status -> ApiError."""
        reply = self.open(method, path, query, body)
        if reply.status >= 400:
            with reply:
                raise ApiError(docker_error(reply.read(), reply.status))
        return reply


def json_lines(chunks):
    """Objects of an NDJSON byte stream; None for a keepalive (b'')."""
    rest = b''
    for data in chunks:
        if not data:
            yield None
            continue
        *lines, rest = (rest + data).split(b'\n')
        for line in lines:
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError:
                    pass


def frames(chunks, tty):
    """(stream, bytes) pieces of a log / exec stream, stream 1 = stdout, 2 = stderr; (0, b'') = keepalive.
    Without a TTY Docker sends frames: [stream, 0, 0, 0, size (4 bytes, big endian)] + data; with one, raw output."""
    buf = b''
    for data in chunks:
        if not data:
            yield 0, b''
        elif tty:
            yield 1, data
        else:
            buf += data
            while len(buf) >= 8:
                size = int.from_bytes(buf[4:8], 'big')
                if len(buf) < 8 + size:
                    break
                yield (2 if buf[0] == 2 else 1), buf[8:8 + size]
                buf = buf[8 + size:]


def text_lines(pieces, timestamps):
    """Lists of [stream, time, text] lines, one list per piece that ends lines; None for a keepalive. A line split
    over pieces is joined; with timestamps Docker puts an RFC 3339 time and a space before every line."""
    rest = {1: b'', 2: b''}

    def line(stream, raw):
        text = raw.decode('utf-8', 'replace').rstrip('\r')
        stamp = ''
        if timestamps and text[:4].isdigit():
            stamp, _, text = text.partition(' ')
        return [stream, stamp, text]

    for stream, data in pieces:
        if not data:
            yield None
            continue
        *done, rest[stream] = (rest[stream] + data).split(b'\n')
        if done:
            yield [line(stream, raw) for raw in done]
    last = [line(stream, raw) for stream, raw in rest.items() if raw]
    if last:
        yield last


# **************************************** Rows for the page ****************************************

def container_row(c):
    labels = c.get('Labels') or {}
    ports, seen = [], set()
    for p in c.get('Ports') or []:             # IPv4 and IPv6 bindings of one port come twice
        key = (p.get('PrivatePort'), p.get('PublicPort') or 0, p.get('Type', 'tcp'))
        if key not in seen:
            seen.add(key)
            ports.append(list(key))
    ports.sort(key=lambda p: (not p[1], p[1], p[0]))
    nets = (c.get('NetworkSettings') or {}).get('Networks') or {}
    return {
        'id': c['Id'], 'name': (c.get('Names') or ['/' + c['Id'][:12]])[0].lstrip('/'),
        'image': c.get('Image', ''), 'imageId': c.get('ImageID', ''), 'command': c.get('Command', ''),
        'state': c.get('State', ''), 'status': c.get('Status', ''), 'created': c.get('Created', 0), 'ports': ports,
        'project': labels.get('com.docker.compose.project', ''), 'service': labels.get('com.docker.compose.service', ''),
        'workdir': labels.get('com.docker.compose.project.working_dir', ''),
        'files': labels.get('com.docker.compose.project.config_files', ''),
        'networks': {name: [n.get('NetworkID', ''), n.get('IPAddress', '')] for name, n in nets.items()},
        'volumes': [m.get('Name', '') for m in c.get('Mounts') or [] if m.get('Type') == 'volume'],
    }


def counters(s, now):
    """Raw counters of one /stats answer."""
    cpu = s.get('cpu_stats') or {}
    usage = cpu.get('cpu_usage') or {}
    mem = s.get('memory_stats') or {}
    extra = mem.get('stats') or {}
    cache = extra.get('total_inactive_file', extra.get('inactive_file', 0))      # cgroup v1 / v2, as `docker stats`
    used = mem.get('usage', 0)
    nets = (s.get('networks') or {}).values()
    io = (s.get('blkio_stats') or {}).get('io_service_bytes_recursive') or []
    return {'t': now, 'cpu': usage.get('total_usage', 0), 'system': cpu.get('system_cpu_usage', 0),
            'cpus': cpu.get('online_cpus') or len(usage.get('percpu_usage') or []) or 1,
            'mem': used - cache if 0 < cache < used else used or None, 'limit': mem.get('limit', 0),
            'rx': sum(n.get('rx_bytes', 0) for n in nets), 'tx': sum(n.get('tx_bytes', 0) for n in nets),
            'read': sum(e.get('value', 0) for e in io if e.get('op', '').lower() == 'read'),
            'write': sum(e.get('value', 0) for e in io if e.get('op', '').lower() == 'write'),
            'pids': (s.get('pids_stats') or {}).get('current', 0)}


def stats_point(prev, cur):
    """[time, cores used, memory, memory limit, rx/s, tx/s, read/s, write/s, processes] between two samples.
    Memory is None when the kernel does not count it (docker info: No memory limit support)."""
    dt = max(cur['t'] - prev['t'], 1e-3)
    used, system = cur['cpu'] - prev['cpu'], cur['system'] - prev['system']
    cores = used / system * cur['cpus'] if system > 0 else used / (dt * 1e9)

    def rate(key):
        return round(max(cur[key] - prev[key], 0) / dt)
    return [round(cur['t'], 1), round(max(cores, 0), 3), cur['mem'], cur['limit'],
            rate('rx'), rate('tx'), rate('read'), rate('write'), cur['pids']]


def event_row(m):
    """A Docker event for the page, None for noise (exec_* of health checks, top, resize)."""
    action = m.get('Action') or m.get('status') or ''
    if action.startswith('exec_') or action in ('top', 'resize', 'attach', 'detach'):
        return None
    actor = m.get('Actor') or {}
    attrs = actor.get('Attributes') or {}
    ident = actor.get('ID') or m.get('id') or ''
    return {'time': m.get('time', 0), 'type': m.get('Type', ''), 'action': action, 'id': ident,
            'name': attrs.get('name') or attrs.get('image') or ident[:12],
            'container': attrs.get('container', '')}


def read_text(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cpu_counters(stat_text):
    """(busy, total) jiffies of all CPUs and the CPU count from /proc/stat."""
    first = stat_text.split('\n', 1)[0].split()
    fields = [int(x) for x in first[1:9]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)       # idle + iowait
    count = len(re.findall(r'^cpu\d+ ', stat_text, re.M)) or 1
    return sum(fields) - idle, sum(fields), count


def meminfo(text):
    """/proc/meminfo -> {name: bytes}."""
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(':')
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[name] = int(parts[0]) * (1024 if parts[1:2] == ['kB'] else 1)
    return values


# **************************************** Sampler and events ****************************************

class Monitor:
    """Stats of the running containers and of the host every INTERVAL s, kept HISTORY samples back, and the Docker
    events stream. Runs only while a page polls: both threads stop IDLE_STOP s after the last poll."""

    def __init__(self):
        self.lock = threading.Lock()
        self.polled = 0.0
        self.threads = {}
        self.points = {}           # container id -> deque of stats_point
        self.last = {}             # container id -> counters of the previous sample
        self.current = {}          # container id -> stats_point of the last round only (points also keep stopped containers)
        self.host = deque(maxlen=HISTORY)       # [time, cores used, memory used, swap used, temperature]
        self.host_last = None
        self.events = deque(maxlen=EVENTS_MAX)
        self.seq = 0
        self.pool = concurrent.futures.ThreadPoolExecutor(8, thread_name_prefix='stats')

    def touch(self):
        with self.lock:
            self.polled = time.monotonic()
            for name, target in (('sampler', self._sample_loop), ('events', self._event_loop)):
                if not (self.threads.get(name) and self.threads[name].is_alive()):
                    self.threads[name] = threading.Thread(target=target, name=name, daemon=True)
                    self.threads[name].start()

    def active(self):
        return time.monotonic() - self.polled < IDLE_STOP

    def _sample_loop(self):
        while self.active():
            start = time.monotonic()
            try:
                self.sample()
            except ApiError:
                pass                                   # Docker down: the poll reports it
            except Exception:
                traceback.print_exc()
            time.sleep(max(0.2, INTERVAL - (time.monotonic() - start)))
        with self.lock:
            self.current = {}

    def _stats(self, cid):
        try:
            return counters(DOCKER.call('GET', url('/containers/{}/stats', cid), {'stream': 'false', 'one-shot': 'true'},
                                        timeout=5), time.time())
        except ApiError:
            return None

    def _running(self):
        return [c['Id'] for c in DOCKER.call('GET', '/containers/json', timeout=10)]

    def sample(self):
        ids = self._running()
        results = list(self.pool.map(self._stats, ids))
        now = time.time()
        with self.lock:
            last, self.last, old, self.current = self.last, {}, self.current, {}
            for cid, cur in zip(ids, results):
                if not cur:                            # one failed reading of a running container: keep its numbers for a while
                    if cid in last and now - last[cid]['t'] < STALE:
                        self.last[cid] = last[cid]
                        self.current.update({cid: old[cid]} if cid in old else {})
                else:
                    self.last[cid] = cur
                    if cid in last and cur['cpu'] >= last[cid]['cpu']:        # a restart resets the counters
                        self.current[cid] = stats_point(last[cid], cur)
                        self.points.setdefault(cid, deque(maxlen=HISTORY)).append(self.current[cid])
            for cid in [c for c, p in self.points.items() if not p or p[-1][0] < now - HISTORY * INTERVAL]:
                del self.points[cid]
            self._host_sample(now)

    def _host_sample(self, now):
        if not HOST_STATS:
            return
        stat, mem = read_text(PROC + '/stat'), read_text(PROC + '/meminfo')
        if not stat or not mem:
            return
        busy, total, count = cpu_counters(stat)
        m = meminfo(mem)
        prev, self.host_last = self.host_last, (busy, total)
        if prev and total > prev[1]:
            cores = (busy - prev[0]) / (total - prev[1]) * count
            used = m.get('MemTotal', 0) - m.get('MemAvailable', m.get('MemFree', 0))
            swap = m.get('SwapTotal', 0) - m.get('SwapFree', 0)
            self.host.append([round(now, 1), round(cores, 3), used, swap, temperature()])

    def _event_loop(self):
        while self.active():
            try:
                with DOCKER.stream('GET', '/events', {'since': str(int(time.time()))}) as reply:
                    for m in json_lines(reply.body(idle=5)):
                        if not self.active():
                            return
                        row = m and event_row(m)
                        if row:
                            with self.lock:
                                self.seq += 1
                                self.events.append({**row, 'seq': self.seq})
            except ApiError:
                time.sleep(5)

    def latest(self, ids):
        with self.lock:
            return {cid: self.current[cid] for cid in ids if cid in self.current}

    def history(self, ident):
        with self.lock:
            return list(self.points.get(ident, ())) if ident else list(self.host)

    def events_after(self, cursor):
        with self.lock:
            return [e for e in self.events if e['seq'] > cursor], self.seq

    def host_info(self):
        if not HOST_STATS:
            return None
        stat, mem = read_text(PROC + '/stat'), read_text(PROC + '/meminfo')
        if not stat or not mem:
            return None
        m = meminfo(mem)
        load = (read_text(PROC + '/loadavg') or '0 0 0').split()[:3]
        uptime = (read_text(PROC + '/uptime') or '0').split()[0]
        root = DOCKER_ROOT if DOCKER_ROOT and os.path.exists(DOCKER_ROOT) else '/'
        disk = shutil.disk_usage(root)
        with self.lock:
            point = self.host[-1] if self.host else None
        return {'cpus': cpu_counters(stat)[2], 'memTotal': m.get('MemTotal', 0), 'swapTotal': m.get('SwapTotal', 0),
                'load': [float(x) for x in load], 'uptime': float(uptime), 'point': point,
                'disk': {'path': root, 'total': disk.total, 'used': disk.total - disk.free}}


def temperature():
    text = read_text(SYS + '/class/thermal/thermal_zone0/temp')
    try:
        return round(int(text) / 1000, 1)
    except (TypeError, ValueError):
        return None


# **************************************** Login ****************************************

class Auth:
    """One password: its PBKDF2 hash in CONFIG_DIR/auth.json (0600, re-read when it changes, so --set-password works on
    a running server). Sessions: a random token in an HttpOnly cookie; the server keeps SHA-256(token) -> expiry in
    sessions.json (0600), so a restart keeps them, logout ends one and a new password ends all. A session lives
    SESSION_DAYS after its last use (renewed at most once a day)."""

    def __init__(self, path):
        self.path, self.mtime, self.data = path, None, {}
        self.sessions_path = os.path.join(os.path.dirname(path), 'sessions.json')
        self.sessions = None       # {sha256(token): expiry}, read on first use
        self.lock = threading.Lock()
        self.failures = {}         # address -> (failed attempts, blocked until)

    def _load(self):
        try:
            st = os.stat(self.path)
            mtime = (st.st_ino, st.st_mtime_ns, st.st_size)    # set_password replaces the file: a new inode
        except OSError:
            self.mtime, self.data = None, {}
            return self.data
        if mtime != self.mtime:
            try:
                with open(self.path) as f:
                    self.data = json.load(f)
            except (OSError, ValueError):
                self.data = {}
            self.mtime, self.sessions = mtime, None             # sessions of another password are dropped on read
        return self.data

    @property
    def enabled(self):
        return bool(self._load().get('hash'))

    @staticmethod
    def _hash(password, salt, rounds):
        return hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), rounds).hex()

    @staticmethod
    def _write(path, data):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def set_password(self, password):
        salt = secrets.token_hex(16)
        self._write(self.path, {'salt': salt, 'rounds': PBKDF2_ROUNDS, 'hash': self._hash(password, salt, PBKDF2_ROUNDS)})
        self.remove(sessions_only=True)

    def remove(self, sessions_only=False):
        for path in [self.sessions_path] + ([] if sessions_only else [self.path]):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        self.sessions = None

    def check(self, password):
        d = self._load()
        if not d.get('hash') or not isinstance(password, str):
            return False
        return hmac.compare_digest(self._hash(password, d['salt'], d['rounds']), d['hash'])

    def _store(self, now):
        """The sessions of the current password, expired ones dropped (call with the lock held)."""
        salt = self._load().get('salt')
        if self.sessions is None:
            try:
                with open(self.sessions_path) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            self.sessions = data.get('sessions', {}) if data.get('salt') == salt else {}
        self.sessions = {k: v for k, v in self.sessions.items() if v > now}
        return self.sessions

    def _save(self):
        self._write(self.sessions_path, {'salt': self._load().get('salt'), 'sessions': self.sessions})

    def login(self, now=None):
        """A new session: its token for the cookie."""
        now, token = now or time.time(), secrets.token_urlsafe(32)
        with self.lock:
            store = self._store(now)
            store[hashlib.sha256(token.encode()).hexdigest()] = now + SESSION_DAYS * 86400
            for key in sorted(store, key=store.get)[:-SESSIONS_MAX]:
                del store[key]                                   # too many: the least recently used go
            self._save()
        return token

    def session(self, token, now=None):
        """'' = no valid session; 'ok'; 'renewed' = valid and extended (send the cookie again)."""
        if not token or not self.enabled:
            return ''
        now, key = now or time.time(), hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            store = self._store(now)
            if key not in store:
                return ''
            if store[key] - now > (SESSION_DAYS - 1) * 86400:
                return 'ok'
            store[key] = now + SESSION_DAYS * 86400
            self._save()
        return 'renewed'

    def logout(self, token):
        with self.lock:
            if self._store(time.time()).pop(hashlib.sha256((token or '').encode()).hexdigest(), None):
                self._save()

    def blocked(self, ip, now=None):
        """Seconds this address must wait before the next try (5 failures -> 30 s, doubling up to an hour)."""
        until = self.failures.get(ip, (0, 0))[1]
        return max(0, int(until - (now or time.time())))

    def failed(self, ip, now=None):
        count = self.failures.get(ip, (0, 0))[0] + 1
        wait = 0 if count < 5 else min(3600, 30 * 2 ** (count - 5))
        self.failures[ip] = (count, (now or time.time()) + wait)

    def passed(self, ip):
        self.failures.pop(ip, None)


def session_cookie(req):
    for part in (req.headers.get('Cookie') or '').split(';'):
        name, _, value = part.strip().partition('=')
        if name == 'vivarium':
            return value
    return ''


def set_cookie(response, value, max_age):
    secure = '; Secure' if app.certfile else ''
    response.headers['Set-Cookie'] = f'vivarium={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}'
    return response


# **************************************** HTTPS ****************************************

def cert_names(hostname, addresses, extra=()):
    """subjectAltName entries of --make-cert: the host name, its short name and short.local (mDNS), localhost,
    extra names / addresses, the LAN addresses, 127.0.0.1."""
    short = hostname.split('.')[0]
    entries = []
    for name in (hostname, short, short + '.local', 'localhost', *extra, *addresses, '127.0.0.1'):
        try:
            entry = 'IP:' + str(ipaddress.ip_address(name))
        except ValueError:
            if not re.fullmatch(r'[A-Za-z0-9*][A-Za-z0-9.-]*', name):
                raise ApiError(f'Not a host name or an address: {name!r}')
            entry = 'DNS:' + name.lower()
        if entry not in entries:
            entries.append(entry)
    return entries


def lan_addresses():
    """This machine's IPv4 address on the network (the source of its default route; nothing is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 9))                        # a documentation address: never reached
            address = s.getsockname()[0]
    except OSError:
        return []
    return [] if address.startswith('127.') else [address]


def make_cert(folder, hostname, addresses, extra=()):
    """--make-cert: a one-off CA and a server certificate signed by it (CERT_DAYS, serverAuth, cert_names) in
    `folder`: ca.crt (to trust on every device), cert.pem, key.pem (0600). The CA key lives only in memory here,
    so the trusted CA can never sign anything else; a new certificate = a new CA to trust. Needs the openssl tool."""
    exe = shutil.which('openssl')
    if not exe:
        raise ApiError('The openssl tool is not installed (Debian / Ubuntu: sudo apt install openssl)')
    san = ','.join(cert_names(hostname, addresses, extra))
    short = hostname.split('.')[0]
    config = ('[req]\ndistinguished_name = dn\n[dn]\n'                     # names come from -subj
              '[ca]\nbasicConstraints = critical, CA:TRUE, pathlen:0\nkeyUsage = critical, keyCertSign, cRLSign\n'
              'subjectKeyIdentifier = hash\n'
              '[leaf]\nbasicConstraints = critical, CA:FALSE\nkeyUsage = critical, digitalSignature, keyEncipherment\n'
              f'extendedKeyUsage = serverAuth\nsubjectAltName = {san}\nsubjectKeyIdentifier = hash\n'
              'authorityKeyIdentifier = keyid\n')
    os.makedirs(folder, mode=0o700, exist_ok=True)

    def openssl(*args, key=''):                                # the CA key goes in on stdin, never into a file
        p = subprocess.run([exe, *args], input=key, capture_output=True, text=True, timeout=120, cwd=tmp)
        if p.returncode:
            raise ApiError('openssl failed: ' + (p.stderr.strip() or p.stdout.strip())[-500:])
        return p.stdout

    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        with open(os.path.join(tmp, 'openssl.cnf'), 'w') as f:
            f.write(config)
        days = str(CERT_DAYS)
        ca_key = openssl('genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048')
        openssl('req', '-x509', '-new', '-key', '/dev/stdin', '-sha256', '-days', days, '-config', 'openssl.cnf',
                '-extensions', 'ca', '-subj', f'/CN=Vivarium CA {short} {time.strftime("%Y-%m-%d")}', '-out', 'ca.crt',
                key=ca_key)
        openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-sha256', '-config', 'openssl.cnf',
                '-subj', f'/CN={short}', '-keyout', 'key.pem', '-out', 'leaf.csr')
        openssl('x509', '-req', '-in', 'leaf.csr', '-CA', 'ca.crt', '-CAkey', '/dev/stdin', '-sha256', '-days', days,
                '-set_serial', '0x' + secrets.token_hex(16), '-extfile', 'openssl.cnf', '-extensions', 'leaf',
                '-out', 'cert.pem', key=ca_key)
        del ca_key
        os.chmod(os.path.join(tmp, 'key.pem'), 0o600)
        for name in ('key.pem', 'cert.pem', 'ca.crt'):
            os.replace(os.path.join(tmp, name), os.path.join(folder, name))
    return san


def fingerprint(path):
    """SHA-256 of the first certificate in a PEM file, as browsers show it (AB:CD:...)."""
    with open(path) as f:
        m = re.search(r'-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----', f.read(), re.S)
    if not m:
        raise ApiError(f'No certificate in {path}')
    return ':'.join(f'{b:02X}' for b in hashlib.sha256(base64.b64decode(''.join(m.group(1).split()))).digest())


def tls_files(host, cert, key):
    """--cert / --key as given; on a LAN address without them, those of --make-cert when they exist."""
    if cert or host in LOCAL_HOSTS:
        return cert, key
    cert, key = os.path.join(CONFIG_DIR, 'cert.pem'), os.path.join(CONFIG_DIR, 'key.pem')
    return (cert, key) if os.path.exists(cert) and os.path.exists(key) else (None, None)


def listen_problem(host, password, tls, insecure):
    """Why the server must not listen on `host` ('' = fine). A LAN address needs a password and HTTPS."""
    if host in LOCAL_HOSTS or insecure:
        return ''
    if not password:
        return (f'Refusing to listen on {host} without a password: whoever opens the page controls Docker, which is '
                'root on this machine. Set one with --set-password (or pass --insecure).')
    if not tls:
        return (f'Refusing plain HTTP on {host}: the password and the session would cross the network in clear '
                'text. Make a certificate with --make-cert (or pass --cert / --key, or --insecure).')
    return ''


# **************************************** Read endpoints ****************************************

def all_containers():
    return DOCKER.call('GET', '/containers/json', {'all': 1})


def compose_version():
    """Version of `docker compose` (the plugin), '' when there is none. Asked once."""
    global COMPOSE_VERSION
    if COMPOSE_VERSION is None:
        exe, COMPOSE_VERSION = shutil.which('docker'), ''
        if exe:
            try:
                p = subprocess.run([exe, 'compose', 'version', '--short'], capture_output=True, text=True, timeout=15,
                                   env={**os.environ, 'DOCKER_HOST': DOCKER.url})
                COMPOSE_VERSION = p.stdout.strip() if p.returncode == 0 else ''
            except (OSError, subprocess.TimeoutExpired):
                pass
    return COMPOSE_VERSION


def api_initial(body):
    global DOCKER_ROOT
    result = {'endpoint': DOCKER.url, 'interval': INTERVAL, 'historyMax': HISTORY, 'auth': AUTH.enabled,
              'server': socket.gethostname(), 'compose': compose_version(), 'ca': ca_served()}
    try:
        info, version = DOCKER.call('GET', '/info'), DOCKER.call('GET', '/version')
    except ApiError as e:
        return {**result, 'error': str(e)}
    DOCKER_ROOT = info.get('DockerRootDir') or ''
    keys = ('Name', 'ServerVersion', 'OperatingSystem', 'OSType', 'Architecture', 'KernelVersion', 'NCPU', 'MemTotal',
            'Driver', 'DockerRootDir', 'CgroupVersion', 'CgroupDriver', 'LoggingDriver', 'Containers',
            'ContainersRunning', 'ContainersPaused', 'ContainersStopped', 'Images')
    return {**result, 'docker': {**{k: info.get(k) for k in keys}, 'ApiVersion': version.get('ApiVersion', '')}}


def api_poll(body):
    MONITOR.touch()
    events, cursor = MONITOR.events_after(int(body.get('cursor') or 0))
    rows = [container_row(c) for c in all_containers()]
    up = [r['id'] for r in rows if r['state'] in ('running', 'paused', 'restarting')]         # stopped a moment ago: no numbers
    return {'time': time.time(), 'containers': rows, 'stats': MONITOR.latest(up),
            'host': MONITOR.host_info(), 'events': events, 'cursor': cursor}


def api_history(body):
    ident = body.get('id') or ''
    return {'id': ident, 'points': MONITOR.history(ident and name_arg(ident, 'container'))}


def api_images(body):
    users = {}
    for c in all_containers():
        users.setdefault(c.get('ImageID'), []).append((c.get('Names') or ['?'])[0].lstrip('/'))
    images = []
    for i in DOCKER.call('GET', '/images/json'):
        tags = [t for t in i.get('RepoTags') or [] if t != '<none>:<none>']
        repo = (i.get('RepoDigests') or ['<none>@'])[0].split('@')[0]
        images.append({'id': i['Id'], 'tags': tags, 'repo': repo, 'created': i.get('Created', 0),
                       'size': i.get('Size', 0), 'containers': users.get(i['Id'], []), 'dangling': not tags})
    return {'images': images}


def api_volumes(body):
    users = {}
    for c in all_containers():
        for m in c.get('Mounts') or []:
            if m.get('Type') == 'volume':
                users.setdefault(m.get('Name'), []).append((c.get('Names') or ['?'])[0].lstrip('/'))
    volumes = []
    for v in DOCKER.call('GET', '/volumes').get('Volumes') or []:
        labels = v.get('Labels') or {}
        volumes.append({'id': v['Name'], 'name': v['Name'], 'driver': v.get('Driver', ''), 'created': v.get('CreatedAt', ''),
                        'mountpoint': v.get('Mountpoint', ''), 'project': labels.get('com.docker.compose.project', ''),
                        'anonymous': 'com.docker.volume.anonymous' in labels or bool(re.fullmatch(r'[0-9a-f]{64}', v['Name'])),
                        'containers': users.get(v['Name'], [])})
    return {'volumes': volumes}


def api_networks(body):
    users = {}
    for c in all_containers():
        for n in ((c.get('NetworkSettings') or {}).get('Networks') or {}).values():
            users.setdefault(n.get('NetworkID'), []).append([(c.get('Names') or ['?'])[0].lstrip('/'), n.get('IPAddress', '')])
    networks = []
    for n in DOCKER.call('GET', '/networks'):
        configs = (n.get('IPAM') or {}).get('Config') or []
        networks.append({'id': n['Id'], 'name': n.get('Name', ''), 'driver': n.get('Driver', ''), 'scope': n.get('Scope', ''),
                         'internal': n.get('Internal', False), 'created': n.get('Created', ''),
                         'subnets': [c['Subnet'] for c in configs if c.get('Subnet')],
                         'gateways': [c['Gateway'] for c in configs if c.get('Gateway')],
                         'project': (n.get('Labels') or {}).get('com.docker.compose.project', ''),
                         'builtin': n.get('Name') in ('bridge', 'host', 'none'), 'containers': users.get(n['Id'], [])})
    return {'networks': networks}


def api_df(body):
    """Sizes from /system/df (slow: Docker walks the volumes); the page merges them into its lists."""
    df = DOCKER.call('GET', '/system/df', timeout=600)
    return {
        'layers': df.get('LayersSize', 0),
        'images': {i['Id']: [i.get('Size', 0), max(i.get('SharedSize', 0), 0), i.get('Containers', 0)] for i in df.get('Images') or []},
        'containers': {c['Id']: [c.get('SizeRw', 0), c.get('State', '')] for c in df.get('Containers') or []},
        'volumes': {v['Name']: [(v.get('UsageData') or {}).get('Size', -1), (v.get('UsageData') or {}).get('RefCount', 0)]
                    for v in df.get('Volumes') or []},
        'build': [{'id': b.get('ID', ''), 'type': b.get('Type', ''), 'description': b.get('Description', ''),
                   'size': b.get('Size', 0), 'inUse': b.get('InUse', False), 'shared': b.get('Shared', False),
                   'created': b.get('CreatedAt', ''), 'lastUsed': b.get('LastUsedAt') or '', 'usage': b.get('UsageCount', 0)}
                  for b in df.get('BuildCache') or []],
    }


INSPECT = {'container': '/containers/{}/json', 'image': '/images/{}/json', 'volume': '/volumes/{}', 'network': '/networks/{}'}


def api_inspect(body):
    template = INSPECT.get(body.get('kind'))
    if not template:
        raise ApiError(f'Bad kind: {body.get("kind")!r}')
    return {'data': DOCKER.call('GET', url(template, body.get('id')))}


def api_top(body):
    path = url('/containers/{}/top', body.get('id'))
    try:
        top = DOCKER.call('GET', path, {'ps_args': 'aux'})
    except ApiError:
        top = DOCKER.call('GET', path)          # a ps without BSD options (busybox)
    return {'titles': top.get('Titles') or [], 'processes': top.get('Processes') or []}


def api_layers(body):
    return {'layers': [{'id': h.get('Id', ''), 'created': h.get('Created', 0), 'by': h.get('CreatedBy', ''),
                        'size': h.get('Size', 0), 'tags': h.get('Tags') or [], 'comment': h.get('Comment', '')}
                       for h in DOCKER.call('GET', url('/images/{}/history', body.get('id')))]}


# **************************************** Write endpoints ****************************************

def flag(value):
    return '1' if value else '0'


def stop_time(body):
    t = body.get('timeout', 10)
    return t if isinstance(t, int) and 0 <= t <= 600 else 10


def restart_policy(body):
    name = body.get('policy')
    if name not in ('no', 'always', 'unless-stopped', 'on-failure'):
        raise ApiError(f'Bad restart policy: {name!r}')
    retries = body.get('retries', 0)
    return {'Name': name, 'MaximumRetryCount': retries if name == 'on-failure' and isinstance(retries, int) and retries >= 0 else 0}


# action -> run(id, body); `parallel` ones run for several ids at once (as `docker stop a b c` does)
ACTIONS = {
    'start':   lambda i, b: DOCKER.call('POST', url('/containers/{}/start', i), timeout=120),
    'stop':    lambda i, b: DOCKER.call('POST', url('/containers/{}/stop', i), {'t': stop_time(b)}, timeout=stop_time(b) + 60),
    'restart': lambda i, b: DOCKER.call('POST', url('/containers/{}/restart', i), {'t': stop_time(b)}, timeout=stop_time(b) + 120),
    'pause':   lambda i, b: DOCKER.call('POST', url('/containers/{}/pause', i)),
    'unpause': lambda i, b: DOCKER.call('POST', url('/containers/{}/unpause', i)),
    'kill':    lambda i, b: DOCKER.call('POST', url('/containers/{}/kill', i)),
    'remove':  lambda i, b: DOCKER.call('DELETE', url('/containers/{}', i), {'force': flag(b.get('force')), 'v': flag(b.get('volumes'))}, timeout=120),
    'rename':  lambda i, b: DOCKER.call('POST', url('/containers/{}/rename', i), {'name': name_arg(b.get('name'), 'container name')}),
    'restart_policy': lambda i, b: DOCKER.call('POST', url('/containers/{}/update', i), body={'RestartPolicy': restart_policy(b)}),
    'image_remove':   lambda i, b: DOCKER.call('DELETE', url('/images/{}', i), {'force': flag(b.get('force'))}, timeout=300),
    'volume_remove':  lambda i, b: DOCKER.call('DELETE', url('/volumes/{}', i), timeout=300),
    'network_remove': lambda i, b: DOCKER.call('DELETE', url('/networks/{}', i), timeout=60),
}
PARALLEL = {'start', 'stop', 'restart', 'pause', 'unpause', 'kill'}


def api_action(body):
    action, ids = body.get('action'), body.get('ids')
    run = ACTIONS.get(action)
    if not run:
        raise ApiError(f'Unknown action: {action!r}')
    if not isinstance(ids, list) or not ids or len(ids) > 500:
        raise ApiError('No ids')

    def one(ident):
        try:
            run(name_arg(ident, 'id'), body)
            return {'id': ident}
        except ApiError as e:
            return {'id': ident, 'error': str(e)}
    if action in PARALLEL and len(ids) > 1:
        with concurrent.futures.ThreadPoolExecutor(min(8, len(ids))) as pool:
            results = list(pool.map(one, ids))
    else:
        results = [one(i) for i in ids]
    return {'ok': all('error' not in r for r in results), 'results': results}


def prune_query(body):
    """Query of the build cache prune: all = all unused cache (not only dangling); until '24h' / '7d' = only older."""
    query, until = {}, body.get('until') or ''
    if body.get('all'):
        query['all'] = '1'
    if until:
        m = re.fullmatch(r'(\d{1,5})([mhd])', until)
        if not m:
            raise ApiError(f'Bad age: {until!r}')
        n, unit = int(m.group(1)), m.group(2)
        query['filters'] = json.dumps({'until': [f'{n * 24}h' if unit == 'd' else f'{n}{unit}']})
    return query


def api_prune(body):
    """Build cache only. The rest is removed by id from the lists the user has seen: Docker's own volume prune takes
    named volumes too before API 1.42."""
    result = DOCKER.call('POST', '/build/prune', prune_query(body), timeout=1800) or {}
    return {'count': len(result.get('CachesDeleted') or []), 'freed': result.get('SpaceReclaimed', 0)}


# **************************************** Streams ****************************************

def ndjson(messages):
    """NDJSON lines of a message generator; None -> an empty keepalive line. A failure after the start (the status is
    sent already) ends the stream with {error}. Closing it (the page went away) closes the Docker connection."""
    try:
        for m in messages:
            yield '\n' if m is None else json.dumps(m, ensure_ascii=False) + '\n'
    except ApiError as e:
        yield json.dumps({'error': str(e)}) + '\n'
    finally:
        messages.close()


def container_tty(cid):
    return bool(((DOCKER.call('GET', url('/containers/{}/json', cid)) or {}).get('Config') or {}).get('Tty'))


def log_query(body, follow):
    tail = body.get('tail', 500)
    if tail != 'all':
        if not isinstance(tail, int) or tail < 0:
            raise ApiError(f'Bad tail: {tail!r}')
        tail = str(min(tail, LOG_TAIL_MAX))
    return {'stdout': 1, 'stderr': 1, 'timestamps': 1, 'follow': flag(follow), 'tail': tail}


def stream_logs(body):
    cid = name_arg(body.get('id'), 'container')
    tty = container_tty(cid)
    reply = DOCKER.stream('GET', url('/containers/{}/logs', cid), log_query(body, body.get('follow')))

    def messages():
        with reply:
            for batch in text_lines(frames(reply.body(idle=STREAM_IDLE), tty), True):
                yield batch and {'lines': batch}
        yield {'end': True}
    return messages()


def stream_exec(body):
    cid, cmd = name_arg(body.get('id'), 'container'), body.get('cmd')
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > EXEC_MAX:
        raise ApiError('Bad command')
    shell = body.get('shell') if body.get('shell') in ('sh', 'bash') else 'sh'
    created = DOCKER.call('POST', url('/containers/{}/exec', cid), body={
        'AttachStdin': False, 'AttachStdout': True, 'AttachStderr': True, 'Tty': False, 'Cmd': [shell, '-c', cmd]})
    exec_id = created['Id']
    reply = DOCKER.stream('POST', url('/exec/{}/start', exec_id), body={'Detach': False, 'Tty': False})

    def messages():
        with reply:
            for batch in text_lines(frames(reply.body(idle=STREAM_IDLE), False), False):
                yield batch and {'lines': batch}
        yield {'exit': DOCKER.call('GET', url('/exec/{}/json', exec_id)).get('ExitCode')}
    return messages()


def stream_pull(body):
    name, tag = image_ref(body.get('image'))
    reply = DOCKER.stream('POST', '/images/create', {'fromImage': name, 'tag': tag})

    def messages():
        with reply:
            for m in json_lines(reply.body(idle=STREAM_IDLE)):
                if m is None:
                    yield None
                elif m.get('error'):
                    yield {'error': m['error']}
                    return
                else:
                    d = m.get('progressDetail') or {}
                    yield {'pull': [m.get('id', ''), m.get('status', ''), d.get('current', 0), d.get('total', 0)]}
        yield {'end': True}
    return messages()


def compose_args(project, command, labels):
    """`docker compose` arguments for a stack from the labels of one of its containers."""
    workdir = labels.get('com.docker.compose.project.working_dir', '')
    files = [f for f in labels.get('com.docker.compose.project.config_files', '').split(',') if f]
    if not workdir or not os.path.isdir(workdir):
        raise ApiError(f'The stack folder {workdir or "(unknown)"} is not reachable from this server')
    return ['compose', '--ansi', 'never', '-p', project, '--project-directory', workdir,
            *[a for f in files for a in ('-f', f)], *COMPOSE[command]]


def stream_compose(body):
    project, command = name_arg(body.get('project'), 'stack'), body.get('command')
    if command not in COMPOSE:
        raise ApiError(f'Bad stack command: {command!r}')
    if not compose_version():
        raise ApiError('Stack actions need the docker command line tool with the compose plugin on this server')
    found = DOCKER.call('GET', '/containers/json', {'all': 1, 'filters': json.dumps({'label': [f'com.docker.compose.project={project}']})})
    if not found:
        raise ApiError(f'No containers of the stack {project}')
    args = [shutil.which('docker'), *compose_args(project, command, found[0].get('Labels') or {})]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            cwd=args[args.index('--project-directory') + 1], env={**os.environ, 'DOCKER_HOST': DOCKER.url})

    def messages():
        done = False
        try:
            yield {'lines': [[0, '', '$ docker ' + ' '.join(args[1:])]]}
            for raw in proc.stdout:
                yield {'lines': [[1, '', raw.decode('utf-8', 'replace').rstrip()]]}
            done = True
            yield {'exit': proc.wait()}
        finally:
            if not done:      # the page went away: let the command finish, reading its output so it never blocks
                threading.Thread(target=lambda: (proc.stdout.read(), proc.wait()), daemon=True).start()
    return messages()


# **************************************** HTTP ****************************************

API = {'initial': api_initial, 'poll': api_poll, 'history': api_history, 'images': api_images, 'volumes': api_volumes,
       'networks': api_networks, 'df': api_df, 'inspect': api_inspect, 'top': api_top, 'layers': api_layers,
       'action': api_action, 'prune': api_prune}
STREAMS = {'logs': stream_logs, 'exec': stream_exec, 'pull': stream_pull, 'compose': stream_compose}

app = Server(HOST, PORT, root=ROOT, quiet=['/api/poll'])


def check_access(req, header=True):
    """Raises unless the request may use the API. Returns the session token when the session was renewed: the answer
    sends the cookie again, so the browser keeps it."""
    if header and req.headers.get('X-Vivarium') != '1':
        raise HttpError(403, 'Missing X-Vivarium header')
    if AUTH.enabled:
        token = session_cookie(req)
        state = AUTH.session(token)
        if not state:
            raise HttpError(401, 'Log in')
        return token if state == 'renewed' else ''
    if re.sub(r':\d+$', '', req.headers.get('Host') or '') not in LOCAL_HOSTS and not ARGS.insecure:
        raise HttpError(403, 'Bad Host header')
    return ''


@app.route('GET', '/')
def index_page(req: Request, resp):
    response = Response.withFile('index.html')
    response.headers.update(SECURITY_HEADERS)
    return response


@app.route('POST', '/api/login')
def login(req: Request, resp):
    if req.headers.get('X-Vivarium') != '1':
        raise HttpError(403, 'Missing X-Vivarium header')
    if not AUTH.enabled:
        return Response.withJson({'ok': True})
    wait = AUTH.blocked(req.ip)
    if wait:
        return Response.withJson({'error': f'Too many wrong passwords: try again in {wait} s'}, 429)
    if not AUTH.check((req.json() or {}).get('password')):
        AUTH.failed(req.ip)
        print(f'Login failed from {req.ip}', flush=True)
        return Response.withJson({'error': 'Wrong password'}, 403)
    AUTH.passed(req.ip)
    return set_cookie(Response.withJson({'ok': True}), AUTH.login(), SESSION_DAYS * 86400)


@app.route('POST', '/api/logout')
def logout(req: Request, resp):
    check_access(req)
    AUTH.logout(session_cookie(req))
    return set_cookie(Response.withJson({'ok': True}), '', 0)


@app.route('POST', pattern=r'/api/(\w+)')
def api(req: Request, resp):
    name = req.match.group(1)
    if name in ('login', 'logout'):
        return resp
    renewed = check_access(req)
    response = api_answer(name, req)
    return set_cookie(response, renewed, SESSION_DAYS * 86400) if renewed else response


def api_answer(name, req):
    body = req.json() or {}
    if not isinstance(body, dict):
        raise HttpError(400, 'Body must be a JSON object')
    try:
        if name in STREAMS:
            response = Response.withStream(ndjson(STREAMS[name](body)))
            response.headers.update({'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})
            return response
        handler = API.get(name)
        if not handler:
            return Response.withJson({'error': 'Unknown API: ' + name}, 404)
        return Response.withJson(handler(body))
    except ApiError as e:
        return Response.withJson({'error': str(e)}, 400)


@app.route('GET', '/ca.crt')
def ca_cert(req: Request, resp):
    """The CA of --make-cert, to trust on a device. Public (no login): a certificate holds no secret."""
    if not ca_served():
        return Response.withText('This server does not use a certificate made by --make-cert', 404)
    with open(os.path.join(CONFIG_DIR, 'ca.crt')) as f:
        response = Response.withText(f.read(), type='application/x-x509-ca-cert')
    response.headers['Content-Disposition'] = 'attachment; filename="vivarium-ca.crt"'
    return response


def ca_served():
    return app.certfile == os.path.join(CONFIG_DIR, 'cert.pem') and os.path.exists(os.path.join(CONFIG_DIR, 'ca.crt'))


@app.route('GET', pattern=r'/download/logs/([A-Za-z0-9][A-Za-z0-9_.-]*)')
def download_logs(req: Request, resp):
    """The whole log as text, streamed to the browser's download (no X-Vivarium header on a link: reading it
    needs the session, and a cross-site page cannot read the answer)."""
    check_access(req, header=False)
    cid = req.match.group(1)
    try:
        tty = container_tty(cid)
        reply = DOCKER.stream('GET', url('/containers/{}/logs', cid), log_query({'tail': 'all'}, False))
    except ApiError as e:
        return Response.withText(str(e), 400)

    def text():
        with reply:
            for batch in text_lines(frames(reply.body(), tty), True):
                yield ''.join(f'{stamp} {"E " if stream == 2 else ""}{line}\n' for stream, stamp, line in batch or [])
    response = Response.withStream(text(), 'text/plain; charset=utf-8')
    response.headers['Content-Disposition'] = f'attachment; filename="{cid}-{time.strftime("%Y%m%d-%H%M%S")}.log"'
    return response


# **************************************** Tests ****************************************

def run_tests():
    def check(name, actual, expected):
        assert actual == expected, f'FAIL {name}: expected {expected!r}, got {actual!r}'
        print('PASS', name)

    def reply_of(raw, idle=None, then=b''):
        a, b = socket.socketpair()
        b.sendall(raw)
        if not then:
            b.close()
        reply = Reply(a)
        pieces = []
        for piece in reply.body(idle):
            pieces.append(piece)
            if piece == b'' and then:
                b.sendall(then)
                b.close()
                then = b''
        a.close()
        return reply, pieces

    reply, pieces = reply_of(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhelloEXTRA')
    check('reply: length', (reply.status, b''.join(pieces)), (200, b'hello'))
    reply, pieces = reply_of(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n', 0.1, b'6;x=1\r\n world\r\n0\r\n\r\n')
    check('reply: chunks and a keepalive', pieces, [b'hello', b'', b' world'])
    reply, pieces = reply_of(b'HTTP/1.0 200 OK\r\nContent-Type: x\r\n\r\nup to EOF')
    check('reply: up to EOF', b''.join(pieces), b'up to EOF')
    check('reply: 204', reply_of(b'HTTP/1.1 204 No Content\r\n\r\n')[1], [])

    check('json lines', list(json_lines([b'{"a":1}\n{"b"', b'', b':2}\n'])), [{'a': 1}, None, {'b': 2}])
    frame = lambda s, data: bytes([s, 0, 0, 0]) + len(data).to_bytes(4, 'big') + data
    raw = frame(1, b'out 1\nout') + frame(2, b'err\n') + frame(1, b' 2\n')
    pieces = list(frames([raw[:5], raw[5:20], b'', raw[20:]], False))
    check('frames', pieces, [(1, b'out 1\nout'), (0, b''), (2, b'err\n'), (1, b' 2\n')])
    check('frames: tty', list(frames([b'raw'], True)), [(1, b'raw')])
    check('text lines', list(text_lines(pieces, False)), [[[1, '', 'out 1']], None, [[2, '', 'err']], [[1, '', 'out 2']]])
    check('text lines: time, CR, last line', list(text_lines([(1, b'2024-01-02T03:04:05.1Z a b\r\n2024-01-02T03:04:06Z c')], True)),
          [[[1, '2024-01-02T03:04:05.1Z', 'a b']], [[1, '2024-01-02T03:04:06Z', 'c']]])

    s = {'cpu_stats': {'cpu_usage': {'total_usage': 4_000_000_000}, 'system_cpu_usage': 40_000_000_000, 'online_cpus': 4},
         'memory_stats': {'usage': 300, 'limit': 1000, 'stats': {'inactive_file': 100}},
         'networks': {'eth0': {'rx_bytes': 10, 'tx_bytes': 20}, 'eth1': {'rx_bytes': 1, 'tx_bytes': 2}},
         'blkio_stats': {'io_service_bytes_recursive': [{'op': 'read', 'value': 5}, {'op': 'Write', 'value': 7}]},
         'pids_stats': {'current': 3}}
    a = counters(s, 100.0)
    check('counters', (a['mem'], a['rx'], a['tx'], a['read'], a['write'], a['pids'], a['cpus']), (200, 11, 22, 5, 7, 3, 4))
    b = {**a, 't': 102.0, 'cpu': a['cpu'] + 3_000_000_000, 'system': a['system'] + 8_000_000_000, 'rx': a['rx'] + 2000}
    check('stats point: 1.5 of 4 cores', stats_point(a, b), [102.0, 1.5, 200, 1000, 1000, 0, 0, 0, 3])
    check('counters: memory not counted', counters({**s, 'memory_stats': {}}, 100.0)['mem'], None)

    def sampled(*rounds, age=0):                  # the CPU counter of one container in each round, None = not running, '' = failed reading
        monitor, now = Monitor(), time.time()
        for i, cpu in enumerate(rounds):
            monitor._running = lambda: [] if cpu is None else ['x']
            monitor._stats = lambda cid: None if cpu == '' else {**a, 't': now + i - age, 'cpu': cpu}
            monitor.sample()
        return len(monitor.latest(['x'])), len(monitor.history('x'))
    check('current stats: running', sampled(1, 2), (1, 1))
    check('current stats: stopped, the history stays', sampled(1, 2, None), (0, 1))
    check('current stats: started again, no old numbers', (sampled(1, 2, None, 0), sampled(1, 2, 0)), ((0, 1), (0, 1)))
    check('current stats: back after two rounds', sampled(1, 2, None, 0, 1), (1, 2))
    check('current stats: one failed reading keeps them', (sampled(1, 2, ''), sampled(1, 2, '', 3)), ((1, 1), (1, 2)))
    check('current stats: failed for too long', sampled(1, 2, '', age=STALE + 5), (0, 1))
    check('current stats: failed, then stopped', sampled(1, 2, '', None), (0, 1))

    check('cpu counters', cpu_counters('cpu  10 0 10 70 10 0 0 0 0 0\ncpu0 1\ncpu1 2\nintr 5'), (20, 100, 2))
    check('meminfo', meminfo('MemTotal:  2048 kB\nHugePages_Total:  0\nbad'), {'MemTotal': 2097152, 'HugePages_Total': 0})

    row = container_row({'Id': 'abc', 'Names': ['/web'], 'State': 'running', 'Labels': {'com.docker.compose.project': 'p'},
                         'Ports': [{'PrivatePort': 80, 'PublicPort': 8080, 'Type': 'tcp', 'IP': '0.0.0.0'},
                                   {'PrivatePort': 80, 'PublicPort': 8080, 'Type': 'tcp', 'IP': '::'},
                                   {'PrivatePort': 9000, 'Type': 'tcp'}]})
    check('container row', (row['name'], row['project'], row['ports']), ('web', 'p', [[80, 8080, 'tcp'], [9000, 0, 'tcp']]))
    check('event: health check exec is noise', event_row({'Type': 'container', 'Action': 'exec_start: sh'}), None)
    check('event', event_row({'Type': 'container', 'Action': 'die', 'Actor': {'ID': 'abc', 'Attributes': {'name': 'web'}}, 'time': 5}),
          {'time': 5, 'type': 'container', 'action': 'die', 'id': 'abc', 'name': 'web', 'container': ''})

    for bad in ('../x', '-rm', '.x', 'a/b', 'a?b', '', None):
        try:
            name_arg(bad)
            raise AssertionError(f'FAIL name_arg accepted {bad!r}')
        except ApiError:
            pass
    print('PASS name_arg refuses paths and options')
    check('url', url('/containers/{}/json', 'sha256:ab'), '/containers/sha256:ab/json')
    check('image ref', [image_ref(x) for x in ('nginx', 'ghcr.io/a/b:1.2', 'localhost:5000/app', 'x@sha256:12')],
          [('nginx', 'latest'), ('ghcr.io/a/b', '1.2'), ('localhost:5000/app', 'latest'), ('x@sha256:12', None)])
    check('prune: dangling / all / older than 2 days', [prune_query(b) for b in ({}, {'all': True}, {'all': True, 'until': '2d'})],
          [{}, {'all': '1'}, {'all': '1', 'filters': json.dumps({'until': ['48h']})}])
    check('compose args', compose_args('p', 'up', {'com.docker.compose.project.working_dir': ROOT,
                                                   'com.docker.compose.project.config_files': 'a.yml,b.yml'}),
          ['compose', '--ansi', 'never', '-p', 'p', '--project-directory', ROOT, '-f', 'a.yml', '-f', 'b.yml', 'up', '-d', '--remove-orphans'])

    with tempfile.TemporaryDirectory() as tmp:
        auth = Auth(os.path.join(tmp, 'sub', 'auth.json'))
        check('auth: off without a file', (auth.enabled, auth.check('x'), auth.session('x')), (False, False, ''))
        global PBKDF2_ROUNDS
        PBKDF2_ROUNDS, rounds = 1000, PBKDF2_ROUNDS
        auth.set_password('secret')
        check('auth: file mode', oct(os.stat(auth.path).st_mode & 0o777), '0o600')
        check('auth: password', (auth.enabled, auth.check('secret'), auth.check('Secret')), (True, True, False))
        now = time.time()
        token = auth.login(now)
        check('auth: session', (auth.session(token, now), auth.session(token[:-1] + 'x', now),
                                auth.session(token, now + 8 * 86400)), ('ok', '', ''))
        token = auth.login(now)
        check('auth: sessions file mode', oct(os.stat(auth.sessions_path).st_mode & 0o777), '0o600')
        check('auth: renewed after a day of use; past the first 7 days after a restart',
              (auth.session(token, now + 2 * 86400), Auth(auth.path).session(token, now + 2.5 * 86400),
               Auth(auth.path).session(token, now + 8 * 86400)), ('renewed', 'ok', 'renewed'))
        auth.logout(token)
        check('auth: logout ends the session', Auth(auth.path).session(token, now + 2 * 86400), '')
        for _ in range(5):
            auth.failed('1.2.3.4', 1000)
        check('auth: blocked after 5 failures', (auth.blocked('1.2.3.4', 1000), auth.blocked('5.6.7.8', 1000)), (30, 0))
        token = auth.login()
        time.sleep(0.01)
        Auth(auth.path).set_password('new')                    # another process: the running server sees the file
        check('auth: a new password ends the sessions', auth.session(token), '')
        PBKDF2_ROUNDS = rounds

        check('listen: LAN needs a password and HTTPS', [listen_problem(*a)[:22] for a in (
            ('127.0.0.1', False, None, False), ('0.0.0.0', False, 'c', False), ('0.0.0.0', True, None, False),
            ('0.0.0.0', True, 'c', False), ('0.0.0.0', False, None, True))],
              ['', 'Refusing to listen on ', 'Refusing plain HTTP on', '', ''])
        check('cert names', cert_names('box.lan', ['192.168.50.10'], ['Box.example.org', '::1']),
              ['DNS:box.lan', 'DNS:box', 'DNS:box.local', 'DNS:localhost', 'DNS:box.example.org', 'IP:::1',
               'IP:192.168.50.10', 'IP:127.0.0.1'])
        try:
            cert_names('box', [], ['a,IP:1.2.3.4'])
            raise AssertionError('cert names: a comma got into the certificate config')
        except ApiError:
            print('PASS cert names refuse config syntax')
        with open(os.path.join(tmp, 'x.pem'), 'w') as f:
            f.write('-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n')
        check('fingerprint', fingerprint(os.path.join(tmp, 'x.pem'))[:11], 'BA:78:16:BF')
        if shutil.which('openssl'):                            # the real thing, when the tool is there
            folder = os.path.join(tmp, 'tls')
            make_cert(folder, 'box', ['192.168.50.10'])
            verify = subprocess.run(['openssl', 'verify', '-CAfile', 'ca.crt', 'cert.pem'], cwd=folder,
                                    capture_output=True, text=True).stdout.strip()
            check('make cert: files, key mode, chain', (sorted(os.listdir(folder)),
                  oct(os.stat(os.path.join(folder, 'key.pem')).st_mode & 0o777), verify),
                  (['ca.crt', 'cert.pem', 'key.pem'], '0o600', 'cert.pem: OK'))
    print('All tests passed')


DOCKER: Docker = None
MONITOR = Monitor()
AUTH = Auth(os.path.join(CONFIG_DIR, 'auth.json'))
ARGS = argparse.Namespace(cert=None, insecure=False)
PROC, SYS = '/proc', '/sys'
HOST_STATS = False
DOCKER_ROOT = ''
COMPOSE_VERSION = None


def ask_password():
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip('\n')
    first = getpass.getpass('New password: ')
    if first != getpass.getpass('Repeat it: '):
        sys.exit('The passwords differ')
    return first


def main():
    global ARGS, DOCKER, PROC, SYS, HOST_STATS
    parser = argparse.ArgumentParser(description='Docker UI in the browser')
    parser.add_argument('--host', default=HOST, help='address to listen on; 0.0.0.0 = the LAN (needs a password and HTTPS)')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--docker', help='Docker endpoint: unix:///var/run/docker.sock or tcp://host:2375 '
                                         '(default: DOCKER_HOST, else the first socket found)')
    parser.add_argument('--cert', help='TLS certificate (PEM): serve HTTPS (default on a LAN address: the one of --make-cert)')
    parser.add_argument('--key', help='TLS private key (PEM), if not inside --cert')
    parser.add_argument('--proc', default='/proc', help="the host's /proc (when run in a container: mount it)")
    parser.add_argument('--sys', default='/sys', help="the host's /sys (CPU temperature)")
    parser.add_argument('--insecure', action='store_true', help='allow a LAN address without a password or HTTPS')
    parser.add_argument('--make-cert', nargs='*', metavar='NAME', help='make an HTTPS certificate for this machine (its '
                        'name, name.local, LAN address; NAME adds names or addresses) in the config folder and exit')
    parser.add_argument('--set-password', action='store_true', help='set the login password and exit')
    parser.add_argument('--remove-password', action='store_true', help='turn the login off and exit')
    parser.add_argument('--test', action='store_true', help='run the self-tests and exit')
    ARGS = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)  # systemd / a log file see lines at once
    if ARGS.test:
        return run_tests()
    if ARGS.set_password:
        password = ask_password()
        if len(password) < 6:
            sys.exit('Use at least 6 characters')
        AUTH.set_password(password)
        return print(f'Password saved in {AUTH.path}; every open session has ended.')
    if ARGS.remove_password:
        AUTH.remove()
        return print('Login turned off.')
    if ARGS.make_cert is not None:
        try:
            san = make_cert(CONFIG_DIR, socket.gethostname(), lan_addresses(), ARGS.make_cert)
        except ApiError as e:
            sys.exit(str(e))
        ca = os.path.join(CONFIG_DIR, 'ca.crt')
        return print(f'HTTPS certificate for {re.sub(r"(DNS|IP):", "", san).replace(",", ", ")}; valid {CERT_DAYS} days.\n'
                     'Trust this CA once on every device that opens Vivarium (or download it from the page: Help >\n'
                     f'Download certificate), after checking its fingerprint:\n  {ca}\n  SHA-256 {fingerprint(ca)}\n'
                     'Its signing key never left memory: it can sign nothing else. Restart Vivarium to use it.')
    cert, key = tls_files(ARGS.host, ARGS.cert, ARGS.key)
    problem = listen_problem(ARGS.host, AUTH.enabled, cert, ARGS.insecure)
    if problem:
        sys.exit(problem)
    DOCKER = Docker(find_docker(ARGS.docker))
    PROC, SYS = ARGS.proc.rstrip('/'), ARGS.sys.rstrip('/')
    HOST_STATS = DOCKER.local and os.path.exists(PROC + '/stat')
    app.host, app.port, app.certfile, app.keyfile = ARGS.host, ARGS.port, cert, key
    print(f'Docker: {DOCKER.url}; login: {"on" if AUTH.enabled else "off"}; host stats: {"on" if HOST_STATS else "off"}')
    if cert:
        try:
            names = ['certificate', cert] + (['CA', os.path.join(CONFIG_DIR, 'ca.crt')] if ca_served() else [])
            for title, path in zip(names[::2], names[1::2]):
                print(f'HTTPS {title} SHA-256 {fingerprint(path)}')
        except (OSError, ApiError) as e:
            print('HTTPS certificate:', e)
        if ARGS.host not in LOCAL_HOSTS:
            print(f'Open https://{socket.gethostname().split(".")[0]}.local:{ARGS.port}/')
    elif ARGS.host not in LOCAL_HOSTS:
        print('Warning: plain HTTP on the network (--insecure): the password and the data can be read on the way.')
    app.start_and_wait()


if __name__ == '__main__':
    main()
