"""End-to-end tests for BetterConnect -> Upload immediate one-click live streaming."""

from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

# Ensure local sibling Upload package is importable for full cross-platform E2E tests
UPLOAD_SRC = Path("/home/cowboy/research/upload/src")
if UPLOAD_SRC.is_dir() and str(UPLOAD_SRC) not in sys.path:
    sys.path.insert(0, str(UPLOAD_SRC))

from cpmcast.config import BroadcastConfig, key_vault_status, load_stream_key
from cpmcast.cpm_bridge import exec_cpm_command
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.studio_server import BetterConnectStudioServer
from cpmcast.upload_transport import (
    is_loopback_upload_url,
    normalize_upload_base_url,
    probe_upload_server,
)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveUploadTestServer:
    """Runs a real Upload FastAPI/uvicorn instance on a loopback ephemeral port."""

    def __init__(self, data_dir: Path) -> None:
        from upload.config import Settings
        from upload.server import create_app

        self.port = _free_tcp_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        cfg = Settings.from_env(data_dir=data_dir)
        self.app = create_app(cfg)
        self._uv_cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(self._uv_cfg)
        self._thread = threading.Thread(target=self._server.run, name="test-upload-uvicorn", daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            res = probe_upload_server(self.base_url, timeout_sec=0.5)
            if res.get("ok"):
                return
            time.sleep(0.1)
        raise RuntimeError("Upload test server failed to start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


class TestUploadLiveIntegration(unittest.TestCase):
    def test_z80_cpm_live_upload_and_status_offline(self) -> None:
        r_bare = exec_cpm_command("LIVE", ipc_sock="")
        self.assertEqual(r_bare["rc"], 0)
        self.assertEqual(r_bare["transport_mode"], 4)
        self.assertIn("UPLOAD ACCOUNT LIVE INGEST", r_bare["output"])

        r_upl = exec_cpm_command("LIVE UPLOAD", ipc_sock="")
        self.assertEqual(r_upl["rc"], 0)
        self.assertEqual(r_upl["transport_mode"], 4)
        self.assertIn("UPLOAD ACCOUNT LIVE INGEST", r_upl["output"])

    def test_upload_url_validation(self) -> None:
        self.assertEqual(normalize_upload_base_url("http://127.0.0.1:8800/"), "http://127.0.0.1:8800")
        self.assertTrue(is_loopback_upload_url("http://127.0.0.1:8800"))
        self.assertTrue(is_loopback_upload_url("http://localhost:8800"))
        self.assertFalse(is_loopback_upload_url("https://upload.example.com"))
        for bad in ("ftp://127.0.0.1:8800", "http://127.0.0.1:8800\r\nX: 1", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                normalize_upload_base_url(bad)

    def test_one_click_go_live_streams_immediately_to_upload_and_plays_in_chromium(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upload_srv = _LiveUploadTestServer(root / "upload_data")
            upload_srv.start()

            cdir = root / "bc_cfg"
            sock = str(root / "bios_upload.sock")
            cfg = BroadcastConfig(
                width=640,
                height=360,
                fps=30,
                bitrate_kbps=1500,
                default_transport="upload",
                upload_base_url=upload_srv.base_url,
                upload_stream_title="One-Click BetterConnect Live",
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
                recordings_dir=root / "recordings",
            )
            bc_srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            bc_srv.start(auto_probe=False)
            bc_srv.run_upload_probe_sync()

            try:
                bc_base = f"http://127.0.0.1:{bc_srv.port}"

                def post_bc(path: str, body: dict) -> dict:
                    req = urllib.request.Request(
                        f"{bc_base}{path}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"X-BC-Token": bc_srv.token, "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # 1. Pre-create a specific personal Upload account and link it via /api/upload/connect
                reg_req = urllib.request.Request(
                    f"{upload_srv.base_url}/api/v1/creators",
                    data=json.dumps({
                        "handle": "nick_studio",
                        "display_name": "Nick Studio",
                        "creator_type": "human",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(reg_req, timeout=5) as r_reg:
                    reg_data = json.loads(r_reg.read().decode("utf-8"))
                user_api_key = reg_data["api_key"]

                conn_res = post_bc(
                    "/api/upload/connect",
                    {
                        "api_key": user_api_key,
                        "base_url": upload_srv.base_url,
                        "title": "Nick Live from BetterConnect",
                    },
                )
                self.assertTrue(conn_res["ok"])
                self.assertEqual(conn_res["creator"]["handle"], "nick_studio")
                self.assertEqual(load_stream_key("upload", cdir), user_api_key)
                self.assertEqual(stat.S_IMODE((cdir / "upload.key").stat().st_mode), 0o600)
                self.assertNotIn(user_api_key, json.dumps(conn_res))
                vstat = key_vault_status(cdir)
                self.assertTrue(vstat["upload_key_ready"])
                self.assertNotIn(user_api_key, json.dumps(vstat))

                # 2. Launch Playwright Chromium on BetterConnect UI and click the Go Live button directly!
                shot_dir = Path(os.environ.get("BC_SCREENSHOT_DIR", td))
                shot_dir.mkdir(parents=True, exist_ok=True)
                eng.wait_next_jpeg(0, timeout_sec=2.0)

                with sync_playwright() as p:
                    launch_kwargs = {"headless": True, "args": ["--disable-gpu", "--disable-dev-shm-usage"]}
                    for cand in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
                        if os.path.exists(cand):
                            launch_kwargs["executable_path"] = cand
                            break
                    try:
                        browser = p.chromium.launch(**launch_kwargs)
                    except Exception:
                        browser = p.chromium.launch(headless=True)
                    try:
                        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                        bc_page = ctx.new_page()
                        bc_errors: list[str] = []
                        bc_page.on("pageerror", lambda e: bc_errors.append(str(e)))
                        bc_page.goto(bc_srv.url, wait_until="domcontentloaded")
                        bc_page.wait_for_function(
                            "() => document.getElementById('lbl-upload-account') && "
                            "document.getElementById('lbl-upload-account').textContent.includes('@nick_studio')",
                            timeout=6000,
                        )
                        # Click the primary live stream button!
                        bc_page.click("#btn-go-live")
                        bc_page.wait_for_function(
                            "() => document.getElementById('btn-go-live').textContent.trim() === 'Stop Live'",
                            timeout=8000,
                        )
                        bc_page.wait_for_timeout(3200)
                        bc_page.screenshot(path=str(shot_dir / "betterconnect_upload_live.png"))

                        snap = eng.snapshot()
                        self.assertTrue(snap["live"])
                        self.assertEqual(snap["transport_mode"], "upload")
                        self.assertEqual(snap["transport_code"], 4)
                        self.assertEqual(snap["upload_handle"], "nick_studio")
                        watch_url = snap["upload_watch_url"]
                        stream_id = snap["upload_stream_id"]
                        self.assertTrue(watch_url.endswith(f"/live/{stream_id}"))

                        # Verify Z80 STATUS.COM reads MODE: UPLOAD-LIVE via hardware port 0x46
                        st_cpm = exec_cpm_command("STATUS", ipc_sock=sock)
                        self.assertEqual(st_cpm["rc"], 0)
                        self.assertIn("MODE: UPLOAD-LIVE", st_cpm["output"])
                        self.assertIn("STREAM: LIVE", st_cpm["output"])

                        # Wait until Upload has ingested at least 1 CMAF segment
                        deadline = time.monotonic() + 8.0
                        live_info = {}
                        while time.monotonic() < deadline:
                            with urllib.request.urlopen(f"{upload_srv.base_url}/api/v1/live/{stream_id}", timeout=3) as r:
                                live_info = json.loads(r.read().decode("utf-8"))["stream"]
                            if live_info.get("segments_received", 0) >= 1:
                                break
                            time.sleep(0.25)
                        self.assertGreaterEqual(live_info.get("segments_received", 0), 1)
                        self.assertEqual(live_info["creator"]["handle"], "nick_studio")

                        # Open the live stream watch page on Upload in Playwright Chromium and verify MSE buffering
                        up_page = ctx.new_page()
                        up_errors: list[str] = []
                        up_page.on("pageerror", lambda e: up_errors.append(str(e)))
                        up_page.goto(watch_url, wait_until="domcontentloaded")
                        up_page.wait_for_function(
                            "() => document.body.textContent.includes('Nick Live from BetterConnect')",
                            timeout=6000,
                        )
                        up_page.wait_for_function(
                            "() => { const v = document.querySelector('video'); return v && v.buffered && v.buffered.length > 0 && v.buffered.end(0) > 0.5; }",
                            timeout=10000,
                        )
                        up_page.screenshot(path=str(shot_dir / "upload_live_theater.png"))

                        # Also check Upload Home Feed shows the LIVE NOW card
                        home_page = ctx.new_page()
                        home_page.goto(f"{upload_srv.base_url}/", wait_until="domcontentloaded")
                        home_page.wait_for_function(
                            "() => document.body.textContent.includes('LIVE NOW') && document.body.textContent.includes('Nick Live from BetterConnect')",
                            timeout=6000,
                        )
                        home_page.screenshot(path=str(shot_dir / "upload_home_live_now.png"))

                        # Stop Live via BetterConnect UI button
                        bc_page.click("#btn-go-live")
                        bc_page.wait_for_function(
                            "() => document.getElementById('btn-go-live').textContent.includes('Go Live')",
                            timeout=8000,
                        )
                        self.assertFalse(eng.snapshot()["live"])
                        self.assertEqual(bc_errors, [])
                        self.assertEqual(up_errors, [])
                        ctx.close()
                    finally:
                        browser.close()

                # 3. Also verify zero-config auto-provisioning on a brand new config dir!
                cdir2 = root / "bc_auto_cfg"
                cfg2 = BroadcastConfig(
                    width=640,
                    height=360,
                    fps=30,
                    bitrate_kbps=1500,
                    default_transport="upload",
                    upload_base_url=upload_srv.base_url,
                    auto_dnd=False,
                    auto_guard_shield=False,
                    mic_device="",
                    desktop_monitor_device="",
                )
                eng2 = BroadcastMediaEngine(
                    cfg=cfg2,
                    config_dir=cdir2,
                    ipc_socket_path="",
                    headless=True,
                    enable_camera=False,
                    enable_audio_capture=False,
                    enable_mjpeg_preview=False,
                    recordings_dir=root / "rec2",
                )
                eng2.start()
                try:
                    msg = eng2.start_live("upload")
                    self.assertIn("UPLOAD LIVE STARTED", msg)
                    self.assertTrue(eng2.live)
                    self.assertTrue((cdir2 / "upload.key").exists())
                    self.assertEqual(stat.S_IMODE((cdir2 / "upload.key").stat().st_mode), 0o600)
                    eng2.stop_live()
                finally:
                    eng2.stop()
            finally:
                bc_srv.stop()
                eng.stop()
                upload_srv.stop()


if __name__ == "__main__":
    unittest.main()
