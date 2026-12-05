#!/usr/bin/env python3
"""E-Marker USB-C Cable Detector for macOS (Apple Silicon).

Reads the USB-PD Discover Identity response that macOS caches for each
USB-C port (SOP' = cable near-end e-marker) via `ioreg -a` and decodes it
according to the USB Power Delivery 3.x specification.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import struct
import subprocess
import sys
import textwrap
import time
import urllib.request
from functools import lru_cache
from pathlib import Path

# Port-controller classes differ per Apple Silicon generation.
PORT_CONTROLLER_CLASSES = (
    "AppleTCControllerType10",   # M1 / M2
    "AppleTCControllerType11",   # M2 (MagSafe 3 on some models)
    "AppleHPMInterfaceType10",   # M3+
    "AppleHPMInterfaceType11",
    "AppleHPMInterfaceType12",
    "AppleHPMInterfaceType18",
)

CLASS_PD_PREFIX = "IOPortTransportComponentCCUSBPD"
CLASS_SOP = "IOPortTransportComponentCCUSBPDSOP"             # port partner
CLASS_SOP_PRIME = "IOPortTransportComponentCCUSBPDSOPp"      # cable near end
CLASS_SOP_DPRIME = "IOPortTransportComponentCCUSBPDSOPpp"    # cable far end
CLASS_POWER_SOURCE = "IOPortFeaturePowerSource"

DATA_DIR = Path(__file__).resolve().parent / "data"
USB_IDS_URL = "https://usb-ids.gowdy.us/usb.ids"   # official usb.ids repository
USB_IDS_PATHS = (
    DATA_DIR / "usb.ids",                            # bundled (refresh: --update-ids)
    Path("/opt/homebrew/share/hwdata/usb.ids"),      # Homebrew usbutils
    Path("/usr/local/share/hwdata/usb.ids"),
    Path("/usr/share/hwdata/usb.ids"),
    Path("/usr/share/misc/usb.ids"),
)
USBIF_VENDORS_PATH = DATA_DIR / "usbif_vendors.tsv"  # official USB-IF list (fallback)
USB_IDS_VENDOR_RE = re.compile(r"^([0-9a-fA-F]{4})  (.+)$")

# SOP' ID Header, bits 29:27
PRODUCT_TYPES = {
    3: "Passive Cable",
    4: "Active Cable",
    6: "VCONN-Powered Device",
}

# Cable VDO bits 2:0 — USB Highest Speed. The field encodes the signalling
# generation (rate per lane) only; lane count isn't in it. Full-featured
# passive Type-C cables always carry both lanes, so for them "Gen N" = "Gen N×2".
#   bits: (generation, Gbps per lane, label for a passive two-lane cable)
USB_SPEED = {
    0b000: ("USB 2.0 only", 0.48, "USB 2.0 only (480 Mbps)"),
    0b001: ("USB 3.2 Gen 1", 5, "USB 3.2 Gen 1×2 (10 Gbps: 2 lanes × 5 Gbps)"),
    0b010: ("USB 3.2 / USB4 Gen 2", 10, "USB 3.2 / USB4 Gen 2×2 (20 Gbps: 2 lanes × 10 Gbps)"),
    0b011: ("USB4 Gen 3", 20, "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)"),
    0b100: ("USB4 Gen 4", 40, "USB4 Gen 4 (80 Gbps: 2 lanes × 40 Gbps; 120 Gbps asymmetric)"),
}

# Cable VDO bits 6:5 — VBUS Current Handling
VBUS_CURRENT_A = {0b01: 3, 0b10: 5}

# Cable VDO bits 10:9 — Maximum VBUS Voltage (30V/40V are deprecated)
VBUS_VOLTAGE_V = {0b00: 20, 0b01: 30, 0b10: 40, 0b11: 50}

# Cable VDO bits 19:18 — USB Type-C plug to ...
PLUG_TYPE = {0b10: "USB Type-C", 0b11: "Captive"}

# Cable VDO bits 16:13 — Cable Latency (approximate electrical length).
# Codes 1000b+ mean different things for passive and active cables.
_LATENCY_COMMON = {
    0b0001: "<10 ns (~1 m)",
    0b0010: "10–20 ns (~2 m)",
    0b0011: "20–30 ns (~3 m)",
    0b0100: "30–40 ns (~4 m)",
    0b0101: "40–50 ns (~5 m)",
    0b0110: "50–60 ns (~6 m)",
    0b0111: "60–70 ns (~7 m)",
}
CABLE_LATENCY_PASSIVE = {**_LATENCY_COMMON, 0b1000: ">70 ns (>7 m)"}
CABLE_LATENCY_ACTIVE = {
    **_LATENCY_COMMON,
    0b1000: "~1000 ns (~100 m)",
    0b1001: "~2000 ns (~200 m)",
    0b1010: "~3000 ns (~300 m)",
}

# Active Cable VDO1 bits 12:11 — Cable Termination Type
ACTIVE_TERMINATION = {0b10: "one end active", 0b11: "both ends active"}

# Active Cable VDO2 bits 14:12 — U3/CLd (idle) power
U3_POWER = {
    0b000: ">10 mW", 0b001: "5–10 mW", 0b010: "1–5 mW", 0b011: "0.5–1 mW",
    0b100: "0.2–0.5 mW", 0b101: "50–200 µW", 0b110: "<50 µW",
}

# Thunderbolt/USB4 lane adapter "Current Link Speed" (LANE_ADP_CS_1 bits 19:16,
# same encoding as Linux drivers/thunderbolt/tb_regs.h) → Gb/s per lane.
TB_LINK_SPEED_GBPS = {0x8: 10, 0x4: 20, 0x2: 40}
# "Current Link Width" (enum tb_link_width) → (tx lanes, rx lanes)
TB_LINK_WIDTH = {1: (1, 1), 2: (2, 2), 4: (3, 1), 8: (1, 3)}

# IOUSBHostDevice "Device Speed" (kUSBHostConnectionSpeed*) → bit/s
USB_DEVICE_SPEED_BPS = {0: 1_500_000, 1: 12_000_000, 2: 480_000_000,
                        3: 5_000_000_000, 4: 10_000_000_000, 5: 20_000_000_000}
USB_LINK_NAMES = {
    1_500_000: "USB 1.x Low Speed (1.5 Mbps)",
    12_000_000: "USB 1.x Full Speed (12 Mbps)",
    480_000_000: "USB 2.0 High Speed (480 Mbps)",
    5_000_000_000: "USB 3.2 Gen 1 (5 Gbps)",
    10_000_000_000: "USB 3.2 Gen 2 (10 Gbps)",
    20_000_000_000: "USB 3.2 Gen 2×2 (20 Gbps)",
}

PD_REVISION = {1: "PD 1.0", 2: "PD 2.0", 3: "PD 3.x"}


# ── ioreg access ─────────────────────────────────────────────────────────────

def run_ioreg(cls: str) -> list[dict]:
    """Return the registry subtrees for every service of class `cls`."""
    try:
        result = subprocess.run(
            ["ioreg", "-a", "-r", "-l", "-c", cls],
            capture_output=True, check=False,
        )
    except FileNotFoundError:
        raise SystemExit("Error: `ioreg` not found — this tool only runs on macOS.")
    if not result.stdout.strip():
        return []
    try:
        data = plistlib.loads(result.stdout)
    except Exception:
        return []
    return data if isinstance(data, list) else [data]


def find_port_nodes() -> list[dict]:
    seen, ports = set(), []
    for cls in PORT_CONTROLLER_CLASSES:
        for node in run_ioreg(cls):
            if "PortNumber" not in node:
                continue
            if node.get("PortTypeDescription", "USB-C") != "USB-C":
                continue  # e.g. MagSafe 3 — no e-marker to read
            key = node.get("IORegistryEntryID", id(node))
            if key in seen:
                continue
            seen.add(key)
            ports.append(node)
    return ports


def walk(node: dict):
    yield node
    for child in node.get("IORegistryEntryChildren", []):
        yield from walk(child)


def find_child(node: dict, cls: str) -> dict | None:
    for n in walk(node):
        if n.get("IOObjectClass") == cls:
            return n
    return None


def usb_c_port_number(host_port: dict) -> int | None:
    """Map an XHCI root port to its physical USB-C port number."""
    raw = host_port.get("usb-c-port-number")
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 4:
        return struct.unpack("<I", bytes(raw))[0]
    m = re.search(r"Port-USB-C@(\d+)$", str(host_port.get("UsbIOPort", "")))
    return int(m.group(1)) if m else None


def parse_usb_device(dev: dict) -> dict:
    bps = dev.get("UsbLinkSpeed")
    if not isinstance(bps, int):
        bps = USB_DEVICE_SPEED_BPS.get(dev.get("Device Speed"))
    return {
        "name": (dev.get("USB Product Name") or dev.get("kUSBProductString")
                 or dev.get("IORegistryEntryName")),
        "vendor": dev.get("USB Vendor Name") or dev.get("kUSBVendorString"),
        "link_bps": bps,
        "link": USB_LINK_NAMES.get(bps, f"{bps / 1e9:g} Gbps" if bps else None),
        "bcd_usb": dev.get("bcdUSB"),
    }


def usb_devices_by_port(host_ports: list[dict]) -> dict:
    """{USB-C port number: [devices directly attached to that port]}.

    Hub downstream ports also match AppleUSBHostPort but carry no USB-C
    mapping, so only the first device on the cable is reported — which is
    the link the cable itself carries.
    """
    links: dict = {}
    for hp in host_ports:
        num = usb_c_port_number(hp)
        if num is None:
            continue
        for child in hp.get("IORegistryEntryChildren", []):
            if "UsbLinkSpeed" in child or "idVendor" in child:
                links.setdefault(num, []).append(parse_usb_device(child))
    return links


def decode_tb_link(speed_code, width_code) -> dict | None:
    lane_gbps = TB_LINK_SPEED_GBPS.get(speed_code)
    width = TB_LINK_WIDTH.get(width_code)
    if lane_gbps is None or width is None:
        return None
    tx, rx = width
    total = lane_gbps * max(tx, rx)
    if tx == rx:
        label = f"{total} Gb/s ({tx} lane{'s' if tx > 1 else ''} × {lane_gbps} Gb/s)"
    else:
        label = f"{lane_gbps * tx}/{lane_gbps * rx} Gb/s TX/RX (asymmetric, {lane_gbps} Gb/s lanes)"
    gen = {10: 2, 20: 3, 40: 4}[lane_gbps]
    return {"gen": gen, "lane_gbps": lane_gbps, "tx_lanes": tx, "rx_lanes": rx,
            "total_gbps": total, "label": f"{label}, Gen {gen}"}


def tb_links_by_socket(switch_roots: list[dict]) -> dict:
    """{USB-C port number: raw lane-1 adapter state} from the host routers.

    `ioreg -c IOThunderboltSwitch` also returns downstream (device) routers
    as separate roots; those are nested inside a host router and skipped.
    """
    nested = set()
    for root in switch_roots:
        for n in list(walk(root))[1:]:
            if str(n.get("IOObjectClass", "")).startswith("IOThunderboltSwitch"):
                nested.add(n.get("IORegistryEntryID"))
    links = {}
    for root in switch_roots:
        if root.get("IORegistryEntryID") in nested:
            continue
        for port in root.get("IORegistryEntryChildren", []):
            sock = port.get("Socket ID")
            if sock is None or port.get("Lane", 1) != 1:
                continue
            try:
                num = int(sock)
            except (TypeError, ValueError):
                continue
            device = next((n for n in list(walk(port))[1:]
                           if str(n.get("IOObjectClass", "")).startswith("IOThunderboltSwitch")),
                          None)
            links[num] = {
                "speed_code": port.get("Current Link Speed"),
                "width_code": port.get("Current Link Width"),
                "device": ((device or {}).get("Device Model Name")
                           or (device or {}).get("Device Vendor Name")),
            }
    return links


def node_props(node: dict) -> dict:
    """PD identity fields live in the node's "Metadata" dict on most macOS
    versions, and as top-level properties on others — merge both."""
    props = dict(node.get("Metadata") or {})
    for k, v in node.items():
        if k not in ("Metadata", "IORegistryEntryChildren"):
            props.setdefault(k, v)
    return props


# ── VDO decoding (USB PD 3.x) ────────────────────────────────────────────────

def vdo_to_int(raw) -> int | None:
    """ioreg stores each VDO as 4 raw bytes in little-endian order."""
    if isinstance(raw, int):
        return raw & 0xFFFFFFFF
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 4:
        return struct.unpack("<I", bytes(raw))[0]
    return None


def decode_id_header(vdo: int) -> dict:
    return {
        "usb_host": bool(vdo >> 31 & 1),
        "usb_device": bool(vdo >> 30 & 1),
        "product_type": vdo >> 27 & 0b111,
        "modal_operation": bool(vdo >> 26 & 1),
        "vendor_id": vdo & 0xFFFF,
    }


def decode_product_vdo(vdo: int) -> dict:
    return {"product_id": vdo >> 16 & 0xFFFF, "bcd_device": vdo & 0xFFFF}


def usb_speed_info(speed_bits: int, lanes: int | None) -> dict:
    """Label the cable's USB speed. `lanes` is 2 for passive cables, comes
    from VDO2 for active cables, and is None when unknown."""
    entry = USB_SPEED.get(speed_bits)
    if entry is None:
        return {"usb_speed": f"Reserved (0b{speed_bits:03b})",
                "usb_lane_gbps": None, "usb_max_gbps": None}
    gen, lane_gbps, two_lane_label = entry
    if speed_bits == 0b000:
        return {"usb_speed": two_lane_label, "usb_lane_gbps": None, "usb_max_gbps": lane_gbps}
    if lanes == 2:
        return {"usb_speed": two_lane_label, "usb_lane_gbps": lane_gbps,
                "usb_max_gbps": 2 * lane_gbps}
    if lanes == 1:
        return {"usb_speed": f"{gen}×1 ({lane_gbps:g} Gbps, single lane)",
                "usb_lane_gbps": lane_gbps, "usb_max_gbps": lane_gbps}
    return {"usb_speed": f"{gen} ({lane_gbps:g} Gbps per lane)",
            "usb_lane_gbps": lane_gbps, "usb_max_gbps": None}


def decode_cable_vdo(vdo: int, passive: bool = True, lanes: int | None = None) -> dict:
    """Decode a Passive Cable VDO / Active Cable VDO1.

    Speed, current, voltage, latency and plug share bit positions in both
    layouts; bits 3, 4, 7, 8 and 11–12 differ and are decoded for active only.
    """
    speed_bits = vdo & 0b111
    current_bits = vdo >> 5 & 0b11
    voltage_bits = vdo >> 9 & 0b11
    plug_bits = vdo >> 18 & 0b11
    latency_bits = vdo >> 13 & 0xF

    # Active cables may not carry VBUS at all (then the current field is ignored).
    vbus_through = True if passive else bool(vdo >> 4 & 1)
    current_a = VBUS_CURRENT_A.get(current_bits) if vbus_through else None
    voltage_v = VBUS_VOLTAGE_V[voltage_bits]
    epr = bool(vdo >> 17 & 1)

    # SPR tops out at 20V. EPR cables are marked 50V but EPR sources max at 48V.
    # The deprecated 30V/40V markings must be treated as 20V.
    if current_a is None:
        max_power_w = None
    elif voltage_v == 50:
        max_power_w = 48 * current_a
    else:
        max_power_w = 20 * current_a

    result = {
        "hw_version": vdo >> 28 & 0xF,
        "fw_version": vdo >> 24 & 0xF,
        "vdo_version": vdo >> 21 & 0b111,
        **usb_speed_info(speed_bits, 2 if passive else lanes),
        "vbus_through_cable": vbus_through,
        "current_a": current_a,
        "voltage_v": voltage_v,
        "epr_capable": epr,
        "max_power_w": max_power_w,
        "plug_type": PLUG_TYPE.get(plug_bits),
        "latency": (CABLE_LATENCY_PASSIVE if passive else CABLE_LATENCY_ACTIVE).get(latency_bits),
    }
    if not passive:
        sbu_supported = not (vdo >> 8 & 1)          # inverted: 0 = supported
        result.update({
            "termination": ACTIVE_TERMINATION.get(vdo >> 11 & 0b11),
            "sbu_supported": sbu_supported,
            "sbu_active": bool(vdo >> 7 & 1) if sbu_supported else None,
            "sop_pp_controller": bool(vdo >> 3 & 1),
        })
    return result


def decode_active_vdo2(vdo: int) -> dict:
    """Active Cable VDO2 (PD 3.x Table 6-44). The USB4 / USB 3.2 / USB 2.0
    "Supported" bits are inverted in the spec: 0 = supported."""
    return {
        "max_operating_temp_c": vdo >> 24 & 0xFF,
        "shutdown_temp_c": vdo >> 16 & 0xFF,
        "u3_power": U3_POWER.get(vdo >> 12 & 0b111),
        "u3_to_u0_via_u3s": bool(vdo >> 11 & 1),
        "physical_connection": "optical" if vdo >> 10 & 1 else "copper",
        "active_element": "re-timer" if vdo >> 9 & 1 else "re-driver",
        "usb4_supported": not (vdo >> 8 & 1),
        "usb2_hub_hops": vdo >> 6 & 0b11,
        "usb2_supported": not (vdo >> 5 & 1),
        "usb32_supported": not (vdo >> 4 & 1),
        "lanes": 2 if vdo >> 3 & 1 else 1,
        "optically_isolated": bool(vdo >> 2 & 1),
        "usb_gen2_plus": bool(vdo & 1),
    }


# ── Port model ───────────────────────────────────────────────────────────────

def pd_revision_str(spec_rev: int | None, epr: bool = False) -> str | None:
    """The PD header only carries the major revision (3 = "3.x"). EPR cable
    marking was introduced in PD 3.1, so an EPR-capable cable is 3.1 or later."""
    if epr and spec_rev in (3, None):
        return "PD 3.1+ (EPR)"
    return PD_REVISION.get(spec_rev)


def parse_identity(node: dict) -> dict:
    """Build an identity record from an SOP'/SOP'' registry node.

    Apple's pre-parsed fields win; the raw VDOs fill in anything missing.
    VDO order (Discover Identity ACK): ID Header, Cert Stat, Product,
    then product-type VDO(s) — for cables the Cable VDO is at index 3.
    """
    p = node_props(node)
    vdos = [v for v in (vdo_to_int(r) for r in p.get("VDOs") or []) if v is not None]

    ident = {
        "spec_revision": p.get("Specification Revision"),
        "product_type_num": p.get("Product Type"),
        "product_type": p.get("Product Type Description"),
        "vendor_id": p.get("Vendor ID"),
        "product_id": p.get("Product ID"),
        "bcd_device": p.get("bcdDevice"),
        "vdos": vdos,
        "cable": None,
        # Cert Stat VDO: USB-IF XID, 0 = not certified / not programmed
        "usb_if_xid": vdos[1] if len(vdos) >= 2 else None,
    }

    if len(vdos) >= 1:
        hdr = decode_id_header(vdos[0])
        if ident["product_type_num"] is None:
            ident["product_type_num"] = hdr["product_type"]
        if ident["vendor_id"] is None:
            ident["vendor_id"] = hdr["vendor_id"]
    if len(vdos) >= 3:
        prod = decode_product_vdo(vdos[2])
        if ident["product_id"] is None:
            ident["product_id"] = prod["product_id"]
        if ident["bcd_device"] is None:
            ident["bcd_device"] = prod["bcd_device"]
    if not ident["product_type"]:
        ident["product_type"] = PRODUCT_TYPES.get(ident["product_type_num"])
    ident["vendor_name"] = lookup_vendor(ident["vendor_id"])

    # Active cables (VDO1 version 1.3) add a second product-type VDO at index 4.
    ident["active_vdo2"] = None
    if ident["product_type_num"] == 4 and len(vdos) >= 5:
        ident["active_vdo2"] = decode_active_vdo2(vdos[4])

    if ident["product_type_num"] in (3, 4) and len(vdos) >= 4:
        passive = ident["product_type_num"] == 3
        lanes = ident["active_vdo2"]["lanes"] if ident["active_vdo2"] else None
        ident["cable"] = decode_cable_vdo(vdos[3], passive=passive, lanes=lanes)

    epr = bool(ident["cable"] and ident["cable"]["epr_capable"])
    ident["pd_revision"] = pd_revision_str(ident["spec_revision"], epr)

    return ident


def parse_power_option(opt: dict) -> dict:
    """Normalise one IOPortFeaturePowerSourceOption* dict (fixed or PPS/AVS)."""
    kind = str(opt.get("Class", "")).replace("IOPortFeaturePowerSourceOption", "") or "Fixed"
    v = opt.get("Voltage (mV)")
    v_min, v_max = opt.get("Min Voltage (mV)"), opt.get("Max Voltage (mV)")
    return {
        "kind": kind,
        "voltage_mv": v,
        "min_voltage_mv": v_min if v is None else None,
        "max_voltage_mv": v_max if v is None else None,
        "current_ma": opt.get("Max Current (mA)"),
        "power_mw": opt.get("Max Power (mW)"),
    }


def parse_charger(node: dict) -> dict | None:
    """Return the negotiated USB-PD source (charger) feeding this port, if any.

    A `WinningPowerSourceOption` means the Mac negotiated a PD contract as the
    power *sink* on this port.
    """
    for n in walk(node):
        if n.get("IOObjectClass") != CLASS_POWER_SOURCE:
            continue
        winning = n.get("WinningPowerSourceOption")
        if not winning:
            continue
        options = [parse_power_option(o) for o in n.get("PowerSourceOptions") or []]
        options.sort(key=lambda o: (o["voltage_mv"] or o["max_voltage_mv"] or 0))
        return {"options": options, "contract": parse_power_option(winning)}
    return None


# ── Diagnosis ────────────────────────────────────────────────────────────────

def verdict(topic: str, level: str, text: str) -> dict:
    """level: "ok" (not a bottleneck), "limit" (is a bottleneck), "info"."""
    return {"topic": topic, "level": level, "text": text}


def assess_power(port: dict, cable: dict | None) -> list[dict]:
    ch = port["charger"]
    if ch:
        out = []
        pmax = max((o["power_mw"] or 0 for o in ch["options"]), default=0) / 1000
        contract_w = (ch["contract"]["power_mw"] or 0) / 1000
        pmax = pmax or contract_w
        has_20v_3a = any(o["voltage_mv"] == 20000 and (o["current_ma"] or 0) >= 3000
                         for o in ch["options"])
        inferred = port["inferred_5a_cable"]
        if inferred == "yes":
            out.append(verdict("power", "ok",
                f"Charger offers {pmax:g}W using more than 3A, which it may only do over a "
                "5A cable — the cable isn't limiting charging."))
        elif inferred == "likely":
            out.append(verdict("power", "ok",
                f"Charger offers {port['charger_max_ma'] / 1000:g}A, so the cable is probably "
                "5A-rated and isn't limiting charging."))
        elif has_20v_3a:
            out.append(verdict("power", "info",
                "Charger tops out at 20V × 3A = 60W. If it's rated above 60W, the cable "
                "(3A or unmarked) is what's capping it — a 5A e-marked cable would allow more."))
        elif pmax:
            out.append(verdict("power", "ok",
                f"Charging is limited by the charger itself (max {pmax:g}W) — any USB-C "
                "cable can carry that."))
        if contract_w and pmax and contract_w < pmax - 0.5:
            out.append(verdict("power", "info",
                f"The Mac negotiated {contract_w:g}W of the {pmax:g}W on offer."))
        return out

    if not cable:
        return []
    w = cable["max_power_w"]
    if not cable["vbus_through_cable"]:
        return [verdict("power", "limit",
                        "This cable doesn't carry power (no VBUS) — it can't charge anything.")]
    if w is None:
        return [verdict("power", "info",
                        "Cable advertises no current rating; every USB-C cable must handle 3A, "
                        "so plan on 60W max.")]
    if w >= 240:
        return [verdict("power", "ok", "Cable handles up to 240W (EPR) — it won't limit any "
                                       "USB-C charger.")]
    if w >= 100:
        return [verdict("power", "ok", "Cable handles up to 100W. Chargers above 100W "
                                       "(EPR, 140W+) would be capped at 100W.")]
    return [verdict("power", "limit", f"Cable handles {w}W max (3A). Chargers above {w}W "
                                      f"will be capped at {w}W with this cable.")]


def assess_data(port: dict, cable: dict | None) -> list[dict]:
    cmax = cable["usb_max_gbps"] if cable else None
    usb2_cable = cmax is not None and cmax < 1
    tb = port["tb_link"]
    if tb:
        link = tb["total_gbps"]
        if cmax is None:
            return [verdict("data", "info", f"Thunderbolt/USB4 link up at {link} Gb/s.")]
        if link > cmax:
            return [verdict("data", "info",
                f"Thunderbolt link ({link} Gb/s) is faster than the cable's USB rating "
                f"({cmax:g} Gbps) — normal for Thunderbolt 3 cables, which certify "
                "Thunderbolt speed separately.")]
        if link == cmax:
            return [verdict("data", "ok", f"Link runs at the cable's full {link} Gb/s.")]
        return [verdict("data", "ok",
            f"Link at {link} Gb/s; the cable supports {cmax:g} Gbps — the host or device "
            "is the limit, not the cable.")]

    devs = [d for d in port["usb_devices"] if d["link_bps"]]
    if devs:
        d = max(devs, key=lambda d: d["link_bps"])
        name, bps, link_gbps = d["name"] or "Device", d["link_bps"], d["link_bps"] / 1e9
        if bps >= 5e9:
            if cmax is None:
                return [verdict("data", "ok",
                                f"{name} linked at {d['link']} — the cable handles at least that.")]
            if link_gbps >= cmax:
                return [verdict("data", "ok",
                                f"{name} linked at {d['link']} — the cable's full speed.")]
            return [verdict("data", "ok",
                f"{name} linked at {d['link']}; the cable supports {cmax:g} Gbps — the "
                "device is the limit, not the cable.")]
        bcd = d["bcd_usb"]
        if usb2_cable:
            return [verdict("data", "limit",
                f"Cable is USB 2.0-only, so {name} is stuck at {d['link']}. Use a USB 3 or "
                "USB4 cable for faster transfers.")]
        if isinstance(bcd, int) and bcd < 0x0210:
            tail = f" (the cable supports {cmax:g} Gbps)" if cmax else ""
            return [verdict("data", "ok",
                f"{name} presents itself as a USB {bcd >> 8:x}.{bcd >> 4 & 0xF:x} device, so "
                f"it (or its current mode) limits the link to {d['link']} — not the "
                f"cable{tail}.")]
        if cmax and cmax >= 5:
            return [verdict("data", "ok",
                f"{name} linked at USB 2.0 although the cable supports {cmax:g} Gbps — the "
                "device (or its mode, e.g. phone file transfer) is the limit.")]
        return [verdict("data", "info",
            f"{name} linked at USB 2.0. If it supports USB 3, the cable may be "
            "USB 2.0-only — unmarked cables often are.")]

    if usb2_cable:
        return [verdict("data", "info",
                        "Cable is USB 2.0-only: fine for charging, but data tops out at 480 Mbps.")]
    return []


def assess(port: dict) -> list[dict]:
    if not port["connection_active"]:
        return []
    em = port["emarker"]
    if em and em["product_type_num"] == 6:
        return []  # VCONN-powered device, not a cable
    cable = em["cable"] if em else None
    return assess_power(port, cable) + assess_data(port, cable)


def parse_port(node: dict, usb_devices: list | None = None, tb_raw: dict | None = None) -> dict:
    sop_p = find_child(node, CLASS_SOP_PRIME)
    sop_pp = find_child(node, CLASS_SOP_DPRIME)
    sop = find_child(node, CLASS_SOP)
    charger = parse_charger(node)
    max_ma = max((o["current_ma"] or 0 for o in charger["options"]), default=0) if charger else 0
    transports = list(node.get("TransportsActive") or [])

    # Lane adapters always report a speed/width, even idle — only trust them
    # while the port actually has a Thunderbolt/USB4 (CIO) link up.
    tb_link = None
    if tb_raw and "CIO" in transports:
        tb_link = decode_tb_link(tb_raw.get("speed_code"), tb_raw.get("width_code"))
        if tb_link:
            tb_link["device"] = tb_raw.get("device")

    port = {
        "number": node.get("PortNumber"),
        "type": node.get("PortTypeDescription") or "USB-C",
        "connection_active": bool(node.get("ConnectionActive")),
        "active_cable": bool(node.get("ActiveCable")),
        "optical_cable": bool(node.get("OpticalCable")),
        "transports_active": list(node.get("TransportsActive") or []),
        "connect_string": node.get("IOAccessoryUSBConnectString"),
        "emarker": parse_identity(sop_p) if sop_p else None,
        "far_end_emarker": sop_pp is not None,
        "partner_pd_revision": (sop or {}).get("Specification Revision"),
        # macOS only creates the CC/USB-PD component nodes once PD traffic happens.
        "pd_active": any(str(n.get("IOObjectClass", "")).startswith(CLASS_PD_PREFIX)
                         for n in walk(node)),
        "data_transports": [t for t in transports if t != "CC"],
        "mac_is_sink": charger is not None,
        "charger": charger,
        # A source may only offer >3A after reading a 5A e-marker in the cable.
        # 3.25A is borderline: some 65W chargers advertise it regardless.
        "inferred_5a_cable": ("yes" if max_ma >= 3500 else
                              "likely" if max_ma > 3000 else None),
        "charger_max_ma": max_ma or None,
        "usb_devices": list(usb_devices or []),
        "tb_link": tb_link,
    }
    port["verdicts"] = assess(port)
    return port


def parse_ports(port_nodes: list[dict], usb_links: dict | None = None,
                tb_links: dict | None = None) -> list[dict]:
    usb_links, tb_links = usb_links or {}, tb_links or {}
    ports = [parse_port(n, usb_links.get(n.get("PortNumber")), tb_links.get(n.get("PortNumber")))
             for n in port_nodes]
    return sorted(ports, key=lambda p: (p["number"] is None, p["number"] or 0))


def scan() -> list[dict]:
    return parse_ports(find_port_nodes(),
                       usb_devices_by_port(run_ioreg("AppleUSBHostPort")),
                       tb_links_by_socket(run_ioreg("IOThunderboltSwitch")))


# ── Output ───────────────────────────────────────────────────────────────────

def parse_usb_ids(text: str) -> dict:
    """Vendor lines in usb.ids look like `05ac  Apple, Inc.` (no indent)."""
    vendors = {}
    for line in text.splitlines():
        if line.startswith("C "):
            break  # device-class section follows the vendor list
        m = USB_IDS_VENDOR_RE.match(line)
        if m:
            vendors[int(m.group(1), 16)] = m.group(2).strip()
    return vendors


def parse_usbif_tsv(text: str) -> dict:
    vendors = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and "\t" in line:
            vid, name = line.split("\t", 1)
            vendors[int(vid, 16)] = name.strip()
    return vendors


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


@lru_cache(maxsize=None)
def vendor_db() -> dict:
    """usb.ids names first; USB-IF's official list fills the (many) gaps."""
    db = {}
    text = _read(USBIF_VENDORS_PATH)
    if text:
        db.update(parse_usbif_tsv(text))
    for path in USB_IDS_PATHS:
        text = _read(path)
        if text:
            db.update(parse_usb_ids(text))
            break
    return db


def lookup_vendor(vid: int | None) -> str | None:
    # VID 0 means "not programmed" on e-markers, not USB-IF itself.
    if not vid:
        return None
    return vendor_db().get(vid)


def vendor_name(vid: int) -> str:
    name = lookup_vendor(vid)
    return f"{name} (0x{vid:04X})" if name else f"0x{vid:04X} (unknown vendor)"


def update_usb_ids() -> int:
    dest = USB_IDS_PATHS[0]
    print(f"Downloading {USB_IDS_URL} ...")
    try:
        with urllib.request.urlopen(USB_IDS_URL, timeout=60) as resp:
            data = resp.read()
    except OSError as e:
        print(f"Error: download failed: {e}", file=sys.stderr)
        return 1
    text = data.decode("utf-8", errors="replace")
    version = next((l.split(":", 1)[1].strip() for l in text.splitlines()[:30]
                    if l.startswith("# Version:")), None)
    if not version or len(parse_usb_ids(text)) < 1000:
        print("Error: downloaded file doesn't look like usb.ids — not saved.", file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    print(f"Saved usb.ids version {version} to {dest}")
    return 0


def row(label: str, value) -> None:
    print(f"  {label + ':':<16}{value}")


def fmt_option(o: dict) -> str:
    if o["voltage_mv"] is not None:
        volts = f"{o['voltage_mv'] / 1000:g}V"
    elif o["min_voltage_mv"] is not None and o["max_voltage_mv"] is not None:
        volts = f"{o['min_voltage_mv'] / 1000:g}–{o['max_voltage_mv'] / 1000:g}V"
    else:
        volts = "?V"
    amps = f"{o['current_ma'] / 1000:g}A" if o["current_ma"] is not None else "?A"
    watts = f" ({o['power_mw'] / 1000:g}W)" if o["power_mw"] else ""
    kind = f" {o['kind']}" if o["kind"] != "Fixed" else ""
    return f"{volts} {amps}{watts}{kind}"


def print_charger(port: dict) -> None:
    ch = port["charger"]
    if not ch:
        return
    row("Charging from", f"{fmt_option(ch['contract'])}  (negotiated)")
    if ch["options"]:
        row("Charger offers", ", ".join(fmt_option(o) for o in ch["options"]))


def note(*lines: str) -> None:
    for line in lines:
        print(f"  {line}" if line else "")


VERDICT_MARK = {"ok": "✓", "limit": "⚠", "info": "•"}


def print_link(port: dict) -> None:
    tb = port["tb_link"]
    if tb:
        dev = f" — {tb['device']}" if tb.get("device") else ""
        row("TB/USB4 link", f"{tb['label']}{dev}")
    for d in port["usb_devices"]:
        row("USB device", f"{d['name'] or 'Unknown device'} — {d['link'] or 'unknown speed'}")
    others = [t for t in port["data_transports"] if t != "CIO" or not tb]
    if others and not port["usb_devices"] and not tb:
        row("Transports", ", ".join(others))
    elif "DisplayPort" in others:
        row("DisplayPort", "Alt Mode active")


def print_verdicts(port: dict) -> None:
    if not port["verdicts"]:
        return
    print("  Verdict:")
    for v in port["verdicts"]:
        # Keep numbers glued to their units when wrapping (NBSP isn't a break point).
        text = re.sub(r"(\d) (Mbps|Gbps|Gb/s)", "\\1\u00a0\\2", v["text"])
        lines = textwrap.wrap(text, width=66)
        print(f"    {VERDICT_MARK[v['level']]} {lines[0]}")
        for line in lines[1:]:
            print(f"      {line}")


def print_port(port: dict) -> None:
    head = f"Port {port['number']} ({port['type']}):"

    if not port["connection_active"]:
        print(f"{head}  Nothing detected")
        note("(A cable with nothing plugged into its other end is invisible to",
             " the Mac — attach a device at the far end.)")
        return

    em = port["emarker"]
    if em is not None:
        print_emarker(port, em)
        print_link(port)
        print_verdicts(port)
        return

    notes: tuple = ()
    if port["mac_is_sink"]:
        print(f"{head}  Charger connected — e-marker not readable from the Mac")
        print_charger(port)
        notes = ("Why: while the Mac is *charging* on this port, the charger supplies",
                 "VCONN and is the only side allowed to talk to the cable's e-marker",
                 "(SOP'). macOS never sees it, so no tool on the Mac can read it here.",
                 "",
                 "To read the e-marker: unplug the charger and connect this cable",
                 "between the Mac and a device the Mac powers (phone, SSD, hub, dock),",
                 "then run again — or use --watch and swap cables live.")
    elif not port["pd_active"]:
        print(f"{head}  Connected — but no USB-PD session, cable not queried")
        row("Far end", "basic Type-C device (no USB-PD"
            + (")" if port["data_transports"] else ", no USB data)"))
        notes = ("Why: macOS asks the cable for its e-marker only after a USB-PD",
                 "conversation starts. The device on the other end didn't start one,",
                 "so the e-marker was never read — this says nothing about the cable.",
                 "",
                 "Try a far-end device that negotiates USB-PD: a USB-C iPhone/iPad,",
                 "Android phone, USB-C SSD, hub/dock, monitor, or another Mac.")
    else:
        print(f"{head}  Connected — no e-marker reported")
        pd = PD_REVISION.get(port["partner_pd_revision"])
        if pd:
            row("Partner", f"USB-PD device ({pd})")
        notes = ("(The Mac talked USB-PD with the far end but the cable didn't answer:",
                 " likely an unmarked cable. Re-run in a few seconds to be sure.)")
    if port["active_cable"]:
        row("Note", "Active cable reported")
    if port["optical_cable"]:
        row("Note", "Optical cable reported")
    print_link(port)
    print_verdicts(port)
    if notes:
        print()
        note(*notes)


def print_emarker(port: dict, em: dict) -> None:
    head = f"Port {port['number']} ({port['type']}):"
    is_vpd = em["product_type_num"] == 6
    print(f"{head}  {'VCONN-POWERED DEVICE' if is_vpd else 'E-MARKED CABLE DETECTED'}")

    if em["product_type"]:
        row("Device Type" if is_vpd else "Cable Type", em["product_type"])
    if port["optical_cable"]:
        row("Optical Cable", "Yes")
    if em["vendor_id"]:
        row("Vendor", vendor_name(em["vendor_id"]))
    elif em["vendor_id"] == 0:
        row("Vendor", "not programmed (0x0000) — generic e-marker chip")
    if em["product_id"]:
        row("Product ID", f"0x{em['product_id']:04X}")
    if em["bcd_device"]:
        row("bcdDevice", f"0x{em['bcd_device']:04X}")
    if em["usb_if_xid"] is not None:
        row("USB-IF Cert", f"XID {em['usb_if_xid']}" if em["usb_if_xid"] else "none (XID 0)")
    if em["pd_revision"]:
        row("PD Revision", em["pd_revision"])

    cable = em["cable"]
    if is_vpd:
        if port["transports_active"]:
            row("Transports", ", ".join(port["transports_active"]))
        cs = port["connect_string"]
        if cs and cs != "None":
            row("Connect Type", cs)
    elif cable:
        row("USB Speed", cable["usb_speed"])
        if not cable["vbus_through_cable"]:
            row("Power", "VBUS not carried — data-only cable")
        elif cable["current_a"] is None:
            row("Power", "USB-C default (no higher current rating)")
        else:
            epr = " (EPR)" if cable["voltage_v"] == 50 else ""
            row("Power", f"{cable['current_a']}A @ {cable['voltage_v']}V{epr}"
                         f"  →  {cable['max_power_w']}W max")
        if cable["epr_capable"]:
            row("EPR", "Yes (Extended Power Range, up to 48V)")
        if cable["latency"]:
            row("Latency", cable["latency"])
        v2 = em.get("active_vdo2")
        if v2:
            iso = ", optically isolated" if v2["optically_isolated"] else ""
            row("Active element", f"{v2['active_element']}, {v2['physical_connection']}{iso}")
            protocols = [name for name, ok in (("USB4", v2["usb4_supported"]),
                                               ("USB 3.2", v2["usb32_supported"]),
                                               ("USB 2.0", v2["usb2_supported"])) if ok]
            row("Protocols", ", ".join(protocols) or "none reported")
            if v2["max_operating_temp_c"] or v2["shutdown_temp_c"]:
                row("Thermal", f"max {v2['max_operating_temp_c']}°C, "
                               f"shutdown {v2['shutdown_temp_c']}°C")
            if v2["u3_power"]:
                row("Idle power", f"{v2['u3_power']} (U3/CLd)")
        elif em["product_type_num"] == 4:
            row("Note", "Active cable without VDO2 — lane count unknown")
        if cable.get("termination"):
            row("Termination", cable["termination"])
    elif em["product_type_num"] in (3, 4):
        row("Note", "Cable VDO not reported — speed/power unknown")

    print_charger(port)
    if port["far_end_emarker"]:
        row("Far-end chip", "Yes (SOP'')")
    elif cable and cable.get("sop_pp_controller"):
        row("Far-end chip", "Yes (SOP'' controller, not queried)")
    if em["vdos"]:
        row("VDOs", "  ".join(f"0x{v:08X}" for v in em["vdos"]))


def print_report(ports: list[dict]) -> None:
    sep = "═" * 60
    print()
    print("E-Marker USB-C Cable Scanner")
    print(sep)
    if not ports:
        print("  No USB-C port controllers found (Apple Silicon Mac required).")
    for i, port in enumerate(ports):
        if i:
            print()
        print_port(port)
    print(sep)
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Detect and decode USB-C cable e-markers on macOS.")
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--watch", action="store_true",
                    help="keep scanning and reprint whenever a port changes (Ctrl-C to stop)")
    ap.add_argument("--update-ids", action="store_true",
                    help=f"download the latest usb.ids vendor database to {USB_IDS_PATHS[0]}")
    args = ap.parse_args(argv)

    if args.update_ids:
        return update_usb_ids()

    if sys.platform != "darwin":
        print("Error: this tool only runs on macOS.", file=sys.stderr)
        return 1

    def render(ports: list[dict]) -> None:
        if args.json:
            print(json.dumps(ports, indent=2, ensure_ascii=False))
        else:
            print_report(ports)

    if not args.watch:
        render(scan())
        return 0

    print("Watching USB-C ports — plug/unplug cables now. Ctrl-C to stop.")
    last = None
    try:
        while True:
            ports = scan()
            if ports != last:
                print(time.strftime("[%H:%M:%S]"), end="")
                render(ports)
                last = ports
            time.sleep(1)
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
