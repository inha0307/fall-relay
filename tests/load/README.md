# Load test: cameras per server

`run_load.py` measures how many cameras one Fall-Relay server (one `video_bridge.py` process on PostgreSQL) handles.
Each synthetic camera runs the device code that follows inference on the Raspberry Pi, at the device rates:

| Traffic per camera | Rate | Code |
|---|---|---|
| Decision engine and event outbox | one decision every 100 ms | `edge/decision_engine.py`, `edge/event_bridge_v2.py` (SQLite outbox) |
| Heartbeat `/api/edge_result` with the 13-joint skeleton | one per decision; the newest only when the server is slow | `edge/fall_relay_edge_runtime.py` (`edge_result`), `edge/result_transport.py` |
| Clock check `/api/edge_event/context` | every 2 s | `server/bridge/edge_event_runtime.py` (outbox worker) |
| Event messages `/api/edge_event` | open, updates every 2 s, close | outbox worker |
| Hardware report `/api/device_health` | every 5 s | as `server/bridge/demo.py --serve` |

Each camera falls once every `--fall-every` seconds (default 150 s), at staggered times: 0.5 s of high scores, 3 s
lying, then standing, so that the event opens, is updated and closes as `recovered`. One alert stream (SSE, the
`/api/alerts/stream` of the web application) stands in for an open browser. Scores and keypoints are generated: no
camera, pose model, live video or event clip is involved. The heartbeat is sent over one keep-alive connection, as
the device's `requests.Session` does; the test environment does not need `requests`.

For each number of cameras the script starts a new loopback bridge on a temporary PostgreSQL schema (as `demo.py`
does), runs the cameras for `--warmup` s, measures for `--measure` s, lets the last events close and drops the schema.
Clients run in separate processes (8 cameras each) on the same machine as the server.

## Run

```bash
export FALLRELAY_DATABASE_URL='host=127.0.0.1 port=54320 dbname=fall_relay user=fall_relay password=fall_relay_local'
.venv/bin/python tests/load/run_load.py --cameras 1 10 25 50 100 --out /tmp/load.json
```

The environment of the checks (`server/bridge/requirements-test.lock.txt`) is enough. A level takes about 6 min
with the defaults. The script stops after the first level in which fewer than 99 % of the heartbeats were accepted or
the 95th percentile from outbox commit to receipt exceeded 1 s (`--keep-going` runs every level). `--work DIR` keeps
the bridge log, the client logs and the outboxes.

## What the report gives per level

- `heartbeats`: accepted of those expected (cameras × 10 Hz × measured time), heartbeats the device replaced by a
  newer one before sending, errors, request time.
- `event_messages`: time from the device's outbox commit to the server's arrival record (`commit_to_server_ms`) and
  to the receipt back at the device (`commit_to_receipt_ms`), messages sent more than once, duplicate receipts and
  messages still in an outbox at the end.
- `events`: events opened by the cameras, stored by the server (and distinct event identifiers), fall alerts, and
  fall alerts that reached the alert stream; `confirmation_to_stream_ms` is the time from the alert's creation on the
  server to its arrival on the stream.
- `watchdog_alerts`: camera-offline and device-warning alerts raised during the run (a sign of heartbeats arriving too late).
- `cpu_pct_of_one_core`: mean CPU of the bridge, of PostgreSQL and of the clients (100 = one core), of the whole
  machine (% of all logical CPUs), and the bridge's memory.
- `client_step_lag_ms`: how late the clients ran their decisions (0 = the clients kept pace).

The machine, the PostgreSQL version and the settings are recorded with the results.

## Results

[docs/evidence/load/load_results.json](../../docs/evidence/load/load_results.json), 25 November 2026: desktop PC
(Intel Core i9-13900, 32 logical CPUs, 31 GiB, Windows 11 with WSL2 Ubuntu 22.04), Python 3.10.12, PostgreSQL 14.24.
Measured for 300 s per level after a 30 s warm-up; one fall per camera every 150 s.

| Cameras | Heartbeats accepted | Event message, commit to server (ms; median / 95th pct.) | Commit to receipt, 95th pct. (ms) | Events opened / stored / alerts / on stream | Resent / duplicate receipts / left in outbox | Alert to stream, 95th pct. (ms) | Bridge CPU (% of one core) |
|---|---|---|---|---|---|---|---|
| 1 | 100 % | 26 / 49 | 312 | 2 / 2 / 2 / 2 | 0 / 0 / 0 | 358 | 4 |
| 10 | 99.9 % | 36 / 48 | 223 | 19 / 19 / 19 / 19 | 0 / 0 / 0 | 369 | 48 |
| 15 | 99.7 % | 32 / 52 | 256 | 29 / 29 / 29 / 29 | 2 / 2 / 0 | 415 | 76 |
| 20 | 99.8 % | 36 / 50 | 283 | 38 / 38 / 38 / 38 | 0 / 0 / 0 | 453 | 102 |
| 25 | 95.7 % | 27 / 52 | 342 | 47 / 47 / 47 / 47 | 1 / 1 / 0 | 598 | 128 |
| 50 | 45.1 % | 88 / 341 | 593 | 94 / 94 / 94 / 94 | 0 / 0 / 0 | 2,967 | 126 |
| 100 | 12.8 % | 21,489 / 251,917 | 256,943 | 187 / 187 / 187 / 187 | 510 / 461 / 207 | 20,266 | 73 |

Up to 20 cameras the server accepted at least 99.7 % of the heartbeats (one per camera every 100 ms), and every
event reached it, raised one alert and appeared on the alert stream; the bridge process then used about one CPU
core, about 5 ms per heartbeat. With more cameras the devices skipped heartbeats, as they do when the server is
slow. With 50 cameras every event was still delivered within 0.6 s; with 100 cameras event messages waited for
minutes, receipts exceeded the device's 1 s timeout and 510 messages were sent again (the server recognised the
copies: 187 events, 187 alerts), and 207 messages were still in the outboxes when the run ended. No camera-offline
alert was raised at any level, and the clients kept pace at every level (no late decision).

Limits of the setting: clients and server share one machine and talk over the loopback interface; no live video
or event clips; one browser; constant activity with far more falls than a care setting would see. The PostgreSQL
cluster lives on the WSL2 virtual disk, where one commit takes 28 ms (median; 65 ms 99th percentile), so the time
until a receipt, which includes several commits for an `open`, reflects this storage. Levels 15, 20, 50 and 100 were
run after the first run had stopped at 25 cameras under the stop rule.
