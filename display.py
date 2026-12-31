"""Show the latest completed Thread batch on a landscape ST7789 panel."""
from dataclasses import dataclass
import json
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
# Temporary always-on mode: bypass button wake and automatic power-off.
DISPLAY_ALWAYS_ON = True
POWER_PIN = 17
LOW_PERCENT = 10
GREEN = "#50de88"
RED = "#ff646e"
AMBER = "#ffc267"
BG = "#101b18"


def limits_at(history, session, stamp):
    for when, sid, limits in reversed(history):
        if sid == session and when <= stamp:
            return limits
    return None


def moisture(mean, limits):
    dry, wet = limits
    return min(Decimal(100), max(Decimal(0), (mean * 10000 - dry) * 100 / (wet - dry)))


@dataclass(frozen=True)
class Reading:
    node: str
    mean: Decimal | None
    stamp: datetime
    session: int
    seq: int
    status: int
    valid: int

LOG = Path.home() / "workspace" / "log" / "sensor_collector.log"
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


REGISTRY = Path.home() / ".local/state/pi_sensor_display/sensors.json"
EVENT = re.compile(rb"(Discovered|OPEN_ACK|OPEN|CAL) node=([0-9a-f]{16})")
TIMEOUT = re.compile(rb"timeout_s=([0-9.]+)")
REOPEN = re.compile(rb"No recent DATA from ([0-9a-f]{16})")


def apply_event(nodes, line):
    stamp, msg = line[:23], line[24:]
    if msg.startswith(b"UDP ["):
        for sensor in nodes.values():
            sensor["expires"] = 0
        return
    reading = parse(line)
    event = EVENT.match(msg)
    reopen = REOPEN.match(msg)
    if reading:
        node = reading.node
    elif event:
        node = event[2].decode().upper()
    elif reopen:
        node = reopen[1].decode().upper()
    else:
        return
    sensor = nodes.setdefault(node, {"expires": 0, "timeout": 1320, "data": ""})
    if reading:
        sensor["data"] = line.decode()
        sensor["expires"] = reading.stamp.timestamp() + sensor["timeout"]
    elif event and event[1] == b"CAL":
        fields = dict(token.split(b"=", 1) for token in msg.split()[1:])
        pair = [int(fields[k]) for k in (b"dry_1e4_us", b"wet_1e4_us")]
        sid = int(fields[b"session"])
        sensor["cal_event"] = [sid, pair, stamp.decode()]
        sensor.setdefault("calibrations", []).append([stamp.decode(), sid, pair if min(pair) >= 0 else None])
    elif event and event[1] == b"OPEN_ACK":
        session = re.search(rb" session=(\d+)", msg)
        pair = re.search(rb" dry_1e4_us=(\d+) wet_1e4_us=(\d+)\s*$", msg)
        limits = list(map(int, pair.groups())) if pair else None
        if session and (limits is None or 0 <= limits[0] < limits[1] <= 100_000_000):
            history = sensor.setdefault("calibrations", [])
            event = [stamp.decode(), int(session[1]), limits]
            if not history or history[-1][1:] != event[1:]:
                history.append(event)
        timeout = TIMEOUT.search(msg)
        if timeout:
            sensor["timeout"] = float(timeout[1])
        sensor["expires"] = datetime.strptime(stamp.decode(), "%Y-%m-%d %H:%M:%S,%f").timestamp() + sensor["timeout"]
    elif reopen or (event and event[1] == b"OPEN"):
        sensor["expires"] = 0


def load_registry():
    try:
        return json.loads(REGISTRY.read_text())
    except FileNotFoundError:
        return {"nodes": {}, "offsets": {}}


def refresh(state):
    offsets = {}
    files = [*sorted(LOG.parent.glob(LOG.name + ".[1-3]"), reverse=True), LOG]
    for path in files:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            continue
        with stream:
            stat = os.fstat(stream.fileno())
            key = str(stat.st_ino)
            start = state["offsets"].get(key, 0)
            stream.seek(start if start <= stat.st_size else 0)
            pos = stream.tell()
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                apply_event(state["nodes"], line)
                pos += len(line)
            offsets[key] = pos
    if offsets != state["offsets"]:
        REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        tmp = REGISTRY.with_suffix(".tmp")
        tmp.write_text(json.dumps({"nodes": state["nodes"], "offsets": offsets}))
        tmp.replace(REGISTRY)
        state["offsets"] = offsets


def home(nodes, order, selected, now, font):
    image = Image.new("RGB", (320, 240), BG)
    draw = ImageDraw.Draw(image)
    draw.text((10, 7), f"SENSORS   {len(order)}", font=font, fill="white")
    if not order:
        draw.text((12, 88), "Waiting for sensors", font=font, fill="white")
    start = max(0, order.index(selected) - 2) if order else 0
    for i, node in enumerate(order[start:start+3]):
        y = 40 + i*55
        sensor = nodes[node]
        if node == selected:
            draw.rounded_rectangle((6,y,313,y+51), radius=7, fill="#2b443a")
        online = sensor["expires"] > now
        draw.text((14,y+1), node[-6:], font=font, fill="white")
        draw.text((210,y+1), "Online" if online else "Offline", font=font, fill=GREEN if online else "#adbbb6")
        stamp = sensor["data"][:19] or "No packet yet"
        draw.text((14,y+25), stamp, font=font, fill="#bdcac4")
    draw.text((10,211), "Click: next   ·   Double: open", font=font, fill="#bdcac4")
    return image


def graph(path, node, now, font, percent, history):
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
                                limits = limits_at(history, row.session, line[:23].decode())
                                value = moisture(value, limits) if limits else None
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


def summary(reading, technical, small, large, limits, received=None):
    image = Image.new("RGB", (320, 240), BG)
    draw = ImageDraw.Draw(image)
    title = "Sensor details" if technical else "Soil moisture"
    draw.text((12, 8), title.upper(), font=small, fill="white")
    draw.line((12, 37, 308, 37), fill="#365048")
    if technical:
        lines = ["Waiting for a packet"]
        if reading:
            lines = [f"Node   {reading.node}", f"Session   {reading.session}",
                     f"Seq   {reading.seq}     Status   {reading.status}",
                     reading.stamp.strftime("Packet   %d %b %Y %H:%M:%S")]
        for label, raw in zip(("Dry", "Wet"), limits or (-1, -1)):
            value = f"{raw / 10000:.4f} µs" if raw >= 0 else "Unset"
            lines.append(f"{label}   {value}")
        lines.append("Cal rx  " + (received[:19] if received else "Unknown"))
        for index, line in enumerate(lines):
            draw.text((12, 43 + 27*index), line, font=small, fill="white")
        return image
    ring = (8, 52, 181, 225)
    draw.ellipse(ring, outline="#344740", width=11)
    value, color = "—", "#a9b5b1"
    if not limits:
        draw.text((95, 169), "Uncalibrated", font=small, fill=color, anchor="mm")
    if limits and reading and reading.mean is not None:
        pct = moisture(reading.mean, limits)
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
    page = -1
    selected = None
    pending = None
    nodes = {}
    order = []
    previous = None
    reading = None
    next_read = 0
    while True:
        time.sleep(0.02)
        tick = time.monotonic()
        if not DISPLAY_ALWAYS_ON and tick >= deadline:
            return
        if pending is not None and tick > pending:
            if page < 0 and order:
                selected = order[(order.index(selected) + 1) % len(order)]
            elif page >= 0:
                page = (page + 1) % 4
            pending = None
        level = GPIO.input(27)
        if level != candidate:
            candidate, changed = level, tick
        elif level != stable and tick - changed >= 0.05:
            stable = level
            if level == GPIO.LOW:
                if pending is None:
                    pending = tick + 0.35
                else:
                    if selected:
                        page = 0 if page < 0 else -1
                    pending = None
                if not DISPLAY_ALWAYS_ON:
                    deadline = tick + DISPLAY_ON_SECONDS
        if tick >= next_read:
            nodes = load_registry()["nodes"]
            next_read = tick + 2
        now = time.time()
        order = sorted(nodes, key=lambda n: (nodes[n]["expires"] <= now, n))
        if selected is None and order:
            selected = order[0]
        reading = parse(nodes[selected]["data"].encode()) if selected else None
        rows = tuple((n, nodes[n]["expires"] > now, nodes[n]["data"][:23]) for n in order) if page < 0 else ()
        history = nodes.get(selected, {}).get("calibrations", [])
        limits = limits_at(history, reading.session, nodes[selected]["data"][:23]) if reading else None
        event = nodes.get(selected, {}).get("cal_event")
        key = (selected, event, history, rows, reading, page, int(now // 60) if page in (1, 2) else None)
        if previous == key:
            continue
        previous = key
        if page < 0:
            image = home(nodes, order, selected, now, small)
        elif page in (1, 2):
            image = graph(LOG, selected, now, small, percent=page == 1, history=history)
        else:
            tech_pair = history[-1][2] if history else None
            receipt = None
            if event and history and event[0] == history[-1][1] and event[2] == history[-1][0]:
                tech_pair, receipt = event[1:]
            image = summary(reading, page == 3, small, large, tech_pair if page == 3 else limits, receipt)
        panel.display(image)


def park_signals():
    # Keep LCD inputs low while its supply is off.
    subprocess.run(["pinctrl", "set", "8,10,11,24,25", "op", "dl"], check=True)


def main():
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(27, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    park_signals()
    GPIO.setup(POWER_PIN, GPIO.OUT, initial=GPIO.LOW)
    state = load_registry()
    next_scan = 0

    def poll():
        nonlocal next_scan
        if time.monotonic() >= next_scan:
            refresh(state)
            next_scan = time.monotonic() + 2
        time.sleep(0.02)

    while True:
        if not DISPLAY_ALWAYS_ON:
            while GPIO.input(27) == GPIO.LOW:
                poll()
            while GPIO.input(27) == GPIO.HIGH:
                poll()
            time.sleep(0.05)
            if GPIO.input(27) == GPIO.HIGH:
                continue
        deadline = float("inf") if DISPLAY_ALWAYS_ON else time.monotonic() + DISPLAY_ON_SECONDS
        try:
            GPIO.output(POWER_PIN, GPIO.HIGH)
            time.sleep(0.12)
            subprocess.run(["pinctrl", "set", "8", "op", "dh"], check=True)
            subprocess.run(["pinctrl", "set", "10,11", "a0"], check=True)
            # Finish luma's per-device exit hooks before switching power off.
            with subprocess.Popen([sys.executable, __file__, "--awake", str(deadline)]) as child:
                while child.poll() is None:
                    poll()
                if child.returncode:
                    raise RuntimeError(f"Display exited with status {child.returncode}")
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
