"""bin/delve-smart offline tests: the scan, the summary of a `smartctl -j -a` document for
an NVMe disk, an ATA disk, a disk that cannot be opened and a sleeping one, and the file.

No disk or smartctl needed: the module's RUN hook is replaced by a fake that answers with
documents shaped like the host's (C1 fixture; serial numbers made up). Exit 0 = all OK.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Sequence

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
_loader = importlib.machinery.SourceFileLoader("delve_smart", os.path.join(ROOT, "bin", "delve-smart"))
_spec = importlib.util.spec_from_loader("delve_smart", _loader)
assert _spec is not None
smart = importlib.util.module_from_spec(_spec)
_loader.exec_module(smart)

SCAN = json.dumps({"devices": [
    {"name": "/dev/sda", "info_name": "/dev/sda", "type": "sat", "protocol": "ATA"},
    {"name": "/dev/nvme0", "info_name": "/dev/nvme0", "type": "nvme", "protocol": "NVMe"},
    {"name": "/dev/nvme1", "info_name": "/dev/nvme1", "type": "nvme", "protocol": "NVMe"},
    {"name": "/dev/sda", "type": "sat"},
    {"name": "/dev/x; rm -rf /", "type": "sat"},
    {"type": "sat"},
]})
NVME = json.dumps({
    "smartctl": {"exit_status": 0},
    "device": {"name": "/dev/nvme0", "type": "nvme", "protocol": "NVMe"},
    "model_name": "KINGSTON SNV3S1000G", "serial_number": "50026B7300000000",
    "firmware_version": "P3BR0A27", "nvme_total_capacity": 1000204886016,
    "smart_status": {"passed": True},
    "nvme_smart_health_information_log": {
        "critical_warning": 0, "temperature": 45, "available_spare": 100,
        "available_spare_threshold": 10, "percentage_used": 1, "data_units_written": 7241857,
        "power_cycles": 40, "power_on_hours": 352, "unsafe_shutdowns": 6, "media_errors": 0,
        "num_err_log_entries": 0,
    },
    "temperature": {"current": 45}, "power_cycle_count": 40, "power_on_time": {"hours": 352},
    "endurance_used": {"current_percent": 1},
})
ATA = json.dumps({
    "smartctl": {"exit_status": 192},
    "device": {"name": "/dev/sda", "type": "sat", "protocol": "ATA"},
    "model_name": "ST4000VN006-3CW104", "serial_number": "ZW600000", "wwn": {"naa": 5},
    "firmware_version": "SC60", "user_capacity": {"blocks": 7814037168, "bytes": 4000787030016},
    "rotation_rate": 5400, "smart_status": {"passed": True},
    "ata_smart_attributes": {"table": [
        {"id": 5, "name": "Reallocated_Sector_Ct", "value": 98, "thresh": 10, "raw": {"value": 1208}},
        {"id": 9, "name": "Power_On_Hours", "value": 73, "raw": {"value": 24341}},
        {"id": 187, "name": "Reported_Uncorrect", "value": 1, "raw": {"value": 174}},
        {"id": 197, "name": "Current_Pending_Sector", "value": 99, "raw": {"value": 376}},
        {"id": 198, "name": "Offline_Uncorrectable", "value": 99, "raw": {"value": 376}},
        {"id": 199, "name": "UDMA_CRC_Error_Count", "value": 200, "raw": {"value": 0}},
        {"id": "x"}, "junk",
    ]},
    "temperature": {"current": 35}, "power_cycle_count": 65, "power_on_time": {"hours": 24341},
})
ARGV = ["smartctl", "-j", "-a", "-n", "standby", "/dev/x"]  # every document repeats it
DEAD = json.dumps({"smartctl": {"argv": ARGV, "exit_status": 2, "messages": [
    {"string": "Smartctl open device: /dev/nvme1 failed: Resource temporarily unavailable",
     "severity": "error"}]}})
SLEEPING = json.dumps({"smartctl": {"argv": ARGV, "exit_status": 2, "messages": [
    {"string": "Device is in STANDBY mode, exit(2)", "severity": "information"}]}})


def read_argv(device: str) -> tuple[str, ...]:
    return ("/usr/bin/smartctl", "-j", "-a", "-n", "standby", device)


class FakeRun:
    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if tuple(argv) not in self.answers:
            raise AssertionError(f"unexpected command: {argv}")
        code, out = self.answers[tuple(argv)]
        if code == -1:
            raise subprocess.TimeoutExpired(list(argv), timeout)
        return subprocess.CompletedProcess(list(argv), code, out, "")


class Smart(unittest.TestCase):
    def setUp(self) -> None:
        self._run = smart.RUN
        self._out = smart.OUT_FILE

    def tearDown(self) -> None:
        smart.RUN = self._run
        smart.OUT_FILE = self._out

    def use(self, sda: tuple[int, str] = (192, ATA)) -> FakeRun:
        fake = FakeRun({
            ("/usr/bin/smartctl", "--scan", "-j"): (0, SCAN),
            read_argv("/dev/sda"): sda,
            read_argv("/dev/nvme0"): (0, NVME),
            read_argv("/dev/nvme1"): (2, DEAD),
        })
        smart.RUN = fake
        return fake

    def test_scan(self) -> None:
        self.assertEqual(smart.scan(SCAN), ["/dev/sda", "/dev/nvme0", "/dev/nvme1"])
        self.assertEqual(smart.scan("not json"), [])
        self.assertEqual(smart.scan('{"devices": null}'), [])

    def test_collect(self) -> None:
        fake = self.use()
        data = smart.collect(now=1795990000)
        self.assertEqual(data["checked_at"], 1795990000)
        sda, nvme0, nvme1 = data["devices"]
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(nvme0, {
            "name": "nvme0", "checked_at": 1795990000, "standby": False, "type": "nvme",
            "exit_status": 0, "passed": True, "error": None, "model": "KINGSTON SNV3S1000G",
            "firmware": "P3BR0A27", "capacity_bytes": 1000204886016, "rotation_rpm": None,
            "temp_c": 45, "power_on_hours": 352, "power_cycles": 40, "percent_used": 1,
            "spare_pct": 100, "spare_threshold_pct": 10, "critical_warning": 0,
            "media_errors": 0, "error_log_entries": 0, "unsafe_shutdowns": 6,
            "reallocated": None, "reported_uncorrectable": None, "pending": None,
            "offline_uncorrectable": None, "crc_errors": None,
        })
        # "passed" and a nonzero exit status with reallocated sectors: both are kept
        self.assertEqual((sda["passed"], sda["exit_status"], sda["error"]), (True, 192, None))
        self.assertEqual((sda["reallocated"], sda["reported_uncorrectable"], sda["pending"],
                          sda["offline_uncorrectable"], sda["crc_errors"]), (1208, 174, 376, 376, 0))
        self.assertEqual((sda["rotation_rpm"], sda["capacity_bytes"], sda["percent_used"]),
                         (5400, 4000787030016, None))
        self.assertEqual((nvme1["name"], nvme1["passed"], nvme1["model"]), ("nvme1", None, None))
        self.assertIn("Resource temporarily unavailable", nvme1["error"])
        self.assertFalse(nvme1["standby"])  # not asleep: it cannot be opened
        text = json.dumps(data)
        for secret in ("50026B7300000000", "ZW600000", "wwn", "serial"):
            self.assertNotIn(secret, text)

    def test_a_sleeping_disk_keeps_its_last_values(self) -> None:
        self.use()
        first = smart.collect(now=100)
        self.use(sda=(2, SLEEPING))
        second = smart.collect(first, now=200)
        sda = second["devices"][0]
        self.assertEqual((sda["standby"], sda["checked_at"], sda["reallocated"]), (True, 100, 1208))
        self.assertEqual(second["devices"][1]["checked_at"], 200)
        # never read before: listed, without values
        third = smart.collect(None, now=300)
        self.assertEqual(third["devices"][0], {"name": "sda", "checked_at": None, "error": None, "standby": True})

    def test_a_disk_that_does_not_answer(self) -> None:
        self.use(sda=(-1, ""))
        sda = smart.collect(now=5)["devices"][0]
        self.assertEqual((sda["name"], sda["standby"]), ("sda", False))
        self.assertIn("did not finish", sda["error"])

    def test_garbage_from_smartctl(self) -> None:
        self.use(sda=(1, "smartctl: something went wrong\n"))
        sda = smart.collect(now=5)["devices"][0]
        self.assertEqual((sda["error"], sda["passed"], sda["type"]), ("no SMART data", None, None))

    def test_file(self) -> None:
        tmp = tempfile.mkdtemp(prefix="delve-smart-")
        self.addCleanup(shutil.rmtree, tmp, True)
        smart.OUT_FILE = os.path.join(tmp, "smart.json")
        self.use()
        self.assertEqual(smart.main([]), 0)
        self.assertEqual(os.stat(smart.OUT_FILE).st_mode & 0o777, 0o644)
        self.assertEqual(os.listdir(tmp), ["smart.json"])
        saved = smart.load(smart.OUT_FILE)
        self.assertEqual([d["name"] for d in saved["devices"]], ["sda", "nvme0", "nvme1"])
        self.use(sda=(2, SLEEPING))
        self.assertEqual(smart.main([]), 0)  # reads its own last file for the sleeping disk
        self.assertEqual(smart.load(smart.OUT_FILE)["devices"][0]["reallocated"], 1208)
        self.assertEqual(smart.main(["--help"]), 2)
        self.assertIsNone(smart.load(os.path.join(tmp, "missing.json")))


if __name__ == "__main__":
    unittest.main(verbosity=1)
