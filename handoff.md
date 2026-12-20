# Moisture sensor firmware handoff

The changes covered here are on the Raspberry Pi and Linux PC. The firmware checkout is `Agri_node`, branch `nrf_moisture_node`. Its wire format and reporting interval are in `firmware/src/thread_comm.c`.

## Contract used by the deployed Pi

- The node advertises `_moisture._udp` over Thread. During connection it sends `OPEN_ACK version=2 request=… session=… interval_ms=… node=…`. The current interval is 1,200,000 ms (20 minutes).
- Each DATA packet carries ten ordered charging times in µs, in increments of 0.0625 µs. A failed sample is `-1`. Example from a capture:

      DATA version=2 node=ce1a628164d4ef58 session=1393771169 seq=1 status=0 us=8.0625,8.1250,8.0000,8.0625,8.1250,8.0000,8.0625,8.1250,8.0000,8.0625

- Batch identity is **full node ID + session + sequence**. Sessions can change on reconnect. The collector logs a newly accepted batch and sends `DATA_ACK session=… seq=…` directly to the sensor. It also ACKs valid retries. PC delivery runs independently.
- The Pi adds the local receive timestamp to `~/sensor_collector.log`. A background publisher uses a persistent SQLite outbox to push raw batches over HTTPS to PostgreSQL on the PC. The current-format `batch` table preserves all samples and calculates statistics excluding failures. Older summaries are in `legacy_batch`.

## LCD and calibration

- The independent display service reads the Pi log. GPIO27 wakes the LCD and selects sensors by single/double click. GPIO17 controls LCD power with a 30-second inactivity timeout. Home remembers full node IDs and shows online/offline status using handshake, packet timing and reconnect events.
- Each sensor has four pages: moisture gauge, moisture history, charge-time history and packet details. The six-digit display ID is the suffix of the full ID. The Pi graph window is 24 hours.
- Moisture is currently a **display-side estimate**. Average the valid samples, then calculate `clamp(100 × (mean_us − 2) / (31 − 2), 0, 100)`. Below 10% is red. All-failed batches have no percentage.
- **Future FW change:** the intended feature is per-node dry/wet calibration announced at connection. Field names, units on the wire and versioning still need agreement. The deployed collector strictly matches the v2 handshake; appending fields can cause rejection. Coordinate a backward-compatible collector parser and calibration logging first, then update the display to associate limits with the full node ID and session. Test both old and new nodes, reconnects and duplicate ACKs before rollout.

## Companion code

- [Pi collector and HTTPS publisher](https://github.com/abdul2k10023/pi_sensor_collector/tree/moisture-push)
- [Pi display and button navigation](https://github.com/abdul2k10023/pi_sensor_display/tree/master)
- [PC database, ingestion endpoint and Grafana](https://github.com/abdul2k10023/agriDBContainer/tree/moisture-monitoring)
