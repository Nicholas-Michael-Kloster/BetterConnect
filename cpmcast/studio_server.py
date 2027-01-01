"""Loopback-only authenticated HTTP & MJPEG Studio Server for BetterConnect Obsidian Optical UI."""

from __future__ import annotations

import http.server
import json
import secrets
import subprocess
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from .config import CONFIG_DIR, key_vault_status, save_stream_key
from .cpm_bridge import REPO_ROOT, exec_cpm_command
from .media_engine import BroadcastMediaEngine
from .preflight import run_youtube_preflight


WEB_DIR = Path(__file__).resolve().parent / "web"
FONTS_DIR = REPO_ROOT / "assets" / "fonts"
ICON_FILE = REPO_ROOT / "assets" / "com.nuclide.betterconnect.svg"

STRICT_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


class BetterConnectStudioServer:
    """Binds strictly to 127.0.0.1 with per-launch cryptographic token and strict CSP."""

    def __init__(
        self,
        engine: BroadcastMediaEngine,
        config_dir: Path = CONFIG_DIR,
        ipc_sock: str = "",
        port: int = 0,
    ) -> None:
        self.engine = engine
        self.config_dir = config_dir
        self.ipc_sock = ipc_sock
        self.token = secrets.token_urlsafe(24)
        self._preflight_lock = threading.Lock()
        self._preflight_cache: Optional[Dict[str, Any]] = None
        self._stop_ev = threading.Event()

        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def _send_security_headers(self) -> None:
                self.send_header("Content-Security-Policy", STRICT_CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")

            def _is_authorized(self, parsed: urllib.parse.ParseResult) -> bool:
                hdr_tok = self.headers.get("X-BC-Token", "")
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = qs.get("t", [""])[0]
                return secrets.compare_digest(hdr_tok, server_ref.token) or secrets.compare_digest(
                    q_tok, server_ref.token
                )

            def _send_bytes(self, status: int, body: bytes, ctype: str) -> None:
                self.send_response(status)
                self._send_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def _read_json(self) -> Dict[str, Any]:
                n = int(self.headers.get("Content-Length", "0"))
                if n <= 0 or n > 65536:
                    return {}
                raw = self.rfile.read(n)
                return json.loads(raw.decode("utf-8", errors="ignore"))

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                # Static local studio assets (require token on HTML entry & API/stream)
                if path == "/studio.css":
                    self._send_bytes(200, (WEB_DIR / "studio.css").read_bytes(), "text/css; charset=utf-8")
                    return
                if path == "/studio.js":
                    self._send_bytes(200, (WEB_DIR / "studio.js").read_bytes(), "application/javascript; charset=utf-8")
                    return
                if path == "/fonts/google-sans-flex.woff2":
                    fpath = FONTS_DIR / "google-sans-flex.woff2"
                    if fpath.exists():
                        self._send_bytes(200, fpath.read_bytes(), "font/woff2")
                        return
                    self._send_bytes(404, b"Not found", "text/plain")
                    return
                if path == "/icon.svg":
                    self._send_bytes(200, ICON_FILE.read_bytes(), "image/svg+xml")
                    return

                if not self._is_authorized(parsed):
                    self._send_json(403, {"error": "unauthorized"})
                    return

                if path == "/" or path == "/index.html":
                    self._send_bytes(200, (WEB_DIR / "studio.html").read_bytes(), "text/html; charset=utf-8")
                    return

                if path == "/api/state":
                    self._send_json(200, server_ref.build_state_payload())
                    return

                if path == "/preview.mjpg":
                    self._stream_mjpeg()
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if not self._is_authorized(parsed):
                    self._send_json(403, {"error": "unauthorized"})
                    return

                path = parsed.path
                body = self._read_json()

                if path == "/api/cpm":
                    cmdline = str(body.get("cmd", "")).strip()
                    if not cmdline:
                        self._send_json(400, {"error": "empty_command"})
                        return
                    res = exec_cpm_command(cmdline, ipc_sock=server_ref.ipc_sock)
                    res["state"] = server_ref.build_state_payload()
                    self._send_json(200, res)
                    return

                if path == "/api/key":
                    raw_key = str(body.get("key", "")).strip()
                    kind = str(body.get("kind", "default")).strip()
                    if kind not in ("default", "rtmps", "hls"):
                        kind = "default"
                    if not raw_key:
                        self._send_json(400, {"error": "empty_key"})
                        return
                    save_stream_key(raw_key, kind=kind, config_dir=server_ref.config_dir)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"Saved YouTube stream key ({kind}) with strict 0600 permissions.",
                            "state": server_ref.build_state_payload(),
                        },
                    )
                    return

                if path == "/api/probe":
                    res = server_ref.run_probe_sync()
                    self._send_json(200, {"ok": True, "preflight": res, "state": server_ref.build_state_payload()})
                    return

                if path == "/api/studio":
                    action = str(body.get("action", ""))
                    msg = server_ref.handle_studio_action(action, body)
                    self._send_json(200, {"ok": True, "message": msg, "state": server_ref.build_state_payload()})
                    return

                if path == "/api/open-youtube":
                    try:
                        subprocess.Popen(
                            ["xdg-open", "https://studio.youtube.com/"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        self._send_json(200, {"ok": True, "message": "Opened YouTube Studio in browser."})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "message": str(exc)})
                    return

                self._send_json(404, {"error": "not_found"})

            def _stream_mjpeg(self) -> None:
                boundary = b"betterconnectframe"
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary.decode('ascii')}")
                self.end_headers()
                seq = 0
                while not server_ref._stop_ev.is_set():
                    seq, jpg = server_ref.engine.wait_next_jpeg(seq, timeout_sec=0.4)
                    if not jpg:
                        continue
                    try:
                        hdr = (
                            b"--" + boundary + b"\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            b"Content-Length: " + str(len(jpg)).encode("ascii") + b"\r\n\r\n"
                        )
                        self.wfile.write(hdr)
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    def run_probe_sync(self) -> Dict[str, Any]:
        res = run_youtube_preflight(timeout_sec=3.5)
        with self._preflight_lock:
            self._preflight_cache = res
        return res

    def build_state_payload(self) -> Dict[str, Any]:
        snap = self.engine.snapshot()
        vault = key_vault_status(self.config_dir)
        audit = self.engine.guard.run_audit()
        with self._preflight_lock:
            pf = self._preflight_cache
        return {
            "engine": snap,
            "vault": vault,
            "audit": audit,
            "preflight": pf,
        }

    def handle_studio_action(self, action: str, body: Dict[str, Any]) -> str:
        if action == "mic_gain":
            return self.engine.set_mic_gain(float(body.get("value", 1.0)))
        if action == "desk_gain":
            return self.engine.set_desk_gain(float(body.get("value", 1.0)))
        if action == "pip_layout":
            return self.engine.set_pip_layout(
                corner=body.get("corner"),
                size_key=body.get("size"),
            )
        if action == "bitrate":
            return self.engine.set_bitrate_kbps(int(body.get("kbps", 6000)))
        if action == "rec_toggle":
            return self.engine.stop_recording() if self.engine.recording else self.engine.start_recording()
        if action == "overlay_toggle":
            return self.engine.set_overlay_text("OFF" if self.engine.show_overlay else "ON")
        if action == "overlay_text":
            return self.engine.set_overlay_text(str(body.get("text", "")))
        return f"Unknown studio action: {action}"

    def start(self, auto_probe: bool = True) -> None:
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="bc-studio-http", daemon=True)
        self._thread.start()
        if auto_probe:
            threading.Thread(target=self.run_probe_sync, name="bc-auto-probe", daemon=True).start()

    def stop(self) -> None:
        self._stop_ev.set()
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass
