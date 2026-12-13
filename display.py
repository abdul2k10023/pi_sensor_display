"""Show the latest completed Thread batch on a landscape ST7789 panel."""
import os
import re
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from luma.core.interface.serial import spi
from luma.lcd.device import st7789

LOG = Path.home() / "sensor_collector.log"
DATA = re.compile(rb"([\d-]+ [\d:,]+) DATA version=2 node=([0-9a-f]{16}) session=\d+ seq=\d+ status=-?\d+ us=(-?\d+(?:\.\d+)?(?:,-?\d+(?:\.\d+)?){9})\n")


def parse(line):
    match = DATA.fullmatch(line)
    if match:
        try:
            stamp = datetime.strptime(match[1].decode(), "%Y-%m-%d %H:%M:%S,%f")
        except ValueError:
            return None
        values = [Decimal(x.decode()) for x in match[3].split(b",")]
        valid = [x for x in values if x != -1]
        mean = sum(valid) / len(valid) if valid else None
        return match[2][-6:].decode().upper(), mean, stamp


def readings(path):
    latest = None
    cursor = None
    offset = 0
    # Recover the last reading even immediately after rotation.
    for file in sorted(path.parent.glob(path.name + ".[1-3]"), reverse=True):
        try:
            with file.open("rb") as stream:
                for line in stream:
                    latest = parse(line) or latest
        except FileNotFoundError:
            pass
    while True:
        try:
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if cursor != stat.st_ino or stat.st_size < offset:
                    offset = 0
                cursor = stat.st_ino
                stream.seek(offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    offset += len(line)
                    latest = parse(line) or latest
        except FileNotFoundError:
            pass
        yield latest
        time.sleep(2)


def main():
    panel = st7789(spi(port=0, device=0, gpio_DC=25, gpio_RST=24), width=320, height=240)
    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    small, large = (ImageFont.truetype(font, size) for size in (19, 40))
    previous = object()
    for reading in readings(LOG):
        if previous == reading:
            continue
        previous = reading
        image = Image.new("RGB", (320, 240), "#10252b")
        draw = ImageDraw.Draw(image)
        node, mean, stamp = reading or ("------", None, None)
        draw.text((18, 12), f"Sensor  {node}", font=small, fill="#82e2c2")
        draw.line((18, 46, 302, 46), fill="#48636b")
        draw.text((18, 65), "Average charge time", font=small, fill="white")
        value = f"{mean:.4f} µs" if mean is not None else ("Failed" if stamp else "Waiting")
        draw.text((18, 91), value, font=large, fill="white")
        draw.text((18, 165), "Last packet", font=small, fill="#82e2c2")
        draw.text((18, 193), stamp.strftime("%d %b %Y  %H:%M:%S") if stamp else "—",
                  font=small, fill="white")
        panel.display(image)


if __name__ == "__main__":
    main()
