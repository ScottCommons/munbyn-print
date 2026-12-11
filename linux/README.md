# Linux: AirPrint → Bluetooth bridge for the Munbyn RW403B

This folder runs [munbyn-print](../README.md)'s Bluetooth bridge on a Linux server.
iPhones and Macs then print to the RW403B over **AirPrint**: the server receives
each job through CUPS and sends it to the printer over Bluetooth LE. An optional
reporter shows the bridge's health in **Home Assistant** over MQTT.

```
iPhone ──AirPrint──▶ CUPS (rastertotspl) ──TSPL──▶ linux_bridge.py :9100 ──BLE──▶ RW403B
                                                        ▲
                         ha_health.py ── MQTT ──▶ Home Assistant
```

Everything outside `linux/` is upstream's code, unchanged. `linux/` only adds
files: it imports upstream's `munbyn` package and builds upstream's CUPS filter.

Tested on Ubuntu 24.04 (BlueZ 5.72, CUPS 2.4.7, Python 3.12) with a TP-Link UB5A
(Realtek RTL8761BU) adapter and an RW403B (firmware 1.1.47, BLE 1.2.3).

## Why

The goal: print labels **without Munbyn's app**, from any iPhone, iPad or Mac,
using the normal Print option through **AirPrint**.

Out of the box, the RW403B has no AirPrint. From an iPhone, the only way to print
to it is Munbyn's own app.

Upstream solves a different problem: printing from an Apple Silicon Mac, where
Munbyn's macOS driver doesn't work. Everything there runs on the Mac you're
sitting at:
- the command-line tool and the web page (which listens on `127.0.0.1` by default);
- the print-dialog service and the local CUPS queue;
- the Bluetooth bridge app.

Phones and other devices aren't part of that design.

This folder takes upstream's printer engine (rendering, the Bluetooth protocol,
the CUPS filter) and runs it as an always-on Linux service instead. CUPS shares
the printer on the network as AirPrint, so any Apple device on the network can
print to it with nothing installed. It's built for a printer that's usually
switched off: a job waits until it's turned on.

## What's in here

| File | Purpose |
|---|---|
| `linux_bridge.py` | The bridge: upstream's `Bridge` with Linux logging (journald), longer BlueZ timeouts, a shutdown fix for Python ≥ 3.12.1, and **hold-until-printer-on** (below). |
| `ha_health.py` | Optional Home Assistant reporter (MQTT discovery). |
| `build-cups.sh` | Builds upstream's `rastertotspl` filter and a Linux PPD into `linux/build/`. |
| `install-services.sh`, `systemd/` | systemd units for both services, rendered for this checkout and user. |
| `calibration_label.py` | A raw label with a millimetre ladder, to measure the usable feed length. |
| `dry_run.py` | Runs a TSPL job through the bridge with a fake printer and writes a preview PNG. No Bluetooth. |
| `tests/` | Tests for the Linux parts. None of them touch Bluetooth, MQTT or a printer. |

## Setup

The commands below run from the repository root.

### 1. Packages

```bash
sudo apt install bluez cups avahi-daemon python3-pip build-essential libcups2-dev libcupsimage2-dev
```

### 2. BlueZ: LE only

The RW403B is dual-mode (classic Bluetooth and LE). BlueZ then tries a classic
connection and fails with `br-connection-profile-unavailable`. Force LE:

```bash
sudo sed -i 's/^#\?ControllerMode = .*/ControllerMode = le/' /etc/bluetooth/main.conf
sudo systemctl restart bluetooth
```

This affects every Bluetooth device on the adapter. That's fine for a
dedicated print server.

### 3. Find the printer

The printer accepts **one Bluetooth connection at a time**: close the Munbyn
phone app first.

```bash
bluetoothctl --timeout 15 scan le | grep -i RW403B
```

### 4. Python dependencies and config

Ubuntu's Python has no `venv` by default, so the dependencies go into `linux/vendor/`:

```bash
python3 -m pip install --target linux/vendor -r linux/requirements.txt
mkdir -p ~/.config/munbyn-print
cp linux/config.example.json ~/.config/munbyn-print/config.json
```

In `config.json`, set:
- `ble_address`: the printer's address from step 3.
- `ble_feed_scale`: leave at `1.0` on Bluetooth (see Calibration).
- `ble_hold_seconds`: how long a job waits for the printer to be switched on. Default 600; `0` turns the wait off.

### 5. The bridge service

```bash
linux/install-services.sh
sudo systemctl enable --now munbyn-ble-bridge
journalctl -u munbyn-ble-bridge -f
```

The bridge listens on `127.0.0.1:9100` only.

### 6. CUPS queue and AirPrint

```bash
linux/build-cups.sh
sudo install -m 755 linux/build/rastertotspl /usr/lib/cups/filter/
sudo lpadmin -p Munbyn_RW403B -E -v socket://127.0.0.1:9100 \
  -P linux/build/munbyn-rw403b.ppd -D "Munbyn RW403B (Bluetooth)" -L "$(hostname)" \
  -o printer-is-shared=true
sudo cupsctl --share-printers
```

CUPS advertises shared queues through Avahi as AirPrint (`_ipp._tcp` with the
`_universal` subtype), so iPhones on the same network see
"Munbyn RW403B (Bluetooth) @ yourhost". On a Docker host, limit Avahi to the
LAN interface (`allow-interfaces=eth0` in `/etc/avahi/avahi-daemon.conf`), or
it also advertises on the Docker bridges.

Check the result:

```bash
avahi-browse -tr _universal._sub._ipp._tcp
```

### 7. Try it without a printer

```bash
cupsfilter -e -p linux/build/munbyn-rw403b.ppd -m printer/foo some.pdf > /tmp/job.tspl
PYTHONPATH=linux/vendor:. python3 linux/dry_run.py /tmp/job.tspl /tmp/preview.png
```

`cupsfilter` needs `-e` to use the PPD's filter chain.

## Printing while the printer is off

The bridge assumes the printer is often switched off. When a job arrives, it
takes a quick 5-second look for the printer's Bluetooth signal. If it can't see
the printer, it **holds the job** (default 10 min) and prints as soon as the
printer is switched on.

While a job is held:
- AirPrint already reports the job as sent on the phone; CUPS shows it as processing.
- The bridge's status reply (`printf 'MUNBYN-STATUS\n' | nc -q2 127.0.0.1 9100`) shows `"waiting_for_printer": true`.
- Cancelling the job in CUPS (`cancel -a Munbyn_RW403B`, or the CUPS web page) drops it within about 10 s, and it isn't counted as a failure.

If the printer doesn't appear in time, the job fails with a clear error in the
journal, and in Home Assistant. The bridge only sees the printer's Bluetooth
advert, so a printer that's on but connected to the Munbyn phone app counts as
not there. If scanning itself fails (adapter off, BlueZ restarting), the bridge
skips the wait and tries to print, so the real Bluetooth error is recorded.

The printer uses its own stored darkness and speed. The TSPL header's
DENSITY and SPEED are not sent over Bluetooth.

## Home Assistant (optional)

`ha_health.py` publishes one device, "Munbyn RW403B Bridge", through MQTT
discovery. It checks the server side every 60 s and the printer every 2 min.
A printer check is one short Bluetooth connection, and it's skipped while
a job is printing or held.

1. Create an MQTT login. With the Mosquitto add-on: **Settings → Add-ons → Mosquitto broker → Configuration → Logins**, then restart the add-on.
2. Configure it:
   ```bash
   cp linux/mqtt.env.example ~/.config/munbyn-print/mqtt.env
   chmod 600 ~/.config/munbyn-print/mqtt.env   # then fill in host, user and password
   sudo systemctl enable --now munbyn-ha-health
   ```

Entities:

- **Print path problem:** the overall server-side health, with a `failing` attribute. The printer being off is **not** a problem.
- **Bluetooth adapter, Bridge service, CUPS queue, AirPrint advertised:** the parts behind it.
- **Printer status:** `ready`, `disconnected`, or a fault such as `out of paper` or `cover open`.
- **Printer reachable, Printer problem, Printer last seen:** the printer's own state.
- **Label waiting for printer:** a job is being held.
- **Last job, Last job failed, Last job error:** the most recent print and how it ended.
- **Bridge log:** the last 25 journal lines, in the `text` attribute. The 2-minute status checks are filtered out.
- **Check printer now:** a button that checks the printer straight away.

Availability uses an MQTT last will, so if the server goes down every entity
becomes `unavailable`. "Printer last seen" and the last job are kept in
`/var/lib/munbyn-ha-health/`, so they survive restarts.

## Calibration

Two different settings are involved here; don't mix them up.

- **Feed correction (`ble_feed_scale` in `config.json`):** stretches every
  job to make up for a printer that feeds short. Upstream measured 1.9 % short
  over USB (`feed_scale 0.981`). Over Bluetooth on this unit the feed was
  exact, so leave it at `1.0`.
- **Page fit (`Y_DPI` in `build-cups.sh`):** the PPD's vertical resolution,
  which sets how many rows a page becomes. The printer can't print the full
  label length:
  - printing starts about 1.4 mm into the label;
  - the last full row is at about 151 mm.

  A 4×6 page at upstream's 203×207 dpi is 1242 rows (155 mm), so its bottom
  was cut off. `build-cups.sh` defaults to `Y_DPI=200`: a 6 in page is 1200
  rows (150 mm), which fits. (Upstream's Makefile calls this `FEED_SCALE`; the
  script converts it for you.)

To measure your own unit:

```bash
PYTHONPATH=linux/vendor:. python3 linux/calibration_label.py /tmp/cal.tspl /tmp/cal.png
nc -q5 127.0.0.1 9100 < /tmp/cal.tspl      # prints one label
```

Read the last ladder number whose line is fully on the label: that's T mm.
Choose a vertical resolution Y ≤ 4T/3 dpi (whole number, 185–225), rebuild
with `Y_DPI=Y linux/build-cups.sh`, and re-add the queue's PPD:

```bash
sudo lpadmin -p Munbyn_RW403B -P linux/build/munbyn-rw403b.ppd
```

## Tests

```bash
python3 -m pip install --target linux/vendor-dev -r linux/requirements-dev.txt
PYTHONPATH=linux/vendor-dev python3 -m pytest -c /dev/null -p no:cacheprovider --timeout=60 linux/tests
```

(`-c /dev/null` skips upstream's `pytest.ini`, which points at upstream's macOS test setup.)

## Troubleshooting

- **`br-connection-profile-unavailable`:** BlueZ isn't in LE-only mode (step 2).
- **`BlePrinterNotFound`:** the printer is off, out of range, or connected to the phone app.
- **Logs:** `journalctl -u munbyn-ble-bridge` and `journalctl -u munbyn-ha-health`.
- **`cupsfilter` stops at PostScript:** add `-e`.
