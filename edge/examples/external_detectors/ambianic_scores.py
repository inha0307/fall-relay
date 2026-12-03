#!/usr/bin/env python3
"""Ambianic's open-source fall detector (Apache-2.0, https://github.com/ambianic/fall-detection) -> per-step score rows.

Ambianic compares the body line of two poses at least 1 s apart, so it is called once per second of video time;
its result is held for the ten 100 ms time steps of that second. The rows go to edge/examples/any_detector_adapter.py
as JSON lines on standard input; Fall-Relay itself is not changed.

    python ambianic_scores.py --ambianic ~/fall-detection VIDEO.mp4 | \
        python ../any_detector_adapter.py --server URL --camera 1 --input - --outbox OUTBOX
"""

import argparse
import json
import os
import sys
import time
import types

import cv2
from PIL import Image

ap = argparse.ArgumentParser()
ap.add_argument('video')
ap.add_argument('--ambianic', required=True, help='checkout of github.com/ambianic/fall-detection')
ap.add_argument('--upright-deg', type=float, default=30.0, help='body line within this angle of vertical = upright')
a = ap.parse_args()

sys.path.insert(0, os.path.abspath(a.ambianic))
import src.pipeline.fall_detect as fd  # noqa: E402

clock = {'t': 0.0}
# Ambianic times its frames with time.monotonic(); give only its module a clock that reads the video time
fd.time = types.SimpleNamespace(monotonic=lambda: clock['t'], sleep=time.sleep)
model = os.path.join(a.ambianic, 'ai_models')
detector = fd.FallDetector(
    model={
        'tflite': os.path.join(model, 'posenet_mobilenet_v1_100_257x257_multi_kpt_stripped.tflite'),
        'edgetpu': None,
    },
    labels=os.path.join(model, 'pose_labels.txt'),
    confidence_threshold=0.6,
    model_name='mobilenet',
)

video = cv2.VideoCapture(a.video)
fps = video.get(cv2.CAP_PROP_FPS)
frame_no, step, state = 0, 0, (0.0, 0, None)  # (score, eligible, upright) held between Ambianic calls
while True:
    ok, frame = video.read()
    if not ok:
        break
    t = frame_no / fps
    frame_no += 1
    if step % 10 == 0 and t >= step / 10:  # once per second: run Ambianic on this frame
        clock['t'] = t
        result = next(detector.process_sample(image=Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))))
        found = result is not None and result['inference_result'] is not None
        score = max(
            (r['confidence'] for r in (result or {}).get('inference_result') or [] if r['label'] == 'FALL'), default=0.0
        )
        angles = [
            x
            for x in (
                detector._prev_data[-1][k] for k in (detector.LEFT_ANGLE_WITH_YAXIS, detector.RIGHT_ANGLE_WITH_YAXIS)
            )
            if x is not None
        ]
        upright = int(min(angles) < a.upright_deg) if found and angles else None
        state = (float(score), int(found), upright)
    while t >= step / 10:  # emit every 100 ms step up to this frame
        print(json.dumps({'t_s': round(step / 10, 1), 'score': state[0], 'eligible': state[1], 'upright': state[2]}))
        step += 1
