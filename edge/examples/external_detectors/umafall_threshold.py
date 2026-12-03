#!/usr/bin/env python3
"""A wearable fall detector on a UMAFall recording (waist accelerometer) -> per-step score rows for the adapter.

UMAFall (Casilari and Santoyo-Ramon, Universidad de Malaga, CC BY 4.0, https://doi.org/10.6084/m9.figshare.4214283)
holds one CSV per trial. The detector is a simple impact-and-posture rule: an impact above 2.5 g followed, within 2 s,
by a trunk tilted more than 45 degrees from its orientation in the first second. It is an example input, not a tuned
detector. The rows go to edge/examples/any_detector_adapter.py as JSON lines on standard input.

    python umafall_threshold.py TRIAL.csv | python ../any_detector_adapter.py --theta 0.5 --input - ...
"""

import argparse
import json
import math

ap = argparse.ArgumentParser()
ap.add_argument('trial')
ap.add_argument('--impact-g', type=float, default=2.5)
ap.add_argument('--tilt-deg', type=float, default=45.0)
a = ap.parse_args()

WAIST, ACCELEROMETER = 2, 0
samples = []  # (t_s, x, y, z) of the waist accelerometer, in g
with open(a.trial) as fh:
    for line in fh:
        parts = line.strip().split(';')
        if line.startswith('%') or len(parts) < 7 or not parts[0].strip():
            continue
        if int(parts[5]) == ACCELEROMETER and int(parts[6]) == WAIST:
            samples.append((int(parts[0]) / 1000, float(parts[2]), float(parts[3]), float(parts[4])))
if not samples:
    raise SystemExit('no waist accelerometer data in ' + a.trial)

t0 = samples[0][0]
steps = {}
for t, x, y, z in samples:
    steps.setdefault(int((t - t0) * 10), []).append((x, y, z))


def mean(v):
    return [sum(c) / len(v) for c in zip(*v)]


def angle(u, v):
    dot = sum(p * q for p, q in zip(u, v)) / (math.hypot(*u) * math.hypot(*v) or 1)
    return math.degrees(math.acos(max(-1.0, min(1.0, dot))))


reference = mean([s for k in range(10) for s in steps.get(k, [])] or steps[min(steps)])
last_impact = -1e9
for k in range(max(steps) + 1):
    v = steps.get(k)
    row = {'t_s': round(k / 10, 1), 'score': 0.0, 'eligible': int(bool(v)), 'upright': None}
    if v:
        if max(math.sqrt(x * x + y * y + z * z) for x, y, z in v) >= a.impact_g:
            last_impact = k
        # posture from the mean of the last second, so that the motion of running or hopping averages out
        tilt = angle(mean([s for j in range(k - 9, k + 1) for s in steps.get(j, [])]), reference)
        row['score'] = float(k - last_impact <= 20 and tilt > a.tilt_deg)
        row['upright'] = int(tilt < 30)
    print(json.dumps(row))
