"""Show the latest completed Thread batch on a landscape ST7789 panel."""
from dataclasses import dataclass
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
DRY_US = Decimal("2")
WET_US = Decimal("31")
LOW_PERCENT = 10
GREEN = "#50de88"
RED = "#ff646e"
AMBER = "#ffc267"
BG = "#101b18"


def moisture(mean):
    return min(Decimal(100), max(Decimal(0), (mean - DRY_US) * 100 / (WET_US - DRY_US)))


@dataclass(frozen=True)
class Reading:
    node: str
    mean: Decimal | None
    stamp: datetime
    session: int
    seq: int
    status: int
    valid: int

LOG = Path.home() / "sensor_collector.log"
DATA = re.compile(rb"([\d-]+ [\d:,]+) DATA version=2 node=([0-9a-f]{16}) session=(\d+) seq=(\d+) status=(-?\d+) us=(-?\d+(?:\.\d+)?(?:,-?\d+(?:\.\d+)?){9})\n")


def parse(line):
    match = DATA.fullmatch(line)
    if match:
        try:
            stamp = datetime.strptime(match[1].decode(), "%Y-%m-%d %H:%M:%S,%f")
        except ValueError:
            return None
        values = [Decimal(x.decode()) for x in match[6].split(b",")]
        valid = [x for x in values if x != -1]
        mean = sum(valid) / len(valid) if valid else None
        return Reading(match[2].decode().upper(), mean, stamp, int(match[3]), int(match[4]), int(match[5]), len(valid))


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



def graph(path, node, now, font, percent):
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
                    if row and row.node == node:
                        t = row.stamp.timestamp()
                        if start <= t <= now:
                            value = row.mean
                            if percent and value is not None:
                                value = moisture(value)
                            points.append((t, float(value) if value is not None else None))
        except FileNotFoundError:
            pass
    values = [v for _, v in points if v is not None]
    image = Image.new("RGB", (320, 240), BG)
    draw = ImageDraw.Draw(image)
    draw.text((10, 5), f"{'Moisture' if percent else 'Charge time'}   /   {HISTORY_HOURS:g} h", font=font, fill="white")
    draw.text((8, 33), "v (%)" if percent else "v (µs)", font=font, fill="#82e2c2")
    left, right, top, bottom = 68, 308, 65, 195
    lo = min(values, default=0)
    hi = max(values, default=1)
    pad = max(0.0625, (hi - lo) * 0.1)
    lo, hi = max(0, lo - pad), hi + pad
    if percent:
        lo, hi = 0, 100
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
        color = (RED if v < LOW_PERCENT else GREEN) if percent else AMBER
        if previous:
            px, py, pv = previous
            if percent and (pv < LOW_PERCENT) != (v < LOW_PERCENT):
                f = (LOW_PERCENT - pv) / (v - pv)
                cross = (round(px + f*(x-px)), round(py + f*(y-py)))
                draw.line(((px, py), cross), fill=RED if pv < LOW_PERCENT else GREEN, width=4)
                px, py = cross
            draw.line(((px, py), (x, y)), fill=color, width=4)
        draw.ellipse((x-2,y-2,x+2,y+2), fill=color)
        previous = (x, y, v)
    if not values:
        draw.text((left+5, top+15), "No valid readings", font=font, fill="white")
    return image


def summary(reading, technical, small, large):
    image = Image.new("RGB", (320, 240), BG)
    draw = ImageDraw.Draw(image)
    title = "Sensor details" if technical else "Soil moisture"
    draw.text((12, 8), title.upper(), font=small, fill="white")
    draw.line((12, 37, 308, 37), fill="#365048")
    if technical:
        lines = ["Waiting for a packet"]
        if reading:
            mean = f"{reading.mean:.4f} µs" if reading.mean is not None else "—"
            lines = [f"Node   {reading.node}", f"Session   {reading.session}",
                     f"Seq   {reading.seq}     Status   {reading.status}",
                     f"Valid samples   {reading.valid}/10", f"Mean   {mean}",
                     reading.stamp.strftime("%d %b %Y   %H:%M:%S")]
        for index, line in enumerate(lines):
            draw.text((12, 47 + 30*index), line, font=small, fill="white")
        return image
    ring = (8, 52, 181, 225)
    draw.ellipse(ring, outline="#344740", width=11)
    value, color = "—", "#a9b5b1"
    if reading and reading.mean is not None:
        pct = moisture(reading.mean)
        color = RED if pct < LOW_PERCENT else GREEN
        value = f"{pct:.1f}%"
        if pct < LOW_PERCENT and round(pct, 1) == LOW_PERCENT:
            value = f"<{LOW_PERCENT}%"
        if pct:
            draw.arc(ring, -90, -90 + float(pct)*3.6, fill=color, width=11)
    draw.text((95, 139), value, font=large, fill=color, anchor="mm")
    draw.text((193, 64), "Sensor", font=small, fill="#acc0b6")
    draw.text((193, 89), reading.node[-6:] if reading else "—", font=small, fill="white")
    draw.text((193, 133), "Last packet", font=small, fill="#acc0b6")
    if reading:
        draw.multiline_text((193, 158), reading.stamp.strftime("%d %b %Y\n%H:%M:%S"), font=small, fill="white")
    return image


def show_until_timeout(deadline):
    panel = st7789(spi(port=0, device=0, gpio_DC=25, gpio_RST=24), width=320, height=240)
    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    small, large = (ImageFont.truetype(font, size) for size in (19, 40))
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(27, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    stable = candidate = GPIO.input(27)
    changed = time.monotonic()
    page = 0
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
                page = (page + 1) % 4
                deadline = tick + DISPLAY_ON_SECONDS
        if tick >= next_read:
            reading = next(source)
            next_read = tick + 2
        now = time.time()
        key = (reading, page, int(now // 60) if page in (1, 2) else None)
        if previous == key:
            continue
        previous = key
        if page in (1, 2):
            image = graph(LOG, reading.node if reading else "", now, small, percent=page == 1)
        else:
            image = summary(reading, page == 3, small, large)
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
