"""Tests for BetterConnect v2.2 Studio Server, CSP, MJPEG bus, gain/PiP/REC controls, Playwright UI, and preflight."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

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
        deck = (REPO_ROOT / "cpmcast" / "deck_ui.py").read_text(encoding="utf-8")

        for blob in (html, css, js, deck):
            self.assertNotIn("\u2014", blob)
            self.assertNotIn("https://cdn", blob.lower())
            self.assertNotIn("fonts.googleapis.com", blob.lower())

        self.assertNotIn("style=", html)
        self.assertNotIn("onclick=", html.lower())
        self.assertNotIn(".style.", js)
        self.assertNotIn("||||", html)
        self.assertNotIn("||||", js)
        self.assertIn("Nuclide Research |||", js)
        self.assertIn("BetterConnect 2.2 [Nuclide Research |||]", js)
        self.assertIn("BetterConnect v2.2", deck)
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 560px)", css)
        self.assertIn("<progress", html)
        self.assertIn("btn-restore-window", html)
        self.assertIn("select-key-kind", html)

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
                ctx.exception.close()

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

    def test_playwright_desktop_and_mobile_studio_ui(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios_pw.sock")
            shot_dir = Path(os.environ.get("BC_SCREENSHOT_DIR", td))
            shot_dir.mkdir(parents=True, exist_ok=True)
            desktop_shot = shot_dir / "studio_desktop.png"
            mobile_shot = shot_dir / "studio_mobile.png"

            cfg = BroadcastConfig(
                width=640,
                height=360,
                fps=30,
                bitrate_kbps=6000,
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
                recordings_dir=cdir / "recordings",
            )
            srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            srv.start(auto_probe=False)
            try:
                # Allow MJPEG generator to produce at least one frame before browser connects
                eng.wait_next_jpeg(0, timeout_sec=2.0)

                with sync_playwright() as p:
                    launch_kwargs = {
                        "headless": True,
                        "args": ["--disable-gpu", "--disable-dev-shm-usage"],
                    }
                    for candidate in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
                        if os.path.exists(candidate):
                            launch_kwargs["executable_path"] = candidate
                            break
                    try:
                        browser = p.chromium.launch(**launch_kwargs)
                    except Exception:
                        browser = p.chromium.launch(headless=True)
                    try:
                        # 1. Desktop 1440x900
                        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                        page = ctx.new_page()
                        console_errors = []
                        page_errors = []
                        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: page_errors.append(str(e)))

                        resp = page.goto(srv.url, wait_until="domcontentloaded")
                        self.assertIsNotNone(resp)
                        self.assertEqual(resp.status, 200)
                        csp = resp.headers.get("content-security-policy", "")
                        self.assertIn("default-src 'self'", csp)
                        self.assertIn("frame-ancestors 'none'", csp)

                        page.wait_for_function(
                            "() => document.getElementById('cpm-log') && "
                            "document.getElementById('cpm-log').textContent.includes('BetterConnect 2.2')",
                            timeout=5000,
                        )
                        page.wait_for_timeout(700)

                        # Strict zero non-empty inline style= attribute check in live DOM
                        inline_styles = page.evaluate(
                            "() => Array.from(document.querySelectorAll('[style]'))"
                            ".filter(e => (e.getAttribute('style') || '').trim().length > 0)"
                            ".map(e => [e.tagName, e.id, e.getAttribute('style')])"
                        )
                        self.assertEqual(inline_styles, [])

                        # Zero horizontal overflow on 1440x900
                        overflow_d = page.evaluate(
                            "() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })"
                        )
                        self.assertLessEqual(overflow_d["sw"], overflow_d["cw"])

                        # Scale labels present on telemetry chart
                        self.assertEqual(page.locator("#chart-min").text_content(), "0k")
                        self.assertIn("k", page.locator("#chart-max").text_content() or "")

                        # Capture clean desktop screenshot on Connect tab
                        page.screenshot(path=str(desktop_shot))

                        # Exercise Scene Preset + Tab Switching + Z80 CP/M .COM execution
                        page.locator('.scene-btn[data-scene="fullscreen"]').click()
                        page.wait_for_timeout(200)

                        page.locator('.seg-btn[data-tab="studio"]').click()
                        self.assertFalse(page.locator("#tab-studio").evaluate("el => el.classList.contains('hidden')"))

                        page.locator('.seg-btn[data-tab="cpm"]').click()
                        self.assertFalse(page.locator("#tab-cpm").evaluate("el => el.classList.contains('hidden')"))

                        page.fill("#input-cpm", "SHIELD ON")
                        page.click("#btn-run-cpm")
                        page.wait_for_function(
                            "() => document.getElementById('pill-state-text').textContent === 'SHIELD ACTIVE'",
                            timeout=5000,
                        )
                        self.assertTrue(eng.shield)

                        page.fill("#input-cpm", "SHIELD OFF")
                        page.click("#btn-run-cpm")
                        page.wait_for_function(
                            "() => document.getElementById('pill-state-text').textContent === 'STANDBY'",
                            timeout=5000,
                        )

                        # Re-check non-empty inline styles after all interactions
                        inline_styles_after = page.evaluate(
                            "() => Array.from(document.querySelectorAll('[style]'))"
                            ".filter(e => (e.getAttribute('style') || '').trim().length > 0)"
                            ".map(e => [e.tagName, e.id, e.getAttribute('style')])"
                        )
                        self.assertEqual(inline_styles_after, [])
                        self.assertEqual(console_errors, [])
                        self.assertEqual(page_errors, [])
                        ctx.close()

                        # 2. Mobile 390x844
                        m_ctx = browser.new_context(viewport={"width": 390, "height": 844})
                        m_page = m_ctx.new_page()
                        m_console_errors = []
                        m_page_errors = []
                        m_page.on("console", lambda m: m_console_errors.append(m.text) if m.type == "error" else None)
                        m_page.on("pageerror", lambda e: m_page_errors.append(str(e)))

                        m_resp = m_page.goto(srv.url, wait_until="domcontentloaded")
                        self.assertIsNotNone(m_resp)
                        self.assertEqual(m_resp.status, 200)
                        m_page.wait_for_function(
                            "() => document.getElementById('cpm-log') && "
                            "document.getElementById('cpm-log').textContent.includes('BetterConnect 2.2')",
                            timeout=5000,
                        )
                        m_page.wait_for_timeout(700)

                        overflow_m = m_page.evaluate(
                            "() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })"
                        )
                        self.assertLessEqual(overflow_m["sw"], overflow_m["cw"])
                        m_styles = m_page.evaluate(
                            "() => Array.from(document.querySelectorAll('[style]'))"
                            ".filter(e => (e.getAttribute('style') || '').trim().length > 0)"
                            ".map(e => [e.tagName, e.id, e.getAttribute('style')])"
                        )
                        self.assertEqual(m_styles, [])

                        # Visible mobile touch targets >= 44px
                        touch_heights = m_page.evaluate(
                            "() => Array.from(document.querySelectorAll('.btn-pill, .seg-btn, .scene-btn'))"
                            ".map(el => el.getBoundingClientRect().height)"
                            ".filter(h => h > 0)"
                        )
                        self.assertGreater(len(touch_heights), 0)
                        self.assertGreaterEqual(min(touch_heights), 44.0)

                        m_page.screenshot(path=str(mobile_shot), full_page=True)
                        self.assertEqual(m_console_errors, [])
                        self.assertEqual(m_page_errors, [])
                        m_ctx.close()
                    finally:
                        browser.close()
            finally:
                srv.stop()
                eng.stop()


if __name__ == "__main__":
    unittest.main()
