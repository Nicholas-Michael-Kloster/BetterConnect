"""Gate 2 Challenger regression tests capturing reproducible BetterConnect defects."""

from __future__ import annotations

import http.client
import json
import tempfile
import unittest
from pathlib import Path

from cpmcast.config import key_vault_status, save_stream_key
from cpmcast.cpm_bridge import exec_cpm_command
from cpmcast.privacy_guard import PrivacyGuard
from cpmcast.studio_server import BetterConnectStudioServer


class _MinimalStudioEngine:
    def __init__(self, config_dir: Path) -> None:
        self.guard = PrivacyGuard(config_dir=config_dir)
        self.recording = False
        self.show_overlay = True
        self.shield = False

    def set_mic_gain(self, gain: float) -> str:
        return f"MIC_GAIN:{gain}"

    def set_desk_gain(self, gain: float) -> str:
        return f"DESK_GAIN:{gain}"

    def set_bitrate_kbps(self, kbps: int) -> str:
        return f"BITRATE:{kbps}"

    def wait_next_jpeg(self, last_seq: int, timeout_sec: float = 0.4):
        return last_seq, b""

    def snapshot(self):
        return {"live": False, "shield": self.shield, "recording": self.recording}


class TestChallengerRegressions(unittest.TestCase):
    def test_studio_server_rejects_null_and_wrong_type_numeric_params_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            eng = _MinimalStudioEngine(config_dir=cdir)
            srv = BetterConnectStudioServer(
                engine=eng,  # type: ignore[arg-type]
                config_dir=cdir,
                ipc_sock=str(cdir / "bios.sock"),
            )
            srv.start(auto_probe=False)
            try:
                bad_payloads = [
                    {"action": "mic_gain", "value": None},
                    {"action": "mic_gain", "value": [1]},
                    {"action": "desk_gain", "value": None},
                    {"action": "bitrate", "kbps": None},
                    {"action": "bitrate", "kbps": [6000]},
                ]
                for payload in bad_payloads:
                    with self.subTest(payload=payload):
                        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                        try:
                            conn.request(
                                "POST",
                                "/api/studio",
                                body=json.dumps(payload).encode("utf-8"),
                                headers={
                                    "X-BC-Token": srv.token,
                                    "Content-Type": "application/json",
                                },
                            )
                            resp = conn.getresponse()
                            data = json.loads(resp.read().decode("utf-8"))
                            self.assertEqual(resp.status, 400)
                            self.assertFalse(data.get("ok", True))
                        finally:
                            conn.close()
            finally:
                srv.stop()

    def test_key_vault_status_never_exposes_plaintext_short_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            secret = "abcd"
            save_stream_key(secret, kind="default", config_dir=cdir)
            status = key_vault_status(config_dir=cdir)
            self.assertNotEqual(status["keys"]["default"]["masked"], secret)
            self.assertNotIn(secret, json.dumps(status))

    def test_pip_no_args_outputs_state_only_without_trailing_usage(self) -> None:
        res = exec_cpm_command("PIP", ipc_sock="")
        self.assertEqual(res["rc"], 0)
        self.assertIn("PIP: BR MD", res["output"])
        self.assertNotIn("USAGE:", res["output"])

    def test_pip_invalid_args_offline_matches_ipc_usage(self) -> None:
        res = exec_cpm_command("PIP BOGUS", ipc_sock="")
        self.assertEqual(res["rc"], 0)
        self.assertIn("USAGE:", res["output"])


if __name__ == "__main__":
    unittest.main()
