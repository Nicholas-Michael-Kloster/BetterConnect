"""Tests for BetterConnect v2.0 Studio Server, CSP, MJPEG bus, gain/PiP/REC controls, icon hygiene, and preflight."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cpmcast.config import BroadcastConfig
from cpmcast.cpm_bridge import REPO_ROOT
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.preflight import YOUTUBE_ENDPOINTS, probe_tls_endpoint
from cpmcast.studio_server import BetterConnectStudioServer


class TestBetterConnectApp(unittest.TestCase):
    def test_svg_icon_and_web_assets_strict_hygiene(self) -> None:
        svg = (REPO_ROOT / "assets" / "com.nuclide.betterconnect.svg").read_text(encoding="utf-8")
        self.assertIn("<svg", svg)
        self.assertNotIn("<ellipse", svg.lower())
        self.assertNotIn("\u2014", svg)
        self.assertTrue((REPO_ROOT / "assets" / "fonts" / "google-sans-flex.woff2").exists())

        html = (REPO_ROOT / "cpmcast" / "web" / "studio.html").read_text(encoding="utf-8")
        css = (REPO_ROOT / "cpmcast" / "web" / "studio.css").read_text(encoding="utf-8")
        js = (REPO_ROOT / "cpmcast" / "web" / "studio.js").read_text(encoding="utf-8")
        for blob in (html, css, js):
            self.assertNotIn("\u2014", blob)
            self.assertNotIn("https://cdn", blob.lower())
            self.assertNotIn("fonts.googleapis.com", blob.lower())
        self.assertNotIn("style=", html)
        self.assertNotIn("onclick=", html.lower())

    def test_desktop_template_and_installer_present(self) -> None:
        dt = (REPO_ROOT / "assets" / "com.nuclide.betterconnect.desktop.in").read_text(encoding="utf-8")
        self.assertIn("Name=BetterConnect", dt)
        self.assertIn("Icon=com.nuclide.betterconnect", dt)
        self.assertIn("StartupWMClass=com.nuclide.betterconnect", dt)
        self.assertTrue((REPO_ROOT / "install.sh").exists())

    def test_preflight_endpoint_definitions_and_unreachable_handling(self) -> None:
        self.assertEqual(len(YOUTUBE_ENDPOINTS), 4)
        hosts = {h for _, h, _, _ in YOUTUBE_ENDPOINTS}
        self.assertIn("a.rtmps.youtube.com", hosts)
        self.assertIn("b.rtmps.youtube.com", hosts)
        self.assertIn("a.upload.youtube.com", hosts)
        self.assertIn("b.upload.youtube.com", hosts)
        res = probe_tls_endpoint("bad", "127.0.0.1", 1, "Unreachable", timeout_sec=0.2)
        self.assertFalse(res.ok)
        self.assertTrue(len(res.error) > 0)

    def test_studio_server_auth_csp_mjpeg_gain_pip_and_local_recording(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            rec_dir = cdir / "recordings"
            sock = str(cdir / "bios.sock")
            cfg = BroadcastConfig(
                width=640,
                height=360,
                fps=30,
                bitrate_kbps=2000,
                auto_dnd=False,
                auto_guard_shield=False,
                mic_device="",
                desktop_monitor_device="",
            )
            eng = BroadcastMediaEngine(
                cfg=cfg,
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=False,
                enable_camera=False,
                enable_audio_capture=False,
                enable_mjpeg_preview=True,
                recordings_dir=rec_dir,
            )
            srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            srv.start(auto_probe=False)
            try:
                base = f"http://127.0.0.1:{srv.port}"
                # Unauthorized request must be rejected with 403
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/state", timeout=3)
                self.assertEqual(ctx.exception.code, 403)

                # Authorized request returns strict CSP and live state
                req = urllib.request.Request(f"{base}/api/state", headers={"X-BC-Token": srv.token})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("default-src 'self'", resp.headers.get("Content-Security-Policy", ""))
                    state = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(state["engine"]["pip_corner"], "br")

                # Wait briefly for real MJPEG preview frame
                time.sleep(0.8)
                seq, jpg = eng.wait_next_jpeg(0, timeout_sec=2.0)
                self.assertGreater(seq, 0)
                self.assertTrue(jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9"))

                # Exercise Studio API: gain, PiP layout, bitrate, and local .ts recording
                def post(path: str, body: dict) -> dict:
                    r = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"X-BC-Token": srv.token, "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(r, timeout=5) as out:
                        return json.loads(out.read().decode("utf-8"))

                r_gain = post("/api/studio", {"action": "mic_gain", "value": 1.25})
                self.assertAlmostEqual(r_gain["state"]["engine"]["mic_gain"], 1.25, places=2)

                r_pip = post("/api/studio", {"action": "pip_layout", "corner": "tl", "size": "lg"})
                self.assertEqual(r_pip["state"]["engine"]["pip_corner"], "tl")
                self.assertEqual(r_pip["state"]["engine"]["pip_size"], "lg")

                r_br = post("/api/studio", {"action": "bitrate", "kbps": 4500})
                self.assertEqual(r_br["state"]["engine"]["target_bitrate_kbps"], 4500)

                r_rec_on = post("/api/studio", {"action": "rec_toggle"})
                self.assertTrue(r_rec_on["state"]["engine"]["recording"])
                rec_file = Path(r_rec_on["state"]["engine"]["recording_path"])
                time.sleep(1.5)
                r_rec_off = post("/api/studio", {"action": "rec_toggle"})
                self.assertFalse(r_rec_off["state"]["engine"]["recording"])
                self.assertTrue(rec_file.exists())
                raw_ts = rec_file.read_bytes()
                self.assertGreater(len(raw_ts), 188 * 10)
                self.assertEqual(raw_ts[0], 0x47)  # Authentic MPEG-TS sync byte!

                # Execute real Z80 CP/M .COM command via /api/cpm
                r_cpm = post("/api/cpm", {"cmd": "SHIELD ON"})
                self.assertEqual(r_cpm["rc"], 0)
                self.assertTrue(r_cpm["state"]["engine"]["shield"])
            finally:
                srv.stop()
                eng.stop()


if __name__ == "__main__":
    unittest.main()
