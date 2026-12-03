#!/usr/bin/env python3
"""Load test: how many cameras one Fall-Relay server handles.

N synthetic cameras run the device code that follows inference on the Raspberry Pi, at the device rates: the
decision engine and EventBridgeV2 with its SQLite outbox at one decision every 100 ms, one /api/edge_result
heartbeat per decision with the 13-joint skeleton (sent by the deployed ResultTransport, which keeps only the newest
heartbeat when the server is slow), the outbox worker's clock check every 2 s, and one hardware report every 5 s.
Each camera falls once every --fall-every seconds, at staggered times (0.5 s of high scores, 3 s lying, then
standing); otherwise its person stands. One alert stream (SSE) stands in for an open browser. Scores and keypoints
are generated: no camera, pose model, live video or event clip is involved.

For each number of cameras the script starts a new loopback bridge on a temporary PostgreSQL schema (as
server/bridge/demo.py does), runs the cameras for --warmup s, measures for --measure s, lets the last events close
and drops the schema. Clients and server share the machine. The report (--out) gives per level: heartbeats
accepted of those expected, event messages from outbox commit to receipt, events opened / stored / alerted /
seen on the alert stream, duplicates, messages left in an outbox, watchdog alerts, and the CPU and memory of the
bridge, PostgreSQL and the clients.

    export FALLRELAY_DATABASE_URL=...   # as for server/bridge/run_checks.py
    python tests/load/run_load.py --cameras 1 10 25 50 100 --out /tmp/load.json
"""

import argparse
import http.client
import json
import math
import os
import platform
import queue
import random
import secrets
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BRIDGE = ROOT / 'server' / 'bridge'
EDGE = ROOT / 'edge'
sys.path.insert(0, str(BRIDGE))

SLOT_S = 0.1  # one decision every 100 ms (10 Hz), as on the Pi 5
SLOT_NS = 100_000_000
TELEMETRY_S = 5.0  # pi_hardware_agent default interval
FALL = [(0.99, False, False)] * 5 + [(0.02, False, True)] * 30  # (score, upright, lying) per decision
STAND = (0.01, True, False)
CAMERAS_PER_PROCESS = 8
TAIL_S = 15.0  # after the measured interval: the last events close and the outboxes drain


def pct(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(q / 100 * len(ordered)) - 1))]


def summary_ms(seconds):
    ms = [s * 1000 for s in seconds]
    return {
        'n': len(ms),
        'p50': round(pct(ms, 50), 1) if ms else None,
        'p95': round(pct(ms, 95), 1) if ms else None,
        'max': round(max(ms), 1) if ms else None,
    }


# ---------------------------------------------------------------- client side (one worker process per 8 cameras)


class Response:
    def __init__(self, status, data):
        self.status_code, self.data = status, data

    def json(self):
        return json.loads(self.data)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise OSError(f'HTTP {self.status_code}')


class Session:
    """The part of requests.Session that ResultTransport uses, on one keep-alive connection as requests keeps it."""

    def __init__(self, server):
        parts = urllib.parse.urlsplit(server)
        self.host, self.port, self.conn = parts.hostname, parts.port, None

    def post(self, url, **kw):
        if self.conn is None:
            self.conn = http.client.HTTPConnection(self.host, self.port, timeout=kw.get('timeout', (2, 3))[1])
        try:
            self.conn.request(
                'POST',
                urllib.parse.urlsplit(url).path,
                json.dumps(kw['json']).encode(),
                {'Content-Type': 'application/json', **kw.get('headers', {})},
            )
            response = self.conn.getresponse()
            return Response(response.status, response.read())
        except (OSError, http.client.HTTPException):
            self.conn.close()
            self.conn = None
            raise


class Core:  # the attributes edge_result() reads from EdgeRuntimeV2Core
    def __init__(self, engine, featurizer):
        self.engine, self.history_valid, self.min_valid, self.featurizer = engine, [True] * 20, 10, featurizer


def camera(cam, token, falls, spec, modules, table, results):
    import demo
    from features_v2 import ORDER
    from result_transport import ResultTransport

    DecisionEngine, DecisionParams, EventBridgeV2, SlotFeaturizer, runtime = modules
    server, headers, work = spec['server'], {'X-Camera-Token': token}, Path(spec['work'])
    params = DecisionParams(theta=0.95, k=3, n=5, m=3, cooldown_s=0.0)  # deployed operating point
    engine = DecisionEngine(params)
    run_id = uuid.uuid4().hex
    outbox = work / f'outbox_{cam}.sqlite3'
    bridge = EventBridgeV2(outbox, server, cam, run_id, engine, headers)
    settings = {
        'inference_hz': 10,
        'window_slots': 20,
        'min_valid_pose_slots': 10,
        'fall_threshold': 0.95,
        'fall_confirm_slots': 3,
    }
    edge_config = work / f'edge_config_{cam}.json'
    edge_config.write_text('{"synthetic": true}\n')
    manifest = json.loads((EDGE / 'bundle_manifest.json').read_text())
    identity = runtime.run_identity(run_id, manifest, edge_config, runtime.__file__, settings, params, bridge)
    core = Core(engine, SlotFeaturizer(table))
    t0, warm, measured = spec['t0'], spec['warmup'], spec['measure']
    window = (t0 + warm, t0 + warm + measured)
    stop = threading.Event()
    pending = queue.Queue(maxsize=1)  # as on the device: a slow server makes the sender skip to the newest heartbeat
    heartbeats, replaced, telemetry = [], [], {'sent': 0, 'errors': 0}

    def sender():
        transport, session = ResultTransport(identity), Session(server)
        while not (stop.is_set() and pending.empty()):
            try:
                due, payload = pending.get(timeout=0.5)
            except queue.Empty:
                continue
            started = time.monotonic()
            try:
                transport.send(session, server + '/api/edge_result', payload, headers)
                error = None
            except Exception as exc:  # counted, as the device logs and carries on
                error = f'{type(exc).__name__}: {exc}'[:120]
            heartbeats.append((due, error, time.monotonic() - started))

    def hardware():
        device = (f'load-{cam}', cam, 'Raspberry Pi 5 Model B (synthetic)', 'Camera Module 3', 'active cooler', 10.0)
        rng, started = random.Random(cam), time.time()
        due = t0 + random.Random(cam + 'h').uniform(0, TELEMETRY_S)
        while not stop.wait(max(0.0, due - time.time())):
            body = json.dumps(demo.telemetry(device, started, rng)).encode()
            request = urllib.request.Request(
                server + '/api/device_health', body, {'Content-Type': 'application/json', **headers}
            )
            try:
                urllib.request.urlopen(request, timeout=5).read()
                telemetry['sent'] += 1
            except OSError:
                telemetry['errors'] += 1
            due += TELEMETRY_S

    threads = [threading.Thread(target=f, daemon=True) for f in (sender, hardware)]
    for thread in threads:
        thread.start()
    opened, lags, plan = [], [], None
    time.sleep(max(0.0, t0 - time.time()))
    mono = time.monotonic_ns()
    end = window[1] + TAIL_S
    i = 0
    try:
        while True:
            due = t0 + i * SLOT_S
            if due >= end:
                break
            late = time.time() - due
            if late < 0:
                time.sleep(-late)
            lags.append(max(0.0, late))
            if i in falls:
                plan = iter(FALL)
            step = next(plan, None) if plan else None
            score, upright, lying = step or STAND
            sensor = mono + i * SLOT_NS
            events = engine.step(sensor / 1e9, score, True, upright, lying)
            bridge.step(sensor, time.time(), score, True, 7, events)
            r = {
                'state': engine.state,
                'eligible': True,
                'valid': True,
                'k17': demo.keypoints(not upright),
                'box': [280.0, 60.0, 360.0, 310.0],
                'people': 1,
                'track_id': 7,
                'score': score,
                'detector_score': 0.9,
            }
            payload = runtime.edge_result(r, core, params, cam, i, identity, (2.0, 2.0), 50.0, bridge, ORDER)
            if any(ev['kind'] == 'open' for ev in events):
                opened.append(due)
            try:
                pending.get_nowait()
                replaced.append(due)
            except queue.Empty:
                pass
            pending.put_nowait((due, payload))
            i += 1
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
        deadline = time.monotonic() + 30
        while bridge.box.status()['outbox_pending'] and time.monotonic() < deadline:
            time.sleep(0.1)
        left = bridge.box.status()['outbox_pending']
    finally:
        stop.set()
        bridge.close()
    with sqlite3.connect(outbox) as db:
        messages = db.execute(
            'SELECT event_uid,message_seq,kind,created_at,acked_at,attempts,receipt_json FROM outbox'
        ).fetchall()
    inside = lambda t: window[0] <= t < window[1]  # noqa: E731
    results[cam] = {
        'decision_steps': sum(inside(t0 + k * SLOT_S) for k in range(i)),
        'heartbeats_sent': sum(inside(d) for d, _, _ in heartbeats),
        'heartbeats_accepted': sum(inside(d) and e is None for d, e, _ in heartbeats),
        'heartbeat_errors': [e for d, e, _ in heartbeats if inside(d) and e],
        'heartbeat_request_s': [s for d, e, s in heartbeats if inside(d) and e is None],
        'replaced_before_send': sum(inside(d) for d in replaced),
        'events_opened': len(opened),
        'messages': [
            {
                'event_uid': uid,
                'message_seq': seq,
                'kind': kind,
                'created_at': created,
                'latency_s': (acked - created) if acked else None,
                'attempts': attempts,
                'duplicate': bool(json.loads(receipt).get('duplicate')) if receipt else None,
            }
            for uid, seq, kind, created, acked, attempts, receipt in messages
        ],
        'outbox_pending_end': left,
        'slow_heartbeats': [(round(d, 3), round(s, 3)) for d, e, s in heartbeats if s > 0.25],
        'lag_s': [lag for k, lag in enumerate(lags) if inside(t0 + k * SLOT_S)],
        'telemetry': telemetry,
    }


def worker(spec_path):
    spec = json.loads(Path(spec_path).read_text())
    import demo

    modules = demo.edge_modules()
    table = demo.head_table()
    results = {}
    threads = [
        threading.Thread(target=camera, args=(cam, token, set(falls), spec, modules, table, results), daemon=True)
        for cam, token, falls in spec['cameras']
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    Path(spec['result']).write_text(json.dumps(results))


# ---------------------------------------------------------------- server side and measurement


def proc_ticks(pid):
    try:
        with open(f'/proc/{pid}/stat') as fh:
            fields = fh.read().rsplit(')', 1)[1].split()
        return int(fields[11]) + int(fields[12])  # utime + stime
    except (OSError, IndexError, ValueError):
        return None


def proc_rss_kib(pid):
    try:
        with open(f'/proc/{pid}/status') as fh:
            return next(int(line.split()[1]) for line in fh if line.startswith('VmRSS:'))
    except (OSError, StopIteration, ValueError):
        return 0


def processes():
    """pid -> (ppid, command name) for every process."""
    table = {}
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            try:
                with open(f'/proc/{entry}/stat') as fh:
                    head, tail = fh.read().rsplit(')', 1)
                table[int(entry)] = (int(tail.split()[1]), head.split('(', 1)[1])
            except (OSError, IndexError, ValueError):
                pass
    return table


def descendants(table, roots):
    found, frontier = set(roots), set(roots)
    while frontier:
        frontier = {pid for pid, (ppid, _) in table.items() if ppid in frontier} - found
        found |= frontier
    return found


def machine_ticks():
    with open('/proc/stat') as fh:
        values = [int(v) for v in fh.readline().split()[1:]]
    return sum(values), values[3] + values[4]  # total, idle + iowait


def sampler(bridge_pid, client_pids, samples, stop):
    while not stop.is_set():
        table = processes()
        groups = {
            'bridge': descendants(table, [bridge_pid]),
            'postgres': {pid for pid, (_, name) in table.items() if name == 'postgres'},
            'clients': descendants(table, list(client_pids)),
        }
        samples.append(
            {
                'wall': time.time(),
                'ticks': {g: {pid: proc_ticks(pid) for pid in pids} for g, pids in groups.items()},
                'bridge_rss_kib': sum(proc_rss_kib(pid) for pid in groups['bridge']),
                'machine': machine_ticks(),
            }
        )
        stop.wait(1.0)


def cpu_over(samples, start, end):
    """Mean CPU (% of one core) per process group, and of the whole machine (% of all logical CPUs), in [start, end]."""
    rows = [s for s in samples if start <= s['wall'] <= end]
    hz = os.sysconf('SC_CLK_TCK')
    out = {}
    for group in ('bridge', 'postgres', 'clients'):
        ticks = 0
        for a, b in zip(rows, rows[1:]):
            for pid, value in b['ticks'][group].items():
                if value is not None:
                    ticks += value - (a['ticks'][group].get(pid) or 0)
        out[group] = round(100 * ticks / hz / (rows[-1]['wall'] - rows[0]['wall']), 1) if len(rows) > 1 else None
    if len(rows) > 1:
        total = rows[-1]['machine'][0] - rows[0]['machine'][0]
        idle = rows[-1]['machine'][1] - rows[0]['machine'][1]
        out['machine_pct_of_all_cpus'] = round(100 * (total - idle) / total, 1)
    rss = [s['bridge_rss_kib'] / 1024 for s in rows]
    out['bridge_rss_MiB'] = {'p50': round(statistics.median(rss)), 'max': round(max(rss))} if rss else None
    return out


def alert_stream(server, headers, arrivals, stop, errors):
    """A browser stand-in: the alert stream with Last-Event-ID resume; first arrival time of each alert id."""
    from notification_policy import VERSION

    cursor = None
    while not stop.is_set():
        h = dict(headers, **({'Last-Event-ID': cursor} if cursor else {}))
        url = f'{server}/api/alerts/stream?device=load-browser&policy={VERSION}'
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=10) as response:
                event, data = None, []
                for raw in response:
                    line = raw.decode().rstrip('\r\n')
                    if line.startswith('id: '):
                        cursor = line[4:]
                    elif line.startswith('event: '):
                        event = line[7:]
                    elif line.startswith('data: '):
                        data.append(line[6:])
                    elif not line:
                        if event in ('alert', 'snapshot') and data:
                            now, body = time.time(), json.loads(''.join(data))
                            for alert in body.get('alerts', []) if event == 'snapshot' else [body.get('alert') or {}]:
                                if 'id' in alert:
                                    arrivals.setdefault(alert['id'], now)
                        event, data = None, []
                    if stop.is_set():
                        break
        except (OSError, ValueError) as exc:
            errors.append(f'{type(exc).__name__}: {exc}'[:120])
            stop.wait(0.5)


def request(server, path, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(server + path, data, {'Content-Type': 'application/json', **headers})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.loads(response.read())


def run_level(n, args, conninfo, work):
    import psycopg
    from demo import create_schema, drop_schema

    out = work / f'cameras_{n:03d}'
    out.mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    server, secret = f'http://127.0.0.1:{port}', secrets.token_urlsafe(32)
    cams = [str(k) for k in range(1, n + 1)]
    config = {
        'schema_version': 1,
        'host': '127.0.0.1',
        'port': port,
        'database_url_env': 'FALLRELAY_LOAD_DATABASE_URL',
        'archive_dir': str(out / 'decision_logs'),
        'clip_dir': str(out / 'clips'),
        'require_camera_tokens': True,
        'require_media_token': True,
        'write_token_env': 'FALLRELAY_LOAD_WRITE_TOKEN',
        'features': {'alerts': True},
        'cameras': [{'id': cam, 'label': f'LOAD {cam}', 'location': 'Load test only'} for cam in cams],
    }
    (out / 'server.json').write_text(json.dumps(config, indent=1))
    schema, database = create_schema(conninfo, out)
    env = {**os.environ, 'FALLRELAY_LOAD_DATABASE_URL': database, 'FALLRELAY_LOAD_WRITE_TOKEN': secret}
    log = (out / 'bridge.log').open('w')
    bridge = subprocess.Popen(
        [sys.executable, str(BRIDGE / 'video_bridge.py'), '--config', str(out / 'server.json')],
        env=env,
        stdout=log,
        stderr=log,
        cwd=BRIDGE,
    )
    write = {'X-Write-Token': secret}
    workers, stop, samples, arrivals, sse_errors = [], threading.Event(), [], {}, []
    try:
        deadline = time.monotonic() + 30
        while True:
            if bridge.poll() is not None:
                raise RuntimeError('bridge exited; see ' + str(out / 'bridge.log'))
            try:
                request(server, '/api/cameras', write)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError('bridge start timed out')
                time.sleep(0.2)
        tokens = {cam: request(server, f'/api/admin/cameras/{cam}/token', write, {})['token'] for cam in cams}
        t0 = time.time() + 10  # every worker has imported its modules by then
        first_fall = args.warmup + 5
        last_fall = args.warmup + args.measure - 15
        plan = {}
        for j, cam in enumerate(cams):
            start = first_fall + args.fall_every * j / n
            plan[cam] = [round(s / SLOT_S) for s in _times(start, last_fall, args.fall_every)]
        admin = {**write, 'X-Alert-Actor': 'LOAD-BROWSER', 'X-Alert-Role': 'admin', 'X-Alert-Cameras': '*'}
        stream = threading.Thread(target=alert_stream, args=(server, admin, arrivals, stop, sse_errors), daemon=True)
        stream.start()
        groups = [cams[k : k + CAMERAS_PER_PROCESS] for k in range(0, n, CAMERAS_PER_PROCESS)]
        for g, group in enumerate(groups):
            spec = {
                'server': server,
                't0': t0,
                'warmup': args.warmup,
                'measure': args.measure,
                'work': str(out),
                'result': str(out / f'worker_{g}.json'),
                'cameras': [(cam, tokens[cam], plan[cam]) for cam in group],
            }
            (out / f'worker_{g}.spec.json').write_text(json.dumps(spec))
            workers.append(
                subprocess.Popen(
                    [sys.executable, __file__, '--worker', str(out / f'worker_{g}.spec.json')],
                    stdout=(out / f'worker_{g}.log').open('w'),
                    stderr=subprocess.STDOUT,
                )
            )
        meter = threading.Thread(
            target=sampler, args=(bridge.pid, [w.pid for w in workers], samples, stop), daemon=True
        )
        meter.start()
        for w in workers:
            w.wait(timeout=args.warmup + args.measure + TAIL_S + 180)
        time.sleep(3)  # the alert stream polls every 0.25 s
        stop.set()
        stream.join(timeout=15)
        meter.join(timeout=5)
        window = (t0 + args.warmup, t0 + args.warmup + args.measure)
        clients = {}
        for g in range(len(groups)):
            result = out / f'worker_{g}.json'
            if not result.exists():
                raise RuntimeError(f'client process {g} failed:\n' + (out / f'worker_{g}.log').read_text()[-3000:])
            clients.update(json.loads(result.read_text()))
            if len(clients) != min(n, (g + 1) * CAMERAS_PER_PROCESS):
                raise RuntimeError(
                    f'a camera of client process {g} failed:\n' + (out / f'worker_{g}.log').read_text()[-3000:]
                )
        with psycopg.connect(database) as db:
            events = db.execute(
                "SELECT count(*), count(DISTINCT event_uid) FROM events WHERE source='edge_event'"
            ).fetchone()
            falls = db.execute("SELECT id, created_at FROM alerts WHERE type='fall'").fetchall()
            received = {
                (uid, seq): at
                for uid, seq, at in db.execute('SELECT event_uid, message_seq, received_at FROM edge_event_receipts')
            }
            watchdog = dict(
                db.execute(
                    "SELECT type, count(*) FROM alerts WHERE type<>'fall' AND created_at BETWEEN %s AND %s GROUP BY type",
                    (t0, window[1] + TAIL_S),
                ).fetchall()
            )
    finally:
        stop.set()
        for w in workers:
            if w.poll() is None:
                w.kill()
        bridge.terminate()
        try:
            bridge.wait(timeout=10)
        except subprocess.TimeoutExpired:
            bridge.kill()
        log.close()
        drop_schema(conninfo, schema)

    every = list(clients.values())
    messages = [m for c in every for m in c['messages']]
    expected = round(n * args.measure / SLOT_S)
    accepted = sum(c['heartbeats_accepted'] for c in every)
    errors = [e for c in every for e in c['heartbeat_errors']]
    return {
        'cameras': n,
        'client_processes': len(groups),
        'heartbeats': {
            'expected': expected,
            'decision_steps': sum(c['decision_steps'] for c in every),
            'sent': sum(c['heartbeats_sent'] for c in every),
            'accepted': accepted,
            'accepted_share': round(accepted / expected, 4),
            'per_camera_hz': round(accepted / n / args.measure, 2),
            'replaced_before_send': sum(c['replaced_before_send'] for c in every),
            'errors': len(errors),
            'error_examples': sorted(set(errors))[:5],
            'request_ms': summary_ms([s for c in every for s in c['heartbeat_request_s']]),
        },
        'event_messages': {
            'count': len(messages),
            'commit_to_receipt_ms': summary_ms([m['latency_s'] for m in messages if m['latency_s'] is not None]),
            'commit_to_server_ms': summary_ms(
                [
                    received[k] - m['created_at']
                    for m in messages
                    if (k := (m['event_uid'], m['message_seq'])) in received
                ]
            ),
            'open_commit_to_receipt_ms': summary_ms(
                [m['latency_s'] for m in messages if m['kind'] == 'open' and m['latency_s'] is not None]
            ),
            'sent_more_than_once': sum(m['attempts'] > 1 for m in messages),
            'duplicate_receipts': sum(bool(m['duplicate']) for m in messages),
            'outbox_pending_at_end': sum(c['outbox_pending_end'] for c in every),
        },
        'events': {
            'opened': sum(c['events_opened'] for c in every),
            'stored': events[0],
            'distinct_event_uids': events[1],
            'fall_alerts': len(falls),
            'fall_alerts_on_stream': sum(a in arrivals for a, _ in falls),
        },
        'confirmation_to_stream_ms': summary_ms([arrivals[a] - created for a, created in falls if a in arrivals]),
        'stream_errors': len(sse_errors),
        'watchdog_alerts': watchdog,
        'hardware_reports': {
            'sent': sum(c['telemetry']['sent'] for c in every),
            'errors': sum(c['telemetry']['errors'] for c in every),
        },
        'client_step_lag_ms': summary_ms([s for c in every for s in c['lag_s']]),
        'slow_heartbeats': sorted((d, s, cam) for cam, c in clients.items() for d, s in c['slow_heartbeats'])[:50],
        'fall_alert_times': sorted(round(created, 3) for _, created in falls)[:50],
        'cpu_pct_of_one_core': cpu_over(samples, *window),
    }


def _times(start, last, every):
    t = start
    while t <= last:
        yield t
        t += every


def machine():
    info = {'logical_cpus': os.cpu_count(), 'python': platform.python_version(), 'kernel': platform.release()}
    try:
        with open('/proc/cpuinfo') as fh:
            info['cpu'] = next(line.split(':', 1)[1].strip() for line in fh if line.startswith('model name'))
        with open('/proc/meminfo') as fh:
            info['memory_GiB'] = round(
                int(next(line.split()[1] for line in fh if line.startswith('MemTotal'))) / 2**20, 1
            )
    except (OSError, StopIteration):
        pass
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--cameras', type=int, nargs='+', default=[1, 10, 25, 50, 100])
    ap.add_argument('--warmup', type=float, default=30)
    ap.add_argument('--measure', type=float, default=300)
    ap.add_argument('--fall-every', type=float, default=150, help='seconds between falls of one camera')
    ap.add_argument('--out', type=Path, help='report (JSON)')
    ap.add_argument('--keep-going', action='store_true', help='run every level even after the stop rule is met')
    ap.add_argument('--work', type=Path, help='new directory that keeps the logs and outboxes (default: temporary)')
    ap.add_argument('--worker', help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.worker:
        return worker(args.worker)
    if not args.out:
        ap.error('--out is required')
    conninfo = os.environ.get('FALLRELAY_DATABASE_URL')
    if not conninfo:
        raise SystemExit('set FALLRELAY_DATABASE_URL to a PostgreSQL database in which this role may create schemas')
    import psycopg

    with psycopg.connect(conninfo) as db:
        postgres = db.execute('SHOW server_version').fetchone()[0]
    report = {
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'machine': {**machine(), 'postgresql': postgres},
        'settings': {
            'warmup_s': args.warmup,
            'measure_s': args.measure,
            'fall_every_s': args.fall_every,
            'decision_hz': 1 / SLOT_S,
            'hardware_report_s': TELEMETRY_S,
            'cameras_per_client_process': CAMERAS_PER_PROCESS,
        },
        'stop_rule': 'stop after a level with < 99 % of heartbeats accepted or a 95th percentile above 1 s from '
        'outbox commit to receipt',
        'not_included': 'live video, event clips, more than one browser, network between devices and server',
        'levels': [],
    }
    with tempfile.TemporaryDirectory(prefix='fallrelay-load-') as tmp:
        if args.work:
            args.work.mkdir(parents=True)
        for n in args.cameras:
            level = run_level(n, args, conninfo, args.work or Path(tmp))
            report['levels'].append(level)
            args.out.write_text(json.dumps(report, indent=1) + '\n')
            hb, msg = level['heartbeats'], level['event_messages']
            print(
                json.dumps(
                    {
                        'cameras': n,
                        'heartbeats_accepted': hb['accepted_share'],
                        'event_p95_ms': msg['commit_to_receipt_ms']['p95'],
                        'events': level['events'],
                        'cpu': level['cpu_pct_of_one_core'],
                    }
                ),
                flush=True,
            )
            p95 = msg['commit_to_receipt_ms']['p95']
            if not args.keep_going and (hb['accepted_share'] < 0.99 or (p95 is not None and p95 > 1000)):
                report['stopped_after'] = n
                args.out.write_text(json.dumps(report, indent=1) + '\n')
                break


if __name__ == '__main__':
    main()
