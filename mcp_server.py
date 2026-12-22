#!/usr/bin/env python3
"""
Generic Local MCP Server for BG05 / DG01 50mm Round LCD E-Badges.
Configure EBADGE_ADDR in your MCP client environment.
"""

import asyncio
import os
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer

from bg05_ble import (
    BleakClient,
    BleakScanner,
    CMD_DIAL_NOTIFY,
    CMD_SETTING,
    CdNotifyAssembler,
    UUID_BATTERY,
    UUID_DIS_FW,
    UUID_DIS_HW,
    cmd_push,
    get_no_value_protocol,
    resolve_uart_chars,
    switch_protocol,
    write_fragmented,
    wt3_switch_frame,
)

DEFAULT_ADDR = os.environ.get("EBADGE_ADDR", "")
mcp = MCPServer("bg05-ebadge-mcp")


def _addr(address: Optional[str]) -> str:
    resolved = (address or DEFAULT_ADDR).strip()
    if not resolved:
        raise ValueError("Provide a BLE address/UUID or set EBADGE_ADDR environment variable.")
    return resolved


@mcp.tool()
async def ebadge_scan(timeout: float = 6.0) -> str:
    """Scan nearby Bluetooth Low Energy devices for BG05 / DG01 E-Badges."""
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    lines = []
    for dev, adv in devices.values():
        name = dev.name or adv.local_name or ""
        mfg = list((adv.manufacturer_data or {}).keys())
        if any(k in name.lower() for k in ("bg05", "dg01", "badge")) or 0xAA01 in mfg:
            lines.append(f"{dev.address}  RSSI={adv.rssi}  Name={name!r}  Mfg={[hex(m) for m in mfg]}")
    return "\n".join(lines) if lines else "No BG05/DG01 E-Badge found."


@mcp.tool()
async def ebadge_status(address: Optional[str] = None) -> str:
    """Read battery percentage, firmware/hardware IDs, and free flash space."""
    import struct

    target = _addr(address)
    async with BleakClient(target, timeout=15.0) as client:
        tx, rx = resolve_uart_chars(client, False)
        bat = (await client.read_gatt_char(UUID_BATTERY))[0]
        fw = (await client.read_gatt_char(UUID_DIS_FW)).decode(errors="replace").strip()
        hw = (await client.read_gatt_char(UUID_DIS_HW)).decode(errors="replace").strip()

        assembler = CdNotifyAssembler()
        free_bytes: Optional[int] = None

        def on_notify(_sender: int, data: bytearray) -> None:
            nonlocal free_bytes
            for pkt in assembler.push(bytes(data)):
                if pkt[3] == CMD_DIAL_NOTIFY and pkt[5] == 4 and len(pkt) >= 16:
                    free_bytes = struct.unpack(">Q", pkt[8:16])[0]

        await client.start_notify(rx, on_notify)
        await client.write_gatt_char(tx, get_no_value_protocol(CMD_DIAL_NOTIFY, 4), response=False)
        await asyncio.sleep(0.7)
        await client.stop_notify(rx)
        sp = f"{free_bytes / 1024:.1f} KB" if free_bytes is not None else "unknown"
        return f"Connected | HW={hw} | FW={fw} | Battery={bat}% | Free Flash={sp}"


@mcp.tool()
async def ebadge_push_media(
    file_path: str,
    watch_id: int = 1001,
    switch_focus: bool = True,
    force: bool = False,
    address: Optional[str] = None,
) -> str:
    """Push any PNG/JPG (as 240x240 JPEG) or GIF/AVI (as looping MJPEG AVI) to the E-Badge."""
    target = _addr(address)
    p = Path(file_path).expanduser().resolve()
    await cmd_push(
        address=target,
        file_path=p,
        watch_id=watch_id,
        width=240,
        height=240,
        quality=85,
        fps=5,
        max_frames=8,
        chunk_size=5000,
        frag_size=180,
        gap_ms=8,
        switch_after=switch_focus,
        force=force,
        apk_uart=False,
    )
    return f"Pushed {p.name} to watch_id={watch_id} (focused={switch_focus})."


@mcp.tool()
async def ebadge_switch(watch_id: int, address: Optional[str] = None) -> str:
    """Switch the active displayed screen on the E-Badge by watch_id."""
    target = _addr(address)
    async with BleakClient(target, timeout=15.0) as client:
        tx, _ = resolve_uart_chars(client, False)
        await write_fragmented(client, tx, wt3_switch_frame(watch_id))
        await asyncio.sleep(0.3)
    return f"Switched active screen to watch_id={watch_id}."


@mcp.tool()
async def ebadge_flash(address: Optional[str] = None) -> str:
    """Flash the E-Badge screen (Find Device alert)."""
    target = _addr(address)
    async with BleakClient(target, timeout=15.0) as client:
        tx, _ = resolve_uart_chars(client, False)
        await client.write_gatt_char(tx, switch_protocol(CMD_SETTING, 11, 1), response=False)
    return "Sent Find-Device flash."


if __name__ == "__main__":
    mcp.run()
