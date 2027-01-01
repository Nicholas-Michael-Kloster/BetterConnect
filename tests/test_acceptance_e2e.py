"""Cross-milestone black-box acceptance tests for BetterConnect (CPM-CAST 2.2)."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cpmcast import CONSTITUTIONAL_INVARIANTS
from cpmcast.config import BroadcastConfig, load_stream_key, save_privacy_rules
from cpmcast.cpm_bridge import REPO_ROOT
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.privacy_guard import PrivacyGuard
from cpmcast.studio_server import STRICT_CSP, BetterConnectStudioServer
from cpmcast.youtube_transport import YouTubeHlsIngest


class _LoopbackHlsCaptureHandler(http.server.BaseHTTPRequestHandler):
    segments: list[tuple[str, int]] = []
    playlists: list[str] = []

    def do_PUT(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        if "file=media.m3u8" in self.path:
            _LoopbackHlsCaptureHandler.playlists.append(body.decode("ascii", errors="ignore"))
        elif ".ts" in self.path:
            _LoopbackHlsCaptureHandler.segments.append((self.path, len(body)))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, _fmt: str, *_args: object) -> None:
        return


class TestBetterConnectAcceptanceE2E(unittest.TestCase):
    """Black-box integration and hygiene acceptance suite across all 6 BetterConnect areas."""

    def _http_get_json(self, base: str, token: str, path: str) -> tuple[int, dict, dict]:
        req = urllib.request.Request(f"{base}{path}", headers={"X-BC-Token": token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            payload = json.loads(resp.read().decode("utf-8"))
            return resp.status, headers, payload

    def _http_post_json(self, base: str, token: str, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{base}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"X-BC-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_cross_boundary_z80_studio_http_media_engine_and_transport(self) -> None:
        _LoopbackHlsCaptureHandler.segments = []
        _LoopbackHlsCaptureHandler.playlists = []
        hls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHlsCaptureHandler)
        hls_port = hls_srv.server_address[1]
        hls_thread = threading.Thread(target=hls_srv.serve_forever, daemon=True)
        hls_thread.start()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "cfg"
            rec_dir = root / "recordings"
            sock = str(root / "bios_e2e.sock")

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
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                enable_mjpeg_preview=False,
                recordings_dir=rec_dir,
            )
            srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            srv.start(auto_probe=False)
            try:
                base = f"http://127.0.0.1:{srv.port}"

                # 0. Initial state: vault not ready, default PiP BR/MD
                st_code, _, init_state = self._http_get_json(base, srv.token, "/api/state")
                self.assertEqual(st_code, 200)
                self.assertFalse(init_state["engine"]["vault_ready"])
                self.assertEqual(init_state["engine"]["pip_corner"], "br")
                self.assertEqual(init_state["engine"]["pip_size"], "md")

                _, init_cpm = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(init_cpm["rc"], 0)
                self.assertTrue(init_cpm["ipc_connected"])
                self.assertEqual(init_cpm["ext_status_bits"] & 0x04, 0)
                self.assertEqual(init_cpm["pip_state"], 0x07)

                # 1. Store HLS and RTMPS stream keys via POST /api/key, verify 0600, vault_ready, & Z80 0x4B bit2
                hls_secret = "yt-hls-acceptance-secret-01"
                rtmps_secret = "yt-rtmps-acceptance-secret-02"
                code_hls, res_hls = self._http_post_json(
                    base, srv.token, "/api/key", {"key": hls_secret, "kind": "hls"}
                )
                self.assertEqual(code_hls, 200)
                self.assertTrue(res_hls["ok"])
                self.assertTrue(res_hls["state"]["engine"]["vault_ready"])

                code_rtmps, res_rtmps = self._http_post_json(
                    base, srv.token, "/api/key", {"key": rtmps_secret, "kind": "rtmps"}
                )
                self.assertEqual(code_rtmps, 200)
                self.assertTrue(res_rtmps["ok"])

                for fname, expected in (("youtube_hls.key", hls_secret), ("youtube_rtmps.key", rtmps_secret)):
                    kf = cdir / fname
                    self.assertTrue(kf.exists())
                    self.assertEqual(stat.S_IMODE(kf.stat().st_mode), 0o600)
                    self.assertEqual(kf.read_text(encoding="utf-8").strip(), expected)

                self.assertEqual(load_stream_key("hls", cdir), hls_secret)
                self.assertEqual(load_stream_key("rtmps", cdir), rtmps_secret)

                _, _, state_after_key = self._http_get_json(base, srv.token, "/api/state")
                self.assertTrue(state_after_key["engine"]["vault_ready"])
                serialized_state = json.dumps(state_after_key)
                self.assertNotIn(hls_secret, serialized_state)
                self.assertNotIn(rtmps_secret, serialized_state)

                _, cpm_status_key = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_status_key["rc"], 0)
                self.assertEqual(cpm_status_key["ext_status_bits"] & 0x04, 0x04)
                self.assertIn("VAULT: OK", cpm_status_key["output"])

                # 2. Drive REC ON -> STATUS (0x4B bit0) -> REC OFF via POST /api/cpm
                _, cpm_rec_on = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "REC ON"})
                self.assertEqual(cpm_rec_on["rc"], 0)
                self.assertTrue(cpm_rec_on["state"]["engine"]["recording"])
                rec_path = Path(cpm_rec_on["state"]["engine"]["recording_path"])
                self.assertEqual(rec_path.parent, rec_dir)

                _, _, state_rec_on = self._http_get_json(base, srv.token, "/api/state")
                self.assertTrue(state_rec_on["engine"]["recording"])

                _, cpm_status_rec = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_status_rec["rc"], 0)
                self.assertEqual(cpm_status_rec["ext_status_bits"] & 0x01, 0x01)
                self.assertIn("REC: ON", cpm_status_rec["output"])

                time.sleep(1.2)
                _, cpm_rec_off = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "REC OFF"})
                self.assertEqual(cpm_rec_off["rc"], 0)
                self.assertFalse(cpm_rec_off["state"]["engine"]["recording"])
                self.assertTrue(rec_path.exists())
                rec_bytes = rec_path.read_bytes()
                self.assertGreater(len(rec_bytes), 188)
                self.assertEqual(rec_bytes[0], 0x47)

                # 3. Drive PIP BL LG -> verify GET /api/state & Z80 STATUS port 0x4C telemetry
                _, cpm_pip = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "PIP BL LG"})
                self.assertEqual(cpm_pip["rc"], 0)
                _, _, state_pip = self._http_get_json(base, srv.token, "/api/state")
                self.assertEqual(state_pip["engine"]["pip_corner"], "bl")
                self.assertEqual(state_pip["engine"]["pip_size"], "lg")

                _, cpm_status_pip = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_status_pip["rc"], 0)
                self.assertEqual(cpm_status_pip["pip_state"], 0x0A)  # bl=2 (bits0..1), lg=2<<2=8 (bits2..3)
                self.assertIn("PIP: BL/LG", cpm_status_pip["output"])

                # 4. Drive SHIELD ON -> STATUS -> SHIELD OFF via POST /api/cpm
                _, cpm_sh_on = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "SHIELD ON"})
                self.assertEqual(cpm_sh_on["rc"], 0)
                _, _, state_sh_on = self._http_get_json(base, srv.token, "/api/state")
                self.assertTrue(state_sh_on["engine"]["shield"])
                self.assertEqual(state_sh_on["engine"]["scene"], "shield")
                self.assertFalse(state_sh_on["engine"]["mic"])
                self.assertFalse(state_sh_on["engine"]["desktop"])

                _, cpm_status_sh_on = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_status_sh_on["rc"], 0)
                self.assertEqual(cpm_status_sh_on["status_bits"] & 0x02, 0x02)
                self.assertIn("SHIELD: ON", cpm_status_sh_on["output"])

                _, cpm_sh_off = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "SHIELD OFF"})
                self.assertEqual(cpm_sh_off["rc"], 0)
                _, _, state_sh_off = self._http_get_json(base, srv.token, "/api/state")
                self.assertFalse(state_sh_off["engine"]["shield"])
                self.assertTrue(state_sh_off["engine"]["mic"])
                self.assertTrue(state_sh_off["engine"]["desktop"])

                _, cpm_status_sh_off = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_status_sh_off["rc"], 0)
                self.assertEqual(cpm_status_sh_off["status_bits"] & 0x02, 0)
                self.assertIn("SHIELD: OFF", cpm_status_sh_off["output"])

                # 5. Drive POST /api/studio scene presets & verify engine.snapshot()["scene"]
                for scene_name in ("standby", "screen_pip", "fullscreen", "shield", "standby"):
                    code_sc, res_sc = self._http_post_json(
                        base, srv.token, "/api/studio", {"action": "scene", "scene": scene_name}
                    )
                    self.assertEqual(code_sc, 200)
                    self.assertTrue(res_sc["ok"])
                    self.assertEqual(eng.snapshot()["scene"], scene_name)
                    self.assertEqual(res_sc["state"]["engine"]["scene"], scene_name)

                # 6. Cross-boundary Media Engine -> HLS Dual Transport -> Studio HTTP -> Z80 STATUS/STOP
                hls_base = f"http://127.0.0.1:{hls_port}/http_upload_hls"
                ingest = YouTubeHlsIngest(
                    stream_key=hls_secret,
                    enable_backup=True,
                    target_seg_sec=1.5,
                    primary_base=hls_base,
                    backup_base=hls_base,
                )
                with eng._transport_lock:
                    eng.hls_transport = ingest
                    eng.live = True
                    eng.transport_mode = "hls"
                    eng._live_start_ts = time.monotonic()

                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    if _LoopbackHlsCaptureHandler.segments and _LoopbackHlsCaptureHandler.playlists:
                        break
                    time.sleep(0.2)

                self.assertGreater(len(_LoopbackHlsCaptureHandler.segments), 0)
                self.assertGreater(len(_LoopbackHlsCaptureHandler.playlists), 0)

                _, _, state_live = self._http_get_json(base, srv.token, "/api/state")
                self.assertTrue(state_live["engine"]["live"])
                self.assertEqual(state_live["engine"]["transport_mode"], "hls")
                self.assertGreater(state_live["engine"]["primary_bytes"], 0)
                self.assertGreater(state_live["engine"]["backup_bytes"], 0)
                self.assertIn(state_live["engine"]["active_ingest_role"], ("PRIMARY", "BACKUP", "DUAL"))

                _, cpm_live_status = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STATUS"})
                self.assertEqual(cpm_live_status["rc"], 0)
                self.assertEqual(cpm_live_status["status_bits"] & 0x01, 0x01)
                self.assertEqual(cpm_live_status["transport_mode"], 2)

                _, cpm_stop = self._http_post_json(base, srv.token, "/api/cpm", {"cmd": "STOP"})
                self.assertEqual(cpm_stop["rc"], 0)
                self.assertFalse(cpm_stop["state"]["engine"]["live"])
                self.assertEqual(cpm_stop["state"]["engine"]["transport_mode"], "idle")
            finally:
                srv.stop()
                eng.stop()
                hls_srv.shutdown()
                hls_srv.server_close()
                hls_thread.join(timeout=2.0)

    def test_security_headers_csp_auth_and_privacy_guard_isolation(self) -> None:
        # Verify STRICT_CSP forbids inline styles/scripts, frames, forms, and objects
        csp_parts = {part.strip() for part in STRICT_CSP.split(";") if part.strip()}
        self.assertIn("default-src 'self'", csp_parts)
        self.assertIn("style-src 'self'", csp_parts)
        self.assertIn("script-src 'self'", csp_parts)
        self.assertIn("frame-ancestors 'none'", csp_parts)
        self.assertIn("form-action 'none'", csp_parts)
        self.assertIn("object-src 'none'", csp_parts)
        self.assertIn("base-uri 'none'", csp_parts)
        self.assertNotIn("'unsafe-inline'", STRICT_CSP)
        self.assertNotIn("'unsafe-eval'", STRICT_CSP)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "cfg"
            sock = str(root / "bios_sec.sock")
            save_privacy_rules(["vault-secret-token"], config_dir=cdir)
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
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                enable_mjpeg_preview=False,
                recordings_dir=root / "recordings",
            )
            srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            srv.start(auto_probe=False)
            try:
                base = f"http://127.0.0.1:{srv.port}"

                # Missing token rejected with 403
                with self.assertRaises(urllib.error.HTTPError) as unauth_ctx:
                    urllib.request.urlopen(f"{base}/api/state", timeout=3)
                self.assertEqual(unauth_ctx.exception.code, 403)
                unauth_ctx.exception.close()

                # Spoofed Host rejected with 403
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                try:
                    conn.request("GET", "/api/state", headers={"Host": "evil.example:80", "X-BC-Token": srv.token})
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 403)
                finally:
                    conn.close()

                # Spoofed Origin rejected with 403
                conn2 = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                try:
                    conn2.request(
                        "POST",
                        "/api/key",
                        body=b'{"key":"abc","kind":"hls"}',
                        headers={
                            "Host": f"127.0.0.1:{srv.port}",
                            "Origin": "https://attacker.invalid",
                            "X-BC-Token": srv.token,
                            "Content-Type": "application/json",
                            "Content-Length": "26",
                        },
                    )
                    resp2 = conn2.getresponse()
                    resp2.read()
                    self.assertEqual(resp2.status, 403)
                finally:
                    conn2.close()

                # CRLF stream key rejected with 400
                _, hdrs, _ = self._http_get_json(base, srv.token, "/api/state")
                self.assertEqual(hdrs.get("content-security-policy"), STRICT_CSP)
                self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                self.assertEqual(hdrs.get("cross-origin-resource-policy"), "same-origin")
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

                bad_key_req = urllib.request.Request(
                    f"{base}/api/key",
                    data=json.dumps({"key": "bad\r\nX-Inject: 1", "kind": "hls"}).encode("utf-8"),
                    headers={"X-BC-Token": srv.token, "Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as bad_ctx:
                    urllib.request.urlopen(bad_key_req, timeout=3)
                self.assertEqual(bad_ctx.exception.code, 400)
                bad_body = json.loads(bad_ctx.exception.read().decode("utf-8"))
                bad_ctx.exception.close()
                self.assertFalse(bad_body["ok"])

                # PrivacyGuard env hygiene check inside isolated process environment
                guard = PrivacyGuard(config_dir=cdir)
                old_env = os.environ.get("YOUTUBE_STREAM_KEY")
                os.environ["YOUTUBE_STREAM_KEY"] = "secret-env-key-1234"
                try:
                    audit = guard.run_audit()
                    self.assertFalse(audit["zero_env_key_leak"])
                    self.assertFalse(audit["passed"])
                finally:
                    if old_env is None:
                        os.environ.pop("YOUTUBE_STREAM_KEY", None)
                    else:
                        os.environ["YOUTUBE_STREAM_KEY"] = old_env
            finally:
                srv.stop()
                eng.stop()

    def test_repo_hygiene_web_assets_and_constitutional_invariants(self) -> None:
        # 1. Zero U+2014 em dashes across all tracked source/web/C/asm/test files
        tracked = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "ls-files"],
            text=True,
        ).splitlines()
        self.assertGreater(len(tracked), 20)
        binary_suffixes = {".woff2", ".com", ".png", ".jpg", ".jpeg", ".gif", ".ico"}
        em_dash_hits: list[str] = []
        for rel in tracked:
            p = REPO_ROOT / rel
            if not p.is_file() or p.suffix.lower() in binary_suffixes:
                continue
            content = p.read_text(encoding="utf-8", errors="strict")
            if "\u2014" in content:
                em_dash_hits.append(rel)
        self.assertEqual(em_dash_hits, [], f"Found U+2014 em dashes in tracked files: {em_dash_hits}")

        # 2. Strict CSP / zero-inline / zero-CDN / brand audit on cpmcast/web/studio.{html,css,js}
        web_dir = REPO_ROOT / "cpmcast" / "web"
        html = (web_dir / "studio.html").read_text(encoding="utf-8")
        css = (web_dir / "studio.css").read_text(encoding="utf-8")
        js = (web_dir / "studio.js").read_text(encoding="utf-8")

        # Zero inline style= attributes
        self.assertIsNone(re.search(r"\bstyle\s*=", html, re.IGNORECASE))
        # Zero .style. DOM mutations in JS
        self.assertNotIn(".style.", js)
        # Zero inline <script> blocks (every <script> tag must use src= and have empty body)
        script_tags = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.IGNORECASE | re.DOTALL)
        self.assertGreater(len(script_tags), 0)
        for attrs, body in script_tags:
            self.assertRegex(attrs, r'\bsrc\s*=\s*"/studio\.js"')
            self.assertEqual(body.strip(), "", "Inline <script> body must be empty")
        # Zero on*= event attributes in HTML
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE))
        # Zero external http(s):// CDN references
        for name, blob in (("studio.html", html), ("studio.css", css), ("studio.js", js)):
            urls = re.findall(r"https?://[^\s\"'<>)]+", blob, re.IGNORECASE)
            self.assertEqual(urls, [], f"External http(s) URLs found in {name}: {urls}")
            self.assertNotIn("||||", blob)
            self.assertIn("Nuclide Research |||", blob)

        # 3. Verify all 7 non-clinical constitutional invariants
        expected_invariants = {
            "advisory_only": True,
            "clinical_action_authorized": False,
            "cure_claim": False,
            "wet_lab_validation_required": True,
            "sentience_claimed": False,
            "zoe_clone_claimed": False,
            "l5_agi_qualified": False,
        }
        self.assertEqual(CONSTITUTIONAL_INVARIANTS, expected_invariants)


if __name__ == "__main__":
    unittest.main()
