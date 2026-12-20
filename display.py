"""Show the latest completed Thread batch on a landscape ST7789 panel."""
import os
import subprocess
import signal
import sys
import RPi.GPIO as GPIO
import re
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from luma.core.interface.serial import spi
from luma.lcd.device import st7789

HISTORY_HOURS = 24  # Graph window in hours; use a positive number.

DISPLAY_ON_SECONDS = 30
POWER_PIN = 17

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



def graph(path, node, now, font):
    window_seconds = HISTORY_HOURS * 3600
    if window_seconds <= 0:
        raise ValueError("HISTORY_HOURS must be positive")
    start = now - window_seconds
    points = []
    for file in [*sorted(path.parent.glob(path.name + ".[1-3]"), reverse=True), path]:
        try:
            with file.open("rb") as stream:
                for line in stream:
                    row = parse(line)
                    if row and row[0] == node:
                        t = row[2].timestamp()
                        if start <= t <= now:
                            points.append((t, float(row[1]) if row[1] is not None else None))
        except FileNotFoundError:
            pass
    values = [v for _, v in points if v is not None]
    image = Image.new("RGB", (320, 240), "#10252b")
    draw = ImageDraw.Draw(image)
    draw.text((10, 5), f"{node}   /   Last {HISTORY_HOURS:g} h", font=font, fill="white")
    draw.text((8, 33), "v (µs)", font=font, fill="#82e2c2")
    left, right, top, bottom = 68, 308, 65, 195
    lo = min(values, default=0)
    hi = max(values, default=1)
    pad = max(0.0625, (hi - lo) * 0.1)
    lo, hi = max(0, lo - pad), hi + pad
    for frac in (0, 0.5, 1):
        y = round(bottom - frac * (bottom - top))
        draw.line((left, y, right, y), fill="#48636b")
        draw.text((left-5, y), f"{lo + frac*(hi-lo):.2f}", anchor="rm", font=font, fill="white")
    draw.line((left, top, left, bottom), fill="white")
    for x, label, anchor in [(left, f"−{HISTORY_HOURS:g}h", "lt"), ((left+right)//2, "t (h)", "mt"), (right, "now", "rt")]:
        draw.text((x, bottom+10), label, anchor=anchor, font=font, fill="white")
    previous = None
    for t, v in sorted(points, key=lambda pair: pair[0]):
        if v is None:
            previous = None
            continue
        x = round(left + (t-start)/window_seconds * (right-left))
        y = round(bottom - (v-lo)/(hi-lo) * (bottom-top))
        if previous:
            draw.line((previous, (x, y)), fill="#82e2c2", width=4)
        draw.ellipse((x-2,y-2,x+2,y+2), fill="#82e2c2")
        previous = (x, y)
    if not values:
        draw.text((left+5, top+15), "No valid readings", font=font, fill="white")
    return image


def show_until_timeout(deadline):
    panel = st7789(spi(port=0, device=0, gpio_DC=25, gpio_RST=24), width=320, height=240)
    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    small, large = (ImageFont.truetype(font, size) for size in (19, 40))
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(27, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    stable = candidate = GPIO.input(27)
    changed = time.monotonic()
    history = False
    source = readings(LOG)
    previous = None
    reading = None
    next_read = 0
    while True:
        time.sleep(0.02)
        tick = time.monotonic()
        if tick >= deadline:
            return
        level = GPIO.input(27)
        if level != candidate:
            candidate, changed = level, tick
        elif level != stable and tick - changed >= 0.05:
            stable = level
            if level == GPIO.LOW:
                history = not history
                deadline = tick + DISPLAY_ON_SECONDS
        if tick >= next_read:
            reading = next(source)
            next_read = tick + 2
        now = time.time()
        key = (reading, history, int(now // 60) if history else None)
        if previous == key:
            continue
        previous = key
        if history:
            panel.display(graph(LOG, reading[0] if reading else "------", now, small))
            continue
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


def park_signals():
    # Keep LCD inputs low while its supply is off.
    subprocess.run(["pinctrl", "set", "8,10,11,24,25", "op", "dl"], check=True)


def main():
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(27, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    park_signals()
    GPIO.setup(POWER_PIN, GPIO.OUT, initial=GPIO.LOW)
    while True:
        while GPIO.input(27) == GPIO.LOW:
            time.sleep(0.02)
        while GPIO.input(27) == GPIO.HIGH:
            time.sleep(0.02)
        time.sleep(0.05)
        if GPIO.input(27) == GPIO.HIGH:
            continue
        deadline = time.monotonic() + DISPLAY_ON_SECONDS
        try:
            GPIO.output(POWER_PIN, GPIO.HIGH)
            time.sleep(0.12)
            subprocess.run(["pinctrl", "set", "8", "op", "dh"], check=True)
            subprocess.run(["pinctrl", "set", "10,11", "a0"], check=True)
            # Finish luma's per-device exit hooks before switching power off.
            subprocess.run([sys.executable, __file__, "--awake", str(deadline)], check=True)
        finally:
            park_signals()
            GPIO.output(POWER_PIN, GPIO.LOW)


if __name__ == "__main__":
    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    if sys.argv[1:2] == ["--awake"]:
        show_until_timeout(float(sys.argv[2]))
    else:
        main()
