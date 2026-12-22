# bg05-ebadge-ble

Open-source, cross-platform Bluetooth Low Energy (BLE) toolkit for **50mm Round LCD E-Badges** (`BG05` / `DG01` / `LJ733_MB_V1.5` / `240×240` FitPro `WatchTheme3` badges).

Push **static images (PNG/JPG)** and **looping animations (GIF → pure-Python MJPEG AVI)** directly from **macOS, Linux, Windows, or any Web Bluetooth browser** — with zero proprietary mobile app required.

## Features
- **Cross-platform Python CLI (`bg05_ble.py`):** Works natively over macOS CoreBluetooth, Linux BlueZ, and Windows WinRT via `bleak`.
- **Static Images & Looping Animations:** Auto-converts PNG/JPG to baseline 240×240 JPEG (`fileType=2`), and converts animated GIFs to compact 240×240 RIFF MJPEG `.avi` loops (`fileType=1`) in **pure Python** (zero `ffmpeg` dependency).
- **SHA-256 Deduplication:** Tracks uploaded `(device, watch_id)` hashes locally in `~/.bg05_ebadge_manifest.json` so re-runs skip unchanged files (`--force` to override).
- **Standalone Web Bluetooth Uploader (`web/index.html`):** Zero-backend HTML page for pushing images from Chrome (desktop/Android) or **Bluefy** (iOS).
- **MCP Server (`mcp_server.py`):** Local Model Context Protocol server for controlling your badge from AI assistants.
- **Full Wire Spec (`PROTOCOL.md`):** Documents `WatchTheme3` 5,000B chunking, `u32 BE` checksums, and OOM byte-deficit codes.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 1. Scan for your badge (disconnect from phone app, wake screen)
python3 bg05_ble.py scan

# 2. Check hardware info, battery, resolution, and free flash space
python3 bg05_ble.py info  <BLE_ADDRESS_OR_UUID>
python3 bg05_ble.py dims  <BLE_ADDRESS_OR_UUID>
python3 bg05_ble.py space <BLE_ADDRESS_OR_UUID>

# 3. Flash screen (Find Device)
python3 bg05_ble.py find  <BLE_ADDRESS_OR_UUID>

# 4. Push a static image (unplug USB charger first; battery > ~25%)
python3 bg05_ble.py push <BLE_ADDRESS_OR_UUID> photo.png --watch-id 1001 --switch

# 5. Push an animated GIF (auto-encoded to looping MJPEG AVI) or raw .avi
python3 bg05_ble.py push <BLE_ADDRESS_OR_UUID> anim.gif --watch-id 1002 --max-frames 6 --fps 5 --switch

# 6. Switch active displayed screen
python3 bg05_ble.py switch <BLE_ADDRESS_OR_UUID> 1001
```

## Notes & Tips
- **Unplug USB while uploading:** `BG05` firmware refuses flash writes while charging (`ERROR_CHARGE_BATTERY`, code `4`) or below ~25% battery (`ERROR_BATTERY_LOW`, code `3`). Once uploaded, you can keep it plugged in for 24/7 always-on display.
- **Flash budget (~220 KB user flash):** Delete unused or stock images directly on the badge's on-screen menu to free space for multiple animations (~40–45 KB per 6-frame looping AVI, ~20 KB per JPEG).

## Credits
Built on the `0xCD` FitPro/DG01 BLE framing documented by [DynamicDevices/lcd-badge-ble](https://github.com/DynamicDevices/lcd-badge-ble), extended with `WatchTheme3` JPEG & MJPEG AVI protocol support for `BG05` / `LJ733` hardware.

## License
MIT
