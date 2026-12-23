#!/usr/bin/env python3
"""Fake Docker Engine: checks the page without Docker (a machine without Docker, a sandbox, a demo).
A small server with two compose stacks, single containers, stopped ones, dangling images, unused volumes,
build cache, events, logs with colours, exec. Only what vivarium.py asks for.

    python3 test/fake_docker.py --port 23750 --host-dir $TMPDIR/fakehost
    python3 vivarium.py --docker tcp://127.0.0.1:23750 --proc $TMPDIR/fakehost/proc --sys $TMPDIR/fakehost/sys

--host-dir: also writes a fake /proc (stat, meminfo, loadavg, uptime) and CPU temperature there every second.
Streams end at EOF (HTTP/1.0 of server.py), not in chunks as the real engine; vivarium.py --test covers chunks.
"""
import argparse
import hashlib
import json
import math
import os
import random
import sys
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from server import Response, Server  # noqa: E402

T0 = time.time()
NCPU, MEM = 4, 8 * 2 ** 30
LOCK = threading.Lock()
EVENTS = []
STATE = {'exec': {}, 'cpu_ns': {}, 'net': {}, 'last': {}, 'build': []}


def hexid(text):
    return hashlib.sha256(text.encode()).hexdigest()


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + f'.{int(t % 1 * 1e9):09d}Z'


def human(seconds):
    """Go units.HumanDuration, as in docker ps."""
    s = int(seconds)
    if s < 1: return 'Less than a second'
    if s == 1: return '1 second'
    if s < 60: return f'{s} seconds'
    m = s // 60
    if m == 1: return 'About a minute'
    if m < 60: return f'{m} minutes'
    h = round(s / 3600)
    if h == 1: return 'About an hour'
    if h < 48: return f'{h} hours'
    if h < 24 * 7 * 2: return f'{h // 24} days'
    if h < 24 * 30 * 3: return f'{h // 24 // 7} weeks'
    if h < 24 * 365 * 2: return f'{h // 24 // 30} months'
    return f'{h // 24 // 365} years'


IMAGES = {}
for name, size, days, digest in [
        ('ghcr.io/example/shop-api:1.8.2', 412_000_000, 5, True), ('postgres:16', 438_000_000, 12, True),
        ('grafana/grafana:latest', 489_000_000, 9, True), ('prom/prometheus:latest', 298_000_000, 20, True),
        ('traefik:v3.1', 189_000_000, 30, True), ('coredns/coredns:latest', 65_200_000, 40, True),
        ('nginx:alpine', 47_900_000, 60, True), ('alpine:3.19', 7_700_000, 200, True), ('ubuntu:24.04', 101_000_000, 90, True),
        ('python:3.11', 1_010_000_000, 120, True), ('containrrr/watchtower:latest', 14_700_000, 300, True),
        ('<none>:<none>#1', 1_590_000_000, 45, True), ('<none>:<none>#2', 880_000_000, 33, True), ('<none>:<none>#3', 151_000_000, 70, False)]:
    iid = 'sha256:' + hexid(name)
    repo = name.split(':')[0] if not name.startswith('<none>') else ['ghcr.io/example/shop-api', 'grafana/grafana', ''][int(name[-1]) - 1]
    IMAGES[iid] = {'Id': iid, 'RepoTags': [] if name.startswith('<none>') else [name],
                   'RepoDigests': [f'{repo}@sha256:{hexid(name + "d")}'] if digest and repo else [],
                   'Created': int(T0 - days * 86400), 'Size': size, 'SharedSize': -1, 'Containers': -1, 'Labels': {}, 'ParentId': ''}
IMAGE_BY_TAG = {t: i for i in IMAGES.values() for t in i['RepoTags']}

NETWORKS = {}
for name, driver, subnet, project in [('bridge', 'bridge', '172.17.0.0/16', ''), ('host', 'host', '', ''), ('none', 'null', '', ''),
                                      ('shop_default', 'bridge', '172.20.0.0/16', 'shop'), ('monitoring_default', 'bridge', '172.21.0.0/16', 'monitoring'),
                                      ('proxy', 'bridge', '172.22.0.0/16', ''), ('old_network', 'bridge', '172.23.0.0/16', '')]:
    nid = hexid('net' + name)
    NETWORKS[name] = {'Name': name, 'Id': nid, 'Created': iso(T0 - 200 * 86400), 'Scope': 'local', 'Driver': driver,
                      'EnableIPv6': False, 'Internal': False, 'Attachable': False, 'Containers': {}, 'Options': {},
                      'IPAM': {'Driver': 'default', 'Config': [{'Subnet': subnet, 'Gateway': subnet.replace('0.0/16', '0.1')}] if subnet else []},
                      'Labels': {'com.docker.compose.project': project} if project else {}}

VOLUMES = {}
for name, size, project in [('shop_pgdata', 380_000_000, 'shop'), ('shop_uploads', 2_150_000_000, 'shop'),
                            ('monitoring_prometheus_data', 210_000_000, 'monitoring'), ('monitoring_grafana_data', 3_400_000, 'monitoring'),
                            ('traefik_certs', 1_200_000, ''),
                            ('old_db_data', 812_000_000, ''), (hexid('anon1'), 54_000_000, ''), (hexid('anon2'), 0, '')]:
    labels = {'com.docker.compose.project': project, 'com.docker.compose.volume': name.split('_', 1)[1]} if project else {}
    if len(name) == 64:
        labels = {'com.docker.volume.anonymous': ''}
    VOLUMES[name] = {'Name': name, 'Driver': 'local', 'Mountpoint': f'/var/lib/docker/volumes/{name}/_data', 'Scope': 'local',
                     'CreatedAt': iso(T0 - 100 * 86400)[:19] + 'Z', 'Labels': labels, 'Options': None, '_size': size}

CONTAINERS = {}


def add(name, image, state='running', project='', service='', ports=(), cpu=0.02, mem=40e6, limit=0, volumes=(), networks=('bridge',),
        health=None, created=10, up=5 * 3600, code=0, tty=False, restart='unless-stopped', cmd='/init', size=12_000_000, wave=60):
    cid = hexid('c' + name)
    labels = {}
    if project:
        labels = {'com.docker.compose.project': project, 'com.docker.compose.service': service or name,
                  'com.docker.compose.project.working_dir': f'/srv/{project}',
                  'com.docker.compose.project.config_files': f'/srv/{project}/compose.yml',
                  'com.docker.compose.container-number': '1', 'com.docker.compose.version': '2.29.7'}
    CONTAINERS[cid] = {'id': cid, 'name': name, 'image': image, 'state': state, 'labels': labels, 'ports': ports, 'cpu': cpu,
                       'mem': mem, 'limit': limit, 'volumes': volumes, 'networks': networks, 'health': health, 'tty': tty,
                       'created': T0 - created * 86400, 'started': T0 - up, 'finished': T0 - up, 'code': code, 'restart': restart,
                       'cmd': cmd, 'size': size, 'wave': wave, 'phase': random.random() * 6}


add('web', 'nginx:alpine', project='shop', ports=((80, 8080, 'tcp'),), cpu=0.012, mem=14e6, networks=('shop_default', 'proxy'),
    cmd="/docker-entrypoint.sh nginx -g 'daemon off;'", up=3 * 86400)
add('api', 'ghcr.io/example/shop-api:1.8.2', project='shop', ports=((3000, 3000, 'tcp'),), cpu=0.35, mem=610e6, limit=1536 * 2 ** 20,
    volumes=('shop_uploads',), networks=('shop_default',), cmd='/sbin/tini -- node server.js', up=26 * 3600, wave=25, size=4_200_000)
add('postgres', 'postgres:16', project='shop', ports=((5432, 5432, 'tcp'),), cpu=0.18, mem=420e6, volumes=('shop_pgdata',),
    networks=('shop_default',), cmd='docker-entrypoint.sh postgres', up=3 * 86400, health='healthy', size=81_000_000)
add('grafana', 'grafana/grafana:latest', project='monitoring', ports=((3000, 3001, 'tcp'),), cpu=0.06, mem=95e6, limit=256 * 2 ** 20,
    volumes=('monitoring_grafana_data',), networks=('monitoring_default', 'proxy'), cmd='/run.sh', up=6 * 86400)
add('prometheus', 'prom/prometheus:latest', project='monitoring', ports=((9090, 9090, 'tcp'),), cpu=0.07, mem=218e6,
    volumes=('monitoring_prometheus_data',), networks=('monitoring_default',), cmd='/bin/prometheus --config.file=/etc/prometheus/prometheus.yml', up=6 * 86400)
add('coredns', 'coredns/coredns:latest', ports=((53, 53, 'tcp'), (53, 53, 'udp')), cpu=0.03, mem=32e6, health='healthy',
    cmd='/coredns -conf /etc/coredns/Corefile', up=9 * 86400)
add('traefik', 'traefik:v3.1', ports=((80, 80, 'tcp'), (443, 443, 'tcp')), cpu=0.026, mem=74e6, volumes=('traefik_certs',), networks=('proxy',),
    cmd='/entrypoint.sh traefik', up=9 * 86400)
add('watchtower', 'containrrr/watchtower:latest', cpu=0.001, mem=11e6, networks=('host',), cmd='/watchtower --cleanup', up=9 * 86400, restart='always')
add('flaky-app', 'python:3.11', state='restarting', code=1, cmd='python app.py', up=8, restart='always', cpu=0.0, mem=0)
add('backup-job', 'alpine:3.19', state='exited', code=0, cmd='sh -c "pg_dump -h postgres shop > /backup/shop.sql"', up=2 * 86400, restart='no',
    volumes=(hexid('anon2'),), size=1_100_000)
add('test-ubuntu', 'ubuntu:24.04', state='exited', code=137, cmd='bash', tty=True, up=36 * 86400, created=40, restart='no', size=212_000_000)
add('old-build', 'python:3.11', state='created', cmd='python -m http.server', restart='no', created=50, size=0)

for i, (kind, desc, size, used, days) in enumerate([
        ('regular', 'mount / from exec /bin/sh -c apt-get update && apt-get install -y build-essential', 412_000_000, False, 3),
        ('regular', 'mount / from exec /bin/sh -c pip install -r requirements.txt', 268_000_000, False, 3),
        ('source.local', 'local source for context', 12_000_000, False, 3),
        ('regular', 'mount / from exec /bin/sh -c npm ci', 731_000_000, False, 21),
        ('exec.cachemount', 'cached mount /root/.npm from exec /bin/sh -c npm ci', 190_000_000, False, 21),
        ('frontend', 'pulled from docker.io/docker/dockerfile:1', 9_000_000, False, 60),
        ('regular', 'mount / from exec /bin/sh -c go build -o /app ./cmd/server', 96_000_000, True, 0),
        ('source.local', 'local source for dockerfile', 4096, False, 0)]):
    STATE['build'].append({'ID': hexid(f'b{i}')[:25], 'Parents': None, 'Type': kind, 'Description': desc, 'InUse': used,
                           'Shared': False, 'Size': size, 'CreatedAt': iso(T0 - days * 86400 - 3600),
                           'LastUsedAt': iso(T0 - days * 86400), 'UsageCount': 3})


def event(kind, action, ident, attrs):
    with LOCK:
        EVENTS.append({'Type': kind, 'Action': action, 'Actor': {'ID': ident, 'Attributes': attrs},
                       'scope': 'local', 'time': int(time.time()), 'timeNano': time.time_ns()})


def cevent(c, action):
    event('container', action, c['id'], {'name': c['name'], 'image': c['image']})


def status(c):
    now = time.time()
    if c['state'] == 'running':
        return f'Up {human(now - c["started"])}' + (f' ({c["health"]})' if c['health'] else '')
    if c['state'] == 'paused':
        return f'Up {human(now - c["started"])} (Paused)'
    if c['state'] == 'restarting':
        return f'Restarting ({c["code"]}) {human(now - c["finished"])} ago'
    if c['state'] == 'exited':
        return f'Exited ({c["code"]}) {human(now - c["finished"])} ago'
    return 'Created'


def image_id(c):
    return IMAGE_BY_TAG.get(c['image'], {}).get('Id', c['image'])


def summary(c):
    ip = lambda i, n: '' if n in ('host', 'none') else NETWORKS[n]['IPAM']['Config'][0]['Subnet'].replace('0.0/16', f'0.{i + 2}')
    return {'Id': c['id'], 'Names': ['/' + c['name']], 'Image': c['image'], 'ImageID': image_id(c), 'Command': c['cmd'],
            'Created': int(c['created']), 'State': c['state'], 'Status': status(c), 'Labels': c['labels'],
            'Ports': [p for priv, pub, t in c['ports'] for p in ({'IP': '0.0.0.0', 'PrivatePort': priv, 'PublicPort': pub, 'Type': t},
                                                                  {'IP': '::', 'PrivatePort': priv, 'PublicPort': pub, 'Type': t})]
            if c['state'] in ('running', 'paused') else [{'PrivatePort': priv, 'Type': t} for priv, pub, t in c['ports']],
            'Mounts': [{'Type': 'volume', 'Name': v, 'Source': VOLUMES[v]['Mountpoint'], 'Destination': '/data', 'Driver': 'local',
                        'Mode': 'z', 'RW': True, 'Propagation': ''} for v in c['volumes']],
            'HostConfig': {'NetworkMode': c['networks'][0]},
            'NetworkSettings': {'Networks': {n: {'NetworkID': NETWORKS[n]['Id'], 'IPAddress': ip(k, n) if c['state'] == 'running' else '',
                                                 'Gateway': '', 'MacAddress': ''} for k, n in enumerate(c['networks'])}}}


def inspect(c):
    s = summary(c)
    running = c['state'] in ('running', 'paused', 'restarting')
    return {'Id': c['id'], 'Created': iso(c['created']), 'Path': c['cmd'].split()[0], 'Args': c['cmd'].split()[1:],
            'State': {'Status': c['state'], 'Running': running, 'Paused': c['state'] == 'paused', 'Restarting': c['state'] == 'restarting',
                      'OOMKilled': False, 'Dead': False, 'Pid': 4242 if running else 0, 'ExitCode': c['code'], 'Error': '',
                      'StartedAt': iso(c['started']), 'FinishedAt': iso(c['finished']) if not running else '0001-01-01T00:00:00Z',
                      **({'Health': {'Status': c['health'], 'FailingStreak': 0, 'Log': []}} if c['health'] else {})},
            'Image': image_id(c), 'Name': '/' + c['name'], 'RestartCount': 3 if c['name'] == 'flaky-app' else 0, 'Driver': 'overlay2',
            'Platform': 'linux', 'LogPath': f'/var/lib/docker/containers/{c["id"]}/{c["id"]}-json.log',
            'HostConfig': {'RestartPolicy': {'Name': c['restart'], 'MaximumRetryCount': 0}, 'Memory': c['limit'], 'NanoCpus': 0,
                           'NetworkMode': c['networks'][0], 'Privileged': c['name'] == 'watchtower',
                           'PortBindings': {f'{priv}/{t}': [{'HostIp': '', 'HostPort': str(pub)}] for priv, pub, t in c['ports']},
                           'LogConfig': {'Type': 'json-file', 'Config': {}}},
            'Config': {'Hostname': c['id'][:12], 'User': '', 'Tty': c['tty'], 'Image': c['image'], 'WorkingDir': '/app' if 'python' in c['image'] else '',
                       'Env': ['PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'TZ=Europe/Berlin',
                               f'HOSTNAME={c["id"][:12]}'],
                       'Cmd': c['cmd'].split()[1:] or None, 'Entrypoint': [c['cmd'].split()[0]], 'Labels': c['labels'],
                       'ExposedPorts': {f'{priv}/{t}': {} for priv, pub, t in c['ports']}},
            'Mounts': s['Mounts'], 'NetworkSettings': {'Networks': s['NetworkSettings']['Networks'],
                                                       'Ports': {f'{priv}/{t}': [{'HostIp': '0.0.0.0', 'HostPort': str(pub)}] for priv, pub, t in c['ports']}}}


def find(ident):
    for c in CONTAINERS.values():
        if ident in (c['id'], c['name']) or (len(ident) >= 4 and c['id'].startswith(ident)):
            return c
    return None


def stats(c):
    now = time.time()
    cid = c['id']
    last = STATE['last'].get(cid, now - 2)
    STATE['last'][cid] = now
    wave = 1 + 0.6 * math.sin(now / c['wave'] + c['phase']) + (0.8 * random.random() if c['name'] == 'api' else 0.15 * random.random())
    cores = c['cpu'] * wave if c['state'] == 'running' else 0
    STATE['cpu_ns'][cid] = STATE['cpu_ns'].get(cid, 1e12 * c['cpu']) + cores * (now - last) * 1e9
    rx, tx, rd, wr = STATE['net'].get(cid, (1e8 * c['cpu'], 2e7 * c['cpu'], 5e7, 3e7))
    k = (now - last) * (c['cpu'] * 4e5 + 300) * wave
    rx, tx, rd, wr = rx + k * 3, tx + k, rd + (k * 2 if random.random() < 0.2 else 0), wr + k * 0.7
    STATE['net'][cid] = (rx, tx, rd, wr)
    mem = int(c['mem'] * (1 + 0.04 * math.sin(now / 90 + c['phase']))) if c['state'] == 'running' else 0
    return {'read': iso(now), 'preread': '0001-01-01T00:00:00Z', 'name': '/' + c['name'], 'id': cid,
            'pids_stats': {'current': 12 if c['state'] == 'running' else 0, 'limit': 4096},
            'cpu_stats': {'cpu_usage': {'total_usage': int(STATE['cpu_ns'][cid]), 'usage_in_kernelmode': 0, 'usage_in_usermode': 0},
                          'system_cpu_usage': int((now - T0 + 5e5) * NCPU * 1e9), 'online_cpus': NCPU, 'throttling_data': {}},
            'precpu_stats': {'cpu_usage': {'total_usage': 0}, 'throttling_data': {}},
            'memory_stats': {'usage': mem + 30_000_000, 'limit': c['limit'] or MEM, 'stats': {'inactive_file': 30_000_000, 'anon': mem}},
            'networks': {'eth0': {'rx_bytes': int(rx), 'tx_bytes': int(tx), 'rx_packets': 0, 'tx_packets': 0}},
            'blkio_stats': {'io_service_bytes_recursive': [{'major': 8, 'minor': 0, 'op': 'read', 'value': int(rd)},
                                                           {'major': 8, 'minor': 0, 'op': 'write', 'value': int(wr)}]}}


LOG_LINES = {
    'api': [(1, '\x1b[32m{t} INFO\x1b[0m  GET /products 200 {n} ms'), (1, '\x1b[32m{t} INFO\x1b[0m  POST /cart 201 {n} ms'),
            (2, '\x1b[33m{t} WARN\x1b[0m  slow query: 412 ms, SELECT * FROM orders'), (1, '\x1b[32m{t} INFO\x1b[0m  GET /products/{n} 200 8 ms'),
            (2, '\x1b[31m{t} ERROR\x1b[0m payment gateway timeout, retrying')],
    'postgres': [(2, '{t} UTC [27] LOG:  checkpoint starting: time'), (2, '{t} UTC [27] LOG:  checkpoint complete: wrote {n} buffers (0.{r}%)'),
                 (2, '{t} UTC [{n}] ERROR:  duplicate key value violates unique constraint "users_email_key"')],
    'coredns': [(1, '[INFO] 172.22.0.4:{n} - 4711 "A IN api.example.com. udp 45 false 1232" NOERROR qr,rd,ra 90 0.0{r}s'),
                (2, '[ERROR] plugin/errors: 2 example.org. AAAA: read udp 172.17.0.3:53: i/o timeout')],
    'flaky-app': [(1, 'Starting app on port 5000...'), (2, 'Traceback (most recent call last):'), (2, '  File "/app/app.py", line 3, in <module>'),
                  (2, '    import flask'), (2, "ModuleNotFoundError: No module named 'flask'")],
}
DEFAULT_LINES = [(1, '{t} [info] worker {n} ready'), (1, '{t} [info] GET /health 200 0.4ms'), (1, '{t} [debug] cache hit ratio {r}%'),
                 (2, '{t} [warn] slow response: {n} ms')]


def log_line(c, n, t):
    kind, text = (LOG_LINES.get(c['name']) or DEFAULT_LINES)[n % len(LOG_LINES.get(c['name']) or DEFAULT_LINES)]
    return kind, text.format(t=time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)), n=n % 97, r=80 + n % 20)


def frame(stream, text, tty):
    data = text.encode()
    return data if tty else bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, 'big') + data


def logs(c, query):
    ts, follow, tty = query.get('timestamps') == '1', query.get('follow') == '1', c['tty']
    tail = query.get('tail', 'all')
    count = 3000 if tail == 'all' else min(int(tail), 3000)
    now = time.time()

    def gen():
        chunk = []
        for i in range(count):
            t = now - (count - i) * 7
            kind, text = log_line(c, i, t)
            chunk.append(frame(kind, (iso(t) + ' ' if ts else '') + text + '\n', tty))
            if len(chunk) >= 200:
                yield b''.join(chunk)
                chunk = []
        if chunk:
            yield b''.join(chunk)
        n = count
        while follow and c['state'] == 'running':
            time.sleep(random.choice((0.4, 1, 2.5)))
            kind, text = log_line(c, n, time.time())
            n += 1
            yield frame(kind, (iso(time.time()) + ' ' if ts else '') + text + '\n', tty)
    return Response.withStream(gen(), 'application/vnd.docker.multiplexed-stream')


EXEC_OUT = {
    'ls': 'bin\ndev\netc\nhome\nlib\nmedia\nopt\nproc\nroot\nrun\nsbin\nsrv\nsys\ntmp\nusr\nvar\n',
    'df -h': 'Filesystem      Size  Used Avail Use% Mounted on\noverlay          58G   21G   35G  38% /\ntmpfs            64M     0   64M   0% /dev\n'
             '/dev/sda1        58G   21G   35G  38% /data\n',
    'ps': 'PID   USER     TIME  COMMAND\n    1 root      0:02 /sbin/tini -- node server.js\n   57 root      1:13 node server.js\n  301 root      0:00 ps\n',
    'env': 'PATH=/usr/local/bin:/usr/bin:/bin\nTZ=Europe/Berlin\nHOME=/root\n',
    'uname -a': 'Linux 1f0e2d3c4b5a 6.1.0-28-amd64 #1 SMP PREEMPT_DYNAMIC Debian 6.1.119-1 (2024-11-22) x86_64 Linux\n',
}


def exec_start(eid):
    e = STATE['exec'][eid]
    cmd = e['cmd']

    def gen():
        if cmd.startswith('ping'):
            for i in range(5):
                yield frame(1, f'64 bytes from 192.168.50.1: seq={i} ttl=64 time={random.uniform(0.3, 2):.3f} ms\n', False)
                time.sleep(1)
            e['code'] = 0
        elif cmd in EXEC_OUT:
            yield frame(1, EXEC_OUT[cmd], False)
            e['code'] = 0
        elif cmd.startswith('echo '):
            yield frame(1, cmd[5:] + '\n', False)
            e['code'] = 0
        elif cmd.startswith('cat '):
            yield frame(2, f'cat: can\'t open \'{cmd[4:]}\': No such file or directory\n', False)
            e['code'] = 1
        else:
            yield frame(2, f'sh: {cmd.split()[0]}: not found\n', False)
            e['code'] = 127
    return Response.withStream(gen(), 'application/vnd.docker.raw-stream')


def pull(query):
    name = query.get('fromImage', '') + ':' + query.get('tag', 'latest')
    if 'nope' in name:
        return error(404, f'pull access denied for {name}, repository does not exist or may require \'docker login\'')

    def gen():
        msg = lambda **m: json.dumps(m).encode() + b'\r\n'
        yield msg(status=f'Pulling from {query.get("fromImage")}', id=query.get('tag', 'latest'))
        layers = [hexid(name + str(i))[:12] for i in range(3)]
        for lay in layers:
            yield msg(status='Pulling fs layer', progressDetail={}, id=lay)
        for step in range(1, 11):
            for k, lay in enumerate(layers):
                total = 3_000_000 * (k + 1)
                yield msg(status='Downloading', progressDetail={'current': total * step // 10, 'total': total}, id=lay)
            time.sleep(0.25)
        for lay in layers:
            yield msg(status='Pull complete', progressDetail={}, id=lay)
        yield msg(status=f'Digest: sha256:{hexid(name)}')
        yield msg(status=f'Status: Downloaded newer image for {name}')
        event('image', 'pull', name, {'name': name})
    return Response.withStream(gen())


def df():
    time.sleep(1.2)              # the real one walks the volumes
    used = {}
    for c in CONTAINERS.values():
        used[image_id(c)] = used.get(image_id(c), 0) + 1
    refs = {}
    for c in CONTAINERS.values():
        for v in c['volumes']:
            refs[v] = refs.get(v, 0) + 1
    return {'LayersSize': sum(i['Size'] for i in IMAGES.values()) - 900_000_000,
            'Images': [{**i, 'SharedSize': 7_700_000 if i['Size'] > 50_000_000 else 0, 'Containers': used.get(i['Id'], 0)} for i in IMAGES.values()],
            'Containers': [{**summary(c), 'SizeRw': c['size'], 'SizeRootFs': c['size'] + 100_000_000} for c in CONTAINERS.values()],
            'Volumes': [{**{k: v for k, v in vol.items() if k != '_size'}, 'UsageData': {'Size': vol['_size'], 'RefCount': refs.get(n, 0)}}
                        for n, vol in VOLUMES.items()],
            'BuildCache': STATE['build']}


def error(code, message):
    return Response.withJson({'message': message}, code)


def prune_build(query):
    with LOCK:
        keep = [b for b in STATE['build'] if b['InUse'] or (query.get('all') != '1' and b['Type'] != 'regular')]
        gone = [b for b in STATE['build'] if b not in keep]
        STATE['build'] = keep
        return {'CachesDeleted': [b['ID'] for b in gone], 'SpaceReclaimed': sum(b['Size'] for b in gone)}


def container_action(c, action, query, body):
    now = time.time()
    if action == 'start':
        if c['state'] == 'running':
            return Response(304)
        c.update(state='running', started=now)
        cevent(c, 'start')
    elif action in ('stop', 'kill'):
        if c['state'] not in ('running', 'paused', 'restarting'):
            return Response(304) if action == 'stop' else error(409, f'Cannot kill container: {c["name"]}: container {c["id"]} is not running')
        time.sleep(0.6 if action == 'stop' else 0.1)
        c.update(state='exited', finished=now, code=0 if action == 'stop' else 137)
        cevent(c, 'kill')
        cevent(c, 'die')
        if action == 'stop':
            cevent(c, 'stop')
    elif action == 'restart':
        time.sleep(0.8)
        c.update(state='running', started=time.time())
        cevent(c, 'restart')
    elif action == 'pause':
        if c['state'] != 'running':
            return error(409, f'Container {c["id"]} is not running')
        c['state'] = 'paused'
        cevent(c, 'pause')
    elif action == 'unpause':
        if c['state'] != 'paused':
            return error(500, f'Container {c["id"]} is not paused')
        c['state'] = 'running'
        cevent(c, 'unpause')
    elif action == 'rename':
        new = query.get('name', '')
        if any(o['name'] == new for o in CONTAINERS.values()):
            return error(409, f'Conflict. The container name "/{new}" is already in use by container "{find(new)["id"]}". You have to remove (or rename) that container to be able to reuse that name.')
        c['name'] = new
        cevent(c, 'rename')
    elif action == 'update':
        c['restart'] = (body.get('RestartPolicy') or {}).get('Name', c['restart'])
        cevent(c, 'update')
        return Response.withJson({'Warnings': []})
    elif action == 'exec':
        if c['state'] != 'running':
            return error(409, f'Container {c["id"]} is not running')
        eid = hexid(f'exec{now}{random.random()}')
        STATE['exec'][eid] = {'cmd': body['Cmd'][-1], 'code': None}
        return Response.withJson({'Id': eid}, 201)
    else:
        return error(404, 'page not found')
    return Response(204)


def handle(req):
    path, q = req.url, req.query
    if path.startswith('/v1.'):
        path = '/' + path.split('/', 2)[2]
    parts = path.strip('/').split('/')
    method = req.method
    if path == '/_ping':
        return Response.withText('OK')
    if path == '/version':
        return Response.withJson({'Version': '27.3.1', 'ApiVersion': '1.47', 'MinAPIVersion': '1.24', 'Os': 'linux', 'Arch': 'amd64',
                                  'KernelVersion': '6.1.0-28-amd64', 'GoVersion': 'go1.22.7'})
    if path == '/info':
        states = [c['state'] for c in CONTAINERS.values()]
        return Response.withJson({'Name': 'docker-host', 'ServerVersion': '27.3.1', 'OperatingSystem': 'Debian GNU/Linux 12 (bookworm)',
                                  'OSType': 'linux', 'Architecture': 'x86_64', 'KernelVersion': '6.1.0-28-amd64', 'NCPU': NCPU,
                                  'MemTotal': MEM, 'Driver': 'overlay2', 'DockerRootDir': '/var/lib/docker', 'CgroupVersion': '2',
                                  'CgroupDriver': 'systemd', 'LoggingDriver': 'json-file', 'Containers': len(states),
                                  'ContainersRunning': states.count('running'), 'ContainersPaused': states.count('paused'),
                                  'ContainersStopped': len(states) - states.count('running') - states.count('paused'), 'Images': len(IMAGES)})
    if path == '/events':
        since = float(q.get('since') or time.time())

        def gen():
            sent = 0
            while True:
                with LOCK:
                    new = [e for e in EVENTS[sent:] if e['time'] >= since]
                    sent = len(EVENTS)
                for e in new:
                    yield json.dumps(e) + '\n'
                time.sleep(0.3)
        return Response.withStream(gen())
    if path == '/system/df':
        return Response.withJson(df())
    if path == '/build/prune' and method == 'POST':
        return Response.withJson(prune_build(q))
    if parts[0] == 'containers':
        if path == '/containers/json':
            filters = json.loads(q.get('filters') or '{}')
            rows = [c for c in CONTAINERS.values() if q.get('all') == '1' or c['state'] in ('running', 'paused', 'restarting')]
            for label in filters.get('label', []):
                k, _, v = label.partition('=')
                rows = [c for c in rows if c['labels'].get(k) == v]
            return Response.withJson([summary(c) for c in rows])
        c = find(parts[1])
        if not c:
            return error(404, f'No such container: {parts[1]}')
        action = parts[2] if len(parts) > 2 else ''
        if method == 'DELETE':
            if c['state'] in ('running', 'paused', 'restarting') and q.get('force') != '1':
                return error(409, f'cannot remove container "/{c["name"]}": container is running: stop the container before removing or force remove')
            with LOCK:
                del CONTAINERS[c['id']]
            cevent(c, 'destroy')
            return Response(204)
        if action == 'json':
            return Response.withJson(inspect(c))
        if action == 'stats':
            return Response.withJson(stats(c))
        if action == 'logs':
            return logs(c, q)
        if action == 'top':
            if c['state'] != 'running':
                return error(409, f'Container {c["id"]} is not running')
            aux = q.get('ps_args') == 'aux'
            titles = ['USER', 'PID', '%CPU', '%MEM', 'VSZ', 'RSS', 'TTY', 'STAT', 'START', 'TIME', 'COMMAND'] if aux else \
                ['UID', 'PID', 'PPID', 'C', 'STIME', 'TTY', 'TIME', 'CMD']
            procs = [['root', '4242', '0.3', '1.2', '12000', '8000', '?', 'Ss', '10:00', '0:02', c['cmd']],
                     ['root', '4310', f'{c["cpu"] * 100:.1f}', '9.8', '480000', '400000', '?', 'Sl', '10:00', '1:13', c['cmd'] + ' --worker']]
            return Response.withJson({'Titles': titles, 'Processes': procs if aux else [[p[0], p[1], '4242', '0', '10:00', '?', p[9], p[10]] for p in procs]})
        return container_action(c, action, q, req.json() or {})
    if parts[0] == 'exec':
        e = STATE['exec'].get(parts[1])
        if not e:
            return error(404, 'No such exec instance')
        if parts[2] == 'start':
            return exec_start(parts[1])
        return Response.withJson({'ID': parts[1], 'Running': e['code'] is None, 'ExitCode': e['code'], 'Pid': 5000})
    if parts[0] == 'images':
        if path == '/images/json':
            return Response.withJson(list(IMAGES.values()))
        if path == '/images/create':
            return pull(q)
        image = IMAGES.get(parts[1]) or IMAGE_BY_TAG.get(parts[1])
        if not image:
            return error(404, f'No such image: {parts[1]}')
        if method == 'DELETE':
            users = [c for c in CONTAINERS.values() if image_id(c) == image['Id']]
            if any(c['state'] == 'running' for c in users):
                return error(409, f'conflict: unable to delete {image["Id"][7:19]} (cannot be forced) - image is being used by running container {users[0]["id"][:12]}')
            if users and q.get('force') != '1':
                return error(409, f'conflict: unable to delete {image["Id"][7:19]} (must be forced) - image is being used by stopped container {users[0]["id"][:12]}')
            with LOCK:
                del IMAGES[image['Id']]
            event('image', 'delete', image['Id'], {'name': image['Id']})
            return Response.withJson([{'Untagged': t} for t in image['RepoTags']] + [{'Deleted': image['Id']}])
        if parts[2] == 'json':
            return Response.withJson({**image, 'Created': iso(image['Created']), 'Architecture': 'amd64', 'Os': 'linux',
                                      'Config': {'Env': ['PATH=/usr/local/bin:/usr/bin:/bin'], 'Cmd': ['/init'], 'Entrypoint': None,
                                                 'WorkingDir': '', 'ExposedPorts': {}, 'Labels': {'org.opencontainers.image.source': 'https://github.com/example'}},
                                      'RootFS': {'Type': 'layers', 'Layers': ['sha256:' + hexid(image['Id'] + str(i)) for i in range(4)]}})
        if parts[2] == 'history':
            return Response.withJson([{'Id': image['Id'] if i == 0 else '<missing>', 'Created': image['Created'] - i * 3600, 'Size': size,
                                       'CreatedBy': by, 'Tags': image['RepoTags'] if i == 0 else None, 'Comment': ''}
                                      for i, (by, size) in enumerate([('CMD ["/init"]', 0), ('COPY rootfs / # buildkit', 2_400_000),
                                                                       ('RUN /bin/sh -c apk add --no-cache python3 py3-pip # buildkit', image['Size'] - 10_000_000),
                                                                       ('/bin/sh -c #(nop) ADD file:5851aef23205a072ef361dd412a73a39 in / ', 7_600_000)])])
    if parts[0] == 'volumes':
        if path == '/volumes':
            return Response.withJson({'Volumes': [{k: v for k, v in vol.items() if k != '_size'} for vol in VOLUMES.values()], 'Warnings': None})
        vol = VOLUMES.get(parts[1])
        if not vol:
            return error(404, f'get {parts[1]}: no such volume')
        if method == 'DELETE':
            users = [c['id'] for c in CONTAINERS.values() if vol['Name'] in c['volumes']]
            if users:
                return error(409, f'remove {vol["Name"]}: volume is in use - [{", ".join(users)}]')
            with LOCK:
                del VOLUMES[vol['Name']]
            event('volume', 'destroy', vol['Name'], {'driver': 'local'})
            return Response(204)
        return Response.withJson({k: v for k, v in vol.items() if k != '_size'})
    if parts[0] == 'networks':
        if path == '/networks':
            return Response.withJson(list(NETWORKS.values()))
        net = next((n for n in NETWORKS.values() if parts[1] in (n['Id'], n['Name'])), None)
        if not net:
            return error(404, f'network {parts[1]} not found')
        if method == 'DELETE':
            if net['Name'] in ('bridge', 'host', 'none'):
                return error(403, f'{net["Name"]} is a pre-defined network and cannot be removed')
            if any(net['Name'] in c['networks'] for c in CONTAINERS.values()):
                return error(403, f'error while removing network: network {net["Name"]} id {net["Id"]} has active endpoints')
            with LOCK:
                del NETWORKS[net['Name']]
            event('network', 'destroy', net['Id'], {'name': net['Name'], 'type': 'bridge'})
            return Response(204)
        return Response.withJson(net)
    return error(404, 'page not found')


def churn():
    """The flaky container restarts every 20 s; once in a while a health check fails and recovers."""
    while True:
        time.sleep(20)
        c = next((c for c in CONTAINERS.values() if c['name'] == 'flaky-app'), None)
        if c and c['state'] == 'restarting':
            cevent(c, 'start')
            cevent(c, 'die')
            c['finished'] = time.time()
        p = next((c for c in CONTAINERS.values() if c['name'] == 'coredns'), None)
        if p and p['state'] == 'running' and random.random() < 0.3:
            p['health'] = 'unhealthy'
            cevent(p, 'health_status: unhealthy')
            time.sleep(6)
            p['health'] = 'healthy'
            cevent(p, 'health_status: healthy')


def fake_host(folder):
    """A fake /proc and CPU temperature of a 4-core machine with 8 GB."""
    os.makedirs(folder + '/proc', exist_ok=True)
    os.makedirs(folder + '/sys/class/thermal/thermal_zone0', exist_ok=True)
    busy, idle, t = 0.0, 0.0, time.time()
    while True:
        time.sleep(1)
        now = time.time()
        dt, t = now - t, now
        load = min(NCPU, 0.25 + sum(c['cpu'] * (1.2 + 0.5 * math.sin(now / 40)) for c in CONTAINERS.values() if c['state'] == 'running'))
        busy += load * dt * 100
        idle += (NCPU - load) * dt * 100
        used = int(sum(c['mem'] for c in CONTAINERS.values() if c['state'] == 'running') + 1900e6 + 60e6 * math.sin(now / 50))
        files = {
            'proc/stat': f'cpu  {int(busy * .8)} 0 {int(busy * .2)} {int(idle)} 0 0 0 0 0 0\n' +
                         ''.join(f'cpu{i} 1 0 1 1 0 0 0 0 0 0\n' for i in range(NCPU)) + 'intr 1\n',
            'proc/meminfo': f'MemTotal: {MEM // 1024} kB\nMemFree: 300000 kB\nMemAvailable: {(MEM - used) // 1024} kB\n'
                            f'SwapTotal: {1024 * 1024 // 2} kB\nSwapFree: {1024 * 1024 // 2 - 120000} kB\n',
            'proc/loadavg': f'{load:.2f} {load * .9:.2f} {load * .8:.2f} 2/412 31337\n',
            'proc/uptime': f'{now - T0 + 9 * 86400:.2f} 1000.0\n',
            'sys/class/thermal/thermal_zone0/temp': f'{int(48000 + load * 2500 + random.uniform(-500, 500))}\n',
        }
        for name, text in files.items():
            with open(os.path.join(folder, name + '.tmp'), 'w') as f:
                f.write(text)
            os.replace(os.path.join(folder, name + '.tmp'), os.path.join(folder, name))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--port', type=int, default=23750)
    parser.add_argument('--host-dir', help='write a fake /proc and /sys here')
    args = parser.parse_args()
    server = Server('127.0.0.1', args.port, root=os.path.dirname(os.path.realpath(__file__)))
    server.route(pattern='.*')(lambda req, resp: handle(req))
    threading.Thread(target=churn, daemon=True).start()
    if args.host_dir:
        threading.Thread(target=fake_host, args=(args.host_dir,), daemon=True).start()
    server.start_and_wait()


if __name__ == '__main__':
    main()
