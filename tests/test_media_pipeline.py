"""Live end-to-end integration test: C99 Z80 CP/M .COM binaries -> AF_UNIX BIOS -> GStreamer 1.28.2 -> Mock YouTube HLS."""

from __future__ import annotations

import http.server
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from cpmcast.config import BroadcastConfig, save_stream_key
from cpmcast.cpm_bridge import exec_cpm_command
from cpmcast.media_engine import BroadcastMediaEngine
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
            cfg = BroadcastConfig(
                width=640,
                height=360,
                fps=30,
                bitrate_kbps=1500,
                auto_dnd=False,
                auto_guard_shield=False,
                mic_device="",
                desktop_monitor_device="",
            )
            engine = BroadcastMediaEngine(
                cfg=cfg,
                config_dir=cdir,
                ipc_socket_path=sock,
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
            )
            engine.start()
            try:
                # Attach local mock YouTube HLS endpoints to verify REAL GStreamer x264+AAC+MPEG-TS output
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

                # Control the live GStreamer pipeline via REAL compiled Z80 .COM binaries!
                r1 = exec_cpm_command("SHIELD ON", ipc_sock=sock)
                self.assertEqual(r1["rc"], 0)
                self.assertTrue(r1["ipc_connected"])
                self.assertTrue(engine.shield)
                self.assertFalse(engine.mic_on)  # Auto-muted under shield!

                r2 = exec_cpm_command("SHIELD OFF", ipc_sock=sock)
                self.assertEqual(r2["rc"], 0)
                self.assertFalse(engine.shield)
                self.assertTrue(engine.mic_on)   # Audio restored cleanly!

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

                # Wait ~3.5s for real 30fps x264+AAC MPEG-TS segments to upload to Primary & Backup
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


if __name__ == "__main__":
    unittest.main()
