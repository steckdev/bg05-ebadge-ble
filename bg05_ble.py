#!/usr/bin/env python3
"""
Cross-platform Bluetooth Low Energy (BLE) CLI for 50mm Round LCD E-Badges
(BG05 / DG01 / LJ733 / FitPro WatchTheme3).

Supports pushing static images (PNG/JPG -> baseline JPEG) and looping animations
(GIF -> pure-Python RIFF MJPEG AVI, or raw .avi) natively from macOS, Linux, or Windows.
"""

import argparse
import asyncio
import hashlib
import io
import json
import struct
import sys
from pathlib import Path
from typing import Optional

from bleak import BleakClient, BleakScanner
from PIL import Image, ImageSequence

# Nordic UART Service UUIDs (BG05 / DG01 hardware uses 7e40..., FitPro APK uses 6e40...)
DG01_NUS_TX = "7e400002-b5a3-f393-e0a9-e50e24dcca9d"
DG01_NUS_RX = "7e400003-b5a3-f393-e0a9-e50e24dcca9d"
APK_NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9d"
APK_NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9d"

# Standard GATT UUIDs
UUID_DIS_MFG = "00002a29-0000-1000-8000-00805f9b34fb"
UUID_DIS_MODEL = "00002a24-0000-1000-8000-00805f9b34fb"
UUID_DIS_SERIAL = "00002a25-0000-1000-8000-00805f9b34fb"
UUID_DIS_FW = "00002a26-0000-1000-8000-00805f9b34fb"
UUID_DIS_HW = "00002a27-0000-1000-8000-00805f9b34fb"
UUID_DIS_SW = "00002a28-0000-1000-8000-00805f9b34fb"
UUID_BATTERY = "00002a19-0000-1000-8000-00805f9b34fb"

CMD_SETTING = 18
CMD_DIAL_TRANSFER = 31
CMD_DIAL_NOTIFY = 32

SUB_DIAL_FILE = 1
SUB_DIAL_START = 2
SUB_DIAL_FINISH = 3
SUB_DIAL_SWITCH = 5

FILE_TYPE_BMP = 0
FILE_TYPE_AVI = 1
FILE_TYPE_JPEG = 2

FATAL_STATUS_MESSAGES = {
    1: "ERROR_CHECK (1003) — checksum / verification failed",
    3: "ERROR_BATTERY_LOW (1008) — battery too low to upload (~25%+ required)",
    4: "ERROR_CHARGE_BATTERY (1009) — unplug USB charger before uploading",
    5: "ERROR_OUT_OF_MEMORY (1010) — insufficient flash space",
    7: "ERROR_UNKNOWN (1007) — device not ready",
}

MANIFEST_PATH = Path.home() / ".bg05_ebadge_manifest.json"


# ---------------------------------------------------------------------------
# Wire Protocol Helpers (0xCD Framing + WatchTheme3)
# ---------------------------------------------------------------------------
def get_protocol(cmd: int, sub_key: int, payload: bytes = b"") -> bytes:
    plen = len(payload)
    frame_len = (5 + plen) & 0xFFFF
    return struct.pack(">BHBBBH", 0xCD, frame_len, cmd, 0x01, sub_key, plen) + payload


def get_no_value_protocol(cmd: int, sub_key: int) -> bytes:
    return get_protocol(cmd, sub_key, b"")


def switch_protocol(cmd: int, sub_key: int, val: int) -> bytes:
    return bytes([0xCD, 0x00, 0x06, cmd, 0x01, sub_key, 0x00, 0x01, val & 0xFF])


def wt3_start_frame(watch_id: int, file_type: int, file_size: int, flags: int = 0x08) -> bytes:
    """17-byte WatchTheme3 start frame (cmd 31 sub 2).
    file_type: 0=BMP, 1=AVI, 2=JPEG; flags: 0x08 = custom background payload."""
    payload = (
        struct.pack(">I", watch_id)
        + bytes([file_type & 0xFF, flags & 0xFF, 0x00, 0x00, 0x00])
        + struct.pack(">I", file_size)
        + b"\x00\x00\x00\x00"
    )
    return get_protocol(CMD_DIAL_TRANSFER, SUB_DIAL_START, payload)


def wt3_chunk_frame(seq: int, chunk: bytes) -> bytes:
    """WatchTheme3 file chunk: [seq u16 BE] + chunk + [sum(seq+chunk) u32 BE]."""
    body = struct.pack(">H", seq) + chunk
    ck = struct.pack(">I", sum(body) & 0xFFFFFFFF)
    return get_protocol(CMD_DIAL_TRANSFER, SUB_DIAL_FILE, body + ck)


def wt3_finish_frame(payload: bytes) -> bytes:
    total_sum = sum(payload) & 0xFFFFFFFF
    return get_protocol(CMD_DIAL_TRANSFER, SUB_DIAL_FINISH, struct.pack(">I", total_sum))


def wt3_switch_frame(watch_id: int) -> bytes:
    return get_protocol(CMD_DIAL_TRANSFER, SUB_DIAL_SWITCH, struct.pack(">I", watch_id))


class CdNotifyAssembler:
    """Reassembles 0xCD frames split across multiple BLE notifications."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def push(self, chunk: bytes) -> list[bytes]:
        self.buf.extend(chunk)
        packets: list[bytes] = []
        while self.buf:
            if self.buf[0] != 0xCD:
                idx = self.buf.find(0xCD)
                if idx == -1:
                    self.buf.clear()
                else:
                    del self.buf[:idx]
                continue
            if len(self.buf) < 3:
                break
            need = struct.unpack(">H", self.buf[1:3])[0] + 3
            if len(self.buf) < need:
                break
            packets.append(bytes(self.buf[:need]))
            del self.buf[:need]
        return packets


def parse_ack_status(pkt: bytes) -> Optional[int]:
    if len(pkt) < 12 or pkt[0] != 0xCD:
        return None
    cmd, sub = pkt[3], pkt[5]
    if cmd not in (CMD_DIAL_NOTIFY, CMD_DIAL_TRANSFER):
        return None
    if sub not in (SUB_DIAL_FILE, SUB_DIAL_START):
        return None
    return struct.unpack(">i", pkt[8:12])[0]


# ---------------------------------------------------------------------------
# Media Conversion (Baseline JPEG + Pure-Python RIFF MJPEG AVI)
# ---------------------------------------------------------------------------
def image_to_jpeg(path: Path, width: int = 240, height: int = 240, quality: int = 85) -> bytes:
    """Convert any PNG/JPG/BMP/WebP to baseline (non-progressive) JPEG."""
    img = Image.open(path).convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, subsampling=0, optimize=False, progressive=False)
    return buf.getvalue()


def frames_to_mjpeg_avi(frames: list[Image.Image], fps: int = 5, quality: int = 45) -> bytes:
    """Pure-Python standard RIFF MJPEG .avi encoder (zero ffmpeg dependency)."""
    jpegs: list[bytes] = []
    for fr in frames:
        buf = io.BytesIO()
        fr.convert("RGB").save(buf, format="JPEG", quality=quality, subsampling=2, optimize=False, progressive=False)
        jpegs.append(buf.getvalue())

    num_frames = len(jpegs)
    w, h = frames[0].size
    usec_per_frame = int(1_000_000 / max(1, fps))
    max_frame_sz = max(len(j) for j in jpegs)
    avg_bps = int((sum(len(j) for j in jpegs) / num_frames) * fps)

    def chunk(tag: bytes, data: bytes) -> bytes:
        pad = b"\x00" if len(data) % 2 == 1 else b""
        return tag + struct.pack("<I", len(data)) + data + pad

    def list_chunk(list_type: bytes, data: bytes) -> bytes:
        return chunk(b"LIST", list_type + data)

    avih = struct.pack(
        "<14I",
        usec_per_frame, avg_bps, 0, 0x10, num_frames, 0, 1, max_frame_sz, w, h, 0, 0, 0, 0
    )
    strh = struct.pack(
        "<4s4sIHHIIIIIIIIhhhh",
        b"vids", b"MJPG", 0, 0, 0, 0, 1, fps, 0, num_frames, max_frame_sz, 0, 0, 0, 0, w, h
    )
    strf = struct.pack("<IIIHH4sIIIII", 40, w, h, 1, 24, b"MJPG", w * h * 3, 0, 0, 0, 0)

    strl = list_chunk(b"strl", chunk(b"strh", strh) + chunk(b"strf", strf))
    hdrl = list_chunk(b"hdrl", chunk(b"avih", avih) + strl)

    movi_body = bytearray()
    idx_entries = bytearray()
    offset = 4
    for jpg in jpegs:
        c = chunk(b"00dc", jpg)
        movi_body.extend(c)
        idx_entries.extend(struct.pack("<4sIII", b"00dc", 0x10, offset, len(jpg)))
        offset += len(c)

    movi = list_chunk(b"movi", bytes(movi_body))
    idx1 = chunk(b"idx1", bytes(idx_entries))
    return b"RIFF" + struct.pack("<I", 4 + len(hdrl) + len(movi) + len(idx1)) + b"AVI " + hdrl + movi + idx1


def gif_to_mjpeg_avi(
    path: Path, width: int = 240, height: int = 240, max_frames: int = 8, fps: int = 5, quality: int = 42
) -> bytes:
    """Sample frames from an animated GIF and encode to a compact MJPEG .avi."""
    gif = Image.open(path)
    all_frames = [f.convert("RGB").resize((width, height), Image.Resampling.LANCZOS) for f in ImageSequence.Iterator(gif)]
    if len(all_frames) > max_frames:
        indices = [int(round(i * (len(all_frames) - 1) / (max_frames - 1))) for i in range(max_frames)]
        all_frames = [all_frames[i] for i in indices]
    return frames_to_mjpeg_avi(all_frames, fps=fps, quality=quality)


# ---------------------------------------------------------------------------
# Local SHA-256 Deduplication Manifest
# ---------------------------------------------------------------------------
def load_manifest() -> dict:
    if MANIFEST_PATH.exists():
        try:
            return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_manifest(data: dict) -> None:
    MANIFEST_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# BLE Transport Helpers
# ---------------------------------------------------------------------------
def resolve_uart_chars(client: BleakClient, force_apk: bool = False) -> tuple[str, str]:
    all_chars = {c.uuid.lower() for svc in client.services for c in svc.characteristics}
    if not force_apk and DG01_NUS_TX in all_chars and DG01_NUS_RX in all_chars:
        return DG01_NUS_TX, DG01_NUS_RX
    if APK_NUS_TX in all_chars and APK_NUS_RX in all_chars:
        return APK_NUS_TX, APK_NUS_RX
    if DG01_NUS_TX in all_chars and DG01_NUS_RX in all_chars:
        return DG01_NUS_TX, DG01_NUS_RX
    raise RuntimeError("Nordic UART characteristics (7e400002/03 or 6e400002/03) not found on device.")


async def write_fragmented(
    client: BleakClient, char_uuid: str, data: bytes, frag_size: int = 180, gap_ms: int = 8
) -> None:
    ch = client.services.get_characteristic(char_uuid)
    max_sz = getattr(ch, "max_write_without_response_size", 20) or 20
    step = min(frag_size, max_sz) if frag_size > 0 else max_sz
    for i in range(0, len(data), step):
        await client.write_gatt_char(char_uuid, data[i : i + step], response=False)
        if gap_ms > 0 and i + step < len(data):
            await asyncio.sleep(gap_ms / 1000.0)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------
async def cmd_scan(timeout: float) -> None:
    print(f"Scanning BLE for {timeout:.1f}s (ensure badge is awake and disconnected from phone)...")
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    matches = []
    for dev, adv in devices.values():
        name = dev.name or adv.local_name or "(unnamed)"
        mfg = list((adv.manufacturer_data or {}).keys())
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        if (
            any(k in name.lower() for k in ("bg05", "dg01", "badge", "fitpro"))
            or 0xAA01 in mfg
            or any(u.startswith(("7e40", "6e40")) for u in uuids)
        ):
            matches.append((adv.rssi, dev.address, name, mfg))

    matches.sort(reverse=True)
    if not matches:
        print("No BG05/DG01 E-Badges found.")
        return
    for rssi, addr, name, mfg in matches:
        print(f"  {addr}  RSSI={rssi:>4}  Name={name!r}  Mfg={[f'0x{m:04X}' for m in mfg]}")


async def cmd_info(address: str) -> None:
    async with BleakClient(address, timeout=15.0) as client:
        print(f"Connected to {address}")
        for label, uuid in [
            ("Manufacturer", UUID_DIS_MFG),
            ("Model", UUID_DIS_MODEL),
            ("Serial", UUID_DIS_SERIAL),
            ("Firmware", UUID_DIS_FW),
            ("Hardware", UUID_DIS_HW),
            ("Software", UUID_DIS_SW),
        ]:
            try:
                val = (await client.read_gatt_char(uuid)).decode("utf-8", errors="replace").strip()
                if val:
                    print(f"  {label:<13}: {val}")
            except Exception:
                pass
        try:
            bat = await client.read_gatt_char(UUID_BATTERY)
            print(f"  {'Battery':<13}: {bat[0]}%")
        except Exception:
            print("  Battery      : (not exposed)")


async def cmd_dims(address: str, apk_uart: bool) -> None:
    async with BleakClient(address, timeout=15.0) as client:
        tx, rx = resolve_uart_chars(client, apk_uart)
        assembler = CdNotifyAssembler()
        got = asyncio.Event()
        payload_out: list[bytes] = []

        def on_notify(_sender: int, data: bytearray) -> None:
            for pkt in assembler.push(bytes(data)):
                if len(pkt) >= 8 and pkt[3] == CMD_DIAL_NOTIFY and pkt[5] == 2:
                    payload_out.append(pkt[8:])
                    got.set()

        await client.start_notify(rx, on_notify)
        await client.write_gatt_char(tx, get_no_value_protocol(CMD_DIAL_NOTIFY, 2), response=False)
        try:
            await asyncio.wait_for(got.wait(), timeout=5.0)
            pl = payload_out[-1]
            print(f"Raw dial info ({len(pl)}B): {pl.hex()}")
            if len(pl) >= 6:
                w, h = struct.unpack(">HH", pl[2:6])
                print(f"Screen Type: {pl[0]} | Resolution: {w}x{h}")
        finally:
            await client.stop_notify(rx)


async def cmd_space(address: str, apk_uart: bool) -> None:
    async with BleakClient(address, timeout=15.0) as client:
        tx, rx = resolve_uart_chars(client, apk_uart)
        assembler = CdNotifyAssembler()
        pkts: list[bytes] = []

        def on_notify(_sender: int, data: bytearray) -> None:
            pkts.extend(assembler.push(bytes(data)))

        await client.start_notify(rx, on_notify)
        try:
            await client.write_gatt_char(tx, get_no_value_protocol(CMD_DIAL_NOTIFY, 4), response=False)
            await asyncio.sleep(0.8)
            await client.write_gatt_char(tx, get_no_value_protocol(CMD_DIAL_NOTIFY, 3), response=False)
            await asyncio.sleep(0.8)
            for p in pkts:
                if p[3] == CMD_DIAL_NOTIFY and p[5] == 4 and len(p) >= 16:
                    sp = struct.unpack(">Q", p[8:16])[0]
                    print(f"Free Flash Space: {sp} bytes ({sp / 1024:.1f} KB)")
                elif p[3] == CMD_DIAL_NOTIFY and p[5] == 3 and len(p) >= 14:
                    pl = p[8:]
                    entry_sz = pl[1]
                    body = pl[2:]
                    for off in range(0, len(body) - entry_sz + 1, entry_sz):
                        rec = body[off : off + entry_sz]
                        wid = struct.unpack(">I", rec[0:4])[0]
                        sz = (rec[5] << 16) | (rec[6] << 8) | rec[7] if entry_sz >= 8 else 0
                        print(f"Dial Slot: watch_id={wid} (0x{wid:08x}) flags=0x{rec[4]:02x} size={sz / 1024:.1f} KB")
        finally:
            await client.stop_notify(rx)


async def cmd_find(address: str, apk_uart: bool) -> None:
    async with BleakClient(address, timeout=15.0) as client:
        tx, _ = resolve_uart_chars(client, apk_uart)
        await client.write_gatt_char(tx, switch_protocol(CMD_SETTING, 11, 1), response=False)
        print("Sent Find-Device flash.")


async def cmd_switch(address: str, watch_id: int, apk_uart: bool) -> None:
    async with BleakClient(address, timeout=15.0) as client:
        tx, _ = resolve_uart_chars(client, apk_uart)
        await write_fragmented(client, tx, wt3_switch_frame(watch_id))
        await asyncio.sleep(0.3)
        print(f"Switched active screen to watch_id={watch_id}.")


async def cmd_push(
    address: str,
    file_path: Path,
    watch_id: int,
    width: int,
    height: int,
    quality: int,
    fps: int,
    max_frames: int,
    chunk_size: int,
    frag_size: int,
    gap_ms: int,
    switch_after: bool,
    force: bool,
    apk_uart: bool,
) -> None:
    if not file_path.exists():
        raise FileNotFoundError(file_path)

    ext = file_path.suffix.lower()
    if ext == ".avi":
        media = file_path.read_bytes()
        ftype = FILE_TYPE_AVI
    elif ext == ".gif":
        media = gif_to_mjpeg_avi(file_path, width=width, height=height, max_frames=max_frames, fps=fps, quality=min(quality, 55))
        ftype = FILE_TYPE_AVI
    else:
        media = image_to_jpeg(file_path, width=width, height=height, quality=quality)
        ftype = FILE_TYPE_JPEG

    payload = struct.pack(">I", len(media)) + media
    digest = hashlib.sha256(payload).hexdigest()
    key = f"{address}:{watch_id}"

    manifest = load_manifest()
    if not force and manifest.get(key) == digest:
        print(f"Unchanged (sha256={digest[:12]}). Skipping upload for watch_id={watch_id} (pass --force to re-upload).")
        return

    chunks = [payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size)]
    label = "AVI" if ftype == FILE_TYPE_AVI else "JPEG"
    print(f"Prepared {label} ({width}x{height}): {len(media)}B -> {len(chunks)} chunks (watch_id={watch_id})")

    async with BleakClient(address, timeout=15.0) as client:
        tx, rx = resolve_uart_chars(client, apk_uart)
        assembler = CdNotifyAssembler()
        ack_q: asyncio.Queue[int] = asyncio.Queue()

        def on_notify(_sender: int, data: bytearray) -> None:
            for pkt in assembler.push(bytes(data)):
                st = parse_ack_status(pkt)
                if st is not None:
                    ack_q.put_nowait(st)

        await client.start_notify(rx, on_notify)
        try:
            await write_fragmented(client, tx, wt3_start_frame(watch_id, ftype, len(payload)), frag_size, gap_ms)
            st = await asyncio.wait_for(ack_q.get(), timeout=6.0)
            if st in FATAL_STATUS_MESSAGES:
                raise RuntimeError(f"Badge rejected upload: {FATAL_STATUS_MESSAGES[st]}")
            if 100_000_000 <= st < 200_000_000:
                need = st - 100_000_000
                raise RuntimeError(f"Out of flash space: need {need} more bytes ({need / 1024:.1f} KB). Delete old images on device.")

            for seq, chunk in enumerate(chunks, start=1):
                frame = wt3_chunk_frame(seq, chunk)
                acked = False
                for _ in range(3):
                    await write_fragmented(client, tx, frame, frag_size, gap_ms)
                    try:
                        st = await asyncio.wait_for(ack_q.get(), timeout=6.0)
                        if st in FATAL_STATUS_MESSAGES:
                            raise RuntimeError(f"Badge error at chunk {seq}: {FATAL_STATUS_MESSAGES[st]}")
                        acked = True
                        break
                    except asyncio.TimeoutError:
                        continue
                if not acked:
                    raise RuntimeError(f"Timed out waiting for ACK on chunk {seq}/{len(chunks)}")
                print(f"\rUploading: {seq}/{len(chunks)} ({seq * 100 / len(chunks):5.1f}%) [ACK {st}]", end="", flush=True)
            print()

            await write_fragmented(client, tx, wt3_finish_frame(payload), frag_size, gap_ms)
            fin = await asyncio.wait_for(ack_q.get(), timeout=6.0)
            print(f"Finish ACK: {fin} ({'SUCCESS!' if fin == 2 else 'status'})")

            if switch_after:
                await write_fragmented(client, tx, wt3_switch_frame(watch_id), frag_size, gap_ms)
                await asyncio.sleep(0.3)

            manifest[key] = digest
            save_manifest(manifest)
        finally:
            await client.stop_notify(rx)


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-platform BLE uploader for BG05 / DG01 LCD E-Badges")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan for nearby BG05 / DG01 E-Badges")
    p_scan.add_argument("--timeout", type=float, default=8.0)

    p_info = sub.add_parser("info", help="Read GATT Device Info & Battery")
    p_info.add_argument("address")

    p_dims = sub.add_parser("dims", help="Query panel resolution (cmd 32 sub 2)")
    p_dims.add_argument("address")
    p_dims.add_argument("--apk-uart", action="store_true")

    p_space = sub.add_parser("space", help="Query free flash space and dial slots")
    p_space.add_argument("address")
    p_space.add_argument("--apk-uart", action="store_true")

    p_find = sub.add_parser("find", help="Flash badge screen (Find Device)")
    p_find.add_argument("address")
    p_find.add_argument("--apk-uart", action="store_true")

    p_sw = sub.add_parser("switch", help="Switch active displayed screen by watch_id")
    p_sw.add_argument("address")
    p_sw.add_argument("watch_id", type=int)
    p_sw.add_argument("--apk-uart", action="store_true")

    p_push = sub.add_parser("push", help="Push PNG/JPG (JPEG) or GIF/AVI (looping MJPEG AVI) to badge")
    p_push.add_argument("address")
    p_push.add_argument("file", type=Path)
    p_push.add_argument("--watch-id", type=int, default=1001)
    p_push.add_argument("--width", type=int, default=240)
    p_push.add_argument("--height", type=int, default=240)
    p_push.add_argument("--quality", type=int, default=85, help="JPEG quality (1-95; GIF->AVI capped at 55)")
    p_push.add_argument("--fps", type=int, default=5, help="Target FPS when converting GIF -> MJPEG AVI")
    p_push.add_argument("--max-frames", type=int, default=8, help="Max frames when converting GIF -> MJPEG AVI")
    p_push.add_argument("--chunk", type=int, default=5000)
    p_push.add_argument("--frag", type=int, default=180)
    p_push.add_argument("--gap-ms", type=int, default=8)
    p_push.add_argument("--switch", action="store_true", help="Switch badge focus to this watch_id after upload")
    p_push.add_argument("--force", action="store_true", help="Ignore local SHA-256 deduplication cache")
    p_push.add_argument("--apk-uart", action="store_true")

    args = parser.parse_args()
    try:
        if args.cmd == "scan":
            asyncio.run(cmd_scan(args.timeout))
        elif args.cmd == "info":
            asyncio.run(cmd_info(args.address))
        elif args.cmd == "dims":
            asyncio.run(cmd_dims(args.address, args.apk_uart))
        elif args.cmd == "space":
            asyncio.run(cmd_space(args.address, args.apk_uart))
        elif args.cmd == "find":
            asyncio.run(cmd_find(args.address, args.apk_uart))
        elif args.cmd == "switch":
            asyncio.run(cmd_switch(args.address, args.watch_id, args.apk_uart))
        elif args.cmd == "push":
            asyncio.run(
                cmd_push(
                    args.address, args.file, args.watch_id, args.width, args.height,
                    args.quality, args.fps, args.max_frames, args.chunk, args.frag,
                    args.gap_ms, args.switch, args.force, args.apk_uart,
                )
            )
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
