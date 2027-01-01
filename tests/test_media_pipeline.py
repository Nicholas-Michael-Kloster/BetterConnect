"""Live end-to-end integration and concurrency tests for BetterConnect M3 Media Engine & Wayland Portal."""

from __future__ import annotations

import http.server
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from cpmcast.config import BroadcastConfig, save_stream_key
from cpmcast.cpm_bridge import exec_cpm_command
from cpmcast.media_engine import BroadcastMediaEngine, detect_video_encoder
from cpmcast.wayland_portal import ScreenCastGrant, WaylandScreenCastPortal
from cpmcast.youtube_transport import YouTubeHlsIngest


class _LiveHlsCaptureHandler(http.server.BaseHTTPRequestHandler):
    segments: list[tuple[str, int]] = []
    playlists: list[str] = []

    def do_PUT(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        if "file=media.m3u8" in self.path:
            _LiveHlsCaptureHandler.playlists.append(body.decode("ascii", errors="ignore"))
        elif ".ts" in self.path:
            _LiveHlsCaptureHandler.segments.append((self.path, len(body)))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, _fmt, *_args):
        return


class TestLiveMediaPipelineAndCpmIpc(unittest.TestCase):
    def _make_cfg(self) -> BroadcastConfig:
        return BroadcastConfig(
            width=640,
            height=360,
            fps=30,
            bitrate_kbps=1500,
            auto_dnd=False,
            auto_guard_shield=False,
            mic_device="",
            desktop_monitor_device="",
        )

    def test_z80_cpm_controls_live_gstreamer_pipeline_and_emits_hls_segments(self) -> None:
        _LiveHlsCaptureHandler.segments = []
        _LiveHlsCaptureHandler.playlists = []
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LiveHlsCaptureHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios.sock")
            save_stream_key("live-e2e-test-key", config_dir=cdir)
            engine = BroadcastMediaEngine(
                cfg=self._make_cfg(),
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                recordings_dir=cdir / "rec",
            )
            engine.start()
            try:
                base = f"http://127.0.0.1:{port}/http_upload_hls"
                engine.hls_transport = YouTubeHlsIngest(
                    stream_key="live-e2e-test-key",
                    enable_backup=True,
                    target_seg_sec=1.5,
                    primary_base=base,
                    backup_base=base,
                )
                engine.live = True
                engine.transport_mode = "hls"

                r1 = exec_cpm_command("SHIELD ON", ipc_sock=sock)
                self.assertEqual(r1["rc"], 0)
                self.assertTrue(r1["ipc_connected"])
                self.assertTrue(engine.shield)
                self.assertFalse(engine.mic_on)

                r2 = exec_cpm_command("SHIELD OFF", ipc_sock=sock)
                self.assertEqual(r2["rc"], 0)
                self.assertFalse(engine.shield)
                self.assertTrue(engine.mic_on)

                r3 = exec_cpm_command("MIXER SILENT", ipc_sock=sock)
                self.assertEqual(r3["rc"], 0)
                self.assertFalse(engine.mic_on)
                self.assertFalse(engine.desk_on)
                self.assertFalse(engine.cam_on)

                r4 = exec_cpm_command("MIXER ALL", ipc_sock=sock)
                self.assertEqual(r4["rc"], 0)
                self.assertTrue(engine.mic_on)
                self.assertTrue(engine.desk_on)
                self.assertTrue(engine.cam_on)

                r5 = exec_cpm_command("OVERLAY Live Coding on CPM-CAST 2.2", ipc_sock=sock)
                self.assertEqual(r5["rc"], 0)
                self.assertIn("Live Coding on CPM-CAST 2.2", engine.overlay_text)

                time.sleep(3.5)

                r6 = exec_cpm_command("STATUS", ipc_sock=sock)
                self.assertEqual(r6["rc"], 0)
                self.assertIn("STREAM: LIVE", r6["output"])
                self.assertIn("MODE: HLS-PUT-DUAL", r6["output"])
                self.assertGreater(r6["fps"], 0)

                r7 = exec_cpm_command("AUDIT", ipc_sock=sock)
                self.assertEqual(r7["rc"], 0)
                self.assertIn("MONO PRIVACY FIREWALL AUDIT", r7["output"])

                r8 = exec_cpm_command("STOP", ipc_sock=sock)
                self.assertEqual(r8["rc"], 0)
                self.assertFalse(engine.live)

                self.assertGreaterEqual(len(_LiveHlsCaptureHandler.segments), 2)
                self.assertTrue(any("copy=0" in p for p, _ in _LiveHlsCaptureHandler.segments))
                self.assertTrue(any("copy=1" in p for p, _ in _LiveHlsCaptureHandler.segments))
                self.assertTrue(all(sz >= 188 for _, sz in _LiveHlsCaptureHandler.segments))
                self.assertGreaterEqual(len(_LiveHlsCaptureHandler.playlists), 1)
            finally:
                engine.stop()
                srv.shutdown()
                srv.server_close()

    def test_z80_rec_pip_probe_and_async_window_ipc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios_m3.sock")
            rec_dir = cdir / "recordings"
            save_stream_key("m3-vault-test-key", config_dir=cdir)
            engine = BroadcastMediaEngine(
                cfg=self._make_cfg(),
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                recordings_dir=rec_dir,
            )
            engine.start()
            try:
                # 1. REC ON -> real MPEG-TS bytes -> REC STATUS -> REC OFF
                r_on = exec_cpm_command("REC ON", ipc_sock=sock)
                self.assertEqual(r_on["rc"], 0)
                self.assertTrue(r_on["ipc_connected"])
                self.assertTrue(engine.recording)

                time.sleep(1.2)
                r_st = exec_cpm_command("REC STATUS", ipc_sock=sock)
                self.assertEqual(r_st["rc"], 0)
                self.assertIn("REC: ACTIVE", r_st["output"])

                r_off = exec_cpm_command("REC OFF", ipc_sock=sock)
                self.assertEqual(r_off["rc"], 0)
                self.assertFalse(engine.recording)
                ts_files = list(rec_dir.glob("*.ts"))
                self.assertEqual(len(ts_files), 1)
                ts_data = ts_files[0].read_bytes()
                self.assertGreater(len(ts_data), 188 * 4)
                self.assertEqual(ts_data[0], 0x47)

                # 2. PIP TL LG via Z80 PIP.COM + read back via PIP query (port 0x4C)
                r_pip = exec_cpm_command("PIP TL LG", ipc_sock=sock)
                self.assertEqual(r_pip["rc"], 0)
                self.assertIn("corner=TL size=LG", r_pip["output"])
                snap = engine.snapshot()
                self.assertEqual(snap["pip_corner"], "tl")
                self.assertEqual(snap["pip_size"], "lg")

                r_pip_read = exec_cpm_command("PIP", ipc_sock=sock)
                self.assertEqual(r_pip_read["rc"], 0)
                self.assertNotIn("USAGE:", r_pip_read["output"])
                self.assertIn("PIP: TL LG", r_pip_read["output"])

                # 3. PROBE via Z80 PROBE.COM capped at <= 2.5s
                fake_pf = {
                    "all_ok": True,
                    "rtmps_dual_ok": True,
                    "hls_dual_ok": True,
                    "avg_rtt_ms": 42.0,
                    "recommended_protocol": "rtmps",
                    "recommended_bitrate_kbps": 6000,
                    "recommendation": "EXCELLENT",
                    "endpoints": [
                        {
                            "key": "rtmps_primary",
                            "label": "RTMPS Primary",
                            "host": "a.rtmps.youtube.com",
                            "port": 443,
                            "ok": True,
                            "rtt_ms": 42.0,
                            "tls_version": "TLSv1.3",
                            "error": "",
                        }
                    ],
                }
                with mock.patch("cpmcast.media_engine.run_youtube_preflight", return_value=fake_pf) as m_pf:
                    t0 = time.monotonic()
                    r_probe = exec_cpm_command("PROBE", ipc_sock=sock)
                    elapsed = time.monotonic() - t0
                    self.assertEqual(r_probe["rc"], 0)
                    self.assertLessEqual(elapsed, 2.5)
                    self.assertIn("YOUTUBE 4-POP TLS PREFLIGHT", r_probe["output"])
                    self.assertIn("a.rtmps.youtube.com:443", r_probe["output"])
                    m_pf.assert_called_once()
                    called_timeout = m_pf.call_args.kwargs.get("timeout_sec", 2.5)
                    self.assertLessEqual(called_timeout, 2.5)

                # 4. WINDOW / restore_window dispatch asynchronously without stalling BIOS IPC
                gate = threading.Event()

                def slow_pick(*_args, **_kwargs):
                    gate.wait(timeout=2.0)
                    raise RuntimeError("cancelled-in-test")

                with mock.patch.object(engine.portal, "pick_source", side_effect=slow_pick):
                    t_w0 = time.monotonic()
                    r_win = exec_cpm_command("WINDOW", ipc_sock=sock)
                    w_elapsed = time.monotonic() - t_w0
                    self.assertEqual(r_win["rc"], 0)
                    self.assertLess(w_elapsed, 0.8)
                    self.assertIn("DISPATCHED ASYNC", r_win["output"])

                    r_res = engine.handle_bios_command("restore_window")
                    self.assertIn("WAYLAND", r_res["message"])
                    gate.set()
                    time.sleep(0.05)

                    gate.clear()
                    t_r0 = time.monotonic()
                    r_async = engine.restore_window_async()
                    r_elapsed = time.monotonic() - t_r0
                    self.assertLess(r_elapsed, 0.3)
                    self.assertIn("WAYLAND RESTORE: DISPATCHED ASYNC", r_async)
                    gate.set()
                    time.sleep(0.05)
            finally:
                engine.stop()

    def test_late_start_flv_header_caching_and_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios_flv.sock")
            save_stream_key("flv-late-start-key", config_dir=cdir)
            engine = BroadcastMediaEngine(
                cfg=self._make_cfg(),
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                recordings_dir=cdir / "rec",
            )
            engine.start()
            try:
                # Let real GStreamer flvmux emit initial FLV header + AVC/AAC sequence tags while rtmps_transport is None
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    with engine._flv_hdr_lock:
                        if len(engine._flv_headers) >= 3:
                            break
                    time.sleep(0.05)

                with engine._flv_hdr_lock:
                    cached = list(engine._flv_headers)
                self.assertGreaterEqual(len(cached), 3)
                self.assertTrue(cached[0].startswith(b"FLV"))

                captured_init: dict[str, object] = {}
                pushed_chunks: list[tuple[int, bool, object]] = []

                class _FakeEndpoint:
                    def __init__(self):
                        self.stats = type(
                            "S", (), {"ok": True, "bytes_sent": 2048, "last_status": "STREAMING", "retries": 0, "rtt_ms": 15.0}
                        )()

                class _FakeRtmps:
                    def __init__(self, stream_key: str, enable_backup: bool = True, initial_headers=None):
                        captured_init["stream_key"] = stream_key
                        captured_init["enable_backup"] = enable_backup
                        captured_init["initial_headers"] = list(initial_headers or [])
                        self.primary = _FakeEndpoint()
                        self.backup = _FakeEndpoint() if enable_backup else None

                    def push_flv_chunk(self, data: bytes, is_delta: bool, is_header=None) -> None:
                        pushed_chunks.append((len(data), bool(is_delta), is_header))

                    def telemetry(self):
                        return {
                            "protocol": "RTMPS-DUAL",
                            "primary_ok": True,
                            "backup_ok": True,
                            "primary_rtt_ms": 15.0,
                            "backup_rtt_ms": 18.0,
                            "primary_status": "STREAMING",
                            "backup_status": "STREAMING",
                            "segments_sent": 0,
                            "retries": 0,
                            "kbps": 1500,
                            "uptime_sec": 1,
                            "active_ingest_role": "DUAL",
                            "primary_bytes": 2048,
                            "backup_bytes": 2048,
                        }

                    def stop(self) -> None:
                        return

                with mock.patch("cpmcast.media_engine.YouTubeRtmpsDualIngest", _FakeRtmps):
                    msg = engine.start_live("rtmps")
                    self.assertIn("YOUTUBE PUBLIC LIVE STARTED [RTMPS]", msg)
                    self.assertEqual(len(captured_init["initial_headers"]), len(cached))
                    self.assertTrue(captured_init["initial_headers"][0].startswith(b"FLV"))

                    time.sleep(0.6)
                    self.assertGreater(len(pushed_chunks), 0)
                    self.assertTrue(all(isinstance(is_h, bool) for _, _, is_h in pushed_chunks))

                    snap = engine.snapshot()
                    self.assertEqual(snap["active_ingest_role"], "DUAL")
                    self.assertEqual(snap["primary_bytes"], 2048)
                    self.assertEqual(snap["backup_bytes"], 2048)
                    self.assertTrue(snap["vault_ready"])

                    stop_msg = engine.stop_live()
                    self.assertIn("STOPPED", stop_msg)
            finally:
                engine.stop()

    def test_scene_presets_overlay_fix_and_portal_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios_scene.sock")
            engine = BroadcastMediaEngine(
                cfg=self._make_cfg(),
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                recordings_dir=cdir / "rec",
            )
            engine.start()
            try:
                # Attach synthetic screen source + grant without needing interactive portal
                fake_grant = ScreenCastGrant(
                    pipewire_fd=os.dup(0),
                    node_id=99,
                    width=1920,
                    height=1080,
                    source_type=2,
                    session_handle="/org/freedesktop/portal/desktop/session/test/1",
                    restore_token="tok-1",
                )
                engine.portal._grant = fake_grant
                fake_pad = engine._compositor.request_pad_simple("sink_%u")
                fake_pad.set_property("zorder", 1)
                engine._screen_pad = fake_pad
                engine.screen_attached = True
                engine.screen_label = "Wayland Window (1920x1080)"

                # Scene transitions preserve Wayland grant across standby & shield
                s1 = engine.set_scene("standby")
                self.assertIn("STANDBY", s1)
                self.assertFalse(engine.shield)
                self.assertFalse(engine.cam_on)
                self.assertTrue(engine.screen_attached)
                self.assertIs(engine.portal.current_grant, fake_grant)
                self.assertEqual(fake_pad.get_property("alpha"), 0.0)

                s2 = engine.set_scene("screen_pip")
                self.assertIn("SCREEN_PIP", s2)
                self.assertFalse(engine.shield)
                self.assertTrue(engine.cam_on)
                self.assertEqual(fake_pad.get_property("alpha"), 1.0)

                s3 = engine.set_scene("fullscreen")
                self.assertIn("FULLSCREEN", s3)
                self.assertFalse(engine.cam_on)
                self.assertEqual(fake_pad.get_property("alpha"), 1.0)

                s4 = engine.set_scene("shield")
                self.assertIn("PRIVACY SHIELD ENGAGED", s4)
                self.assertTrue(engine.shield)
                self.assertFalse(engine.mic_on)
                self.assertIs(engine.portal.current_grant, fake_grant)
                self.assertEqual(fake_pad.get_property("alpha"), 0.0)

                # Leaving shield via fullscreen restores mic
                engine.set_scene("fullscreen")
                self.assertFalse(engine.shield)
                self.assertTrue(engine.mic_on)

                with self.assertRaises(ValueError):
                    engine.set_scene("invalid_scene")

                # Overlay ON refreshes _render_hud_pixbuf and empty text skips save_config
                with mock.patch.object(engine, "_render_hud_pixbuf", wraps=engine._render_hud_pixbuf) as m_hud:
                    engine.set_overlay_text("ON")
                    m_hud.assert_called_once()
                with mock.patch("cpmcast.media_engine.save_config") as m_save:
                    engine.set_overlay_text("   ")
                    m_save.assert_not_called()

                # Standby card at 640x360 (cw=380) fits text within cw - 24 margins
                import cairo
                from cpmcast.media_engine import _fit_font_size
                surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 380, 120)
                ctx = cairo.Context(surf)
                ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                ext = _fit_font_size(
                    ctx,
                    "Click Pick Window or run A>WINDOW to attach a Wayland source",
                    11,
                    max_width=380 - 24,
                )
                self.assertLessEqual(ext.width, 380 - 24)

                # Failed attach_wayland_window preserves existing grant & screen source
                with mock.patch.object(engine.portal, "pick_source", side_effect=RuntimeError("user cancelled")):
                    with self.assertRaises(RuntimeError):
                        engine.attach_wayland_window(use_restore=False)
                self.assertTrue(engine.screen_attached)
                self.assertIs(engine.portal.current_grant, fake_grant)

                # Clean up synthetic compositor pad before engine.stop()
                engine._compositor.release_request_pad(fake_pad)
                engine._screen_pad = None
            finally:
                engine.stop()

    def test_wayland_portal_fd_bounds_check_and_encoder_probe(self) -> None:
        # 1. WaylandScreenCastPortal fd_idx bounds check closes leaked fds and raises
        with tempfile.TemporaryDirectory() as td:
            portal = WaylandScreenCastPortal(config_dir=Path(td))
            r_fd, w_fd = os.pipe()
            fake_out_fds = mock.Mock()
            fake_out_fds.steal_fds.return_value = [r_fd, w_fd]
            fake_bus = mock.Mock()
            fake_bus.call_with_unix_fd_list_sync.return_value = (
                mock.Mock(unpack=lambda: (5,)),  # Out-of-bounds fd_idx!
                fake_out_fds,
            )

            def fake_portal_req(method, _params, **_kw):
                if method == "CreateSession":
                    return 0, {"session_handle": "/org/freedesktop/portal/desktop/session/t/9"}
                if method == "SelectSources":
                    return 0, {}
                if method == "Start":
                    return 0, {"streams": [(123, {"size": (1920, 1080), "source_type": 2})]}
                raise AssertionError(method)

            with (
                mock.patch.object(portal, "_get_bus", return_value=fake_bus),
                mock.patch.object(portal, "_portal_request", side_effect=fake_portal_req),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    portal.pick_source()
                self.assertIn("invalid fd index", str(ctx.exception))
            # Verify both stolen fds were closed cleanly
            for leaked in (r_fd, w_fd):
                with self.assertRaises(OSError):
                    os.fstat(leaked)

        # 2. Encoder detection + safe fallback
        enc_x264 = detect_video_encoder("x264")
        self.assertEqual(enc_x264["encoder_backend"], "x264enc")
        self.assertFalse(enc_x264["encoder_hw"])

        with mock.patch("cpmcast.media_engine._probe_vaapi_encoder", return_value=False):
            enc_auto = detect_video_encoder("vaapi")
            self.assertEqual(enc_auto["encoder_backend"], "x264enc")
            self.assertFalse(enc_auto["encoder_hw"])

        # Runtime VA-API probe fallback when element factory claims presence but pipeline fails
        with (
            mock.patch("cpmcast.media_engine.Gst.ElementFactory.find", return_value=object()),
            mock.patch("cpmcast.media_engine.Gst.ElementFactory.make", return_value=None),
        ):
            enc_rt_fallback = detect_video_encoder("vaapi")
            self.assertEqual(enc_rt_fallback["encoder_backend"], "x264enc")
            self.assertFalse(enc_rt_fallback["encoder_hw"])

        # Camera PiP uses Gst.ElementFactory.make instead of Gst.parse_launch
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            cfg = self._make_cfg()
            cfg.camera_device = "/dev/video99_nonexistent_test;rm -rf /"
            engine = BroadcastMediaEngine(
                cfg=cfg,
                config_dir=cdir,
                ipc_socket_path="",
                headless=True,
                enable_camera=True,
                enable_audio_capture=False,
            )
            try:
                with (
                    mock.patch("cpmcast.media_engine.os.path.exists", return_value=True),
                    mock.patch("cpmcast.media_engine.Gst.parse_launch", side_effect=AssertionError("parse_launch forbidden")),
                ):
                    # Real v4l2src may fail PLAYING on nonexistent device, which must cleanly stay None without parse_launch
                    engine._start_camera_pip()
                    self.assertIsNone(engine._cam_pipe)
            finally:
                engine.stop()

    def test_concurrent_snapshot_and_state_mutations_thread_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sock = str(cdir / "bios_conc.sock")
            engine = BroadcastMediaEngine(
                cfg=self._make_cfg(),
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                recordings_dir=cdir / "rec",
            )
            engine.start()
            errors: list[Exception] = []
            stop_ev = threading.Event()

            def snap_worker() -> None:
                while not stop_ev.is_set():
                    try:
                        s = engine.snapshot()
                        self.assertIn("encoder_backend", s)
                        self.assertIn("encoder_hw", s)
                        self.assertIn("dnd_locked", s)
                        self.assertIn("vault_ready", s)
                        self.assertIn("active_ingest_role", s)
                        self.assertIn("primary_bytes", s)
                        self.assertIn("backup_bytes", s)
                        self.assertEqual(len(s["history"]["fps"]), 60)
                    except Exception as exc:
                        errors.append(exc)
                        return

            def mutator_worker() -> None:
                try:
                    for i in range(8):
                        engine.set_mic(i % 2 == 0)
                        engine.set_scene("shield" if i % 2 == 0 else "standby")
                        engine.set_pip_layout(corner="tl" if i % 2 == 0 else "br", size_key="lg" if i % 2 == 0 else "md")
                        if i % 3 == 0:
                            engine.start_recording()
                            time.sleep(0.05)
                            engine.stop_recording()
                        time.sleep(0.02)
                except Exception as exc:
                    errors.append(exc)

            try:
                t_snap = threading.Thread(target=snap_worker, daemon=True)
                t_mut = threading.Thread(target=mutator_worker, daemon=True)
                t_snap.start()
                t_mut.start()
                t_mut.join(timeout=10.0)
                stop_ev.set()
                t_snap.join(timeout=2.0)
                self.assertEqual(errors, [])
                self.assertFalse(t_mut.is_alive())
            finally:
                stop_ev.set()
                engine.stop()


if __name__ == "__main__":
    unittest.main()
