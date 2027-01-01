"""Security tests for Milestone M4: Key Vault, Config, PipeWire fallback, Privacy Guard, and Studio HTTP Server."""

from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from cpmcast.config import (
    BroadcastConfig,
    detect_pipewire_audio_devices,
    key_vault_status,
    load_config,
    load_portal_restore_token,
    load_privacy_rules,
    load_stream_key,
    save_config,
    save_portal_restore_token,
    save_privacy_rules,
    save_stream_key,
)
from cpmcast.media_engine import BroadcastMediaEngine
from cpmcast.privacy_guard import PrivacyGuard, _is_betterconnect_entrypoint
from cpmcast.studio_server import STRICT_CSP, BetterConnectStudioServer


class _StubEngine:
    """Minimal lightweight BroadcastMediaEngine stub for isolated HTTP server security tests."""

    def __init__(self, config_dir: Path, has_set_scene: bool = True) -> None:
        self.guard = PrivacyGuard(config_dir=config_dir)
        self.recording = False
        self.show_overlay = True
        self.shield = False
        self.mic_gain = 1.0
        self.desk_gain = 1.0
        self.pip_corner = "br"
        self.pip_size = "md"
        self.calls: list[tuple] = []
        if has_set_scene:
            self.set_scene = self._set_scene_impl  # type: ignore[method-assign]

    def _set_scene_impl(self, scene: str) -> str:
        self.calls.append(("set_scene", scene))
        return f"SCENE:{scene}"

    def attach_wayland_window(self, use_restore: bool = False) -> str:
        self.calls.append(("attach_wayland_window", use_restore))
        return f"RESTORED:{use_restore}"

    def set_shield(self, enabled: bool) -> str:
        self.shield = bool(enabled)
        self.calls.append(("set_shield", enabled))
        return f"SHIELD:{enabled}"

    def set_cam(self, on: bool) -> str:
        self.calls.append(("set_cam", on))
        return f"CAM:{on}"

    def set_mic_gain(self, gain: float) -> str:
        self.mic_gain = gain
        return f"MIC_GAIN:{gain}"

    def set_desk_gain(self, gain: float) -> str:
        self.desk_gain = gain
        return f"DESK_GAIN:{gain}"

    def set_pip_layout(self, corner=None, size_key=None) -> str:
        return f"PIP:{corner}:{size_key}"

    def set_bitrate_kbps(self, kbps: int) -> str:
        return f"BITRATE:{kbps}"

    def start_recording(self) -> str:
        self.recording = True
        return "REC:ON"

    def stop_recording(self) -> str:
        self.recording = False
        return "REC:OFF"

    def set_overlay_text(self, text: str) -> str:
        return f"OVL:{text}"

    def wait_next_jpeg(self, last_seq: int, timeout_sec: float = 0.4):
        return last_seq, b""

    def snapshot(self):
        return {
            "live": False,
            "shield": self.shield,
            "pip_corner": self.pip_corner,
            "pip_size": self.pip_size,
            "recording": self.recording,
        }


class TestConfigAndKeyVaultSecurity(unittest.TestCase):
    def test_broadcast_config_defaults_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            cfg = BroadcastConfig(
                encoder_preference="vaapi",
                sensitive_patterns=["vault-secret", "token.txt"],
                mic_device="alsa_input.mic1",
                desktop_monitor_device="alsa_output.spk.monitor",
            )
            p = save_config(cfg, config_dir=cdir)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            loaded = load_config(config_dir=cdir)
            self.assertEqual(loaded.encoder_preference, "vaapi")
            self.assertEqual(loaded.sensitive_patterns, ["vault-secret", "token.txt"])

    def test_stream_key_rejects_empty_crlf_nul_and_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            bad_keys = [
                "",
                "   ",
                "abc def",
                "abc\tdef",
                "abc\r\ndef",
                "abc\ndef",
                "abc\rdef",
                "abc\x00def",
                " leading",
                "trailing ",
            ]
            for bad in bad_keys:
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        save_stream_key(bad, config_dir=cdir)

            ok_path = save_stream_key("abcd-efgh-1234-5678", kind="rtmps", config_dir=cdir)
            self.assertEqual(stat.S_IMODE(ok_path.stat().st_mode), 0o600)
            self.assertEqual(load_stream_key("rtmps", config_dir=cdir), "abcd-efgh-1234-5678")

    def test_short_key_masking_never_exposes_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            for short_key in ("q", "qxyz", "q9w8e7r"):
                save_stream_key(short_key, kind="default", config_dir=cdir)
                st = key_vault_status(config_dir=cdir)
                self.assertEqual(st["keys"]["default"]["masked"], "****")
                if len(short_key) >= 2:
                    self.assertNotIn(short_key, json.dumps(st))

            save_stream_key("12345678", kind="default", config_dir=cdir)
            st8 = key_vault_status(config_dir=cdir)
            self.assertEqual(st8["keys"]["default"]["masked"], "****5678")
            self.assertNotIn("12345678", json.dumps(st8))

    def test_symlink_rejection_across_vault_config_restore_and_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            target = cdir / "outside_target.txt"
            target.write_text("sensitive-or-dummy\n", encoding="utf-8")

            for fname, load_fn, save_fn in [
                ("youtube.key", lambda d: load_stream_key("default", d), lambda d: save_stream_key("valid-key-1234", "default", d)),
                ("config.json", load_config, lambda d: save_config(BroadcastConfig(), d)),
                ("portal_restore.json", load_portal_restore_token, lambda d: save_portal_restore_token("tok123", d)),
                ("privacy_rules.json", load_privacy_rules, lambda d: save_privacy_rules(["custom-rule"], d)),
            ]:
                p = cdir / fname
                p.symlink_to(target)
                with self.subTest(file=fname, op="load"):
                    with self.assertRaises((ValueError, OSError)):
                        load_fn(cdir)
                with self.subTest(file=fname, op="save"):
                    with self.assertRaises((ValueError, OSError)):
                        save_fn(cdir)
                p.unlink()

                # Broken symlink must also be rejected
                p.symlink_to(cdir / "does_not_exist.txt")
                with self.subTest(file=fname, op="broken_symlink_save"):
                    with self.assertRaises((ValueError, OSError)):
                        save_fn(cdir)
                p.unlink()

    def test_privacy_rules_0600_and_pipewire_monitor_exclusion_with_pactl_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            rp = save_privacy_rules(["Secret-Project", "  custom.pem  ", "secret-project"], config_dir=cdir)
            self.assertEqual(stat.S_IMODE(rp.stat().st_mode), 0o600)
            self.assertEqual(load_privacy_rules(config_dir=cdir), ["secret-project", "  custom.pem  "])

        # pw-dump returns a .monitor Audio/Source that must be excluded in favor of real mic
        fake_pwdump = json.dumps([
            {"info": {"props": {"media.class": "Audio/Source", "node.name": "alsa_output.pci.analog-stereo.monitor"}}},
            {"info": {"props": {"media.class": "Audio/Source", "node.name": "alsa_input.pci.Digital-Mic1"}}},
            {"info": {"props": {"media.class": "Audio/Sink", "node.name": "alsa_output.pci.Speaker"}}},
        ])
        with mock.patch("cpmcast.config.subprocess.check_output", return_value=fake_pwdump):
            mic, desk = detect_pipewire_audio_devices()
        self.assertEqual(mic, "alsa_input.pci.Digital-Mic1")
        self.assertEqual(desk, "alsa_output.pci.Speaker.monitor")

        # Empty/missing pw-dump falls back cleanly to pactl list short sources
        def fake_check_output(cmd, **_kwargs):
            if cmd[0] == "pw-dump":
                raise FileNotFoundError("pw-dump missing")
            if cmd[:3] == ["pactl", "list", "short"]:
                return (
                    "42\talsa_output.pci.analog-stereo.monitor\tPipeWire\ts32le 2ch 48000Hz\tIDLE\n"
                    "43\talsa_input.usb.Mic1\tPipeWire\ts16le 2ch 48000Hz\tRUNNING\n"
                )
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch("cpmcast.config.subprocess.check_output", side_effect=fake_check_output):
            mic2, desk2 = detect_pipewire_audio_devices()
        self.assertEqual(mic2, "alsa_input.usb.Mic1")
        self.assertEqual(desk2, "alsa_output.pci.analog-stereo.monitor")


class TestPrivacyGuardHardening(unittest.TestCase):
    def test_narrow_self_exclusion_helper_and_process_scan(self) -> None:
        self.assertTrue(_is_betterconnect_entrypoint(["/usr/local/bin/betterconnect", "app"]))
        self.assertTrue(_is_betterconnect_entrypoint(["bin/cpm-cast", "daemon"]))
        self.assertTrue(_is_betterconnect_entrypoint(["/opt/bc/bin/cpm-kernel", "--disk-a", "disk_a"]))
        self.assertTrue(_is_betterconnect_entrypoint(["python3", "-m", "cpmcast.deck_ui"]))
        self.assertTrue(_is_betterconnect_entrypoint(["python3", "/home/user/BetterConnect/bin/betterconnect"]))

        # Unrelated process referencing betterconnect in an arg with /.env must NOT be excluded
        self.assertFalse(_is_betterconnect_entrypoint(["vim", "/home/user/betterconnect/.env"]))
        self.assertFalse(_is_betterconnect_entrypoint(["cat", "/tmp/betterconnect/aws/credentials"]))
        self.assertFalse(_is_betterconnect_entrypoint(["python3", "-c", "sleep(1)", "--note=betterconnect"]))

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            save_privacy_rules(["my-internal-secret"], config_dir=cdir)
            guard = PrivacyGuard(config_dir=cdir)

            # Spawn a benign child process holding a high-risk pattern + "betterconnect" substring in argv
            proc = subprocess.Popen(
                ["python3", "-c", "import time; time.sleep(5)", "/tmp/betterconnect/.env"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                hits = guard.scan_own_processes()
                self.assertTrue(
                    any(f"pid={proc.pid}:/.env" == h for h in hits),
                    f"Expected /.env detection for pid={proc.pid}, got {hits}",
                )
            finally:
                proc.terminate()
                proc.wait(timeout=3)

            # Also verify other dev-stream & custom patterns against cmdline matching
            for sample_arg in (
                ["cat", ".env"],
                ["env", "--env-file=.env"],
                ["gpg", "--homedir", "/home/u/.gnupg"],
                ["cat", "/home/u/.aws/credentials"],
                ["curl", "--netrc-file", "/home/u/.netrc"],
                ["cat", "/home/u/.npmrc"],
                ["python3", "deploy.py", "prod-service-account.json"],
                ["less", "/tmp/my-internal-secret.txt"],
            ):
                proc2 = subprocess.Popen(
                    ["python3", "-c", "import time; time.sleep(5)", *sample_arg],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    hits2 = guard.scan_own_processes()
                    self.assertTrue(
                        any(h.startswith(f"pid={proc2.pid}:") for h in hits2),
                        f"Expected hit for {sample_arg}, got {hits2}",
                    )
                finally:
                    proc2.terminate()
                    proc2.wait(timeout=3)

    def test_env_key_hygiene_and_audit_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            secret = "secret-yt-key-99887766"
            save_stream_key(secret, config_dir=cdir)
            guard = PrivacyGuard(config_dir=cdir)

            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertTrue(guard.check_env_key_hygiene())
                audit_clean = guard.run_audit()
                self.assertTrue(audit_clean["zero_env_key_leak"])

            with mock.patch.dict(os.environ, {"LEAKED_VAR": f"prefix-{secret}-suffix"}, clear=True):
                self.assertFalse(guard.check_env_key_hygiene())
                audit_dirty = guard.run_audit()
                self.assertFalse(audit_dirty["zero_env_key_leak"])
                self.assertFalse(audit_dirty["passed"])
                rep = guard.format_audit_report()
                self.assertIn("ZERO ENV LEAK:   FAILED", rep)
                self.assertNotIn("\u2014", rep)

            with mock.patch.dict(os.environ, {"YOUTUBE_STREAM_KEY": "anything"}, clear=True):
                self.assertFalse(guard.check_env_key_hygiene())


class TestStudioServerSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.cdir = Path(self._td.name)
        self.engine = _StubEngine(config_dir=self.cdir, has_set_scene=True)
        self.srv = BetterConnectStudioServer(
            engine=self.engine,  # type: ignore[arg-type]
            config_dir=self.cdir,
            ipc_sock=str(self.cdir / "bios.sock"),
        )
        self.srv.start(auto_probe=False)

    def tearDown(self) -> None:
        self.srv.stop()
        self._td.cleanup()

    def _raw_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=3)
        try:
            hdrs = {"X-BC-Token": self.srv.token}
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return resp.status, resp_hdrs, data
        finally:
            conn.close()

    def test_security_headers_and_strict_csp(self) -> None:
        status, hdrs, _ = self._raw_request("GET", "/api/state")
        self.assertEqual(status, 200)
        csp = hdrs.get("content-security-policy", "")
        self.assertEqual(csp, STRICT_CSP)
        self.assertIn("form-action 'none'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("cross-origin-resource-policy"), "same-origin")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

    def test_host_and_origin_enforcement(self) -> None:
        st_bad_host, _, data_host = self._raw_request(
            "GET",
            "/api/state",
            headers={"Host": "evil.example:9999"},
        )
        self.assertEqual(st_bad_host, 403)
        self.assertEqual(data_host["error"], "forbidden_host")

        st_bad_origin, _, data_origin = self._raw_request(
            "POST",
            "/api/studio",
            body=b'{"action": "rec_toggle"}',
            headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
        )
        self.assertEqual(st_bad_origin, 403)
        self.assertEqual(data_origin["error"], "forbidden_origin")

        st_localhost, _, _ = self._raw_request(
            "POST",
            "/api/studio",
            body=b'{"action": "rec_toggle"}',
            headers={
                "Host": f"localhost:{self.srv.port}",
                "Origin": f"http://localhost:{self.srv.port}",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(st_localhost, 200)

    def test_malformed_json_and_content_length_return_400(self) -> None:
        # Malformed JSON
        st1, _, d1 = self._raw_request(
            "POST",
            "/api/key",
            body=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st1, 400)
        self.assertFalse(d1["ok"])

        # JSON array instead of object
        st2, _, d2 = self._raw_request(
            "POST",
            "/api/key",
            body=b"[1, 2, 3]",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st2, 400)
        self.assertFalse(d2["ok"])

        # Non-numeric Content-Length via raw socket
        import socket

        def _send_raw_and_read_all(raw_req: bytes) -> str:
            with socket.create_connection(("127.0.0.1", self.srv.port), timeout=3) as s:
                s.sendall(raw_req)
                chunks = []
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="ignore")

        raw_resp = _send_raw_and_read_all(
            (
                f"POST /api/key HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.srv.port}\r\n"
                f"X-BC-Token: {self.srv.token}\r\n"
                f"Content-Length: not-a-number\r\n"
                f"\r\n"
            ).encode("ascii")
        )
        self.assertIn("400 Bad Request", raw_resp)
        self.assertIn('"ok": false', raw_resp)

        # Oversized Content-Length
        raw_resp2 = _send_raw_and_read_all(
            (
                f"POST /api/key HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.srv.port}\r\n"
                f"X-BC-Token: {self.srv.token}\r\n"
                f"Content-Length: 999999\r\n"
                f"\r\n"
            ).encode("ascii")
        )
        self.assertIn("400 Bad Request", raw_resp2)
        self.assertIn("payload_too_large", raw_resp2)

    def test_key_crlf_rejection_and_cpm_exception_handling(self) -> None:
        st_bad_key, _, d_bad_key = self._raw_request(
            "POST",
            "/api/key",
            body=json.dumps({"key": "abc\r\ndef", "kind": "hls"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_bad_key, 400)
        self.assertFalse(d_bad_key["ok"])

        with mock.patch(
            "cpmcast.studio_server.exec_cpm_command",
            side_effect=subprocess.TimeoutExpired(cmd="cpm-kernel", timeout=5),
        ):
            st_to, _, d_to = self._raw_request(
                "POST",
                "/api/cpm",
                body=b'{"cmd": "STATUS"}',
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(st_to, 408)
        self.assertEqual(d_to["error"], "cpm_timeout")

        with mock.patch("cpmcast.studio_server.exec_cpm_command", side_effect=OSError("kernel missing")):
            st_os, _, d_os = self._raw_request(
                "POST",
                "/api/cpm",
                body=b'{"cmd": "STATUS"}',
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(st_os, 500)
        self.assertFalse(d_os["ok"])

    def test_studio_restore_window_and_scene_dispatch(self) -> None:
        st_rw, _, d_rw = self._raw_request(
            "POST",
            "/api/studio",
            body=b'{"action": "restore_window"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_rw, 200)
        self.assertTrue(d_rw["ok"])
        self.assertIn(("attach_wayland_window", True), self.engine.calls)

        for scene in ("standby", "screen_pip", "fullscreen", "shield"):
            st_sc, _, d_sc = self._raw_request(
                "POST",
                "/api/studio",
                body=json.dumps({"action": "scene", "scene": scene}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st_sc, 200)
            self.assertIn(("set_scene", scene), self.engine.calls)

        st_bad_sc, _, d_bad_sc = self._raw_request(
            "POST",
            "/api/studio",
            body=b'{"action": "scene", "scene": "invalid_scene"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_bad_sc, 400)
        self.assertFalse(d_bad_sc["ok"])

        # Verify fallback path when engine lacks set_scene attribute and stop() before start() never deadlocks
        fallback_eng = _StubEngine(config_dir=self.cdir, has_set_scene=False)
        fallback_srv = BetterConnectStudioServer(engine=fallback_eng, config_dir=self.cdir)  # type: ignore[arg-type]
        self.assertEqual(fallback_srv.handle_studio_action("scene", {"scene": "shield"}), "SHIELD:True")
        self.assertEqual(fallback_srv.handle_studio_action("scene", {"scene": "screen_pip"}), "CAM:True")
        t0 = time.monotonic()
        fallback_srv.stop()
        fallback_srv.stop()
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_studio_rejects_null_bool_and_non_numeric_payloads_with_400(self) -> None:
        invalid_payloads = [
            ("/api/studio", {"action": "mic_gain", "value": None}),
            ("/api/studio", {"action": "mic_gain", "value": [1]}),
            ("/api/studio", {"action": "mic_gain", "value": True}),
            ("/api/studio", {"action": "mic_gain", "value": "NaN"}),
            ("/api/studio", {"action": "desk_gain", "value": None}),
            ("/api/studio", {"action": "desk_gain", "value": False}),
            ("/api/studio", {"action": "desk_gain", "value": "inf"}),
            ("/api/studio", {"action": "bitrate", "kbps": None}),
            ("/api/studio", {"action": "bitrate", "kbps": [6000]}),
            ("/api/studio", {"action": "bitrate", "kbps": True}),
            ("/api/studio", {"action": "bitrate", "kbps": 6000.5}),
            ("/api/studio", {"action": "pip_layout", "corner": 123}),
            ("/api/studio", {"action": "overlay_text", "text": None}),
            ("/api/studio", {"action": None}),
            ("/api/cpm", {"cmd": None}),
        ]
        for path, payload in invalid_payloads:
            with self.subTest(path=path, payload=payload):
                st, _, data = self._raw_request(
                    "POST",
                    path,
                    body=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 400)
                self.assertFalse(data.get("ok", True))

    def test_real_engine_restore_window_async_does_not_block_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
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
                headless=True,
                enable_camera=False,
                enable_audio_capture=False,
                enable_mjpeg_preview=False,
            )
            srv = BetterConnectStudioServer(engine=eng, config_dir=cdir, ipc_sock=sock)
            eng.start()
            srv.start(auto_probe=False)

            started_ev = threading.Event()
            release_ev = threading.Event()

            def blocking_pick_source(**_kwargs):
                started_ev.set()
                release_ev.wait(timeout=5.0)
                raise RuntimeError("mock portal cancelled")

            try:
                with mock.patch.object(eng.portal, "pick_source", side_effect=blocking_pick_source):
                    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                    try:
                        t0 = time.monotonic()
                        conn.request(
                            "POST",
                            "/api/studio",
                            body=b'{"action": "restore_window"}',
                            headers={"X-BC-Token": srv.token, "Content-Type": "application/json"},
                        )
                        resp = conn.getresponse()
                        data = json.loads(resp.read().decode("utf-8"))
                        elapsed = time.monotonic() - t0
                    finally:
                        conn.close()

                self.assertEqual(resp.status, 200)
                self.assertTrue(data["ok"])
                self.assertIn("DISPATCHED ASYNC", data["message"])
                self.assertLess(elapsed, 1.0)
                self.assertTrue(started_ev.wait(timeout=2.0))
            finally:
                release_ev.set()
                time.sleep(0.05)
                srv.stop()
                eng.stop()

    def test_zero_em_dashes_in_m4_files(self) -> None:
        root = Path("/home/cowboy/research/BetterConnect")
        for rel in (
            "cpmcast/config.py",
            "cpmcast/privacy_guard.py",
            "cpmcast/studio_server.py",
            "tests/test_security_and_server.py",
        ):
            text = (root / rel).read_text(encoding="utf-8")
            self.assertNotIn("\u2014", text, f"Found U+2014 em dash in {rel}")


if __name__ == "__main__":
    unittest.main()
