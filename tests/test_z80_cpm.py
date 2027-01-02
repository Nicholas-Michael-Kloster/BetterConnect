"""Unit and integration tests for the C99 Z80 CPU, two-pass assembler, BDOS/BIOS, and Drive A: .COM binaries."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from asm.z80asm import assemble_source
from cpmcast.cpm_bridge import DISK_A_DIR, KERNEL_BIN, exec_cpm_command


class _MockBiosIpcServer:
    def __init__(self, sock_path: str, response: dict, delay_sec: float = 0.0) -> None:
        self.sock_path = sock_path
        self.response = response
        self.delay_sec = delay_sec
        self.requests: list[dict] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        self._srv.bind(sock_path)
        self._srv.listen(4)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                raw = conn.recv(4096).decode("utf-8", errors="ignore").strip()
                if raw:
                    self.requests.append(json.loads(raw))
                if self.delay_sec > 0:
                    time.sleep(self.delay_sec)
                payload = json.dumps(self.response) + "\n"
                conn.sendall(payload.encode("utf-8"))
            finally:
                conn.close()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)


class TestZ80AndCpmKernel(unittest.TestCase):
    def test_kernel_and_all_16_coms_exist(self) -> None:
        self.assertTrue(KERNEL_BIN.exists(), "bin/cpm-kernel not compiled")
        expected = {
            "AUDIT.COM", "CLIP.COM", "DIR.COM", "HELP.COM", "LIVE.COM", "MIXER.COM",
            "OVERLAY.COM", "PIP.COM", "PROBE.COM", "REC.COM",
            "SHIELD.COM", "STATUS.COM", "STOP.COM", "TUNNEL.COM", "WINDOW.COM", "YT.COM",
        }
        actual = {p.name for p in DISK_A_DIR.glob("*.COM")}
        self.assertEqual(expected, actual, f"COM mismatch: missing={expected - actual}, extra={actual - expected}")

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
            ("DIR", "PROBE.COM"),
            ("HELP", "CPM-CAST 2.2 BROADCAST OS"),
            ("STATUS", "[CPM-CAST BIOS 0x41..0x4C TELEMETRY]"),
            ("STATUS", "PIP: BR/MD"),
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
            ("REC", "BIOS[SIM]: REC IDLE"),
            ("REC STATUS", "BIOS[SIM]: REC IDLE"),
            ("REC ON", "BIOS[SIM]: REC STARTED"),
            ("REC OFF", "BIOS[SIM]: REC STOPPED"),
            ("REC BADARG", "USAGE: REC [ON|OFF|STATUS]"),
            ("PIP", "PIP: BR MD"),
            ("PIP TL LG", "BIOS[SIM]: PIP LAYOUT -> TL LG"),
            ("PIP TR S", "BIOS[SIM]: PIP LAYOUT -> TR SM"),
            ("PIP BOGUS", "PIP USAGE: PIP [TL|TR|BL|BR] [S|M|L]"),
            ("PIP TL BOGUS", "PIP USAGE: PIP [TL|TR|BL|BR] [S|M|L]"),
            ("PIP ?", "USAGE: PIP [TL|TR|BL|BR] [S|M|L]"),
            ("PROBE", "BIOS[SIM]: PROBE OFFLINE"),
            ("CLIP", "BIOS[SIM]: CLIP 30S REQUESTED"),
            ("TUNNEL STATUS", "BIOS[SIM]: TUNNEL OFFLINE"),
            ("YT", "BIOS[OFFLINE]: yt_status"),
            ("YT FAILOVER", "BIOS[OFFLINE]: yt_failover"),
            ("AUDIT", "BIOS[OFFLINE]: audit"),
            ("WINDOW", "BIOS[OFFLINE]: pick_window"),
            ("OVERLAY Nuclide Research", "Nuclide Research"),
        ]:
            res = exec_cpm_command(cmd, ipc_sock="")
            self.assertEqual(res["rc"], 0, f"{cmd} failed: {res}")
            self.assertIn(expect, res["output"], f"{cmd} output mismatch: {res['output']!r}")

        bare_pip = exec_cpm_command("PIP", ipc_sock="")
        self.assertEqual(bare_pip["rc"], 0)
        self.assertIn("PIP: BR MD", bare_pip["output"])
        self.assertNotIn("USAGE:", bare_pip["output"])

        bogus_pip = exec_cpm_command("PIP BOGUS", ipc_sock="")
        self.assertEqual(bogus_pip["rc"], 0)
        self.assertIn("PIP USAGE:", bogus_pip["output"])
        self.assertEqual(bogus_pip["pip_state"], 0x07)

    def test_ext_status_and_pip_state_registers_offline_and_ipc(self) -> None:
        r_rec = exec_cpm_command("REC ON", ipc_sock="")
        self.assertEqual(r_rec["ext_status_bits"] & 0x01, 0x01)
        r_pip = exec_cpm_command("PIP TL LG", ipc_sock="")
        self.assertEqual(r_pip["pip_state"], 0x08)

        with tempfile.TemporaryDirectory() as td:
            sock = str(Path(td) / "bios.sock")
            mock = _MockBiosIpcServer(
                sock,
                {
                    "live": True,
                    "shield": False,
                    "mic": True,
                    "desktop": True,
                    "camera": True,
                    "primary_ok": True,
                    "backup_ok": True,
                    "guard_tripped": False,
                    "recording": True,
                    "dnd_locked": True,
                    "vault_ready": True,
                    "encoder_hw": True,
                    "screen_attached": True,
                    "pip_corner": "tl",
                    "pip_size": "lg",
                    "fps": 60,
                    "kbps": 6000,
                    "dropped": 0,
                    "transport_code": 3,
                    "audio_peak": 55,
                    "message": "SYNCED OK\r\n",
                },
            )
            mock.start()
            try:
                res = exec_cpm_command("STATUS", ipc_sock=sock)
                self.assertEqual(res["rc"], 0)
                self.assertTrue(res["ipc_connected"])
                self.assertEqual(res["ext_status_bits"], 0x1F)
                self.assertEqual(res["pip_state"], 0x08)
                self.assertIn("REC: ON", res["output"])
                self.assertIn("DND: ON", res["output"])
                self.assertIn("VAULT: OK", res["output"])
                self.assertIn("ENC: HW", res["output"])
                self.assertIn("SCR: ON", res["output"])
                self.assertIn("PIP: TL/LG", res["output"])

                r_probe = exec_cpm_command("PROBE", ipc_sock=sock)
                self.assertEqual(r_probe["rc"], 0)
                self.assertEqual(mock.requests[-1]["cmd"], "probe")
            finally:
                mock.stop()

    def test_json_scanner_skips_string_literals_and_nested_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock = str(Path(td) / "bios.sock")
            mock = _MockBiosIpcServer(
                sock,
                {
                    "message": 'ALERT "fps": 99 "recording": true "pip_corner": "tl" "kbps": 9999\r\n',
                    "history": {"fps": [11, 22], "kbps": [100, 200]},
                    "live": True,
                    "shield": False,
                    "mic": True,
                    "desktop": False,
                    "camera": False,
                    "primary_ok": True,
                    "backup_ok": False,
                    "guard_tripped": False,
                    "recording": False,
                    "dnd_locked": True,
                    "vault_ready": True,
                    "encoder_hw": False,
                    "screen_attached": True,
                    "pip_corner": "br",
                    "pip_size": "md",
                    "fps": 60,
                    "kbps": 4500,
                    "dropped": 1,
                    "transport_code": 1,
                    "audio_peak": 42,
                },
            )
            mock.start()
            try:
                res = exec_cpm_command("STATUS", ipc_sock=sock)
                self.assertEqual(res["rc"], 0)
                self.assertEqual(res["fps"], 60)
                self.assertEqual(res["kbps"], 4500)
                self.assertEqual(res["ext_status_bits"] & 0x01, 0)
                self.assertEqual(res["ext_status_bits"] & 0x06, 0x06)
                self.assertEqual(res["pip_state"], 0x07)
            finally:
                mock.stop()

    def test_arg_buf_reset_between_sequential_commands(self) -> None:
        src = """
        ORG 0100H
        LD A, 'A'
        OUT (49H), A
        LD A, 'B'
        OUT (49H), A
        LD A, 14H
        OUT (40H), A
        LD A, 1CH
        OUT (40H), A
        RET
        """
        _, blob, _ = assemble_source(src)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "SEQ.COM").write_bytes(blob)
            sock = str(Path(td) / "bios.sock")
            mock = _MockBiosIpcServer(sock, {"live": False, "message": "OK\r\n"})
            mock.start()
            try:
                res = exec_cpm_command("SEQ", ipc_sock=sock, disk_a=Path(td))
                self.assertEqual(res["rc"], 0)
                self.assertEqual(len(mock.requests), 2)
                self.assertEqual(mock.requests[0], {"cmd": "set_overlay", "arg": "AB"})
                self.assertEqual(mock.requests[1], {"cmd": "probe", "arg": ""})
            finally:
                mock.stop()

    def test_ipc_timeout_supports_over_4s_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock = str(Path(td) / "bios.sock")
            mock = _MockBiosIpcServer(
                sock,
                {"live": False, "message": "PROBE 4-POP OK (4.3s)\r\n"},
                delay_sec=4.3,
            )
            mock.start()
            try:
                res = exec_cpm_command("PROBE", ipc_sock=sock, timeout_sec=10.0)
                self.assertEqual(res["rc"], 0)
                self.assertTrue(res["ipc_connected"])
                self.assertIn("PROBE 4-POP OK", res["output"])
            finally:
                mock.stop()

    def test_cpm_bridge_error_handling(self) -> None:
        missing = exec_cpm_command("STATUS", kernel_bin=Path("/nonexistent/cpm-kernel"))
        self.assertEqual(missing["rc"], 127)
        self.assertEqual(missing["exit_code"], -1)
        self.assertEqual(missing["error"], "missing_binary")
        self.assertIn("missing", missing["output"].lower())
        self.assertEqual(missing["state"], {})

        empty = exec_cpm_command("   ")
        self.assertEqual(empty["rc"], 1)
        self.assertEqual(empty["error"], "empty_command")

        with tempfile.TemporaryDirectory() as td:
            src = """
            ORG 0100H
LOOP:
            JP LOOP
            """
            _, blob, _ = assemble_source(src)
            (Path(td) / "SPIN.COM").write_bytes(blob)
            proc_res = exec_cpm_command(
                "SPIN",
                ipc_sock="",
                disk_a=Path(td),
                timeout_sec=0.25,
            )
            # Either watchdog finishes quickly (rc=3) or subprocess times out (rc=124); ensure clean dict
            self.assertIn("exit_code", proc_res)
            self.assertIn("output", proc_res)
            self.assertIn("state", proc_res)


if __name__ == "__main__":
    unittest.main()
