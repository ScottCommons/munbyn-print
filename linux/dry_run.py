"""Dry run, never touches Bluetooth: TSPL file (from cupsfilter) -> the bridge's
real parse/print path with a fake transport -> page sizes and BLE frame counts.

    cupsfilter -e -p linux/build/munbyn-rw403b.ppd -m printer/foo test.pdf > job.tspl
    PYTHONPATH=linux/vendor:. python3 linux/dry_run.py job.tspl [preview.png]
"""
import asyncio, sys
from munbyn import ble_bridge, ble_protocol as bp


class FakeTransport:
    def __init__(self):
        self.calls = []

    async def print_pages(self, pages, copies, *, label_height_mm=None):
        self.calls.append((pages, copies, label_height_mm))
        n = len(pages) * copies
        return type("R", (), {"printed": n, "expected": n, "resends": 0, "seconds": 0.0})()

    async def device_info(self):
        raise RuntimeError("dry run")


async def main(path, preview):
    data = open(path, "rb").read()
    fake = FakeTransport()
    bridge = ble_bridge.Bridge(fake, notifier=lambda t, m: asyncio.sleep(0))
    res = await bridge.run_print(data, 1)
    print("bridge result:", res)
    for pages, copies, h in fake.calls:
        for i, pg in enumerate(pages, 1):
            packets = sum(-(-len(s) // 400) for s in pg.sections)
            print(f"page {i}: copies={copies} label_height_mm={h:.1f} {pg.width_dots}x{pg.height} dots, "
                  f"{len(pg.data)} B packed, {len(pg.sections)} sections, "
                  f"{sum(map(len, pg.sections))} B compressed, {packets} packets @400B")
            if preview:
                from PIL import Image, ImageOps
                img = ImageOps.invert(Image.frombytes("1", (pg.width_dots, pg.height), pg.data).convert("L"))
                img.save(preview)  # BLE packing is 1 = black; PIL "1" is 1 = white, hence invert
                print("preview ->", preview)


asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
