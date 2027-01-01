"""Tests for Dual-Path YouTube HLS HTTPS PUT transport (ordering, retry, failover) and Mono Privacy Guard."""

from __future__ import annotations

import http.server
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from cpmcast.config import key_vault_status, load_stream_key, save_stream_key
from cpmcast.privacy_guard import PrivacyGuard
from cpmcast.youtube_transport import YouTubeHlsIngest


class _MockYouTubeHlsHandler(http.server.BaseHTTPRequestHandler):
    received: list[tuple[str, str, bytes]] = []
    fail_once_copy0: bool = False

    def do_PUT(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if _MockYouTubeHlsHandler.fail_once_copy0 and "copy=0" in self.path and "seg_000001.ts" in self.path:
            _MockYouTubeHlsHandler.fail_once_copy0 = False
            self.send_response(503)
            self.end_headers()
            return
        _MockYouTubeHlsHandler.received.append((self.command, self.path, body))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, _fmt, *_args):
        return


class TestTransportAndGuard(unittest.TestCase):
    def test_key_vault_strict_0600_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            secret = "xxxx-test-youtube-key-9876"
            kpath = save_stream_key(secret, kind="default", config_dir=cdir)
            self.assertEqual(stat.S_IMODE(kpath.stat().st_mode), 0o600)
            self.assertEqual(load_stream_key("rtmps", config_dir=cdir), secret)
            self.assertEqual(load_stream_key("hls", config_dir=cdir), secret)

            st = key_vault_status(config_dir=cdir)
            self.assertTrue(st["any_key_ready"])
            self.assertTrue(st["keys"]["default"]["mode_ok"])
            self.assertNotIn(secret, str(st))
            self.assertTrue(st["keys"]["default"]["masked"].endswith("9876"))

    def test_youtube_hls_active_active_put_retry_and_spec_compliance(self) -> None:
        _MockYouTubeHlsHandler.received = []
        _MockYouTubeHlsHandler.fail_once_copy0 = True

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockYouTubeHlsHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}/http_upload_hls"
            hls = YouTubeHlsIngest(
                stream_key="testkey1234",
                enable_backup=True,
                target_seg_sec=2.0,
                window_size=5,
                primary_base=base,
                backup_base=base,
            )
            # Push 2 full segments across simulated timestamps
            t0 = 100.0
            hls.push_ts_chunk(b"\x47" * 188 * 4, is_keyframe=True, now=t0)
            hls.push_ts_chunk(b"\x47" * 188 * 4, is_keyframe=False, now=t0 + 1.0)
            seg1 = hls.push_ts_chunk(b"\x47" * 188 * 4, is_keyframe=True, now=t0 + 2.05)
            self.assertIsNotNone(seg1)
            seg2 = hls.push_ts_chunk(b"\x47" * 188 * 4, is_keyframe=True, now=t0 + 4.10)
            self.assertIsNotNone(seg2)

            time.sleep(1.0)
            tele = hls.telemetry()
            hls.stop()
            time.sleep(0.3)

            self.assertTrue(tele["primary_ok"])
            self.assertTrue(tele["backup_ok"])
            self.assertGreaterEqual(tele["retries"], 1)  # Proves 503 retry succeeded!

            paths = [p for _, p, _ in _MockYouTubeHlsHandler.received]
            # Verify copy=0 and copy=1 both received seg_000001.ts BEFORE media.m3u8
            c0 = [p for p in paths if "copy=0" in p]
            c1 = [p for p in paths if "copy=1" in p]
            self.assertTrue(any("file=seg_000001.ts" in p for p in c0))
            self.assertTrue(any("file=seg_000001.ts" in p for p in c1))
            self.assertLess(
                next(i for i, p in enumerate(c0) if "file=seg_000001.ts" in p),
                next(i for i, p in enumerate(c0) if "file=media.m3u8" in p),
            )
            # Verify zero master playlist (YouTube HLS spec forbids master playlists)
            self.assertFalse(any("master.m3u8" in p for p in paths))
            # Verify final playlist contains #EXT-X-ENDLIST and rolling tags
            m3u8_bodies = [b.decode("ascii") for _, p, b in _MockYouTubeHlsHandler.received if "file=media.m3u8" in p]
            self.assertTrue(any("#EXT-X-ENDLIST" in m for m in m3u8_bodies))
            self.assertTrue(all("#EXTM3U" in m and "#EXT-X-TARGETDURATION:" in m for m in m3u8_bodies))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mono_privacy_guard_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            save_stream_key("abcd-efgh-ijkl-mnop", config_dir=cdir)
            guard = PrivacyGuard(config_dir=cdir)
            audit = guard.run_audit()
            self.assertTrue(audit["key_vault_ready"])
            self.assertTrue(audit["key_permissions_0600_ok"])
            self.assertTrue(audit["zero_argv_key_leak"])
            rep = guard.format_audit_report()
            self.assertIn("MONO PRIVACY FIREWALL AUDIT", rep)
            self.assertNotIn("\u2014", rep)


if __name__ == "__main__":
    unittest.main()
