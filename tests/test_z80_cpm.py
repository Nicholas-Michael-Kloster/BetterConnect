"""Unit and integration tests for the C99 Z80 CPU, two-pass assembler, BDOS/BIOS, and Drive A: .COM binaries."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from asm.z80asm import assemble_source
from cpmcast.cpm_bridge import DISK_A_DIR, KERNEL_BIN, exec_cpm_command


class TestZ80AndCpmKernel(unittest.TestCase):
    def test_kernel_and_all_11_coms_exist(self) -> None:
        self.assertTrue(KERNEL_BIN.exists(), "bin/cpm-kernel not compiled")
        expected = {
            "AUDIT.COM", "DIR.COM", "HELP.COM", "LIVE.COM", "MIXER.COM",
            "OVERLAY.COM", "SHIELD.COM", "STATUS.COM", "STOP.COM", "WINDOW.COM", "YT.COM",
        }
        actual = {p.name for p in DISK_A_DIR.glob("*.COM")}
        self.assertTrue(expected.issubset(actual), f"Missing COMs: {expected - actual}")

    def test_assembler_and_z80_math_program(self) -> None:
        src = """
        ORG 0100H
        LD A, 20
        ADD A, 22
        CP 42
        JR NZ, FAIL
        LD DE, MSG_OK
        LD C, 09H
        CALL 0005H
        RET
FAIL:
        LD DE, MSG_BAD
        LD C, 09H
        CALL 0005H
        RET
MSG_OK:  DB "Z80_ALU_42_OK$"
MSG_BAD: DB "Z80_FAIL$"
        """
        origin, blob, _ = assemble_source(src)
        self.assertEqual(origin, 0x0100)
        self.assertGreater(len(blob), 10)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "MATH.COM").write_bytes(blob)
            res = exec_cpm_command("MATH", ipc_sock="", disk_a=Path(td))
            self.assertEqual(res["rc"], 0)
            self.assertIn("Z80_ALU_42_OK", res["output"])
            self.assertGreater(res["steps"], 5)

    def test_watchdog_bounds_infinite_loop(self) -> None:
        src = """
        ORG 0100H
LOOP:
        JP LOOP
        """
        _, blob, _ = assemble_source(src)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "HANG.COM").write_bytes(blob)
            proc = subprocess.run(
                [str(KERNEL_BIN), "--disk-a", td, "--ipc", "", "--max-steps", "500", "-c", "HANG", "--json"],
                capture_output=True, text=True, check=False,
            )
            data = json.loads(proc.stdout.strip())
            self.assertEqual(data["rc"], 3)
            self.assertIn("WATCHDOG HALT", data["output"])
            self.assertEqual(data["steps"], 500)

    def test_all_drive_a_coms_execute_cleanly(self) -> None:
        for cmd, expect in [
            ("DIR", "STATUS.COM"),
            ("HELP", "CPM-CAST 2.2 BROADCAST OS"),
            ("STATUS", "[CPM-CAST BIOS 0x41..0x47 TELEMETRY]"),
            ("SHIELD ON", "PRIVACY SHIELD ENGAGED"),
            ("SHIELD OFF", "PRIVACY SHIELD DISENGAGED"),
            ("MIXER SILENT", "SILENT MODE ENGAGED"),
            ("MIXER ALL", "ALL INPUTS ENGAGED"),
            ("MIXER MIC OFF", "MICROPHONE MUTED"),
            ("MIXER DESK OFF", "DESKTOP/ZOE AUDIO MONITOR OFF"),
            ("MIXER CAM ON", "HP HD CAMERA PIP ON"),
            ("LIVE RTMPS", "RTMPS PRIMARY+BACKUP"),
            ("LIVE HLS", "HLS PUT COPY=0+COPY=1"),
            ("LIVE DUAL", "DUAL HLS+RTMPS"),
            ("STOP", "BROADCAST STOPPED"),
            ("YT", "BIOS[OFFLINE]: yt_status"),
            ("YT FAILOVER", "BIOS[OFFLINE]: yt_failover"),
            ("AUDIT", "BIOS[OFFLINE]: audit"),
            ("WINDOW", "BIOS[OFFLINE]: pick_window"),
            ("OVERLAY Nuclide Research", "Nuclide Research"),
        ]:
            res = exec_cpm_command(cmd, ipc_sock="")
            self.assertEqual(res["rc"], 0, f"{cmd} failed: {res}")
            self.assertIn(expect, res["output"], f"{cmd} output mismatch: {res['output']!r}")


if __name__ == "__main__":
    unittest.main()
