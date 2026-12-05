"""Tests for emarker.py — run with: python3 -m unittest -v

VDO fixtures are real Discover Identity responses from publicly reported
cables (WhatCable issues #35 / #111 and flaviocopes.com/whatcable).
"""

import io
import plistlib
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import emarker


def le(vdo: int) -> bytes:
    """Encode a VDO the way ioreg stores it (little-endian raw bytes)."""
    return struct.pack("<I", vdo)


def sopp_node(vdos, **meta):
    return {
        "IOObjectClass": emarker.CLASS_SOP_PRIME,
        "Specification Revision": 3,
        "Metadata": {"VDOs": [le(v) for v in vdos], **meta},
    }


def port_node(number, connected=True, children=()):
    return {
        "IOObjectClass": "AppleTCControllerType10",
        "PortNumber": number,
        "PortTypeDescription": "USB-C",
        "ConnectionActive": connected,
        "ActiveCable": False,
        "OpticalCable": False,
        "TransportsActive": ["CC"],
        "IORegistryEntryChildren": [
            {"IOObjectClass": "IOPortTransportStateCC",
             "IORegistryEntryChildren": list(children)},
        ],
    }


class VdoByteOrder(unittest.TestCase):
    def test_ioreg_bytes_are_little_endian(self):
        # ioreg text shows <40460a00>; the VDO value is 0x000A4640
        self.assertEqual(emarker.vdo_to_int(bytes.fromhex("40460a00")), 0x000A4640)

    def test_bad_input(self):
        self.assertIsNone(emarker.vdo_to_int(b"\x00\x01"))
        self.assertIsNone(emarker.vdo_to_int("nope"))


class DecodeCableVdo(unittest.TestCase):
    def test_240w_usb4_gen3_passive(self):
        c = emarker.decode_cable_vdo(0x110A2E43)
        self.assertEqual(c["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")
        self.assertEqual(c["current_a"], 5)
        self.assertEqual(c["voltage_v"], 50)
        self.assertTrue(c["epr_capable"])
        self.assertEqual(c["max_power_w"], 240)
        self.assertEqual(c["plug_type"], "USB Type-C")
        self.assertEqual(c["latency"], "<10 ns (~1 m)")

    def test_240w_usb2_charging_cable(self):
        c = emarker.decode_cable_vdo(0x000A4640)
        self.assertEqual(c["usb_speed"], "USB 2.0 only (480 Mbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 50, 240))

    def test_100w_gen2_2m(self):
        c = emarker.decode_cable_vdo(0x3208485A)
        self.assertEqual(c["usb_speed"], "USB 3.2 / USB4 Gen 2×2 (20 Gbps: 2 lanes × 10 Gbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 20, 100))
        self.assertFalse(c["epr_capable"])
        self.assertEqual(c["latency"], "10–20 ns (~2 m)")

    def test_lane_fields_passive(self):
        c = emarker.decode_cable_vdo(0x110A2E43)
        self.assertEqual((c["usb_lane_gbps"], c["usb_max_gbps"]), (20, 40))

    def test_active_cable_does_not_assume_two_lanes(self):
        c = emarker.decode_cable_vdo(0x110A2E43, passive=False)
        self.assertEqual(c["usb_speed"], "USB4 Gen 3 (20 Gbps per lane)")
        self.assertIsNone(c["usb_max_gbps"])

    def test_gen4(self):
        c = emarker.decode_cable_vdo(0b100)
        self.assertTrue(c["usb_speed"].startswith("USB4 Gen 4 (80 Gbps"))
        self.assertEqual(c["usb_max_gbps"], 80)

    def test_reserved_speed(self):
        self.assertEqual(emarker.decode_cable_vdo(0b111)["usb_speed"], "Reserved (0b111)")

    def test_3a_spr(self):
        c = emarker.decode_cable_vdo(0b01 << 5)
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (3, 20, 60))

    def test_deprecated_voltage_counts_as_20v(self):
        c = emarker.decode_cable_vdo(0b10 << 5 | 0b01 << 9)  # 5A, "30V"
        self.assertEqual(c["max_power_w"], 100)

    def test_default_current(self):
        c = emarker.decode_cable_vdo(0)
        self.assertIsNone(c["current_a"])
        self.assertIsNone(c["max_power_w"])


class ParseIdentity(unittest.TestCase):
    VDOS = [0x1860291A, 0x0000219C, 0x84870200, 0x110A2E43]

    def test_metadata_fields_and_cable_vdo_index(self):
        node = sopp_node(self.VDOS, **{
            "Product Type": 3, "Product Type Description": "Passive Cable",
            "Vendor ID": 10522, "Product ID": 33927, "bcdDevice": 0x0200,
        })
        ident = emarker.parse_identity(node)
        self.assertEqual(ident["vendor_id"], 0x291A)
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["spec_revision"], 3)
        self.assertEqual(ident["cable"]["max_power_w"], 240)

    def test_falls_back_to_vdos_when_apple_fields_missing(self):
        ident = emarker.parse_identity(sopp_node(self.VDOS))
        self.assertEqual(ident["product_type_num"], 3)
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["vendor_id"], 0x291A)
        self.assertEqual(ident["product_id"], 0x8487)

    def test_active_cable_uses_vdo1_not_last(self):
        vdo2 = 0xFFFFFFFF
        hdr = (4 << 27) | 0x2B1D
        ident = emarker.parse_identity(sopp_node([hdr, 0, 0, 0x3208485A, vdo2]))
        self.assertEqual(ident["product_type"], "Active Cable")
        # VDO2 0xFFFFFFFF has the "two lanes" bit set.
        self.assertEqual(ident["cable"]["usb_speed"],
                         "USB 3.2 / USB4 Gen 2×2 (20 Gbps: 2 lanes × 10 Gbps)")

    def test_active_cable_without_vdo2_reports_per_lane(self):
        hdr = (4 << 27) | 0x2B1D
        ident = emarker.parse_identity(sopp_node([hdr, 0, 0, 0x3208485A]))
        self.assertIsNone(ident["active_vdo2"])
        self.assertEqual(ident["cable"]["usb_speed"], "USB 3.2 / USB4 Gen 2 (10 Gbps per lane)")
        self.assertEqual(ident["cable"]["max_power_w"], 100)

    def test_vpd_has_no_cable_decode(self):
        ident = emarker.parse_identity(sopp_node([6 << 27, 0, 0, 0x110A2E43]))
        self.assertIsNone(ident["cable"])


class UgreenL705(unittest.TestCase):
    """Real capture: UGREEN 240W USB4 cable on an M2 Mac (user report)."""
    VDOS = [0x1C600000, 0x00000000, 0x00000000, 0x000A2643]

    def test_decode(self):
        ident = emarker.parse_identity(sopp_node(self.VDOS))
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["vendor_id"], 0)
        self.assertEqual(ident["usb_if_xid"], 0)
        c = ident["cable"]
        self.assertEqual(c["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 50, 240))
        self.assertTrue(c["epr_capable"])
        self.assertEqual(c["plug_type"], "USB Type-C")
        self.assertEqual(ident["pd_revision"], "PD 3.1+ (EPR)")


class PdRevision(unittest.TestCase):
    def test_header_only_gives_major(self):
        self.assertEqual(emarker.pd_revision_str(3), "PD 3.x")
        self.assertEqual(emarker.pd_revision_str(2), "PD 2.0")

    def test_epr_implies_3_1(self):
        self.assertEqual(emarker.pd_revision_str(3, epr=True), "PD 3.1+ (EPR)")
        self.assertEqual(emarker.pd_revision_str(None, epr=True), "PD 3.1+ (EPR)")

    def test_inconsistent_epr_on_pd2_trusts_header(self):
        self.assertEqual(emarker.pd_revision_str(2, epr=True), "PD 2.0")

    def test_non_epr_cable_stays_3x(self):
        node = sopp_node([3 << 27, 0, 0, 0x3208485A])
        self.assertEqual(emarker.parse_identity(node)["pd_revision"], "PD 3.x")


USB_IDS_SAMPLE = """# Version: 2099.01.01
#
05ac  Apple, Inc.
\t1234  Some Device
0451  Texas Instruments, Inc.
C 00  (Defined at Interface level)
\t01  Audio
L 0436  Afrikaans
"""


class VendorLookup(unittest.TestCase):
    def test_parse_usb_ids_vendor_lines_only(self):
        self.assertEqual(emarker.parse_usb_ids(USB_IDS_SAMPLE),
                         {0x05AC: "Apple, Inc.", 0x0451: "Texas Instruments, Inc."})

    def test_parse_usbif_tsv(self):
        tsv = "# header\n291a\tAnker Innovations Limited\n2b1d\tLintes Technology Co., Ltd.\n"
        self.assertEqual(emarker.parse_usbif_tsv(tsv)[0x291A], "Anker Innovations Limited")

    def test_bundled_db_covers_cable_vendors(self):
        # Missing from usb.ids, present in the USB-IF list.
        self.assertEqual(emarker.lookup_vendor(0x291A), "Anker Innovations Limited")
        self.assertEqual(emarker.lookup_vendor(0x2B1D), "Lintes Technology Co., Ltd.")
        self.assertEqual(emarker.lookup_vendor(0x2E99), "Hynetek Semiconductor Co., Ltd")
        # usb.ids name wins when both have it.
        self.assertEqual(emarker.lookup_vendor(0x05AC), "Apple, Inc.")

    def test_vid_zero_is_not_usb_if(self):
        self.assertIsNone(emarker.lookup_vendor(0))
        ident = emarker.parse_identity(sopp_node(UgreenL705.VDOS))
        self.assertIsNone(ident["vendor_name"])

    def test_unknown_vendor(self):
        self.assertEqual(emarker.vendor_name(0xFFFE), "0xFFFE (unknown vendor)")


class UpdateIds(unittest.TestCase):
    def run_update(self, payload: bytes):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "data" / "usb.ids"
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = payload
            with mock.patch.object(emarker, "USB_IDS_PATHS", (dest,)), \
                 mock.patch("urllib.request.urlopen", return_value=resp), \
                 redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = emarker.update_usb_ids()
            return rc, dest.exists()

    def test_saves_valid_file(self):
        extra = "".join(f"{v:04x}  Vendor {v}\n" for v in range(0x1000, 0x1400))
        big = USB_IDS_SAMPLE.replace("C 00", extra + "C 00", 1)
        self.assertEqual(self.run_update(big.encode()), (0, True))

    def test_rejects_garbage(self):
        self.assertEqual(self.run_update(b"<html>error</html>"), (1, False))


class ParsePorts(unittest.TestCase):
    def test_ports_sorted_and_emarker_detected(self):
        cable = sopp_node(ParseIdentity.VDOS)
        ports = emarker.parse_ports([
            port_node(2, connected=False),
            port_node(1, children=[cable]),
        ])
        self.assertEqual([p["number"] for p in ports], [1, 2])
        self.assertIsNotNone(ports[0]["emarker"])
        self.assertIsNone(ports[1]["emarker"])

    def test_sop_double_prime_is_not_mistaken_for_sop_prime(self):
        far = {"IOObjectClass": emarker.CLASS_SOP_DPRIME, "Metadata": {}}
        port = emarker.parse_ports([port_node(1, children=[far])])[0]
        self.assertIsNone(port["emarker"])
        self.assertTrue(port["far_end_emarker"])

    def test_plist_roundtrip(self):
        # Ensures the data shape survives plistlib like real `ioreg -a` output.
        raw = plistlib.dumps([port_node(1, children=[sopp_node(ParseIdentity.VDOS)])])
        port = emarker.parse_ports(plistlib.loads(raw))[0]
        self.assertEqual(port["emarker"]["cable"]["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")


def pdo(mv, ma):
    return {"Voltage (mV)": mv, "Max Current (mA)": ma, "Max Power (mW)": mv * ma // 1000,
            "Class": "IOPortFeaturePowerSourceOptionFixed"}


def charger_tree(pdos, winning):
    """Shape observed on an M2 Mac charging from a 30W PD charger."""
    return [
        {"IOObjectClass": "IOPortTransportStateCC", "IORegistryEntryChildren": [
            {"IOObjectClass": emarker.CLASS_SOP, "Specification Revision": 3},
        ]},
        {"IOObjectClass": "IOPortFeaturePowerIn", "IORegistryEntryChildren": [
            {"IOObjectClass": emarker.CLASS_POWER_SOURCE, "IORegistryEntryName": "USB-PD",
             "PowerSourceOptions": pdos, "WinningPowerSourceOption": winning},
            {"IOObjectClass": emarker.CLASS_POWER_SOURCE, "IORegistryEntryName": "TypeC",
             "PowerSourceOptions": [pdo(5000, 3000)]},
        ]},
    ]


class ChargerDetection(unittest.TestCase):
    def make_port(self, pdos, winning):
        node = port_node(1)
        node["IORegistryEntryChildren"] = charger_tree(pdos, winning)
        return emarker.parse_ports([node])[0]

    def test_30w_charger_mac_is_sink(self):
        pdos = [pdo(5000, 3000), pdo(9000, 3000), pdo(15000, 2000), pdo(20000, 1500)]
        port = self.make_port(pdos, pdos[-1])
        self.assertTrue(port["mac_is_sink"])
        self.assertIsNone(port["emarker"])
        self.assertIsNone(port["inferred_5a_cable"])
        self.assertEqual(port["partner_pd_revision"], 3)
        self.assertEqual(emarker.fmt_option(port["charger"]["contract"]), "20V 1.5A (30W)")
        self.assertEqual([o["voltage_mv"] for o in port["charger"]["options"]],
                         [5000, 9000, 15000, 20000])

    def test_5a_pdo_implies_5a_emarked_cable(self):
        pdos = [pdo(5000, 3000), pdo(20000, 5000)]
        self.assertEqual(self.make_port(pdos, pdos[-1])["inferred_5a_cable"], "yes")

    def test_3_25a_pdo_is_only_likely(self):
        # Observed: 65W charger offering 20V 3.25A over a UGREEN 240W cable.
        pdos = [pdo(5000, 3000), pdo(20000, 3250)]
        self.assertEqual(self.make_port(pdos, pdos[-1])["inferred_5a_cable"], "likely")

    def test_no_contract_means_not_sink(self):
        port = emarker.parse_ports([port_node(1)])[0]
        self.assertFalse(port["mac_is_sink"])
        self.assertIsNone(port["charger"])

    def test_cc_only_connection_has_no_pd(self):
        # Observed: far-end device with no PD and no USB data — CC node has no children.
        port = emarker.parse_ports([port_node(1)])[0]
        self.assertTrue(port["connection_active"])
        self.assertFalse(port["pd_active"])
        self.assertEqual(port["data_transports"], [])

    def test_pd_partner_marks_pd_active(self):
        node = port_node(1, children=[{"IOObjectClass": emarker.CLASS_SOP,
                                       "Specification Revision": 3}])
        node["TransportsActive"] = ["CC", "USB2"]
        port = emarker.parse_ports([node])[0]
        self.assertTrue(port["pd_active"])
        self.assertEqual(port["data_transports"], ["USB2"])

    def test_pps_option_format(self):
        o = emarker.parse_power_option({"Min Voltage (mV)": 3300, "Max Voltage (mV)": 21000,
                                        "Max Current (mA)": 3000,
                                        "Class": "IOPortFeaturePowerSourceOptionPPS"})
        self.assertEqual(emarker.fmt_option(o), "3.3–21V 3A PPS")


# ── Active cables (#3) ───────────────────────────────────────────────────────

def vdo2(**kw):
    """Build an Active Cable VDO2; protocol bits use the spec's inverted sense."""
    v = kw.get("max_temp", 0) << 24 | kw.get("shutdown", 0) << 16 | kw.get("u3", 0) << 12
    v |= kw.get("u3s", 0) << 11 | kw.get("optical", 0) << 10 | kw.get("retimer", 0) << 9
    v |= (0 if kw.get("usb4", True) else 1) << 8 | kw.get("hops", 0) << 6
    v |= (0 if kw.get("usb2", True) else 1) << 5 | (0 if kw.get("usb32", True) else 1) << 4
    v |= (1 if kw.get("lanes", 2) == 2 else 0) << 3 | kw.get("iso", 0) << 2 | kw.get("gen2", 1)
    return v


def active_vdo1(speed=0b011, vbus=True, current=0b10, voltage=0b00, latency=0b0001,
                term=0b11, sbu_unsupported=0, sop_pp=1):
    return (3 << 21 | 0b10 << 18 | latency << 13 | term << 11 | voltage << 9
            | sbu_unsupported << 8 | current << 5 | int(vbus) << 4 | sop_pp << 3 | speed)


class ActiveCable(unittest.TestCase):
    def test_vdo2_all_fields(self):
        v = emarker.decode_active_vdo2(vdo2(max_temp=100, shutdown=120, u3=0b011, u3s=1,
                                            optical=1, retimer=1, hops=2, iso=1))
        self.assertEqual((v["max_operating_temp_c"], v["shutdown_temp_c"]), (100, 120))
        self.assertEqual(v["u3_power"], "0.5–1 mW")
        self.assertTrue(v["u3_to_u0_via_u3s"])
        self.assertEqual((v["physical_connection"], v["active_element"]), ("optical", "re-timer"))
        self.assertTrue(v["usb4_supported"] and v["usb2_supported"] and v["usb32_supported"])
        self.assertEqual((v["usb2_hub_hops"], v["lanes"]), (2, 2))
        self.assertTrue(v["optically_isolated"] and v["usb_gen2_plus"])

    def test_vdo2_protocol_bits_are_inverted(self):
        v = emarker.decode_active_vdo2(1 << 8 | 1 << 5 | 1 << 4)
        self.assertFalse(v["usb4_supported"] or v["usb2_supported"] or v["usb32_supported"])
        self.assertEqual(v["lanes"], 1)
        self.assertEqual((v["physical_connection"], v["active_element"]), ("copper", "re-driver"))

    def test_tb4_style_active_cable(self):
        hdr = (4 << 27) | 0x2B1D
        ident = emarker.parse_identity(sopp_node([hdr, 0, 0, active_vdo1(), vdo2(retimer=1)]))
        c = ident["cable"]
        self.assertEqual(c["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")
        self.assertEqual((c["current_a"], c["max_power_w"]), (5, 100))
        self.assertEqual(c["termination"], "both ends active")
        self.assertTrue(c["sop_pp_controller"] and c["sbu_supported"])
        self.assertEqual(ident["active_vdo2"]["active_element"], "re-timer")

    def test_single_lane_active_cable(self):
        hdr = 4 << 27
        ident = emarker.parse_identity(sopp_node([hdr, 0, 0, active_vdo1(speed=0b010),
                                                  vdo2(lanes=1)]))
        self.assertEqual(ident["cable"]["usb_speed"], "USB 3.2 / USB4 Gen 2×1 (10 Gbps, single lane)")
        self.assertEqual(ident["cable"]["usb_max_gbps"], 10)

    def test_active_cable_without_vbus(self):
        c = emarker.decode_cable_vdo(active_vdo1(vbus=False), passive=False)
        self.assertFalse(c["vbus_through_cable"])
        self.assertIsNone(c["current_a"])
        self.assertIsNone(c["max_power_w"])

    def test_latency_tables_differ(self):
        self.assertEqual(emarker.decode_cable_vdo(0b1000 << 13)["latency"], ">70 ns (>7 m)")
        self.assertEqual(emarker.decode_cable_vdo(0b1000 << 13, passive=False)["latency"],
                         "~1000 ns (~100 m)")
        self.assertIsNone(emarker.decode_cable_vdo(0b1001 << 13)["latency"])  # reserved


# ── Live link (#2) ───────────────────────────────────────────────────────────

def usb_host_port(num, devices=(), via_path=False):
    hp = {"IOObjectClass": "AppleUSB20XHCIARMPort", "PortNumber": num,
          "IORegistryEntryChildren": list(devices)}
    if via_path:
        hp["UsbIOPort"] = f"IOService:/AppleARMPE/.../AppleHPMDevice@38/Port-USB-C@{num}"
    else:
        hp["usb-c-port-number"] = struct.pack("<I", num)
    return hp


def usb_dev(name="Xiaomi 14T Pro", bps=480_000_000, bcd=0x0200):
    # Observed on this Mac: Xiaomi 14T Pro in MTP mode over the UGREEN cable.
    return {"IOObjectClass": "IOUSBHostDevice", "USB Product Name": name,
            "UsbLinkSpeed": bps, "bcdUSB": bcd, "Device Speed": 2, "idVendor": 0x2717}


def tb_root(rid, sockets, device_on=None, speed=8, width=1):
    ports = []
    for sock in sockets:
        for lane in (1, 2):
            p = {"IOObjectClass": "IOThunderboltPort", "Socket ID": str(sock), "Lane": lane,
                 "Current Link Speed": speed, "Current Link Width": width,
                 "Target Link Speed": 12, "IORegistryEntryChildren": []}
            if device_on == sock and lane == 1:
                p["IORegistryEntryChildren"].append(
                    {"IOObjectClass": "IOThunderboltSwitchType5", "IORegistryEntryID": rid + 100,
                     "Device Model Name": "TS4", "IORegistryEntryChildren": []})
            ports.append(p)
    return {"IOObjectClass": "IOThunderboltSwitchType5", "IORegistryEntryID": rid,
            "IORegistryEntryChildren": ports}


class UsbLinks(unittest.TestCase):
    def test_maps_devices_to_usb_c_ports(self):
        links = emarker.usb_devices_by_port([
            usb_host_port(1, [usb_dev()]),
            usb_host_port(2, via_path=True),
            {"IOObjectClass": "AppleUSB20HubPort", "IORegistryEntryChildren": [usb_dev("Mouse")]},
        ])
        self.assertEqual(list(links), [1])
        d = links[1][0]
        self.assertEqual((d["name"], d["link"], d["bcd_usb"]),
                         ("Xiaomi 14T Pro", "USB 2.0 High Speed (480 Mbps)", 0x0200))

    def test_path_fallback_and_device_speed_fallback(self):
        dev = usb_dev("SSD", bps=None)
        dev.pop("UsbLinkSpeed")
        dev["Device Speed"] = 4
        links = emarker.usb_devices_by_port([usb_host_port(2, [dev], via_path=True)])
        self.assertEqual(links[2][0]["link"], "USB 3.2 Gen 2 (10 Gbps)")


class ThunderboltLinks(unittest.TestCase):
    def test_decode_link(self):
        self.assertEqual(emarker.decode_tb_link(4, 2)["total_gbps"], 40)
        self.assertEqual(emarker.decode_tb_link(4, 2)["label"], "40 Gb/s (2 lanes × 20 Gb/s), Gen 3")
        self.assertEqual(emarker.decode_tb_link(2, 2)["total_gbps"], 80)
        self.assertEqual(emarker.decode_tb_link(8, 1)["total_gbps"], 10)
        self.assertIn("120/40", emarker.decode_tb_link(2, 4)["label"])
        self.assertIsNone(emarker.decode_tb_link(12, 1))

    def test_host_routers_only_and_device_name(self):
        roots = [tb_root(1, [1], device_on=1, speed=4, width=2), tb_root(2, [2])]
        # ioreg also returns the nested device router as its own root
        roots.append(roots[0]["IORegistryEntryChildren"][0]["IORegistryEntryChildren"][0])
        links = emarker.tb_links_by_socket(roots)
        self.assertEqual(sorted(links), [1, 2])
        self.assertEqual(links[1], {"speed_code": 4, "width_code": 2, "device": "TS4"})

    def test_idle_lane_values_ignored_without_cio(self):
        raw = {"speed_code": 8, "width_code": 1, "device": None}
        self.assertIsNone(emarker.parse_port(port_node(1), tb_raw=raw)["tb_link"])
        node = port_node(1)
        node["TransportsActive"] = ["CC", "CIO"]
        self.assertEqual(emarker.parse_port(node, tb_raw=raw)["tb_link"]["total_gbps"], 10)


# ── Bottleneck verdicts (#1) ─────────────────────────────────────────────────

def cable_port(vdos, usb=None, tb=None, transports=("CC", "USB2")):
    node = port_node(1, children=[sopp_node(vdos)])
    node["TransportsActive"] = list(transports)
    return emarker.parse_port(node, usb, tb)


def charger_port(pdos):
    node = port_node(1)
    node["IORegistryEntryChildren"] = charger_tree(pdos, pdos[-1])
    return emarker.parse_port(node)


def levels(port, topic):
    return [(v["level"], v["text"]) for v in port["verdicts"] if v["topic"] == topic]


USB2_ONLY_60W = [3 << 27, 0, 0, 0b01 << 5]              # passive, 3A, USB 2.0 only


class Real3mUsb2Cable(unittest.TestCase):
    """Real capture: second user cable — 3 m, 100W, USB 2.0-only e-marker."""
    VDOS = [0x18000000, 0x00000000, 0x00000000, 0x00086040]

    def test_decode_and_verdict(self):
        p = cable_port(self.VDOS, transports=("CC",))
        c = p["emarker"]["cable"]
        self.assertEqual(c["usb_speed"], "USB 2.0 only (480 Mbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 20, 100))
        self.assertEqual(c["latency"], "20–30 ns (~3 m)")
        self.assertEqual([v["level"] for v in p["verdicts"]], ["ok", "info"])


class Verdicts(unittest.TestCase):
    def test_ugreen_with_xiaomi_usb2_device(self):
        # The exact setup observed on this Mac.
        p = cable_port(UgreenL705.VDOS, usb=[emarker.parse_usb_device(usb_dev())])
        (plevel, ptext), = levels(p, "power")
        self.assertEqual(plevel, "ok")
        self.assertIn("240W", ptext)
        (dlevel, dtext), = levels(p, "data")
        self.assertEqual(dlevel, "ok")
        self.assertIn("presents itself as a USB 2.0 device", dtext)
        self.assertIn("40 Gbps", dtext)

    def test_usb2_only_cable_is_the_bottleneck(self):
        dev = emarker.parse_usb_device(usb_dev("SSD", bcd=0x0210))
        p = cable_port(USB2_ONLY_60W, usb=[dev])
        self.assertEqual(levels(p, "data")[0][0], "limit")
        self.assertEqual(levels(p, "power")[0][0], "limit")   # 60W cable

    def test_usb2_link_without_emarker_hints_at_cable(self):
        node = port_node(1)
        node["TransportsActive"] = ["CC", "USB2"]
        p = emarker.parse_port(node, [emarker.parse_usb_device(usb_dev("SSD", bcd=0x0210))])
        (level, text), = levels(p, "data")
        self.assertEqual(level, "info")
        self.assertIn("may be USB 2.0-only", text)

    def test_superspeed_device_slower_than_cable(self):
        dev = emarker.parse_usb_device(usb_dev("SSD", bps=10_000_000_000, bcd=0x0320))
        (level, text), = levels(cable_port(UgreenL705.VDOS, usb=[dev]), "data")
        self.assertEqual(level, "ok")
        self.assertIn("device is the limit", text)

    def test_thunderbolt_link_at_cable_max(self):
        tb = {"speed_code": 4, "width_code": 2, "device": "TS4"}
        p = cable_port(UgreenL705.VDOS, tb=tb, transports=("CC", "CIO"))
        self.assertEqual(levels(p, "data"), [("ok", "Link runs at the cable's full 40 Gb/s.")])

    def test_tb3_cable_faster_than_usb_rating(self):
        tb = {"speed_code": 4, "width_code": 2, "device": None}
        gen2 = [3 << 27, 0, 0, 0x3208485A]                 # USB 3.2 Gen 2 passive
        (level, text), = levels(cable_port(gen2, tb=tb, transports=("CC", "CIO")), "data")
        self.assertEqual(level, "info")
        self.assertIn("Thunderbolt 3", text)

    def test_charger_limited_by_itself(self):
        pdos = [pdo(5000, 3000), pdo(9000, 3000), pdo(15000, 2000), pdo(20000, 1500)]
        (level, text), = levels(charger_port(pdos), "power")
        self.assertEqual(level, "ok")
        self.assertIn("max 30W", text)

    def test_charger_at_60w_may_be_cable_capped(self):
        pdos = [pdo(5000, 3000), pdo(20000, 3000)]
        (level, text), = levels(charger_port(pdos), "power")
        self.assertEqual(level, "info")
        self.assertIn("60W", text)

    def test_charger_325a_probably_5a_cable(self):
        pdos = [pdo(5000, 3000), pdo(20000, 3250)]
        (level, text), = levels(charger_port(pdos), "power")
        self.assertEqual(level, "ok")
        self.assertIn("probably", text)

    def test_data_only_active_cable(self):
        hdr = 4 << 27
        p = cable_port([hdr, 0, 0, active_vdo1(vbus=False), vdo2()])
        self.assertEqual(levels(p, "power")[0][0], "limit")

    def test_no_verdicts_when_disconnected_or_vpd(self):
        self.assertEqual(emarker.parse_port(port_node(1, connected=False))["verdicts"], [])
        self.assertEqual(cable_port([6 << 27, 0, 0, 0])["verdicts"], [])


if __name__ == "__main__":
    unittest.main()
