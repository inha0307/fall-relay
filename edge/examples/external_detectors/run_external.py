#!/usr/bin/env python3
"""Run detectors written by others through Fall-Relay unchanged: each recording -> detector -> score rows ->
edge/examples/any_detector_adapter.py -> loopback bridge (temporary PostgreSQL schema) -> events and alerts.

    export FALLRELAY_DATABASE_URL=...   # an empty PostgreSQL database, as for server/bridge/run_checks.py
    python run_external.py umafall --data UMAFall_files/ --out umafall.json
    python run_external.py ambianic --data ambianic/videos/ --ambianic ambianic/ --python VENV/bin/python --out ambianic.json

The report lists, per recording, the events the detector opened as seen by the adapter and by the server,
and the alerts the server raised; the totals show whether every event became exactly one alert.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EDGE = HERE.parents[1]
sys.path.insert(0, str(EDGE))
sys.path.insert(0, str(EDGE.parent / 'server' / 'bridge' / 'tests'))
import psycopg  # noqa: E402
from _pg import Schema, url  # noqa: E402
from test_event_bridge_v2 import isolated_bridge  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument('detector', choices=['umafall', 'ambianic'])
ap.add_argument('--data', type=Path, required=True)
ap.add_argument('--out', type=Path, required=True)
ap.add_argument('--ambianic', type=Path, help='checkout of github.com/ambianic/fall-detection')
ap.add_argument('--python', default=sys.executable, help='interpreter with the detector dependencies')
a = ap.parse_args()

if a.detector == 'umafall':
    inputs = sorted(a.data.glob('UMAFall_*.csv'))
    theta = 0.5  # the rule's scores are 0 or 1
    command = lambda p: [a.python, str(HERE / 'umafall_threshold.py'), str(p)]  # noqa: E731
    label = lambda p: 'fall' if '_Fall_' in p.name else 'adl'  # noqa: E731
else:
    inputs = sorted(a.data.glob('*.mp4'))
    theta = 0.6  # Ambianic's own confidence threshold
    command = lambda p: [a.python, str(HERE / 'ambianic_scores.py'), '--ambianic', str(a.ambianic), str(p)]  # noqa: E731
    label = lambda p: 'video'  # noqa: E731


def counts(db):
    return (
        db.execute('SELECT count(*) FROM events').fetchone()[0],
        db.execute("SELECT count(*) FROM alerts WHERE type='fall'").fetchone()[0],
    )


rows, started = [], time.time()
with tempfile.TemporaryDirectory() as tmp, Schema():
    root = Path(tmp)
    with isolated_bridge(root) as (server, headers), psycopg.connect(url(), autocommit=True) as db:
        env = {**os.environ, 'FALLRELAY_CAMERA_TOKEN': headers['X-Camera-Token']}
        for i, path in enumerate(inputs):
            before = counts(db)
            detector = subprocess.Popen(command(path), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=tmp)
            adapter = subprocess.run(
                [
                    sys.executable,
                    str(HERE.parent / 'any_detector_adapter.py'),
                    '--server',
                    server,
                    '--camera',
                    '1',
                    '--input',
                    '-',
                    '--outbox',
                    str(root / f'outbox_{i}.sqlite3'),
                    '--theta',
                    str(theta),
                ],
                stdin=detector.stdout,
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
            detector.wait(timeout=300)
            report = json.loads(adapter.stdout.strip().splitlines()[-1]) if adapter.returncode == 0 else {}
            after = counts(db)
            rows.append(
                {
                    'input': path.name,
                    'class': label(path),
                    'detector_rc': detector.returncode,
                    'adapter_rc': adapter.returncode,
                    'steps': report.get('rows'),
                    'events_opened': report.get('events_opened'),
                    'events_at_server': after[0] - before[0],
                    'alerts': after[1] - before[1],
                    'outbox_pending': (report.get('outbox') or {}).get('outbox_pending'),
                }
            )
            print(json.dumps(rows[-1]), flush=True)

ok = [r for r in rows if r['detector_rc'] == 0 and r['adapter_rc'] == 0]
summary = {
    'detector': a.detector,
    'inputs': len(rows),
    'completed': len(ok),
    'seconds': round(time.time() - started, 1),
    'events_opened': sum(r['events_opened'] for r in ok),
    'events_at_server': sum(r['events_at_server'] for r in ok),
    'alerts': sum(r['alerts'] for r in ok),
    'outbox_pending_at_end': sum(r['outbox_pending'] or 0 for r in ok),
    'by_class': {
        c: {
            'inputs': sum(r['class'] == c for r in ok),
            'with_event': sum(r['class'] == c and r['events_opened'] > 0 for r in ok),
        }
        for c in sorted({r['class'] for r in ok})
    },
}
a.out.write_text(json.dumps({'summary': summary, 'inputs': rows}, indent=1) + '\n')
print(json.dumps(summary))
