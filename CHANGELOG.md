# Changelog

Each release is archived on Zenodo; the DOI 10.5281/zenodo.23719976 resolves to the latest version.

## 1.4.0 — 2026-12-03

- Late-arrival policy: an alert whose event ended without a recovery (input lost, maximum age or runtime stop) is
  now live however old the event is, because the person may still be down. The stale threshold that made such an
  alert manual review after 1 h is optional and off by default; set `edge_event_stale_age_s` to `3600` in the
  server configuration to keep the earlier behaviour.
- Evidence: power-loss trials with ten messages per second on the Raspberry Pi 5 and the Raspberry Pi 4, five power
  losses each (11 November 2026). Of 4,322 messages reported as committed, 53 were lost, each time the most recent
  ones and at most 0.9 s of them; the outbox database stayed intact and every surviving message was stored once and
  in order after the reboot ([docs/evidence/README.md](docs/evidence/README.md)). These are the trials of row D3 of
  Table 2 of the article; versions 1.1.0 to 1.3.0 held only the earlier trials with one message per 2 s.
- `edge/examples/any_detector_adapter.py`: `--update-interval-s` sets the interval of update messages and
  `--progress` prints one line per message as soon as it is committed to the outbox.
- `docs/evidence/power_loss/d3_power_loss.py`: reads the device from `setup.json` (`--device`), sets the message
  interval and the time of the cue, counts the lost messages from the adapter's progress reports, can run the
  repository's event modules on the device (`--repo-code`), falls back to ping when a device does not answer the
  liveness probe, and has two rehearsal modes that pull no power (`--local`, `--kill`).
- `docs/evidence/late_alert_policy/d2/`: `idle.csv`, which the power-loss check uses after the reboot, is included;
  stopping the link gate no longer ends the SSH session that issues the command.
- No change to the edge runtime or the web application.

## 1.3.0 — 2026-12-03

- Detectors written by others: [edge/examples/external_detectors](edge/examples/external_detectors) connects the
  open-source Ambianic fall detector and a threshold rule on the waist accelerometer of the UMAFall dataset through the
  score adapter, with no change to the server. All 178 events that they opened were stored and raised alerts
  ([docs/evidence/external_detectors](docs/evidence/external_detectors)).
- Load test: [tests/load](tests/load) measures how many synthetic cameras one server process handles; the results are
  in [docs/evidence/load](docs/evidence/load). It is not one of the 30 check scripts.
- [edge/examples/README.md](edge/examples/README.md) gives the steps that reproduce a late event and its
  manual-review alert with the hardware-free example (camera 3 in the article).
- The achieved decision rate of the replay trials is now 10 Hz times the share of the expected slots that were
  processed: 10.00 Hz on the Raspberry Pi 5 and 7.23 Hz on the Raspberry Pi 4 (before: 10.11 Hz and 7.31 Hz, from the
  processed slots divided by the video seconds). [edge/MODEL.md](edge/MODEL.md) adds CPU use while a video plays and
  peak memory. The measurements are unchanged.
- [docs/UI_GLOSSARY.md](docs/UI_GLOSSARY.md) lists the terms that differ between the article and the screens.
- Removed `docs/evidence/link_loss/outbox_backlog.png`, a figure of the v1.0.0 article draft.
- No change to the edge runtime, the bridge or the web application.

## 1.2.0 — 2026-11-24

- Broker-based baseline: [tests/baseline_mqtt](tests/baseline_mqtt) injects the faults of the tests A1 and A2 into a
  baseline built on MQTT QoS 1 with persistent sessions (Mosquitto 2.0.11, Eclipse Paho 2.1.0), with a subscriber that
  creates one alert per message or deduplicates by event identifier. Results of two runs and the 30 checks on the same
  host are in [docs/evidence/baseline_mqtt](docs/evidence/baseline_mqtt).
- [training/rescore_test_scores.py](training/rescore_test_scores.py) recomputes the NTU RGB+D test results from the
  per-time-step fall scores with the runtime's own decision code; it needs only numpy. The scores are derived from
  NTU RGB+D and are available from the corresponding author on reasonable request and with permission of the ROSE Lab.
- The Raspberry Pi 4 is described as an experimental platform (about 7 Hz; the decision threshold has not been
  re-validated at that rate).
- `CITATION.cff`: title and abstract aligned with the article.
- No change to the edge runtime, the bridge or the web application.

## 1.1.0 — 2026-11-03

- Notification policy version 2: an alert is classified from the latest state of its event (live, manual review or
  outcome unknown) instead of its arrival time; the device sends the event age, the outbox backlog and a
  clock-synchronised flag as HTTP headers ([docs/EVENT_PROTOCOL.md](docs/EVENT_PROTOCOL.md) §4). Server migration
  `0002`, edge outbox migrations `0003` and `0004`.
- Outbox durability: a thread of the outbox syncs the write-ahead log to storage every second and checkpoints it
  outside commits, so a power loss costs at most the last second of committed messages and never stalls the
  inference loop.
- Contract strings renamed to `fall-relay-edge-event-v1` and `fall-relay-pose13-feature59-v2`; the server still
  accepts messages and run identities that carry the earlier strings.
- Web proxy forwards the alert policy version, so manual-review alerts appear on the Alerts page.
- Evidence of the link-loss, late-arrival and power-loss trials on the Raspberry Pi 5
  ([docs/evidence/README.md](docs/evidence/README.md)); web page captures retaken from one run of this version.
- Code of conduct and issue templates.

## 1.0.1 — 2026-10-29

- Code defaults and documentation aligned with the article; the measured behaviour is unchanged.
- `Licence.txt`, a copy of `LICENSE` under the file name the SoftwareX template asks for.
- CI runs the synthetic workflow on PostgreSQL 14 and 16.

## 1.0.0 — 2026-10-28

- First public release.
