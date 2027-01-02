"""Loopback-only authenticated HTTP & MJPEG Studio Server for BetterConnect Obsidian Optical UI."""

from __future__ import annotations

import http.server
import json
import math
import secrets
import subprocess
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

from .config import CONFIG_DIR, key_vault_status, load_stream_key, save_stream_key
from .cpm_bridge import REPO_ROOT, exec_cpm_command
from .media_engine import BroadcastMediaEngine
from .preflight import run_youtube_preflight
from .qr_svg import render_qr_svg
from .upload_transport import DEFAULT_UPLOAD_BASE_URL, normalize_upload_base_url, probe_upload_server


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
    "form-action 'none'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)


class _BadRequestError(ValueError):
    """Raised when an HTTP JSON request violates framing or syntax limits."""


def _parse_finite_float(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f"invalid_{name}")
    try:
        parsed = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid_{name}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"invalid_{name}")
    return parsed


def _parse_int(val: Any, name: str) -> int:
    if isinstance(val, bool):
        raise ValueError(f"invalid_{name}")
    if isinstance(val, float) and (not math.isfinite(val) or not val.is_integer()):
        raise ValueError(f"invalid_{name}")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid_{name}") from exc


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
        self._upload_probe_lock = threading.Lock()
        self._upload_probe_cache: Optional[Dict[str, Any]] = None
        self._stop_ev = threading.Event()

        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt, *_args):
                return

            def _send_security_headers(self) -> None:
                self.send_header("Content-Security-Policy", STRICT_CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                if self.close_connection:
                    self.send_header("Connection", "close")

            def _check_loopback_headers(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                allowed_hosts = {f"127.0.0.1:{server_ref.port}", f"localhost:{server_ref.port}"}
                if host not in allowed_hosts:
                    self.close_connection = True
                    self._send_json(403, {"error": "forbidden_host"})
                    return False
                origin = (self.headers.get("Origin") or "").strip().lower()
                allowed_origins = {f"http://127.0.0.1:{server_ref.port}", f"http://localhost:{server_ref.port}"}
                if origin and origin not in allowed_origins:
                    self.close_connection = True
                    self._send_json(403, {"error": "forbidden_origin"})
                    return False
                return True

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
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self._send_bytes(status, raw, "application/json; charset=utf-8")

            def _read_json(self) -> Dict[str, Any]:
                raw_cl = self.headers.get("Content-Length")
                if raw_cl is None:
                    return {}
                try:
                    n = int(raw_cl.strip())
                except ValueError as exc:
                    raise _BadRequestError("invalid_content_length") from exc
                if n < 0:
                    raise _BadRequestError("invalid_content_length")
                if n > 65536:
                    raise _BadRequestError("payload_too_large")
                if n == 0:
                    return {}
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise _BadRequestError("incomplete_body")
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise _BadRequestError("invalid_json") from exc
                if not isinstance(data, dict):
                    raise _BadRequestError("json_object_required")
                return data

            def do_GET(self):  # noqa: N802
                if not self._check_loopback_headers():
                    return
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

                if path == "/api/devices":
                    devs = (
                        server_ref.engine.list_devices()
                        if hasattr(server_ref.engine, "list_devices")
                        else {"mic_devices": [], "desktop_devices": [], "camera_devices": []}
                    )
                    self._send_json(200, {"ok": True, **devs})
                    return

                if path == "/api/upload/chat":
                    qs = urllib.parse.parse_qs(parsed.query)
                    sid = (qs.get("stream_id", [""])[0] or "").strip() or None
                    try:
                        chat_res = server_ref.engine.get_upload_chat(stream_id=sid)
                    except (OSError, RuntimeError, ValueError) as exc:
                        self._send_json(200, {"ok": True, "stream_id": sid or "", "messages": [], "stale": True, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, **chat_res})
                    return

                if path == "/api/upload/qr.svg":
                    snap = server_ref.engine.snapshot()
                    share_url = str(snap.get("share_url") or DEFAULT_UPLOAD_BASE_URL)
                    try:
                        svg = render_qr_svg(share_url, border=3, pixel_size=200)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_bytes(200, svg.encode("utf-8"), "image/svg+xml; charset=utf-8")
                    return

                if path == "/preview.mjpg":
                    self._stream_mjpeg()
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self):  # noqa: N802
                if not self._check_loopback_headers():
                    return
                parsed = urllib.parse.urlparse(self.path)
                if not self._is_authorized(parsed):
                    self._send_json(403, {"error": "unauthorized"})
                    return

                path = parsed.path
                try:
                    body = self._read_json()
                except _BadRequestError as exc:
                    self.close_connection = True
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return

                if path == "/api/cpm":
                    raw_cmd = body.get("cmd", "")
                    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                        self._send_json(400, {"ok": False, "error": "empty_command"})
                        return
                    cmdline = raw_cmd.strip()
                    try:
                        res = exec_cpm_command(cmdline, ipc_sock=server_ref.ipc_sock)
                    except subprocess.TimeoutExpired:
                        self._send_json(408, {"ok": False, "error": "cpm_timeout"})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    res["state"] = server_ref.build_state_payload()
                    self._send_json(200, res)
                    return

                if path == "/api/key":
                    raw_key = body.get("key", "")
                    kind = str(body.get("kind", "default")).strip()
                    if kind not in ("default", "rtmps", "hls", "upload"):
                        kind = "default"
                    if not isinstance(raw_key, str) or not raw_key:
                        self._send_json(400, {"ok": False, "error": "empty_key"})
                        return
                    try:
                        save_stream_key(raw_key, kind=kind, config_dir=server_ref.config_dir)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    label = "Upload API key" if kind == "upload" else f"YouTube stream key ({kind})"
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "message": f"Saved {label} with strict 0600 permissions.",
                            "state": server_ref.build_state_payload(),
                        },
                    )
                    return

                if path == "/api/upload/connect":
                    raw_key = body.get("api_key", "")
                    raw_url = body.get("base_url")
                    raw_title = body.get("title")
                    if not isinstance(raw_key, str) or not raw_key.strip():
                        self._send_json(400, {"ok": False, "error": "empty_upload_api_key"})
                        return
                    if raw_url is not None and not isinstance(raw_url, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_base_url"})
                        return
                    if raw_title is not None and not isinstance(raw_title, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_title"})
                        return
                    try:
                        creator = server_ref.engine.connect_upload_account(
                            api_key=raw_key.strip(),
                            base_url=raw_url,
                            title=raw_title,
                        )
                        server_ref.run_upload_probe_sync()
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except (OSError, RuntimeError) as exc:
                        self._send_json(502, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "creator": creator,
                            "message": f"Linked Upload account @{creator.get('handle', '')} (key stored 0600).",
                            "state": server_ref.build_state_payload(),
                        },
                    )
                    return

                if path == "/api/upload/register":
                    raw_handle = body.get("handle", "")
                    raw_name = body.get("display_name", "")
                    raw_url = body.get("base_url")
                    raw_title = body.get("title")
                    if not isinstance(raw_handle, str) or not raw_handle.strip():
                        self._send_json(400, {"ok": False, "error": "empty_upload_handle"})
                        return
                    if not isinstance(raw_name, str) or not raw_name.strip():
                        raw_name = raw_handle.strip()
                    if raw_url is not None and not isinstance(raw_url, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_base_url"})
                        return
                    if raw_title is not None and not isinstance(raw_title, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_title"})
                        return
                    try:
                        creator = server_ref.engine.register_upload_channel(
                            handle=raw_handle.strip(),
                            display_name=raw_name.strip(),
                            base_url=raw_url,
                            title=raw_title,
                        )
                        server_ref.run_upload_probe_sync()
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except (OSError, RuntimeError) as exc:
                        self._send_json(502, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "creator": creator,
                            "message": f"Created & linked Upload channel @{creator.get('handle', '')} (key stored 0600).",
                            "state": server_ref.build_state_payload(),
                        },
                    )
                    return

                if path == "/api/upload/config":
                    raw_url = body.get("base_url")
                    raw_title = body.get("title")
                    raw_arch = body.get("auto_archive")
                    if raw_url is not None and not isinstance(raw_url, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_base_url"})
                        return
                    if raw_title is not None and not isinstance(raw_title, str):
                        self._send_json(400, {"ok": False, "error": "invalid_upload_title"})
                        return
                    if raw_arch is not None and not isinstance(raw_arch, bool):
                        self._send_json(400, {"ok": False, "error": "invalid_auto_archive"})
                        return
                    try:
                        msg = server_ref.engine.configure_upload(
                            base_url=raw_url,
                            title=raw_title,
                            auto_archive=raw_arch,
                        )
                        if raw_url is not None:
                            server_ref.run_upload_probe_sync()
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        200,
                        {"ok": True, "message": msg.strip(), "state": server_ref.build_state_payload()},
                    )
                    return

                if path == "/api/upload/probe":
                    res = server_ref.run_upload_probe_sync()
                    self._send_json(
                        200,
                        {"ok": True, "upload_probe": res, "state": server_ref.build_state_payload()},
                    )
                    return

                if path == "/api/upload/chat":
                    raw_msg = body.get("body", "")
                    raw_sid = body.get("stream_id")
                    if not isinstance(raw_msg, str) or not raw_msg.strip():
                        self._send_json(400, {"ok": False, "error": "empty_chat_message"})
                        return
                    if raw_sid is not None and not isinstance(raw_sid, str):
                        self._send_json(400, {"ok": False, "error": "invalid_stream_id"})
                        return
                    try:
                        res = server_ref.engine.send_upload_chat(raw_msg.strip(), stream_id=raw_sid)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except (OSError, RuntimeError) as exc:
                        self._send_json(502, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, **res})
                    return

                if path == "/api/upload/clip":
                    raw_title = body.get("title")
                    if raw_title is not None and not isinstance(raw_title, str):
                        self._send_json(400, {"ok": False, "error": "invalid_clip_title"})
                        return
                    sync_flag = bool(body.get("sync", False))
                    res = server_ref.engine.clip_last_30s(
                        title=(raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None),
                        upload_async=(not sync_flag),
                    )
                    status_code = 200 if res.get("ok") else 400
                    self._send_json(status_code, {**res, "state": server_ref.build_state_payload()})
                    return

                if path == "/api/upload/tunnel":
                    act = str(body.get("action", "status")).strip().lower()
                    try:
                        if act in ("start", "on"):
                            st = server_ref.engine.start_tunnel(wait_sec=10.0)
                        elif act in ("stop", "off"):
                            st = server_ref.engine.stop_tunnel()
                        elif act == "status":
                            snap = server_ref.engine.snapshot()
                            st = snap.get("tunnel") or {}
                        else:
                            raise ValueError("invalid_tunnel_action")
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    msg = (
                        f"Public share tunnel active: {st.get('public_watch_url')}"
                        if st.get("active")
                        else (st.get("error") or f"Public share tunnel: {st.get('state', 'stopped')}")
                    )
                    self._send_json(
                        200,
                        {"ok": True, "tunnel": st, "message": msg, "state": server_ref.build_state_payload()},
                    )
                    return

                if path == "/api/upload/resume":
                    raw_sid = body.get("stream_id")
                    if raw_sid is not None and not isinstance(raw_sid, str):
                        self._send_json(400, {"ok": False, "error": "invalid_stream_id"})
                        return
                    sid = (raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else "")
                    if not sid:
                        sid = str(server_ref.engine.snapshot().get("upload_last_stream_id") or "")
                    if not sid:
                        self._send_json(400, {"ok": False, "error": "no_previous_stream_id"})
                        return
                    msg = server_ref.engine.start_live("upload", resume_stream_id=sid)
                    ok = not msg.startswith("ERROR:")
                    self._send_json(
                        200 if ok else 400,
                        {"ok": ok, "message": msg.strip(), "state": server_ref.build_state_payload()},
                    )
                    return

                if path == "/api/open-upload":
                    snap = server_ref.engine.snapshot()
                    base_u = DEFAULT_UPLOAD_BASE_URL
                    try:
                        base_u = normalize_upload_base_url(str(snap.get("upload_base_url") or DEFAULT_UPLOAD_BASE_URL))
                    except ValueError:
                        base_u = DEFAULT_UPLOAD_BASE_URL
                    target = str(snap.get("upload_watch_url") or "")
                    if not target or not snap.get("live"):
                        if snap.get("upload_archive_url"):
                            target = str(snap["upload_archive_url"])
                        elif snap.get("upload_handle"):
                            target = f"{base_u}/channel/{snap['upload_handle']}"
                        else:
                            target = f"{base_u}/"
                    try:
                        subprocess.Popen(
                            ["xdg-open", target],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        self._send_json(200, {"ok": True, "url": target, "message": f"Opened Upload: {target}"})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "message": str(exc)})
                    return

                if path == "/api/probe":
                    try:
                        res = server_ref.run_probe_sync()
                    except subprocess.TimeoutExpired:
                        self._send_json(408, {"ok": False, "error": "probe_timeout"})
                        return
                    except (OSError, ValueError) as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "preflight": res, "state": server_ref.build_state_payload()})
                    return

                if path == "/api/studio":
                    raw_action = body.get("action", "")
                    if not isinstance(raw_action, str) or not raw_action.strip():
                        self._send_json(400, {"ok": False, "error": "invalid_action"})
                        return
                    action = raw_action.strip()
                    try:
                        msg = server_ref.handle_studio_action(action, body)
                    except subprocess.TimeoutExpired:
                        self._send_json(408, {"ok": False, "error": "studio_timeout"})
                        return
                    except (ValueError, TypeError) as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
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

    def run_upload_probe_sync(self) -> Dict[str, Any]:
        base_url = DEFAULT_UPLOAD_BASE_URL
        try:
            cfg = getattr(self.engine, "cfg", None)
            if cfg is not None and getattr(cfg, "upload_base_url", ""):
                base_url = str(cfg.upload_base_url)
        except Exception:
            pass
        api_key = None
        try:
            api_key = load_stream_key("upload", self.config_dir)
        except (ValueError, OSError):
            api_key = None
        res = probe_upload_server(base_url=base_url, api_key=api_key, timeout_sec=2.5)
        with self._upload_probe_lock:
            self._upload_probe_cache = res
        return res

    def build_state_payload(self) -> Dict[str, Any]:
        snap = self.engine.snapshot()
        vault = key_vault_status(self.config_dir)
        audit = self.engine.guard.run_audit()
        with self._preflight_lock:
            pf = self._preflight_cache
        with self._upload_probe_lock:
            up = self._upload_probe_cache
        return {
            "engine": snap,
            "vault": vault,
            "audit": audit,
            "preflight": pf,
            "upload_probe": up,
        }

    def handle_studio_action(self, action: str, body: Dict[str, Any]) -> str:
        if action == "mic_gain":
            val = _parse_finite_float(body.get("value", 1.0), "mic_gain")
            return self.engine.set_mic_gain(val)
        if action == "desk_gain":
            val = _parse_finite_float(body.get("value", 1.0), "desk_gain")
            return self.engine.set_desk_gain(val)
        if action == "set_dsp":
            en = body.get("enabled")
            if en is not None and not isinstance(en, bool):
                raise ValueError("invalid_dsp_enabled")
            hz = body.get("hpf_hz")
            hz_int = _parse_int(hz, "hpf_hz") if hz is not None else None
            return self.engine.set_audio_dsp(enabled=en, hpf_hz=hz_int)
        if action == "set_devices":
            mic_d = body.get("mic_device")
            desk_d = body.get("desktop_device")
            cam_d = body.get("camera_device")
            for k, v in (("mic_device", mic_d), ("desktop_device", desk_d), ("camera_device", cam_d)):
                if v is not None and not isinstance(v, str):
                    raise ValueError(f"invalid_{k}")
            return self.engine.set_media_devices(mic_device=mic_d, desktop_device=desk_d, camera_device=cam_d)
        if action == "preset_cosmos":
            return self.engine.apply_cosmos_preset()
        if action == "pip_layout":
            corner = body.get("corner")
            size_key = body.get("size")
            if corner is not None and not isinstance(corner, str):
                raise ValueError("invalid_pip_corner")
            if size_key is not None and not isinstance(size_key, str):
                raise ValueError("invalid_pip_size")
            return self.engine.set_pip_layout(corner=corner, size_key=size_key)
        if action == "bitrate":
            kbps = _parse_int(body.get("kbps", 6000), "bitrate")
            return self.engine.set_bitrate_kbps(kbps)
        if action == "rec_toggle":
            return self.engine.stop_recording() if self.engine.recording else self.engine.start_recording()
        if action == "overlay_toggle":
            return self.engine.set_overlay_text("OFF" if self.engine.show_overlay else "ON")
        if action == "overlay_text":
            raw_text = body.get("text", "")
            if raw_text is None or not isinstance(raw_text, str):
                raise ValueError("invalid_overlay_text")
            return self.engine.set_overlay_text(raw_text)
        if action == "pin_chat":
            raw_body = body.get("body", "")
            raw_author = body.get("author", "")
            raw_handle = body.get("handle", "")
            raw_type = body.get("creator_type", "human")
            if not isinstance(raw_body, str) or not raw_body.strip():
                raise ValueError("invalid_chat_body")
            return self.engine.set_pinned_chat(
                author=str(raw_author or raw_handle or "viewer"),
                handle=str(raw_handle or raw_author or "viewer"),
                creator_type=str(raw_type or "human"),
                body=raw_body,
            )
        if action == "clear_pin_chat":
            return self.engine.clear_pinned_chat()
        if action == "clip_30s":
            raw_title = body.get("title")
            res = self.engine.clip_last_30s(
                title=(raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None),
                upload_async=True,
            )
            return str(res.get("message", "Clip captured"))
        if action == "restore_window":
            if hasattr(self.engine, "restore_window_async"):
                return str(self.engine.restore_window_async())
            if hasattr(self.engine, "_dispatch_wayland_picker_async"):
                return str(self.engine._dispatch_wayland_picker_async(use_restore=True))
            if hasattr(self.engine, "attach_wayland_window"):
                try:
                    return str(self.engine.attach_wayland_window(use_restore=True))
                except RuntimeError as exc:
                    return f"WAYLAND RESTORE: {exc}"
            raise ValueError("restore_window_unsupported")
        if action == "scene":
            raw_scene = body.get("scene", "")
            if not isinstance(raw_scene, str):
                raise ValueError("invalid_scene")
            scene = raw_scene.strip().lower()
            if scene not in ("standby", "screen_pip", "fullscreen", "shield"):
                raise ValueError(f"Unsupported scene: {scene}")
            if hasattr(self.engine, "set_scene"):
                return str(self.engine.set_scene(scene))
            if scene == "shield":
                return str(self.engine.set_shield(True))
            if getattr(self.engine, "shield", False):
                self.engine.set_shield(False)
            if scene == "screen_pip":
                return str(self.engine.set_cam(True))
            return str(self.engine.set_cam(False))
        raise ValueError(f"Unknown studio action: {action}")

    def start(self, auto_probe: bool = True) -> None:
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="bc-studio-http", daemon=True)
        self._thread.start()
        if auto_probe:
            threading.Thread(target=self.run_probe_sync, name="bc-auto-probe", daemon=True).start()
            threading.Thread(target=self.run_upload_probe_sync, name="bc-upload-probe", daemon=True).start()

    def stop(self) -> None:
        self._stop_ev.set()
        try:
            if self._thread is not None and self._thread.is_alive():
                self._httpd.shutdown()
                self._thread.join(timeout=2.0)
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self._thread = None
