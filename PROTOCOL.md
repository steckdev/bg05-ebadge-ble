# BG05 / LJ733 50mm Round LCD E-Badge BLE Protocol

Verified against live **`BG05`** hardware (`LJ733_MB_V1.5`, Firmware `V35924`, Manufacturer `LJ733_V1_BadgeOK`, JieLi `JL701x` SoC, `240×240` round IPS LCD).

## 1. BLE Services & Characteristics

| Service | TX (Write Without Response) | RX (Notify) | Notes |
| :--- | :--- | :--- | :--- |
| `7e400001-b5a3-f393-e0a9-e50e24dcca9d` | `7e400002-...` | `7e400003-...` | Primary Nordic-UART-shaped command pipe (some OEM builds use `6e40...`) |
| `0000180a-...` | — | — | Standard Device Information Service (HW, FW, Mfg) |
| `0000180f-...` | — | — | Standard Battery Service (`0x2A19`) |
| `0000ae00-...` | `0000ae01-...` | `0000ae02-...` | JieLi RCSP vendor service |

## 2. `0xCD` Packet Framing

All UART commands use big-endian `0xCD` framing:

```text
Offset  Size  Field
0       1     0xCD (Magic header)
1       2     u16 BE: 5 + len(payload)
3       1     cmd (18 = Settings, 31 = Dial Transfer, 32 = Dial Query/Notify)
4       1     0x01 (Fixed)
5       1     sub_key
6       2     u16 BE: len(payload)
8       L     payload bytes
```

## 3. Verified Commands

| Operation | `cmd` | `sub_key` | Payload | Response |
| :--- | :---: | :---: | :--- | :--- |
| **Find Device (Flash Screen)** | `18` | `11` | `0x01` (SwitchProtocol) | Screen flashes |
| **Query Panel Dimensions** | `32` | `2` | *(empty)* | `cmd=32 sub=2`: `[screenType(1), 0x00, width(u16 BE), height(u16 BE), ...]` (`00f0 00f0` = `240×240`, `algorithm=4` = JPEG, `shortPkgLen=5000`) |
| **Query Dial List** | `32` | `3` | *(empty)* | `cmd=32 sub=3`: `[count, entrySize, watchId(u32 BE), flags(1), size(u24 BE), ...]` |
| **Query Free Flash Space** | `32` | `4` | *(empty)* | `cmd=32 sub=4`: `u64 BE` remaining free bytes |
| **Switch Active Screen** | `31` | `5` | `watch_id (u32 BE)` | Switches badge display to `watch_id` |

## 4. WatchTheme3 Media Upload (`JPEG` & Looping `MJPEG AVI`)

`BG05` (`algorithm = 4`) accepts **baseline JPEG** (`fileType = 2`) and **RIFF MJPEG AVI** (`fileType = 1`) — **not** raw RGB565 bitmaps.

### Payload Container
Prepend a 4-byte big-endian length header to the raw JPEG or AVI bytes:
```text
payload = u32_be(len(media_bytes)) + media_bytes
```

### Transfer Sequence
1. **Start (`cmd 31, sub 2`, 17-byte payload):**
   ```text
   watch_id (u32 BE) | file_type (1B: 1=AVI, 2=JPEG) | flags (1B: 0x08) | rgb (3B: 00 00 00) | len(payload) (u32 BE) | 00 00 00 00
   ```
   Wait for notify `cmd=32, sub=1` with `i32 BE` status **`1000`**.

2. **Chunked Data (`cmd 31, sub 1`, 5,000-byte chunks):**
   For each 1-indexed chunk `seq = 1..N`:
   ```text
   body = u16_be(seq) + chunk_bytes
   chunk_payload = body + u32_be(sum(body) & 0xFFFFFFFF)
   ```
   Fragment GATT writes to `<= 180` bytes (or link MTU) with ~8 ms pacing. Wait for ACK `1000 + seq`.

3. **Finish (`cmd 31, sub 3`, 4-byte payload):**
   ```text
   u32_be(sum(payload) & 0xFFFFFFFF)
   ```
   Wait for final status **`2`** (`SUCCESS`).

### Error Status Codes (`cmd=32, sub=1`, `i32 BE`)
- `1`: Checksum / verification failed (`ERROR_CHECK`)
- `2`: Transfer finished successfully
- `3`: Battery too low (`ERROR_BATTERY_LOW` — charge above ~25%)
- `4`: Charging (`ERROR_CHARGE_BATTERY` — **must unplug USB cable during upload**)
- `5`: Out of memory (`ERROR_OUT_OF_MEMORY`)
- `100,000,000 + N`: Out of flash space — need `N` additional free bytes (`ERROR_MEMORY_LESS`)

## 5. Known Firmware Limitations (`LJ733_V1_BadgeOK`)
- **Unplug USB before uploading:** Firmware blocks flash writes while USB VBUS is connected (status `4`), though the badge runs fine plugged in for always-on display afterward.
- **Deleting images on `V1` firmware:** `LJ733_V1_BadgeOK` does not free flash via BLE `cmd 31/4` or Baji `0x25` delete packets (which target `V2+` firmware). Delete unwanted or stock images directly on the badge's built-in UI to reclaim ~220+ KB of user flash.
