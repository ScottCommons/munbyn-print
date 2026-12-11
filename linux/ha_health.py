"""Health reporter for the Munbyn AirPrint bridge -> Home Assistant over MQTT.

Publishes one HA device ("Munbyn RW403B Bridge") via MQTT discovery, with the
health of every moving part:

  bluetooth adapter -> munbyn-ble-bridge (systemd + MUNBYN-STATUS) -> CUPS queue
  -> Avahi/AirPrint advert -> printer (DEVICEINFO over BLE)

Cheap checks run every CHECK_INTERVAL s. DEVICEINFO connects to the printer
(it takes one BLE connection at a time), so it runs only every
DEVICEINFO_INTERVAL s, never while the bridge is busy, and on demand via the
"Check printer now" button. It goes through the bridge's queue, so it can't
collide with a print job.

Env (EnvironmentFile): MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS,
CHECK_INTERVAL (60), DEVICEINFO_INTERVAL (120), BRIDGE_PORT (9100),
CUPS_QUEUE (Munbyn_RW403B), AIRPRINT_IFACE (any), STATE_DIRECTORY (set by
systemd's StateDirectory=; keeps "printer last seen" across restarts).

The printer is usually switched off: that is not a fault. A print job sent
while it's off waits in the bridge (up to 10 min) and shows as "Label waiting
for printer".
"""
from __future__ import annotations

import datetime as dt
import json
import re
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

import paho.mqtt.client as mqtt

log = logging.getLogger("ha_health")

HOST = os.environ.get("MQTT_HOST", "")
PORT = int(os.environ.get("MQTT_PORT", "1883"))
USER = os.environ.get("MQTT_USER") or None
PASS = os.environ.get("MQTT_PASS") or None
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "60"))
# Retired entities (their retained discovery config is cleared on announce):
# battery -- mains-powered, the elec field is always 100; job counters reset with the
# bridge; darkness/speed are unknown while the printer is off; queue state/pending
# never move (the bridge takes jobs at once; a stuck queue trips the CUPS check);
# printer_checked was "last attempt" -- replaced by printer_last_seen.
RETIRED = [("sensor", x) for x in ("battery", "jobs_done", "jobs_failed", "density", "speed",
                                    "queue_state", "queue_pending", "printer_checked")]
STATE_FILE = os.path.join(os.environ.get("STATE_DIRECTORY") or ".", "ha_health_state.json")
DEVICEINFO_INTERVAL = int(os.environ.get("DEVICEINFO_INTERVAL", "120"))
BRIDGE_PORT = int(os.environ.get("BRIDGE_PORT", "9100"))
QUEUE = os.environ.get("CUPS_QUEUE", "Munbyn_RW403B")
IFACE = os.environ.get("AIRPRINT_IFACE", "")  # "" = any interface
HOSTNAME = socket.gethostname()
BRIDGE_UNIT = "munbyn-ble-bridge"

NODE = "munbyn_rw403b_bridge"
BASE = "munbyn/rw403b"
AVAIL = BASE + "/availability"
STATE = BASE + "/state"
LOGS = BASE + "/logs"
CMD_CHECK = BASE + "/cmd/check_printer"
DISCOVERY = "homeassistant"

PRINTSTATUS_BITS = ["busy", "out of paper", "cache full", "cover open", "paper jam",
                    "head overheated", "low battery", "motor overheated", "calibrating"]


# --------------------------------------------------------------------------- checks


def run(cmd: List[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def check_adapter() -> Dict[str, Any]:
    try:
        out = run(["bluetoothctl", "show"]).stdout
    except Exception as exc:
        return {"adapter_ok": False, "adapter_detail": str(exc)}
    powered = "Powered: yes" in out
    return {"adapter_ok": powered, "adapter_detail": "powered" if powered else "not powered / not found"}


def unit_active(unit: str) -> str:
    try:
        return run(["systemctl", "is-active", unit]).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def bridge_request(line: bytes, timeout: float) -> Optional[Dict[str, Any]]:
    try:
        with socket.create_connection(("127.0.0.1", BRIDGE_PORT), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(line)
            s.shutdown(socket.SHUT_WR)
            return json.loads(s.makefile().readline())
    except Exception as exc:
        log.debug("bridge request failed: %s", exc)
        return None


def local_iso(naive: Optional[str]) -> Optional[str]:
    """The bridge writes naive local times; HA timestamps need a zone."""
    if not naive:
        return None
    try:
        return dt.datetime.fromisoformat(naive).astimezone().isoformat()
    except ValueError:
        return None


def is_later(a: Optional[str], b: Optional[str]) -> bool:
    """Whether ISO timestamp a is later than b, compared as times, not text (offsets can differ).
    A missing or unreadable b counts as older."""
    try:
        ta = dt.datetime.fromisoformat(a or "")
    except ValueError:
        return False
    try:
        return ta > dt.datetime.fromisoformat(b or "")
    except (ValueError, TypeError):  # TypeError: one has a zone and the other doesn't
        return True


def check_bridge() -> Dict[str, Any]:
    st = bridge_request(b"MUNBYN-STATUS\n", 5.0)
    res: Dict[str, Any] = {"bridge_service": unit_active(BRIDGE_UNIT), "bridge_ok": st is not None}
    if st is None:
        return res
    last = st.get("last_job") or {}
    res.update({
        "bridge_busy": bool(st.get("busy")),
        "bridge_queued": st.get("queued", 0),
        "jobs_done": st.get("jobs_done", 0),
        "jobs_failed": st.get("jobs_failed", 0),
        "bridge_started": local_iso(st.get("started")),
        "waiting_for_printer": bool(st.get("waiting_for_printer")),
        "waiting_since": local_iso(st.get("waiting_since")),
        "waiting_job": st.get("waiting_job"),
        "last_job_ok": last.get("ok") if last else None,
        "last_job_time": local_iso(last.get("finished")) if last else None,
        "last_job_seconds": last.get("seconds") if last else None,
        "last_job_error": (last.get("error") or "")[:250] if last and not last.get("ok") else "",
        "last_job": last,
    })
    return res


def check_cups() -> Dict[str, Any]:
    res: Dict[str, Any] = {"cups_service": unit_active("cups")}
    try:
        p = run(["lpstat", "-p", QUEUE]).stdout
        a = run(["lpstat", "-a", QUEUE]).stdout
        o = run(["lpstat", "-o", QUEUE]).stdout
    except Exception as exc:
        res.update({"cups_ok": False, "queue_state": "error", "queue_detail": str(exc)})
        return res
    if " is idle" in p:
        state = "idle"
    elif "now printing" in p:
        state = "printing"
    elif "disabled" in p:
        state = "stopped"
    else:
        state = "unknown"
    accepting = "accepting requests" in a and "not accepting" not in a
    res.update({
        "queue_state": state,
        "queue_accepting": accepting,
        "queue_pending": len([ln for ln in o.splitlines() if ln.strip()]),
        "queue_detail": p.strip()[:250],
        "cups_ok": res["cups_service"] == "active" and state in ("idle", "printing") and accepting,
    })
    return res


def check_airprint() -> Dict[str, Any]:
    res: Dict[str, Any] = {"avahi_service": unit_active("avahi-daemon")}
    try:
        out = run(["avahi-browse", "-tp", "_universal._sub._ipp._tcp"], timeout=15).stdout
    except Exception:
        out = ""
    mine = [ln for ln in out.splitlines()
            if ln.startswith("+;" + (IFACE + ";" if IFACE else "")) and "Munbyn" in ln and HOSTNAME in ln]
    res["airprint_ok"] = res["avahi_service"] == "active" and bool(mine)
    return res


def check_printer() -> Dict[str, Any]:
    """DEVICEINFO through the bridge (queued, connects over BLE ~3 s)."""
    now = dt.datetime.now().astimezone().isoformat()
    st = bridge_request(b"MUNBYN-STATUS DEVICEINFO\n", 60.0)
    if st is None:
        return {"printer_ok": False, "printer_checked": now, "printer_error": "bridge not answering",
                "printer_status": "unknown (bridge not answering)", "printer_problem": False}
    info = st.get("deviceinfo")
    if not info:
        err = str(st.get("deviceinfo_error") or "no reply")
        return {"printer_ok": False, "printer_checked": now, "printer_error": err[:250],
                "printer_status": "disconnected" if "NotFound" in err else "unreachable",
                "printer_problem": False}
    try:
        bits = int(info.get("printstatus") or 0)
    except ValueError:
        bits = -1
    flags = [name for i, name in enumerate(PRINTSTATUS_BITS) if bits > 0 and bits >> i & 1]
    return {
        "printer_ok": True,
        "printer_checked": now,
        "printer_error": "",
        "printer_status": ", ".join(flags) if flags else ("ready" if bits == 0 else "unknown"),
        "printer_problem": bits != 0,
        "density": info.get("concentration"),
        "speed": info.get("speed"),
        "firmware": info.get("firmwarever"),
        "ble_firmware": info.get("blever"),
    }


POLL_START = re.compile(r"DEVICEINFO request #(\d+) ")
# A poll cut short by a bridge restart never logs its result; these lines end it anyway.
POLL_CUT_SHORT = re.compile(r"DEVICEINFO request #|Job #\d+ from |listening on |Stopping")


def drop_status_polls(raw: List[str]) -> List[str]:
    """Remove the reporter's own DEVICEINFO polls (request line through its result line).

    The bridge runs one thing at a time, so a print job can't interleave with a poll.
    """
    out, polling = [], None
    for ln in raw:
        if polling is not None:
            if polling + ":" in ln or polling + " failed" in ln:
                polling = None
                continue
            if not POLL_CUT_SHORT.search(ln):
                continue
            polling = None
        m = POLL_START.search(ln)
        if m:
            polling = "DEVICEINFO #{}".format(m.group(1))
        else:
            out.append(ln)
    return out


def recent_logs(n: int = 25) -> Dict[str, Any]:
    try:
        out = run(["journalctl", "-u", BRIDGE_UNIT, "-n", "1000", "--no-pager", "-o", "short-iso"]).stdout
        out = "\n".join(drop_status_polls(out.splitlines())[-n:])
    except Exception as exc:
        out = "journalctl failed: {}".format(exc)
    lines = []
    for ln in out.splitlines():
        # "2026-12-10T16:12:32+00:00 myhost python3[123]: INFO munbyn.ble: ..." -> "16:12:32 INFO ..."
        parts = ln.split(" ", 3)
        if len(parts) == 4 and "T" in parts[0]:
            lines.append(parts[0][11:19] + " " + parts[3].replace("munbyn.", ""))
        else:
            lines.append(ln)
    errors = [ln for ln in lines if " ERROR " in ln or " WARNING " in ln]
    return {"lines": lines, "last_problem": errors[-1] if errors else "", "text": "\n".join(lines)}


# --------------------------------------------------------------------------- HA discovery


def device(fw: Optional[str]) -> Dict[str, Any]:
    d = {"identifiers": [NODE], "name": "Munbyn RW403B Bridge", "manufacturer": "Munbyn",
         "model": "RW403B via BLE bridge ({})".format(HOSTNAME),
         "configuration_url": "http://{}.local:631/printers/{}".format(HOSTNAME, QUEUE)}
    if fw:
        d["sw_version"] = fw
    return d


def entities() -> List[Dict[str, Any]]:
    """(component, object_id, config) for every entity."""
    B, S = "binary_sensor", "sensor"
    on_if = lambda key: "{{ 'ON' if value_json.%s else 'OFF' }}" % key  # noqa: E731
    off_if = lambda key: "{{ 'OFF' if value_json.%s else 'ON' }}" % key  # noqa: E731
    ents = [
        # overall
        (B, "healthy", {"name": "Print path problem", "device_class": "problem", "value_template": off_if("healthy"),
                        "json_attributes_topic": STATE, "json_attributes_template":
                        "{{ {'failing': value_json.failing} | tojson }}", "icon": "mdi:printer-alert"}),
        # chain, in order
        (B, "adapter", {"name": "Bluetooth adapter", "device_class": "connectivity", "value_template": on_if("adapter_ok"),
                        "entity_category": "diagnostic"}),
        (B, "bridge", {"name": "Bridge service", "device_class": "running", "value_template": on_if("bridge_ok"),
                       "entity_category": "diagnostic"}),
        (B, "cups", {"name": "CUPS queue", "device_class": "problem", "value_template": off_if("cups_ok"),
                     "entity_category": "diagnostic"}),
        (B, "airprint", {"name": "AirPrint advertised", "device_class": "connectivity",
                         "value_template": on_if("airprint_ok"), "entity_category": "diagnostic"}),
        (B, "printer_reachable", {"name": "Printer reachable", "device_class": "connectivity",
                                  "value_template": on_if("printer_ok"), "entity_category": "diagnostic"}),
        (B, "printer_problem", {"name": "Printer problem", "device_class": "problem",
                                "value_template": on_if("printer_problem")}),
        (B, "waiting_for_printer", {"name": "Label waiting for printer", "icon": "mdi:printer-clock",
                                    "value_template": on_if("waiting_for_printer"),
                                    "json_attributes_topic": STATE, "json_attributes_template":
                                    "{{ {'since': value_json.waiting_since, 'job': value_json.waiting_job} | tojson }}"}),
        (B, "last_job_failed", {"name": "Last job failed", "device_class": "problem",
                                "value_template": "{{ 'ON' if value_json.last_job_ok == false else 'OFF' }}"}),
        # values
        (S, "printer_status", {"name": "Printer status", "value_template": "{{ value_json.printer_status | default('unknown') }}",
                               "icon": "mdi:printer"}),
        (S, "printer_last_seen", {"name": "Printer last seen", "device_class": "timestamp",
                                  "value_template": "{{ value_json.printer_last_seen | default(none) }}",
                                  "icon": "mdi:printer-eye"}),
        (S, "last_job", {"name": "Last job", "device_class": "timestamp",
                         "value_template": "{{ value_json.last_job_time | default(none) }}",
                         "json_attributes_topic": STATE,
                         "json_attributes_template": "{{ (value_json.last_job or {}) | tojson }}"}),
        (S, "last_error", {"name": "Last job error", "value_template":
                           "{{ value_json.last_job_error if value_json.last_job_error else 'none' }}",
                           "icon": "mdi:alert-circle-outline"}),
        (S, "logs", {"name": "Bridge log", "state_topic": LOGS,
                     "value_template": "{{ value_json.last_problem[:250] if value_json.last_problem else 'no warnings' }}",
                     "json_attributes_topic": LOGS,
                     "json_attributes_template": "{{ {'lines': value_json.lines, 'text': value_json.text} | tojson }}",
                     "icon": "mdi:text-box-outline"}),
        ("button", "check_printer", {"name": "Check printer now", "command_topic": CMD_CHECK, "payload_press": "PRESS",
                                     "icon": "mdi:printer-search"}),
    ]
    return ents


# --------------------------------------------------------------------------- main loop


class Reporter:
    def __init__(self) -> None:
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=NODE + "_" + socket.gethostname())
        if USER:
            self.client.username_pw_set(USER, PASS)
        self.client.will_set(AVAIL, "offline", qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.check_now = threading.Event()
        self.stop = threading.Event()
        self.printer: Dict[str, Any] = {}
        self.last_deviceinfo = 0.0
        self.fw: Optional[str] = None
        self.announced_fw: Optional[str] = "unset"
        self.last_job_seen: Optional[str] = None
        self.saved = self.load_state()
        self.fw = self.saved.get("firmware")

    @staticmethod
    def load_state() -> Dict[str, Any]:
        try:
            with open(STATE_FILE) as f:
                return dict(json.load(f))
        except (OSError, ValueError):
            return {}

    def save_state(self, **kv: Any) -> None:
        if all(self.saved.get(k) == v for k, v in kv.items()):
            return
        self.saved.update(kv)
        try:
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.saved, f)
            os.replace(tmp, STATE_FILE)
        except OSError as exc:
            log.warning("Could not save %s: %s", STATE_FILE, exc)

    def on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("MQTT connect refused: %s", reason_code)
            return
        log.info("Connected to MQTT %s:%d.", HOST, PORT)
        client.subscribe(CMD_CHECK)
        client.subscribe(DISCOVERY + "/status")  # HA restarted -> re-announce
        self.announce()
        client.publish(AVAIL, "online", qos=1, retain=True)
        self.check_now.set()

    def on_message(self, client, userdata, msg) -> None:
        if msg.topic == CMD_CHECK:
            log.info("Printer check requested from HA.")
            self.last_deviceinfo = 0.0
            self.check_now.set()
        elif msg.topic == DISCOVERY + "/status" and msg.payload == b"online":
            self.announce()
            self.check_now.set()

    def announce(self) -> None:
        # Retired entities: an empty retained config removes them from HA.
        for comp, oid in RETIRED:
            self.client.publish("{}/{}/{}/{}/config".format(DISCOVERY, comp, NODE, oid), b"", qos=1, retain=True)
        for comp, oid, cfg in entities():
            cfg = dict(cfg)
            cfg.setdefault("state_topic", STATE)
            cfg.update({"unique_id": NODE + "_" + oid, "default_entity_id": "{}.munbyn_{}".format(comp, oid),
                        "availability_topic": AVAIL, "device": device(self.fw)})
            if comp == "button":
                cfg.pop("state_topic", None)
            self.client.publish("{}/{}/{}/{}/config".format(DISCOVERY, comp, NODE, oid), json.dumps(cfg),
                                qos=1, retain=True)
        self.announced_fw = self.fw
        log.info("Announced %d entities to Home Assistant.", len(entities()))

    def cycle(self) -> None:
        state: Dict[str, Any] = {}
        for fn in (check_adapter, check_bridge, check_cups, check_airprint):
            try:
                state.update(fn())
            except Exception as exc:  # one broken check must not stop the others
                log.exception("%s failed", fn.__name__)
                state[fn.__name__ + "_error"] = str(exc)
        # The bridge forgets its last job when it restarts; remember it here.
        job_keys = ("last_job", "last_job_ok", "last_job_time", "last_job_seconds", "last_job_error")
        if state.get("last_job"):
            self.save_state(**{k: state.get(k) for k in job_keys})
        elif self.saved.get("last_job"):
            state.update({k: self.saved.get(k) for k in job_keys})
        job_time = state.get("last_job_time")
        if job_time and job_time != self.last_job_seen:
            if self.last_job_seen is not None:
                self.last_deviceinfo = 0.0  # a job just ran: refresh the printer's status now
            self.last_job_seen = job_time
            if state.get("last_job_ok") and is_later(job_time, self.saved.get("printer_last_seen")):
                self.save_state(printer_last_seen=job_time)
        due = time.monotonic() - self.last_deviceinfo >= DEVICEINFO_INTERVAL or not self.printer
        if due and state.get("bridge_ok") and not state.get("bridge_busy") and state.get("queue_state") != "printing":
            result = check_printer()
            if result.get("printer_error") == "bridge not answering" and \
                    (bridge_request(b"MUNBYN-STATUS\n", 5.0) or {}).get("busy"):
                # A print job reached the bridge just before our check and is printing or held:
                # the check timed out in the queue behind it. Keep the last printer state; retry later.
                log.info("Printer check skipped: a print job got to the bridge first.")
            else:
                prev, self.printer = self.printer, result
                if not self.printer.get("printer_ok"):  # keep last-known settings while it's off
                    for k in ("density", "speed", "firmware", "ble_firmware"):
                        if prev.get(k) is not None:
                            self.printer[k] = prev[k]
                self.last_deviceinfo = time.monotonic()
                log.info("Printer check: %s", self.printer.get("printer_status") or self.printer.get("printer_error"))
                if self.printer.get("firmware"):
                    self.fw = self.printer["firmware"]
                if self.printer.get("printer_ok"):
                    self.save_state(printer_last_seen=self.printer["printer_checked"], firmware=self.fw)
        state.update(self.printer)
        state["printer_last_seen"] = self.saved.get("printer_last_seen")
        failing = [name for name, ok in (
            ("bluetooth adapter", state.get("adapter_ok")),
            ("bridge", state.get("bridge_ok")),
            ("CUPS queue", state.get("cups_ok")),
            ("AirPrint advert", state.get("airprint_ok")),
            ("printer: " + str(state.get("printer_status")), not state.get("printer_problem")),
        ) if not ok]
        state["failing"] = failing
        state["healthy"] = not failing
        state["checked"] = dt.datetime.now().astimezone().isoformat()
        if self.fw != self.announced_fw:
            self.announce()  # put the firmware on the device card
        self.client.publish(STATE, json.dumps(state, default=str), qos=1, retain=True)
        self.client.publish(LOGS, json.dumps(recent_logs()), qos=1, retain=True)

    def run(self) -> None:
        self.client.reconnect_delay_set(min_delay=5, max_delay=120)
        self.client.connect_async(HOST, PORT, keepalive=60)
        self.client.loop_start()
        while not self.stop.is_set():
            self.check_now.wait(CHECK_INTERVAL)
            self.check_now.clear()
            if self.stop.is_set():
                break
            if self.client.is_connected():
                try:
                    self.cycle()
                except Exception:
                    log.exception("check cycle failed")
        self.client.publish(AVAIL, "offline", qos=1, retain=True).wait_for_publish(3)
        self.client.loop_stop()
        self.client.disconnect()


def main() -> None:
    if not HOST:
        raise SystemExit("MQTT_HOST is not set (see linux/mqtt.env.example)")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    r = Reporter()

    def _stop(*_: Any) -> None:
        r.stop.set()
        r.check_now.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    r.run()


if __name__ == "__main__":
    main()
