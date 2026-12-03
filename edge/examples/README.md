# Connecting another fall detector

`any_detector_adapter.py` is the smallest program that speaks Fall-Relay's event contract. It turns a stream of
per-slot scores from *any* fall detector into durable event messages: the same latched decision engine as the
Raspberry Pi runtime opens and closes events, `EventBridgeV2` commits every open/update/close to a local SQLite
outbox and delivers it to the bridge's `/api/edge_event` until a receipt comes back. The bridge then raises,
delivers and lets responders handle the alert exactly as for a device. No camera, pose model or trained fall
model is needed, so this is the path for a reader who has no NTU RGB+D licence and cannot regenerate the
trained models of our fall detector, and for anyone who wants to put a different fall detector behind the same delivery and handling.

```bash
# 1. a bridge with camera 1 (the hardware-free example starts one: server/bridge/demo.py --serve prints the URL)
# 2. the camera token issued by the bridge (demo: see the report; deployment: /api/admin/cameras/<id>/token)
export FALLRELAY_CAMERA_TOKEN=<token>
python3 edge/examples/any_detector_adapter.py --server http://127.0.0.1:<port> --camera 1 \
    --input edge/examples/sample_scores.csv --outbox /tmp/adapter_outbox.sqlite3
```

`sample_scores.csv` is a hand-written sequence: 2 s of low scores, a rise above the 0.95 threshold, lying for a
few seconds, then upright again. With the deployed operating point (θ 0.95, 3 of 5 slots, cooldown 0) it opens one
event at 2.2–2.4 s, updates it while the person lies, and closes it with reason `recovered` after 3 s upright. The
adapter prints one JSON line with the run id, the number of events opened and closed and the outbox status; a
non-empty `outbox_pending` at the end means the bridge never acknowledged some message (exit status 1).

Input columns: `t_s` (seconds, increasing), `score` (0–1), `eligible` (1 when enough of the person was visible for
the score to count), `upright` and `lying` (1/0, or empty when the fall detector cannot say). `--input -` reads JSON
lines with the same keys from standard input, so a live fall detector can pipe into the adapter. `--realtime` paces the
rows by `t_s`; otherwise they are processed as fast as the bridge accepts them.
`--update-interval-s` sets how often an open event sends an update (default 2 s, the deployed value), and
`--progress` prints one JSON line per message as soon as it is committed to the outbox.

What the adapter does not do: it sends no heartbeats (`/api/edge_result`), because a heartbeat declares the run
identity of our fall detector's model bundle (pose, LPN and TCN hashes) that another fall detector cannot truthfully claim. The
camera therefore shows no skeleton or decision rate in the web application; events, receipts, alerts,
acknowledgements and outcomes are stored as for a device. Restarting the adapter with the same `--outbox` replays
unacknowledged messages in order and closes an event left open by the previous run with reason `runtime_stop`.

The check `edge/test_any_detector_adapter.py` (run by `server/bridge/run_checks.py`) starts a loopback bridge,
runs the adapter on the sample file and verifies the stored event, its receipts and the alert.

## An event that arrives late

The adapter can also show what happens to an event that the server receives late (the low-urgency alert of camera 3
in the article). Keep the hardware-free example running and register a third camera on its bridge:

```bash
# terminal 1
.venv/bin/python server/bridge/demo.py --output /tmp/fall-relay-demo-web --serve

# terminal 2: the bridge URL and the write token of this demo
. /tmp/fall-relay-demo-web/demo.env
curl -s -X POST $PIPELINE_SERVER_URL/api/admin/cameras -H "X-Write-Token: $FALLRELAY_DEMO_WRITE_TOKEN" \
    -H 'Content-Type: application/json' -d '{"id": "3", "label": "ADAPTER CAM 3", "location": "Example only"}'
export FALLRELAY_CAMERA_TOKEN=$(curl -s -X POST $PIPELINE_SERVER_URL/api/admin/cameras/3/token \
    -H "X-Write-Token: $FALLRELAY_DEMO_WRITE_TOKEN" | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')

# 1. no server at this address: the event stays in the outbox (exit status 1, "outbox_pending": 7)
.venv/bin/python edge/examples/any_detector_adapter.py --server http://127.0.0.1:9 --camera 3 \
    --input edge/examples/sample_scores.csv --outbox /tmp/adapter_cam3.sqlite3 --drain-timeout 2

# 2. more than 120 s later, the same outbox and one idle row: the seven messages are delivered in order
sleep 125
echo '{"t_s": 0, "score": 0.0, "eligible": 1, "upright": 1, "lying": 0}' | \
    .venv/bin/python edge/examples/any_detector_adapter.py --server $PIPELINE_SERVER_URL --camera 3 \
    --input - --outbox /tmp/adapter_cam3.sqlite3
```

The bridge treats an event as late when its `open` message arrives more than 120 s after the event began
(`edge_event_max_live_age_s`). The simulated person in `sample_scores.csv` has recovered by then, so the alert of
camera 3 is stored with `notification_mode` `manual_review` and `classification_reason` `LATE_RECOVERED`. With
`verify_web_demo.py --serve` (see the [root quickstart](../../README.md)), the Alerts page lists it under *All* as
*Awaiting manual review*.

## Detectors written by others

`external_detectors/` connects two inputs that the authors did not make, with no change to the bridge or the web
application. Each script turns a recording into the adapter's JSON lines (`--input -`); `run_external.py` sends every
recording through the adapter to a loopback bridge on a temporary PostgreSQL schema (like `run_checks.py`, it needs
`FALLRELAY_DATABASE_URL`) and reports, per recording, the events opened, the events stored by the server and the alerts.

- `ambianic_scores.py`: the open-source fall detector of [Ambianic](https://github.com/ambianic/fall-detection)
  (Apache-2.0; PoseNet and a body-line rule). Ambianic compares two poses at least 1 s apart, so it runs once per second
  of video time and its result is held for the ten time steps of that second; its own threshold (`--theta 0.6`) is used.
  Ambianic's files are not changed. Because Ambianic measures that second with the system clock, the script gives its
  module the video time instead, so that a recording can be processed faster than real time; a live camera would not
  need this. The `upright` column comes from the body angle that Ambianic computes internally. It needs `tflite-runtime`, `opencv-python-headless`, `numpy<2` and `pillow` in a separate environment (`--python`).
- `umafall_threshold.py`: a simple impact-and-posture rule (2.5 g impact, then the trunk tilted more than 45 degrees
  from its first-second orientation, posture from a 1 s mean) on the waist accelerometer of the
  [UMAFall](https://doi.org/10.6084/m9.figshare.4214283) dataset (Casilari et al., CC BY 4.0). It is an example input,
  not a tuned detector; recordings without a waist accelerometer are skipped.

```bash
python run_external.py ambianic --data fall-detection/videos --ambianic fall-detection \
    --python venv-ambianic/bin/python --out ambianic.json
python run_external.py umafall --data UMAFall_files --out umafall.json
```

Results of 25 November 2026 are in [docs/evidence/external_detectors](../../docs/evidence/external_detectors). On the five
sample videos of the Ambianic repository, Ambianic raised one event (the other four videos gave no fall score), which
the server stored and turned into one alert. On the 617 UMAFall recordings with a waist accelerometer, the rule opened
177 events (174 of 189 falls, 3 of 428 activities of daily living); all 177 were stored and raised 177 alerts, and no
message was left in an outbox.
