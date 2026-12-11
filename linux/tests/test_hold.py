"""LinuxBridge holds a print job until the printer shows up on Bluetooth.

Never touches Bluetooth: the advert scanner and the printer transport are fakes.
"""
import asyncio
import types

import linux_bridge as lb

# The smallest job the bridge accepts: one blank 16x8-dot bitmap.
JOB = b"SIZE 2 mm,1 mm\r\nGAP 0 mm,0 mm\r\nCLS\r\nBITMAP 0,0,2,8,1," + b"\x00" * 16 + b"\r\nPRINT 1,1\r\n"


class FakeTransport:
    def __init__(self):
        self.calls = 0

    async def print_pages(self, pages, copies, label_height_mm=None):
        self.calls += 1
        return types.SimpleNamespace(printed=1, expected=1, resends=0)

    async def device_info(self):
        return {}


async def _quiet(*_):
    pass


def make_bridge(waiter, hold=600):
    t = FakeTransport()
    b = lb.LinuxBridge(t, port=0, notifier=_quiet, waiter=waiter,
                       config_loader=lambda: {"ble_address": "AA:BB:CC:DD:EE:FF", "ble_hold_seconds": hold})
    return b, t


def scripted(*results):
    """A fake scanner returning each result in turn; records the timeouts it was given."""
    calls = []

    async def waiter(addr, timeout):
        calls.append(round(timeout))
        await asyncio.sleep(0.02)
        return results[len(calls) - 1]
    return waiter, calls


def test_printer_already_on_prints_without_waiting():
    waiter, calls = scripted(True)
    b, t = make_bridge(waiter)
    r = asyncio.run(b.run_print(JOB, 1))
    assert r["ok"] and t.calls == 1
    assert calls == [5]  # one quick look, no hold
    assert not b.status()["waiting_for_printer"]


def test_job_waits_then_prints_when_printer_appears():
    waiter, calls = scripted(False, True)
    b, t = make_bridge(waiter)

    async def go():
        task = asyncio.ensure_future(b.run_print(JOB, 2))
        await asyncio.sleep(0.03)
        st = b.status()
        assert st["waiting_for_printer"] and st["waiting_job"] == 2 and st["waiting_since"]
        return await task
    r = asyncio.run(go())
    assert r["ok"] and t.calls == 1
    assert calls[0] == 5 and calls[1] > 500  # then the rest of the 10 min hold
    assert not b.status()["waiting_for_printer"]


def test_printer_never_appears_fails_without_touching_it():
    waiter, _ = scripted(False, False)
    b, t = make_bridge(waiter)
    r = asyncio.run(b.run_print(JOB, 3))
    assert not r["ok"] and t.calls == 0
    assert "didn't appear on Bluetooth within 10 min" in r["error"]
    assert b.jobs_failed == 1 and b.last_job["ok"] is False
    assert not b.status()["waiting_for_printer"]


def test_bad_job_is_rejected_without_waiting():
    waiter, calls = scripted()
    b, t = make_bridge(waiter)
    r = asyncio.run(b.run_print(b"hello", 4))
    assert not r["ok"] and calls == [] and t.calls == 0


def test_hold_can_be_disabled_with_zero_or_negative():
    for hold in (0, -1):
        waiter, calls = scripted()
        b, t = make_bridge(waiter, hold=hold)
        r = asyncio.run(b.run_print(JOB, 5))
        assert r["ok"] and calls == [] and t.calls == 1, hold


def test_scan_errors_fall_through_to_printing():
    """Adapter off / BlueZ restarting: don't lose the job; let upstream try (and record any failure)."""
    async def broken(addr, timeout):
        raise RuntimeError("org.bluez.Error.NotReady")
    b, t = make_bridge(broken)
    r = asyncio.run(b.run_print(JOB, 7))
    assert r["ok"] and t.calls == 1 and b.last_job["ok"]

    async def breaks_later(addr, timeout, _n=[0]):
        _n[0] += 1
        if _n[0] == 1:
            return False
        raise RuntimeError("adapter went away")
    b, t = make_bridge(breaks_later)
    r = asyncio.run(b.run_print(JOB, 8))
    assert r["ok"] and t.calls == 1 and not b.status()["waiting_for_printer"]


def test_cancel_during_hold_clears_waiting():
    async def first_absent_then_forever(addr, timeout, _n=[0]):
        _n[0] += 1
        if _n[0] == 1:
            return False
        await asyncio.sleep(3600)
    b, _ = make_bridge(first_absent_then_forever)

    async def go():
        task = asyncio.ensure_future(b.run_print(JOB, 6))
        await asyncio.sleep(0.03)
        assert b.status()["waiting_for_printer"]
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(go())
    assert not b.status()["waiting_for_printer"]


def _held_job_over_tcp(waiter, after_send):
    """Send JOB to a real bridge socket the way CUPS's socket backend does (send, half-close,
    wait for the reply), then run after_send(sock, bridge, transport) while it's held."""
    import socket

    async def go():
        t = FakeTransport()
        b = lb.LinuxBridge(t, port=0, notifier=_quiet, waiter=waiter, probe_every=0.05,
                           config_loader=lambda: {"ble_address": "AA:BB:CC:DD:EE:FF"})
        port = await b.start()
        sock = socket.create_connection(("127.0.0.1", port))
        sock.sendall(JOB)
        sock.shutdown(socket.SHUT_WR)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if b.status()["waiting_for_printer"]:
                break
        assert b.status()["waiting_for_printer"]
        try:
            return await after_send(sock, b, t)
        finally:
            await b.close()
    return asyncio.run(go())


def test_job_cancelled_in_cups_during_hold_is_dropped():
    async def absent_then_forever(addr, timeout, _n=[0]):
        _n[0] += 1
        if _n[0] == 1:
            return False
        await asyncio.sleep(3600)

    async def cancel(sock, b, t):
        sock.close()  # CUPS kills the backend: the connection goes away
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not b.status()["waiting_for_printer"]:
                break
        assert not b.status()["waiting_for_printer"]
        assert t.calls == 0 and b.jobs_failed == 0 and b.last_job is None  # dropped, not a failure
    _held_job_over_tcp(absent_then_forever, cancel)


def test_held_job_reply_still_parses_after_probes():
    """The keep-alive probes are spaces, so the client still reads one JSON line."""
    import json

    async def absent_then_after_a_while(addr, timeout, _n=[0]):
        _n[0] += 1
        if _n[0] == 1:
            return False
        await asyncio.sleep(0.3)  # several probes go out meanwhile
        return True

    async def read_reply(sock, b, t):
        loop = asyncio.get_running_loop()
        data = await loop.run_in_executor(None, lambda: sock.makefile("rb").readline())
        sock.close()
        reply = json.loads(data)
        assert reply["ok"] and t.calls == 1 and data.startswith(b" ")
    _held_job_over_tcp(absent_then_after_a_while, read_reply)
