"""ha_health's pure parts. Never touches MQTT, the bridge or Bluetooth."""
import ha_health as h

POLL_OK = [
    "INFO munbyn.ble_bridge: DEVICEINFO request #8 from 127.0.0.1:40822.",
    "INFO munbyn.ble: Looking for Bluetooth device AA:BB (up to 15 s)...",
    "INFO munbyn.ble: Connected to RW403B-XXXX (AA:BB).",
    "INFO munbyn.ble_bridge: DEVICEINFO #8: {'elec': 100}",
]
POLL_FAIL = [
    "INFO munbyn.ble_bridge: DEVICEINFO request #9 from 127.0.0.1:1.",
    "INFO munbyn.ble: Looking for Bluetooth device AA:BB (up to 15 s)...",
    "ERROR munbyn.ble_bridge: DEVICEINFO #9 failed: BlePrinterNotFound: ...",
]
JOB = [
    "INFO munbyn.ble_bridge: Job #10 from 127.0.0.1:2: 122560 bytes.",
    "INFO munbyn.ble: Looking for Bluetooth device AA:BB (up to 15 s)...",
    "INFO munbyn.ble_bridge: Job #10 printed: 1 page(s)",
]


def test_status_polls_are_dropped_and_jobs_kept():
    assert h.drop_status_polls(POLL_OK + JOB + POLL_FAIL) == JOB


def test_unfinished_poll_at_the_end_is_dropped():
    assert h.drop_status_polls(JOB + POLL_FAIL[:2]) == JOB


def test_poll_cut_short_by_a_restart_does_not_hide_later_lines():
    restart = [
        "Stopping munbyn-ble-bridge.service - Munbyn RW403B BLE print bridge...",
        "INFO munbyn.ble_bridge: Stopping (signal).",
        "INFO munbyn.ble_bridge: MunbynBLE bridge 1.0 listening on 127.0.0.1:9100 (pid 2).",
    ]
    # poll #9 never logs a result; ids restart, so "#9" may not come round again for ages
    assert h.drop_status_polls(POLL_FAIL[:2] + restart + JOB) == restart + JOB
    assert h.drop_status_polls(POLL_FAIL[:2] + JOB) == JOB
    assert h.drop_status_polls(POLL_FAIL[:2] + POLL_OK + JOB) == JOB


def test_entities_have_unique_ids_and_retired_ones_are_gone():
    ents = h.entities()
    oids = [oid for _, oid, _ in ents]
    assert len(oids) == len(set(oids))
    assert not {oid for _, oid in h.RETIRED} & set(oids)
    assert "waiting_for_printer" in oids and "printer_last_seen" in oids


def _reporter(monkeypatch, tmp_path, printer_result, bridge_busy_after):
    """A Reporter whose checks and MQTT client are stubs."""
    monkeypatch.setattr(h, "STATE_FILE", str(tmp_path / "state.json"))
    ok = lambda **kv: (lambda: dict(kv))  # noqa: E731
    monkeypatch.setattr(h, "check_adapter", ok(adapter_ok=True))
    monkeypatch.setattr(h, "check_bridge", ok(bridge_ok=True, bridge_busy=False))
    monkeypatch.setattr(h, "check_cups", ok(cups_ok=True, queue_state="idle"))
    monkeypatch.setattr(h, "check_airprint", ok(airprint_ok=True))
    monkeypatch.setattr(h, "check_printer", lambda: dict(printer_result))
    monkeypatch.setattr(h, "bridge_request", lambda line, timeout: {"busy": bridge_busy_after})
    monkeypatch.setattr(h, "recent_logs", lambda: {"lines": [], "last_problem": "", "text": ""})
    r = h.Reporter()
    published = {}
    r.client.publish = lambda topic, payload=None, **k: published.__setitem__(topic, payload)
    return r, published


def test_printer_check_stuck_behind_a_new_job_is_skipped(monkeypatch, tmp_path):
    import json
    timed_out = {"printer_ok": False, "printer_error": "bridge not answering",
                 "printer_status": "unknown (bridge not answering)", "printer_problem": False}
    r, published = _reporter(monkeypatch, tmp_path, timed_out, bridge_busy_after=True)
    r.printer = {"printer_ok": False, "printer_status": "disconnected"}
    r.cycle()
    assert json.loads(published[h.STATE])["printer_status"] == "disconnected"  # kept, not "unknown"
    assert r.last_deviceinfo == 0.0  # still due: retried next cycle


def test_bridge_really_not_answering_is_still_reported(monkeypatch, tmp_path):
    import json
    timed_out = {"printer_ok": False, "printer_error": "bridge not answering",
                 "printer_status": "unknown (bridge not answering)", "printer_problem": False}
    r, published = _reporter(monkeypatch, tmp_path, timed_out, bridge_busy_after=False)
    r.cycle()
    assert json.loads(published[h.STATE])["printer_status"] == "unknown (bridge not answering)"


def test_is_later_compares_times_not_text():
    # 01:30+01:00 is 00:30 UTC: earlier than 00:40 UTC, though "01:30" > "00:40" as text
    assert not h.is_later("2026-03-29T01:30:00+01:00", "2026-03-29T00:40:00+00:00")
    assert h.is_later("2026-03-29T00:41:00+00:00", "2026-03-29T01:30:00.123456+01:00")
    assert h.is_later("2026-12-10T21:03:26+00:00", None)       # nothing seen yet
    assert not h.is_later(None, "2026-12-10T21:03:26+00:00")
