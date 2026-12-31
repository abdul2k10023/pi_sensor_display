# Pi sensor display

A standalone Python panel for the 320 × 240 ST7789. Pillow draws the layout and
luma.lcd sends it over SPI. Every two seconds the script checks the Pi collector
log for a new complete DATA record. It shows the last six hex digits of the
sensor ID, the mean of the valid charging times in µs, and the packet's local
timestamp. Failed samples (-1) are skipped; an all-failed batch displays Failed.

## Wiring (BCM / physical pin)

CS 8/24, DC 25/22, RST 24/18, MOSI 10/19, SCLK 11/23, 3.3 V pin 1, ground pin 6.

## Setup on the Raspberry Pi

    git clone https://github.com/abdul2k10023/pi_sensor_display ~/workspace/pi_sensor_display
    sudo apt-get install python3-luma.lcd python3-pil python3-rpi.gpio fonts-dejavu-core

Enable SPI0 CE0. On Raspberry Pi OS, with the SPI0 pins free, run
`sudo dtoverlay spi0-1cs` for the current boot and set
`dtoverlay=spi0-1cs` under `[all]` in /boot/firmware/config.txt for future boots.
Check that /dev/spidev0.0 exists. The service runs as abdul with spi and gpio access.

    cd ~/workspace/pi_sensor_display
    sudo install -m 644 sensor-display.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now sensor-display
    journalctl -u sensor-display -n 20

Input is ~/workspace/log/sensor_collector.log and its numbered rotations. To pause the LCD
run `sudo systemctl stop sensor-display`. The collector and OTBR run independently.

## History button

Connect a normally open button between BCM GPIO27 (physical pin 13) and GND.
The input uses the Pi's internal pull-up. A press toggles between the current
reading and a rolling 24-hour chart for the displayed sensor. The horizontal
axis t is time and the vertical axis v is average charge time in µs. The
four-pixel line connects valid batch means. All-failed batches break the line.

To change the graph duration, edit `HISTORY_HOURS` at the top of `display.py`
on the Pi, then run `sudo systemctl restart sensor-display`.

## Button wake and LCD power

BCM17 (physical pin 11) controls the active-high high-side switch. With
`DISPLAY_ALWAYS_ON = True` (the current default), the LCD starts automatically
and stays on. GPIO27 remains available for sensor selection and page navigation;
no button press is required to power the display, and inactivity does not turn
it off. New readings continue refreshing while the display is on.

To restore button wake and automatic power-off, set `DISPLAY_ALWAYS_ON = False`
in display.py and restart `sensor-display`. `DISPLAY_ON_SECONDS` controls the
30-second timeout in that mode.
The display service parks CE0, MOSI, SCLK, DC and reset low before cutting VCC.

## Pages and calibration

Entering a sensor opens the moisture gauge. Each press advances through moisture history,
charge-time history, sensor details and back to the gauge. Both graphs use
HISTORY_HOURS. Moisture scales the valid batch mean linearly from DRY_US
(2 µs, 0%) to WET_US (31 µs, 100%) and clamps to that range. Below LOW_PERCENT
(10%) the gauge and moisture trace turn red. Missing means show a dash and
break the trace. Calibration is currently local to the display.

## Sensor selection

Wake opens Home. Click to highlight the next sensor, then double-click within
350 ms to enter it. Click to cycle its four pages; double-click to return Home.
Sensors are sorted online first. Offline sensors keep their last packet.
The service reads the collector log and rotations incrementally and stores known
nodes and read positions atomically in ~/.local/state/pi_sensor_display/sensors.json.

Sensor details shows the dry and wet limits in µs and the Pi local receipt time of the calibration update. A handshake alone supplies no button-event timestamp.
