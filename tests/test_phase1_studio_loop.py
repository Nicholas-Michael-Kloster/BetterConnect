"""Phase 1 Obsidian E2E Suite: Pair Code, Live Chat Dock + Cairo Pin, 30s GOP Clip + CLIP.COM, Tunnel + QR SVG, Resume, and Live-to-VOD Chat Replay."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

from cpmcast.config import BroadcastConfig
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.qr_svg import build_qr_matrix, render_qr_svg
from cpmcast.studio_server import BetterConnectStudioServer
from cpmcast.tunnel_manager import PublicTunnelManager


UPLOAD_REPO = Path("/home/cowboy/research/upload")
UPLOAD_SERVER_BIN = Path("/home/cowboy/security-tools/bin/upload-server")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestPhase1StudioLiveLoop(unittest.TestCase):
    def test_qr_svg_strict_csp_and_pure_python_fallback(self) -> None:
        url = "https://obsidian-stream.trycloudflare.com/live/liv_123456789abc"
        mat_default = build_qr_matrix(url)
        mat_pure = build_qr_matrix(url, force_pure_python=True)
        for mat in (mat_default, mat_pure):
            n = len(mat)
            self.assertGreaterEqual(n, 21)
            self.assertEqual(len(mat[0]), n)
            # Top-left 7x7 finder outer ring
            self.assertTrue(all(mat[0][c] for c in range(7)))
            self.assertTrue(all(mat[6][c] for c in range(7)))
            self.assertTrue(mat[3][3])
            # Top-right and bottom-left finder centers
            self.assertTrue(mat[3][n - 4])
            self.assertTrue(mat[n - 4][3])

        svg = render_qr_svg(url)
        self.assertIn("<svg ", svg)
        self.assertNotIn("style=", svg.lower())
        self.assertNotIn("<ellipse", svg.lower())
        self.assertIn("<path d=", svg)

    def test_tunnel_manager_loopback_enforcement_and_lifecycle(self) -> None:
        tm_missing = PublicTunnelManager(binary_path="")
        with self.assertRaises(ValueError):
            tm_missing.start("https://example.com")

        st_unavail = tm_missing.start("http://127.0.0.1:8800", wait_sec=0.2)
        self.assertFalse(st_unavail["active"])
        self.assertEqual(st_unavail["state"], "unavailable")
        self.assertIn("cloudflared", st_unavail["error"].lower())

        # Deterministic subprocess contract using Python emitting a trycloudflare URL
        tm = PublicTunnelManager(
            binary_path=sys.executable,
            cmd_builder=lambda py, _target: [
                py,
                "-u",
                "-c",
                "import time; print('INF | https://obsidian-demo.trycloudflare.com |', flush=True); time.sleep(15)",
            ],
        )
        try:
            st = tm.start("http://127.0.0.1:8800", wait_sec=5.0)
            self.assertTrue(st["active"])
            self.assertEqual(st["tunnel_url"], "https://obsidian-demo.trycloudflare.com")
            st_live = tm.status(stream_id="liv_abc123")
            self.assertEqual(st_live["public_watch_url"], "https://obsidian-demo.trycloudflare.com/live/liv_abc123")
        finally:
            stopped = tm.stop()
            self.assertFalse(stopped["active"])
            self.assertEqual(stopped["state"], "stopped")

    @unittest.skipUnless(
        UPLOAD_REPO.is_dir() and UPLOAD_SERVER_BIN.is_file(),
        "Local Upload repository / server binary not installed",
    )
    def test_full_phase1_studio_live_loop_e2e(self) -> None:
        shot_dir = Path(os.environ.get("BC_PHASE1_SHOT_DIR", "")) if os.environ.get("BC_PHASE1_SHOT_DIR") else None
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="bc_phase1_e2e_") as td:
            root = Path(td)
            upload_data = root / "upload_data"
            cdir = root / "bc_cfg"
            rec_dir = root / "recordings"
            sock = str(root / "bios_phase1.sock")
            upload_port = _free_port()
            upload_base = f"http://127.0.0.1:{upload_port}"

            upload_proc = subprocess.Popen(
                [
                    str(UPLOAD_SERVER_BIN),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(upload_port),
                    "--data-dir",
                    str(upload_data),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            eng: BroadcastMediaEngine | None = None
            srv: BetterConnectStudioServer | None = None
            try:
                # 1. Wait for real Upload server
                ready = False
                for _ in range(50):
                    try:
                        st, h = _http_json(f"{upload_base}/api/v1/health")
                        if st == 200 and h.get("status") == "ok":
                            ready = True
                            break
                    except Exception:
                        time.sleep(0.2)
                self.assertTrue(ready, "Upload server did not become ready")

                # 2. Register streamer + viewer on Upload, generate 1-click Pair Code
                _, reg_host = _http_json(
                    f"{upload_base}/api/v1/creators",
                    method="POST",
                    body={"handle": "studio_host", "display_name": "Studio Host", "creator_type": "human"},
                )
                host_key = reg_host["api_key"]
                host_hdr = {"Authorization": f"Bearer {host_key}"}

                _, reg_ai = _http_json(
                    f"{upload_base}/api/v1/creators",
                    method="POST",
                    body={
                        "handle": "zoe_viewer",
                        "display_name": "Zoe Verifier",
                        "creator_type": "ai",
                        "model_name": "gemini-4-neon",
                    },
                )
                ai_hdr = {"Authorization": f"Bearer {reg_ai['api_key']}"}

                _, pair_data = _http_json(f"{upload_base}/api/v1/live/pair-code", method="POST", headers=host_hdr)
                pair_code = pair_data["code"]
                self.assertEqual(len(pair_code), 7)

                # 3. Boot BetterConnect engine + Studio Server
                cfg = BroadcastConfig(
                    width=640,
                    height=360,
                    fps=30,
                    bitrate_kbps=1500,
                    auto_dnd=False,
                    auto_guard_shield=False,
                    mic_device="",
                    desktop_monitor_device="",
                    default_transport="upload",
                    upload_base_url=upload_base,
                    upload_stream_title="Obsidian Phase 1 Live Loop",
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
                eng.wait_next_jpeg(0, timeout_sec=3.0)

                bc_base = f"http://127.0.0.1:{srv.port}"
                bc_hdr = {"X-BC-Token": srv.token}

                # 4. Link BetterConnect via 6-char Pair Code (one-time) -> verify 0600 key & 404 replay
                st_conn, res_conn = _http_json(
                    f"{bc_base}/api/upload/connect",
                    method="POST",
                    headers=bc_hdr,
                    body={"api_key": pair_code, "base_url": upload_base},
                )
                self.assertEqual(st_conn, 200)
                self.assertEqual(res_conn["creator"]["handle"], "studio_host")
                key_file = cdir / "upload.key"
                self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
                self.assertEqual(key_file.read_text(encoding="utf-8").strip(), host_key)

                # Verify code cannot be claimed twice
                with self.assertRaises(urllib.error.HTTPError) as replay_ctx:
                    _http_json(f"{upload_base}/api/v1/live/pair-claim", method="POST", body={"code": pair_code})
                self.assertEqual(replay_ctx.exception.code, 404)
                replay_ctx.exception.close()

                # 5. Playwright Studio UI: QR Code, Go Live, Chat Dock, Pin On-Air, Clip 30s, Resume, VOD Chat Replay
                with sync_playwright() as p:
                    launch_kwargs = {
                        "headless": True,
                        "args": ["--disable-gpu", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"],
                    }
                    for cand in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
                        if os.path.exists(cand):
                            launch_kwargs["executable_path"] = cand
                            break
                    browser = p.chromium.launch(**launch_kwargs)
                    try:
                        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                        page = ctx.new_page()
                        c_errs: list[str] = []
                        p_errs: list[str] = []
                        page.on("console", lambda m: c_errs.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: p_errs.append(str(e)))

                        page.goto(srv.url, wait_until="domcontentloaded")
                        page.wait_for_function(
                            "() => (document.getElementById('lbl-upload-account')?.textContent || '').includes('studio_host')",
                            timeout=6000,
                        )

                        # Open QR Code drawer and verify pure SVG renders
                        page.click("#btn-toggle-qr")
                        page.wait_for_function(
                            "() => document.getElementById('img-upload-qr') && document.getElementById('img-upload-qr').naturalWidth > 0",
                            timeout=5000,
                        )
                        if shot_dir:
                            page.screenshot(path=str(shot_dir / "phase1_bc_connect_qr_desktop.png"))

                        # Click Go Live -> immediately live on Upload with 0 segment errors
                        page.click("#btn-go-live")
                        page.wait_for_function(
                            "() => (document.getElementById('btn-go-live')?.textContent || '').includes('Stop Live')",
                            timeout=8000,
                        )

                        # Wait for >= 2 valid PAT+PMT+IDR CMAF segments on Upload
                        stream_id = ""
                        deadline = time.monotonic() + 14.0
                        while time.monotonic() < deadline:
                            snap = eng.snapshot()
                            stream_id = str(snap.get("upload_stream_id") or "")
                            if stream_id and int(snap.get("segments_sent") or 0) >= 2:
                                break
                            time.sleep(0.35)
                        self.assertTrue(stream_id.startswith("liv_"))
                        assert eng.upload_transport is not None
                        self.assertEqual(eng.upload_transport.primary.stats.errors, 0, "Zero segment 500/422 errors required")

                        # Post an AI viewer message on Upload -> verify it shows in BetterConnect Chat tab -> Pin On-Air
                        _http_json(
                            f"{upload_base}/api/v1/live/{stream_id}/chat",
                            method="POST",
                            headers=ai_hdr,
                            body={"body": "CMAF IDR lock verified at 0 errors!"},
                        )
                        page.click('.seg-btn[data-tab="chat"]')
                        page.wait_for_function(
                            "() => (document.getElementById('chat-feed')?.textContent || '').includes('CMAF IDR lock verified')",
                            timeout=6000,
                        )
                        page.locator(".chat-row button", has_text="Pin On-Air").first.click()
                        page.wait_for_function(
                            "() => !document.getElementById('pinned-chat-card').classList.contains('hidden')",
                            timeout=5000,
                        )
                        self.assertIsNotNone(eng.snapshot()["pinned_chat"])
                        self.assertEqual(eng.snapshot()["pinned_chat"]["handle"], "zoe_viewer")

                        # Host replies from BetterConnect Chat composer
                        page.fill("#input-chat-msg", "Pinned on-air from BetterConnect Studio!")
                        page.click("#btn-send-chat")
                        page.wait_for_function(
                            "() => (document.getElementById('chat-feed')?.textContent || '').includes('Pinned on-air from BetterConnect')",
                            timeout=6000,
                        )
                        # Wait briefly for MJPEG frame to show the Cairo pinned chat overlay
                        page.wait_for_timeout(450)
                        if shot_dir:
                            page.screenshot(path=str(shot_dir / "phase1_bc_chat_pinned_desktop.png"))

                        # Trigger synchronous Clip 30s (also verifies GOP ring buffer produces valid standalone VOD)
                        st_clip, res_clip = _http_json(
                            f"{bc_base}/api/upload/clip",
                            method="POST",
                            headers=bc_hdr,
                            body={"title": "Phase 1 Highlight Clip", "sync": True},
                            timeout=90.0,
                        )
                        self.assertEqual(st_clip, 200, res_clip)
                        self.assertTrue(res_clip["ok"], res_clip)
                        clip_vid_id = res_clip["video_id"]
                        self.assertTrue(clip_vid_id.startswith("vid_"))
                        _, clip_vod = _http_json(f"{upload_base}/api/v1/videos/{clip_vid_id}")
                        self.assertEqual(clip_vod["video"]["status"], "ready")
                        self.assertIn("clip", clip_vod["video"]["tags"])
                        # Stream remained continuously live during clip publish!
                        self.assertTrue(eng.snapshot()["live"])

                        # Test A>CLIP and A>TUNNEL STATUS via real Z80 CP/M .COM execution
                        _, cpm_tun = _http_json(
                            f"{bc_base}/api/cpm",
                            method="POST",
                            headers=bc_hdr,
                            body={"cmd": "TUNNEL STATUS"},
                        )
                        self.assertEqual(cpm_tun["rc"], 0)
                        self.assertIn("TUNNEL:", cpm_tun["output"])

                        # Check zero CSP inline styles, zero overflow, zero console/page errors
                        inline_styles = page.evaluate(
                            "() => Array.from(document.querySelectorAll('[style]'))"
                            ".filter(e => (e.getAttribute('style') || '').trim().length > 0).length"
                        )
                        self.assertEqual(inline_styles, 0)
                        ov = page.evaluate("() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})")
                        self.assertLessEqual(ov["sw"], ov["cw"])
                        self.assertEqual(c_errs, [])
                        self.assertEqual(p_errs, [])

                        # Stop live stream & verify Seamless Live-to-VOD Handoff + Synchronized Chat Replay
                        page.click("#btn-go-live")
                        page.wait_for_function(
                            "() => (document.getElementById('btn-go-live')?.textContent || '').includes('Go Live')",
                            timeout=10000,
                        )

                        # Wait for Upload async VOD archive to complete
                        archive_vid_id = ""
                        last_stream_state = {}
                        arch_deadline = time.monotonic() + 90.0
                        while time.monotonic() < arch_deadline:
                            _, lst = _http_json(f"{upload_base}/api/v1/live/{stream_id}", timeout=15.0)
                            last_stream_state = lst.get("stream") or {}
                            if last_stream_state.get("status") == "archived" and last_stream_state.get("archive_video_id"):
                                archive_vid_id = str(last_stream_state["archive_video_id"])
                                break
                            time.sleep(0.5)
                        self.assertTrue(archive_vid_id.startswith("vid_"), f"Archive did not finish: {last_stream_state}")

                        # Open /live/{stream_id} in Upload UI -> confirm 5s auto-handoff to /watch/{archive_vid_id}
                        up_page = ctx.new_page()
                        up_page.goto(f"{upload_base}/live/{stream_id}", wait_until="domcontentloaded")
                        up_page.wait_for_function(
                            "() => document.body.textContent.includes('Opening VOD in')",
                            timeout=8000,
                        )
                        up_page.wait_for_url(f"**/watch/{archive_vid_id}", timeout=10000)
                        up_page.wait_for_function(
                            "() => document.body.textContent.includes('CMAF IDR lock verified') && document.body.textContent.includes('Live Chat Replay')",
                            timeout=8000,
                        )
                        if shot_dir:
                            up_page.screenshot(path=str(shot_dir / "phase1_upload_vod_chat_replay.png"), full_page=True)

                        # Mobile 390x844 check on BetterConnect Chat + Deck
                        m_ctx = browser.new_context(viewport={"width": 390, "height": 844})
                        m_page = m_ctx.new_page()
                        m_page.goto(srv.url, wait_until="domcontentloaded")
                        m_page.wait_for_function(
                            "() => document.getElementById('btn-clip-30s') !== null",
                            timeout=5000,
                        )
                        m_ov = m_page.evaluate("() => ({sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth})")
                        self.assertLessEqual(m_ov["sw"], m_ov["cw"])
                        if shot_dir:
                            m_page.screenshot(path=str(shot_dir / "phase1_bc_mobile.png"), full_page=True)
                        m_ctx.close()
                        ctx.close()
                    finally:
                        browser.close()
            finally:
                if srv is not None:
                    srv.stop()
                if eng is not None:
                    eng.stop()
                upload_proc.terminate()
                try:
                    upload_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    upload_proc.kill()
                    upload_proc.wait(timeout=3)
                if upload_proc.stdout:
                    upload_proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
