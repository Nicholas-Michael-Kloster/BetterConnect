"""Tests for Dual-Path YouTube HLS/RTMPS transport (failover, replay, latency, key hygiene), preflight, and Mono Privacy Guard."""

from __future__ import annotations

import http.server
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from cpmcast.config import key_vault_status, load_stream_key, save_stream_key
from cpmcast.preflight import YOUTUBE_ENDPOINTS, PreflightResult, ProbeResult, probe_tls_endpoint, run_youtube_preflight
from cpmcast.privacy_guard import PrivacyGuard
from cpmcast.youtube_transport import (
    YouTubeHlsIngest,
    YouTubeRtmpsDualIngest,
    _HlsUploaderWorker,
)

Gst.init(None)


def _make_hls_handler(fail_all_copy0: bool = False, fail_once_copy0: bool = False):
    class _MockYouTubeHlsHandler(http.server.BaseHTTPRequestHandler):
        received: list[tuple[str, str, bytes]] = []
        _fail_once = fail_once_copy0

        def do_PUT(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if fail_all_copy0 and "copy=0" in self.path:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if _MockYouTubeHlsHandler._fail_once and "copy=0" in self.path and "seg_000001.ts" in self.path:
                _MockYouTubeHlsHandler._fail_once = False
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            _MockYouTubeHlsHandler.received.append((self.command, self.path, body))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, _fmt, *_args):
            return

    return _MockYouTubeHlsHandler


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

    def test_stream_key_validation_rejects_crlf_nul_and_whitespace(self) -> None:
        bad_keys = [
            "",
            "bad\r\nkey",
            "bad\nkey",
            "bad\x00key",
            "bad key",
            "bad\tkey",
        ]
        for bad in bad_keys:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    YouTubeHlsIngest(stream_key=bad, enable_backup=False, primary_base="http://127.0.0.1:1/hls")
                with self.assertRaises(ValueError):
                    _HlsUploaderWorker("primary", "http://127.0.0.1:1/hls", bad, copy_index=0)
                with self.assertRaises(ValueError):
                    YouTubeRtmpsDualIngest(stream_key=bad, enable_backup=False)

    def test_youtube_hls_active_active_put_retry_and_spec_compliance(self) -> None:
        handler_cls = _make_hls_handler(fail_once_copy0=True)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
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
            self.assertEqual(tele["active_ingest_role"], "DUAL")
            self.assertGreater(tele["primary_bytes"], 0)
            self.assertGreater(tele["backup_bytes"], 0)
            self.assertGreaterEqual(tele["segments_sent"], 2)
            self.assertGreaterEqual(tele["retries"], 1)  # Proves 503 retry succeeded!

            paths = [p for _, p, _ in handler_cls.received]
            c0 = [p for p in paths if "copy=0" in p]
            c1 = [p for p in paths if "copy=1" in p]
            self.assertTrue(any("file=seg_000001.ts" in p for p in c0))
            self.assertTrue(any("file=seg_000001.ts" in p for p in c1))
            self.assertLess(
                next(i for i, p in enumerate(c0) if "file=seg_000001.ts" in p),
                next(i for i, p in enumerate(c0) if "file=media.m3u8" in p),
            )
            self.assertFalse(any("master.m3u8" in p for p in paths))
            m3u8_bodies = [b.decode("ascii") for _, p, b in handler_cls.received if "file=media.m3u8" in p]
            self.assertTrue(any("#EXT-X-ENDLIST" in m for m in m3u8_bodies))
            self.assertTrue(all("#EXTM3U" in m and "#EXT-X-TARGETDURATION:" in m for m in m3u8_bodies))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_youtube_hls_primary_failover_keeps_backup_kbps_and_segments(self) -> None:
        handler_cls = _make_hls_handler(fail_all_copy0=True)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}/http_upload_hls"
            hls = YouTubeHlsIngest(
                stream_key="failoverkey1",
                enable_backup=True,
                target_seg_sec=2.0,
                window_size=5,
                primary_base=base,
                backup_base=base,
            )
            t0 = 100.0
            hls.push_ts_chunk(b"\x47" * 188 * 16, is_keyframe=True, now=t0)
            hls.push_ts_chunk(b"\x47" * 188 * 16, is_keyframe=True, now=t0 + 2.05)
            hls.push_ts_chunk(b"\x47" * 188 * 16, is_keyframe=True, now=t0 + 4.10)

            deadline = time.monotonic() + 4.0
            tele = hls.telemetry()
            while time.monotonic() < deadline and (not tele["backup_ok"] or tele["segments_sent"] < 2):
                time.sleep(0.1)
                tele = hls.telemetry()
            hls.stop()

            self.assertFalse(tele["primary_ok"])
            self.assertTrue(tele["backup_ok"])
            self.assertEqual(tele["active_ingest_role"], "BACKUP")
            self.assertEqual(tele["primary_bytes"], 0)
            self.assertGreater(tele["backup_bytes"], 0)
            self.assertGreater(tele["kbps"], 0)
            self.assertGreaterEqual(tele["segments_sent"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rtmps_late_start_initial_headers_replay_and_grounded_latency(self) -> None:
        headers = [b"FLV_HDR", b"META_TAG", b"AVC_SEQ"]
        rt = YouTubeRtmpsDualIngest(
            stream_key="abcd-efgh-ijkl-mnop",
            enable_backup=True,
            initial_headers=headers,
        )
        try:
            init_tele = rt.telemetry()
            self.assertEqual(init_tele["active_ingest_role"], "IDLE")
            self.assertEqual(init_tele["primary_rtt_ms"], 0.0)
            self.assertEqual(init_tele["backup_rtt_ms"], 0.0)

            seen_p: list[bytes] = []
            seen_b: list[bytes] = []

            def _make_cb(bucket: list[bytes]):
                def _cb(_pad, info):
                    buf = info.get_buffer()
                    if buf is not None:
                        ok, map_info = buf.map(Gst.MapFlags.READ)
                        if ok:
                            bucket.append(bytes(map_info.data))
                            buf.unmap(map_info)
                    return Gst.PadProbeReturn.OK

                return _cb

            p_pad = rt.primary._appsrc.get_static_pad("src")
            b_pad = rt.backup._appsrc.get_static_pad("src")
            self.assertIsNotNone(p_pad)
            self.assertIsNotNone(b_pad)
            p_pad.add_probe(Gst.PadProbeType.BUFFER, _make_cb(seen_p))
            b_pad.add_probe(Gst.PadProbeType.BUFFER, _make_cb(seen_b))

            time.sleep(0.015)
            f1 = b"LIVE_KEY_1" * 16
            f2 = b"LIVE_DELTA_2" * 16
            f3 = b"LIVE_DELTA_3" * 16
            rt.push_flv_chunk(f1, is_delta=False)
            rt.push_flv_chunk(f2, is_delta=True)
            rt.push_flv_chunk(f3, is_delta=True)

            expected = headers + [f1, f2, f3]
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and (len(seen_p) < len(expected) or len(seen_b) < len(expected)):
                time.sleep(0.02)

            self.assertEqual(seen_p, expected)
            self.assertEqual(seen_b, expected)
            self.assertEqual(rt.primary._headers_cache, headers)
            self.assertEqual(rt.backup._headers_cache, headers)

            tele = rt.telemetry()
            self.assertTrue(tele["primary_ok"])
            self.assertTrue(tele["backup_ok"])
            self.assertEqual(tele["active_ingest_role"], "DUAL")
            self.assertGreaterEqual(tele["primary_rtt_ms"], 10.0)
            self.assertGreaterEqual(tele["backup_rtt_ms"], 10.0)
            expected_bytes = len(f1) + len(f2) + len(f3)
            self.assertEqual(tele["primary_bytes"], expected_bytes)
            self.assertEqual(tele["backup_bytes"], expected_bytes)

            # Simulate Primary drop while Backup keeps streaming larger frame
            rt.primary.force_reconnect()
            rt.primary.stats.ok = False
            f4 = b"BACKUP_CARRY_" * 200
            rt.push_flv_chunk(f4, is_delta=True, is_header=False)
            fail_tele = rt.telemetry()
            self.assertFalse(fail_tele["primary_ok"])
            self.assertTrue(fail_tele["backup_ok"])
            self.assertEqual(fail_tele["active_ingest_role"], "BACKUP")
            self.assertGreater(fail_tele["backup_bytes"], fail_tele["primary_bytes"])
            self.assertGreater(fail_tele["kbps"], 0)
        finally:
            rt.stop()

    def test_rtmps_teardown_removes_bus_watch_before_null_and_explicit_is_header(self) -> None:
        rt = YouTubeRtmpsDualIngest(stream_key="teardown-key-1", enable_backup=False)
        events: list[str] = []
        orig_bus = rt.primary._bus
        orig_pipe = rt.primary._pipeline

        class _BusProxy:
            def __init__(self, inner):
                self._inner = inner

            def disconnect(self, hid):
                events.append("disconnect")
                return self._inner.disconnect(hid)

            def remove_signal_watch(self):
                events.append("remove_signal_watch")
                return self._inner.remove_signal_watch()

        class _PipeProxy:
            def __init__(self, inner):
                self._inner = inner

            def set_state(self, st):
                if st == Gst.State.NULL:
                    events.append("set_state_NULL")
                return self._inner.set_state(st)

            def get_bus(self):
                return self._inner.get_bus()

        rt.primary._bus = _BusProxy(orig_bus)
        rt.primary._pipeline = _PipeProxy(orig_pipe)
        rt.stop()

        self.assertIn("remove_signal_watch", events)
        self.assertIn("set_state_NULL", events)
        self.assertLess(events.index("remove_signal_watch"), events.index("set_state_NULL"))

        # Explicit is_header=True/False works when initial_headers is None
        rt2 = YouTubeRtmpsDualIngest(stream_key="explicit-hdr-key", enable_backup=False)
        try:
            rt2.push_flv_chunk(b"H0", is_delta=False, is_header=True)
            rt2.push_flv_chunk(b"FRAME_A" * 64, is_delta=False, is_header=False)
            self.assertEqual(rt2.primary._headers_cache, [b"H0"])
            self.assertEqual(rt2.primary.stats.bytes_sent, len(b"FRAME_A" * 64))
        finally:
            rt2.stop()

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

    def test_preflight_custom_endpoints_and_tls_cipher_timing(self) -> None:
        self.assertEqual(len(YOUTUBE_ENDPOINTS), 4)
        self.assertIs(PreflightResult, ProbeResult)

        with tempfile.TemporaryDirectory() as td:
            cert_path = Path(td) / "cert.pem"
            key_path = Path(td) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-keyout",
                    str(key_path),
                    "-out",
                    str(cert_path),
                    "-days",
                    "1",
                    "-nodes",
                    "-subj",
                    "/CN=127.0.0.1",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

            cli_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            cli_ctx.load_verify_locations(cafile=str(cert_path))
            cli_ctx.check_hostname = False

            stop_ev = threading.Event()
            sockets: list[socket.socket] = []
            ports: list[int] = []

            def _serve(sock: socket.socket) -> None:
                sock.settimeout(0.2)
                while not stop_ev.is_set():
                    try:
                        conn, _addr = sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        with srv_ctx.wrap_socket(conn, server_side=True) as tls:
                            tls.recv(16)
                    except Exception:
                        pass

            threads: list[threading.Thread] = []
            try:
                for _ in range(2):
                    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    ls.bind(("127.0.0.1", 0))
                    ls.listen(4)
                    sockets.append(ls)
                    ports.append(ls.getsockname()[1])
                    t = threading.Thread(target=_serve, args=(ls,), daemon=True)
                    t.start()
                    threads.append(t)

                custom_eps = (
                    ("rtmps_primary", "127.0.0.1", ports[0], "Local RTMPS Primary"),
                    ("rtmps_backup", "127.0.0.1", ports[1], "Local RTMPS Backup"),
                )
                res = run_youtube_preflight(timeout_sec=2.0, endpoints=custom_eps, ssl_context=cli_ctx)
                self.assertTrue(res["all_ok"])
                self.assertTrue(res["rtmps_dual_ok"])
                self.assertFalse(res["hls_dual_ok"])
                self.assertEqual(len(res["endpoints"]), 2)
                for ep in res["endpoints"]:
                    self.assertTrue(ep["ok"])
                    self.assertTrue(ep["tls_version"].startswith("TLSv1."))
                    self.assertTrue(len(ep["tls_cipher"]) > 0)
                    self.assertGreaterEqual(ep["tcp_rtt_ms"], 0.0)
                    self.assertGreaterEqual(ep["tls_rtt_ms"], 0.0)
                    self.assertGreaterEqual(ep["rtt_ms"], 0.0)

                bad = probe_tls_endpoint("bad", "127.0.0.1", 1, "Unreachable", timeout_sec=0.2, ssl_context=cli_ctx)
                self.assertFalse(bad.ok)
                self.assertEqual(bad.tls_cipher, "")
                self.assertTrue(len(bad.error) > 0)
            finally:
                stop_ev.set()
                for ls in sockets:
                    try:
                        ls.close()
                    except OSError:
                        pass
                for t in threads:
                    t.join(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
