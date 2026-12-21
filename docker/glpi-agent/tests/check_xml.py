"""Offline regression tests for the installed Debian agent; no Django or live printer needed."""

import subprocess
import unittest
from pathlib import Path
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent


class AgentXML(unittest.TestCase):
    def replay(self, fixture, cdm=False):
        cmd = ["/usr/bin/glpi-netinventory", "--file", str(HERE / f"{fixture}.walk")]
        if cdm:
            cmd[:0] = ["perl", "-I/usr/share/glpi-agent/lib", f"-I{HERE}", "-MReplayCDM"]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, check=True, timeout=30)
        device = ElementTree.fromstring(result.stdout).find("./CONTENT/DEVICE")
        self.assertIsNotNone(device, result.stdout[:500])
        return device

    def fields(self, device, group, **expected):
        for tag, value in expected.items():
            with self.subTest(group=group, tag=tag):
                self.assertEqual([e.text for e in device.findall(f"{group}/{tag}")], [str(value)])

    def test_kyocera_media_table(self):
        self.fields(self.replay("kyocera"), "PAGECOUNTERS", TOTAL=407855, PRINT_A3=54926, PRINT_A4=351988)

    def test_xerox_without_a3_oids(self):
        self.fields(self.replay("xerox"), "PAGECOUNTERS", TOTAL=6462, BW_A3=0, BW_A4=761, COLOR_A3=0, COLOR_A4=5701)

    def test_konica_sindoh_branch(self):
        self.fields(self.replay("sindoh"), "PAGECOUNTERS", TOTAL=31820, BW_A3=694, BW_A4=26603)

    def test_canon_zero(self):
        # TM-300 walk supplemented with synthetic 112/113 counters to exercise zero vs. missing.
        self.fields(self.replay("canon"), "PAGECOUNTERS", BW_A3=0, BW_A4=760)

    def test_hp_snmp_empty_sysobjectid(self):
        device = self.replay("hp")
        self.fields(device, "INFO", SERIAL="TEST4303", TYPE="PRINTER")
        self.assertIsNone(device.find("PAGECOUNTERS/TOTAL"))

    def test_hp_cdm(self):
        device = self.replay("hp", cdm=True)
        self.fields(device, "INFO", SERIAL="TEST4303")
        self.fields(
            device,
            "PAGECOUNTERS",
            TOTAL=10140,
            BLACK=7104,
            COLOR=3036,
            COPYTOTAL=86,
            SCANNED=151,
            SCAN_COPY=76,
            SCAN_SEND=75,
            SCAN_FAX=0,
            SHEETS_TOTAL=9595,
            SHEETS_SIMPLEX=9050,
            SHEETS_DUPLEX=545,
        )
        self.fields(
            device, "CARTRIDGES", TONERBLACK=90, TONERCYAN=80, TONERMAGENTA=90, TONERYELLOW=80, TRANSFERKIT="OK"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
