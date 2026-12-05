# usb-e-marker

A macOS command-line tool that detects and decodes USB-C e-marker chips in connected cables. It reads from the Apple Type-C controller via `ioreg` and displays limited information including:
- USB speed
- power delivery ratings,
- and vendor information.

## What is an E-Marker?

Some USB-C cables rated for higher speeds or power carry a small chip called an e-marker (Electronically Marked cable). It advertises the cable's capabilities to connected devices via USB Power Delivery messaging (SOP'). This tool reads that data and presents it in a human-readable format.

## Features

- Scans all USB-C ports on Apple Silicon Macs
- Detects e-marked cables, unmarked cables, and VCONN-powered devices (VPDs)
- Decodes Cable VDOs for:
  - USB speed (USB 2.0 through USB4 Gen 4 / 80 Gbps), with per-lane rate and lane count
  - VBUS current and voltage ratings
  - Maximum power (up to 240W with EPR)
  - Cable latency (approximate length)
  - Active/optical cable flags, far-end (SOP'') e-marker presence
- **Live link speed** per port: the attached USB device and its negotiated speed,
  and the Thunderbolt/USB4 link (lanes × Gb/s) when one is up
- **Bottleneck verdicts**: tells you whether the cable, the charger or the
  device is what's limiting charging power and data speed
- Full **active cable** decoding (VDO2): lane count, USB4/3.2/2.0 support,
  re-timer vs re-driver, copper vs optical, thermal limits
- Resolves vendor IDs against ~13,800 vendors (usb.ids + the official USB-IF list)
- Supports M1/M2 (`AppleTCControllerType*`) and M3+ (`AppleHPMInterfaceType*`) port controllers
- `--json` output for scripting
- Zero dependencies — uses only Python 3 and macOS `ioreg`

## Usage

```bash
python3 emarker.py          # human-readable report
python3 emarker.py --json   # machine-readable output
python3 emarker.py --watch  # live view — re-prints whenever you plug/unplug
python3 emarker.py --update-ids  # refresh data/usb.ids from usb-ids.gowdy.us
```

### Why isn't my e-marked cable detected?

The Mac can only read a cable's e-marker when it is the **VCONN source** on
that port, i.e. when the Mac is *powering* the far end:

| Setup | E-marker readable? |
|---|---|
| Mac ⇄ cable ⇄ phone / SSD / hub / dock | Yes |
| Mac ⇄ cable ⇄ charger (Mac is charging) | **No** — only the charger can talk to the e-marker |
| Mac ⇄ cable with nothing on the other end | No — the Mac doesn't see a connection at all |
| Mac ⇄ cable ⇄ basic device with no USB-PD (no data, simple 5V sink) | No — macOS only queries the cable once a USB-PD session starts |

When a charger is attached the tool shows the negotiated contract and the
charger's offers instead. If the charger offers more than 3A, the cable is most
likely a 5A e-marked cable (sources may only offer >3A after reading one;
3.25A is reported as "probably" because some 65W chargers offer it regardless).

### Example Output

```
E-Marker USB-C Cable Scanner
════════════════════════════════════════════════════════════
Port 1 (USB-C):  E-MARKED CABLE DETECTED
  Cable Type:     Passive Cable
  Vendor:         not programmed (0x0000) — generic e-marker chip
  USB-IF Cert:    none (XID 0)
  PD Revision:    PD 3.1+ (EPR)
  USB Speed:      USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)
  Power:          5A @ 50V (EPR)  →  240W max
  EPR:            Yes (Extended Power Range, up to 48V)
  Latency:        <10 ns (~1 m)
  VDOs:           0x1C600000  0x00000000  0x00000000  0x000A2643
  USB device:     Xiaomi 14T Pro — USB 2.0 High Speed (480 Mbps)
  Verdict:
    ✓ Cable handles up to 240W (EPR) — it won't limit any USB-C charger.
    ✓ Xiaomi 14T Pro presents itself as a USB 2.0 device, so it (or its
      current mode) limits the link to USB 2.0 High Speed (480 Mbps) —
      not the cable (the cable supports 40 Gbps).

Port 2 (USB-C):  E-MARKED CABLE DETECTED
  Cable Type:     Passive Cable
  Vendor:         not programmed (0x0000) — generic e-marker chip
  USB-IF Cert:    none (XID 0)
  PD Revision:    PD 3.x
  USB Speed:      USB 2.0 only (480 Mbps)
  Power:          5A @ 20V  →  100W max
  Latency:        20–30 ns (~3 m)
  VDOs:           0x18000000  0x00000000  0x00000000  0x00086040
  Verdict:
    ✓ Cable handles up to 100W. Chargers above 100W (EPR, 140W+) would
      be capped at 100W.
    • Cable is USB 2.0-only: fine for charging, but data tops out at
      480 Mbps.
════════════════════════════════════════════════════════════
```

## Vendor database

Vendor names come from two bundled files in `data/`:

| File | Source | Notes |
|---|---|---|
| `usb.ids` | [usb.ids repository](https://usb-ids.gowdy.us/) | Primary source. Refresh with `--update-ids`. Falls back to a system copy (e.g. Homebrew `usbutils`) if missing. |
| `usbif_vendors.tsv` | [USB-IF vendor ID list](https://www.usb.org/getting-vendor-id) | Fills gaps — usb.ids lacks many cable/e-marker makers (Anker, Lintes, Hynetek…). Regenerate with `tools/build_usbif_vendors.py` (needs `pypdf`). |

A Vendor ID of `0x0000` means the e-marker was never programmed (a generic chip),
so it is shown as "not programmed" rather than looked up. The ID is often the
cable's OEM or the e-marker chip maker, not the brand on the box.

## Verification status

Not every feature has been checked against real hardware yet:

| Feature | Status |
|---|---|
| Passive cable decoding (speed, power, EPR, latency, vendor) | ✅ Verified on an M2 Mac with two real cables (240W USB4, 100W USB 2.0) and against public reports |
| Charger detection, 5A inference, power verdicts | ✅ Verified with real 30W and 65W chargers |
| USB device link speed and port mapping | ✅ Verified at USB 2.0 (480 Mbps); 5–10 Gbps links are untested |
| Thunderbolt/USB4 link speed | ⚠️ **Unverified.** Decoded per the Linux `tb_regs.h` lane-adapter encoding; idle values on an M2 match it, but no live link has been observed |
| Active cable decoding (VDO2, VBUS, termination) | ⚠️ **Unverified.** Implemented from the USB PD 3.x spec tables; no real active cable tested |

If you have a Thunderbolt/USB4 device or an active cable, please open an issue with
the output of:

```bash
python3 emarker.py --json
ioreg -r -l -w0 -c IOThunderboltSwitch
ioreg -r -l -w0 -c IOPortTransportComponentCCUSBPDSOPp
```

(Review the `ioreg` output before posting — it can contain device serial numbers.)

## Requirements

- macOS (Apple Silicon / M-series recommended)
- Python 3.9+ (works with the system `/usr/bin/python3`)

## Tests

```bash
python3 -m unittest -v
```

## License

MIT. `data/usb.ids` is distributed under its own terms (GPL-2.0-or-later or
BSD-3-Clause); `data/usbif_vendors.tsv` is derived from USB-IF's public vendor list.

## Contributing

Pull Requests are welcome.