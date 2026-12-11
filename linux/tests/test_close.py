"""LinuxBridge.close() must not hang while a client is connected (Python >= 3.12.1,
where Server.wait_closed() waits for every open connection). Never touches Bluetooth."""
import asyncio

import linux_bridge as lb


class IdleTransport:
    async def print_pages(self, *a, **k):
        raise AssertionError("not reached")

    async def device_info(self):
        return {}


async def _quiet(*_):
    pass


def test_close_with_an_idle_client_connected_returns_promptly():
    async def go():
        b = lb.LinuxBridge(IdleTransport(), port=0, notifier=_quiet, read_idle_timeout=3600,
                           config_loader=lambda: {})
        port = await b.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)  # connected, sends nothing
        await asyncio.sleep(0.05)
        await asyncio.wait_for(b.close(), 10)  # upstream's close() hangs here on 3.12
        writer.close()
    asyncio.run(go())
