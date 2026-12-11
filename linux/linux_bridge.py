"""Linux entry point for the munbyn-print BLE bridge (TSPL on 127.0.0.1:9100 -> RW403B over BLE).

Reuses upstream's platform-neutral ``munbyn.ble_bridge.Bridge`` unchanged and
replaces only its macOS parts: no osascript notifications (failures go to the
journal), no CoreBluetooth permission prompt, logs on stderr for journald, and
a longer connect timeout (BlueZ connects take ~2-3 s here; upstream uses 4 s).

Needs BlueZ in LE-only mode (``ControllerMode = le`` in /etc/bluetooth/main.conf):
the RW403B is dual-mode and BlueZ 5.72 otherwise tries BR/EDR and fails.

The printer is usually switched off, so a print job first waits (up to
``ble_hold_seconds``, default 10 min) for the printer to show up on Bluetooth,
and only then hands over to upstream's print path. The wait is visible in
``MUNBYN-STATUS`` as ``waiting_for_printer``.

Config: ``~/.config/munbyn-print/config.json`` or ``$MUNBYN_CONFIG`` (JSON; ``ble_address`` = printer MAC, ``ble_bridge_port``,
optional ``ble_hold_seconds``).
"""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import logging
import signal
import sys
import time
from typing import Any, Dict, List, Optional

from munbyn import ble_bridge, ble_transport, tspl_parse
from munbyn import config as config_mod
from munbyn.ble_bridge_client import HOST, bridge_port

log = logging.getLogger("munbyn.ble_bridge")

CONNECT_TIMEOUT_S = 10.0
SCAN_TIMEOUT_S = 15.0
HOLD_S = 600.0  # how long a print job waits for the printer to be switched on
PROBE_S = 5.0  # while holding, how often to check that the sender (CUPS) is still connected

# The connection a request arrived on, so a held job can tell when CUPS cancels it.
_CONNECTION: "contextvars.ContextVar[Optional[asyncio.StreamWriter]]" = contextvars.ContextVar(
    "munbyn_connection", default=None)


async def wait_for_advert(address: str, timeout: float) -> bool:
    """True as soon as the printer advertises (it's on and in range). Scan only, no connect."""
    from bleak import BleakScanner  # lazy: tests never import bleak
    return await BleakScanner.find_device_by_address(address, timeout=timeout) is not None


async def client_gone(writer: asyncio.StreamWriter, every: float) -> None:
    """Return once the sender has hung up (e.g. the job was cancelled in CUPS).

    The sender has already half-closed (that's how a job ends), so only a write
    can tell whether it's still there. The probe is a space: the reply is one
    JSON line, and leading whitespace doesn't change it.
    """
    while not writer.is_closing():
        try:
            writer.write(b" ")
            await asyncio.wait_for(writer.drain(), every)
        except (ConnectionError, OSError):
            return
        except asyncio.TimeoutError:
            pass  # not reading right now; that's not a hang-up
        await asyncio.sleep(every)


def options_from_config(cfg: Optional[Dict[str, Any]] = None) -> ble_transport.BleOptions:
    cfg = cfg if cfg is not None else config_mod.load()
    return ble_transport.BleOptions(
        address=cfg.get("ble_address") or None,
        connect_timeout=float(cfg.get("ble_connect_timeout") or CONNECT_TIMEOUT_S),
        scan_timeout=float(cfg.get("ble_scan_timeout") or SCAN_TIMEOUT_S),
    )


class LinuxBridge(ble_bridge.Bridge):
    """Upstream's Bridge with a close() that works on Python >= 3.12.1, where
    ``Server.wait_closed()`` also waits for every open client connection --
    so upstream's close() (wait_closed first, then cancel the job) hangs while a
    CUPS job is connected and never sends CANCELPRINTING. Here the job is
    cancelled first, then the connections, then we wait for the server.

    It also holds each print job until the printer is switched on (see the
    module docstring)."""

    def __init__(self, *args: Any, waiter: Any = wait_for_advert, probe_every: float = PROBE_S,
                 **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._waiter = waiter
        self._probe_every = probe_every
        self._senders: Dict[int, asyncio.StreamWriter] = {}
        self.waiting_since: Optional[str] = None
        self.waiting_job: Optional[int] = None

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _CONNECTION.set(writer)  # this task's context; submit() below runs in it
        await super()._on_connection(reader, writer)

    async def submit(self, kind: str, data: bytes, peer: str = "local") -> Dict[str, Any]:
        job_id = self._next_id  # the id super().submit() is about to assign (no await before it)
        writer = _CONNECTION.get()
        if kind == "print" and writer is not None:
            self._senders[job_id] = writer
        try:
            return await super().submit(kind, data, peer)
        finally:
            self._senders.pop(job_id, None)

    def status(self) -> Dict[str, Any]:
        st = super().status()
        st["waiting_for_printer"] = self.waiting_since is not None
        st["waiting_since"] = self.waiting_since
        st["waiting_job"] = self.waiting_job
        return st

    async def run_print(self, data: bytes, job_id: int = 0) -> Dict[str, Any]:
        cfg = self._safe_config()
        address = cfg.get("ble_address")
        raw = cfg.get("ble_hold_seconds")
        hold = HOLD_S if raw is None else float(raw)  # 0 or negative: don't hold
        try:
            tspl_parse.parse_job(data)
            parses = True
        except tspl_parse.TsplParseError:
            parses = False  # let upstream reject it straight away
        if address and parses and hold > 0:
            started = time.monotonic()
            found = await self._scan(job_id, address, 5.0)
            if not found:
                log.info("Job #%d: printer is off or out of range; holding the job up to %.0f min for it to be "
                         "switched on.", job_id, hold / 60)
                self.waiting_since, self.waiting_job = ble_bridge._now(), job_id
                sender = self._senders.get(job_id)
                scan = asyncio.ensure_future(
                    self._scan(job_id, address, max(hold - (time.monotonic() - started), 1.0)))
                gone = asyncio.ensure_future(client_gone(sender, self._probe_every)) if sender else None
                try:
                    await asyncio.wait([t for t in (scan, gone) if t], return_when=asyncio.FIRST_COMPLETED)
                finally:
                    self.waiting_since = self.waiting_job = None
                    for t in (scan, gone):
                        if t is not None and not t.done():
                            t.cancel()
                if not scan.done() or scan.cancelled():
                    # Cancelled by the sender: not a failure, so it isn't recorded as one.
                    log.info("Job #%d: the sender hung up while the job was held (cancelled?); dropped, nothing "
                             "printed.", job_id)
                    return {"ok": False, "job": job_id, "error": "cancelled while waiting for the printer"}
                if not scan.result():
                    return await self._fail(job_id, "the printer didn't appear on Bluetooth within {:.0f} min (is "
                                            "it switched on, in range, and not connected to the Munbyn app?); "
                                            "nothing printed".format(hold / 60),
                                            waited=round(time.monotonic() - started))
                log.info("Job #%d: printer appeared after %.0f s; printing.", job_id, time.monotonic() - started)
        return await super().run_print(data, job_id)

    async def _scan(self, job_id: int, address: str, timeout: float) -> bool:
        """The waiter, but a scanning error (adapter off, BlueZ restarting) means "just try":
        upstream's print path then records a proper Bluetooth failure."""
        try:
            return bool(await self._waiter(address, timeout))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Job #%d: couldn't scan for the printer (%s: %s); trying to print anyway.",
                        job_id, type(exc).__name__, exc)
            return True

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._worker_task is not None:
            self._worker_task.cancel()  # the transport sends CANCELPRINTING
            try:
                await asyncio.wait_for(self._worker_task, 15.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        if self._queue is not None:
            while not self._queue.empty():
                req = self._queue.get_nowait()
                if not req.future.done():
                    req.future.set_result({"ok": False, "job": req.job_id, "error": "the bridge is shutting down"})
        # Let handlers send their {"ok": false} replies before cancelling them.
        if self._handlers:
            await asyncio.wait(list(self._handlers), timeout=2.0)
        for task in list(self._handlers):
            task.cancel()
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 5.0)
            except asyncio.TimeoutError:
                log.warning("Some client connections did not close in time.")
        log.info("MunbynBLE bridge stopped.")


async def notify_journal(title: str, message: str) -> None:
    log.warning("[%s] %s", title, message)


async def amain(args: argparse.Namespace) -> int:
    port = args.port if args.port is not None else bridge_port(config_mod.load())
    bridge = LinuxBridge(
        ble_bridge.BleakBridgeTransport(options_from_config),
        port=port,
        notifier=notify_journal,
        authorization=lambda: "n/a (linux)",
    )
    try:
        await bridge.start()
    except OSError as exc:
        log.error("Cannot listen on %s:%d: %s (is something else on the port? `ss -ltnp`)", HOST, port, exc)
        return 75  # EX_TEMPFAIL; systemd restarts us
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log.info("Stopping (signal).")
    await bridge.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Munbyn RW403B BLE print bridge (Linux).")
    p.add_argument("--port", type=int, help="TCP port on 127.0.0.1 (default: config ble_bridge_port, 9100).")
    p.add_argument("--debug", action="store_true", help="Log every Bluetooth frame in hex.")
    args = p.parse_args(argv)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("munbyn")
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if args.debug else logging.INFO)
    ble_bridge._log_path = "journalctl -u munbyn-ble-bridge"  # shown in MUNBYN-STATUS
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
