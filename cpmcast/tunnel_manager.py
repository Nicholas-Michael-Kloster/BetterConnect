"""Managed loopback-only quick public share tunnel (cloudflared) for BetterConnect + Upload."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .upload_transport import is_loopback_upload_url, normalize_upload_base_url

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


def find_cloudflared_binary() -> Optional[str]:
    """Locate cloudflared in PATH or ~/.local/bin without executing anything."""
    found = shutil.which("cloudflared")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "cloudflared"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


class PublicTunnelManager:
    """Lifecycle-managed cloudflared quick tunnel exposing only the local loopback Upload server."""

    def __init__(
        self,
        *,
        binary_path: Optional[str] = None,
        cmd_builder: Optional[Callable[[str, str], List[str]]] = None,
    ) -> None:
        self._explicit_binary = binary_path
        self._cmd_builder = cmd_builder
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._state: str = "stopped"  # stopped | starting | active | error | unavailable
        self._tunnel_url: str = ""
        self._target_url: str = ""
        self._error: str = ""
        self._started_ts: float = 0.0
        self._url_ready_ev = threading.Event()

    def _resolve_binary(self) -> Optional[str]:
        if self._explicit_binary is not None:
            return self._explicit_binary if self._explicit_binary else None
        return find_cloudflared_binary()

    def start(self, target_url: str, *, wait_sec: float = 12.0) -> Dict[str, Any]:
        norm = normalize_upload_base_url(target_url)
        if not is_loopback_upload_url(norm):
            raise ValueError("Public share tunnel only exposes local loopback Upload servers.")

        binary = self._resolve_binary()
        if not binary:
            with self._lock:
                self._state = "unavailable"
                self._tunnel_url = ""
                self._error = "cloudflared binary not found (install cloudflared to ~/.local/bin/cloudflared)"
            return self.status()

        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._target_url == norm:
                if self._tunnel_url:
                    return self.status()
            else:
                self._stop_locked()

            if self._cmd_builder is not None:
                argv = self._cmd_builder(binary, norm)
            else:
                argv = [binary, "tunnel", "--no-autoupdate", "--url", norm]

            self._url_ready_ev.clear()
            self._state = "starting"
            self._tunnel_url = ""
            self._target_url = norm
            self._error = ""
            self._started_ts = time.monotonic()

            try:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                self._state = "error"
                self._error = f"Failed to launch cloudflared: {exc}"
                return self.status()

            self._proc = proc
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                args=(proc,),
                name="bc-cloudflared-tunnel",
                daemon=True,
            )
            self._reader_thread.start()

        if wait_sec > 0:
            self._url_ready_ev.wait(timeout=wait_sec)
        return self.status()

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        last_line = ""
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line:
                    last_line = line[:240]
                m = _TRYCLOUDFLARE_RE.search(line)
                if m:
                    with self._lock:
                        if self._proc is proc:
                            self._tunnel_url = m.group(0).rstrip("/")
                            self._state = "active"
                            self._error = ""
                    self._url_ready_ev.set()
        except Exception as exc:
            last_line = str(exc)[:240]
        finally:
            rc = proc.poll()
            with self._lock:
                if self._proc is proc:
                    if not self._tunnel_url and self._state == "starting":
                        self._state = "error"
                        self._error = last_line or f"cloudflared exited with code {rc}"
                    elif self._state == "active":
                        self._state = "stopped"
                        self._tunnel_url = ""
                    self._proc = None
            self._url_ready_ev.set()

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
        self._state = "stopped"
        self._tunnel_url = ""
        self._error = ""
        self._started_ts = 0.0
        self._url_ready_ev.set()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_locked()
            return self.status()

    def status(self, stream_id: str = "") -> Dict[str, Any]:
        binary = self._resolve_binary()
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            if not alive and self._state in ("active", "starting"):
                self._state = "stopped" if not self._error else "error"
                self._tunnel_url = ""
            t_url = self._tunnel_url if alive else ""
            active = bool(alive and t_url)
            pub_watch = ""
            if active:
                pub_watch = f"{t_url}/live/{stream_id}" if stream_id else f"{t_url}/"
            uptime = int(time.monotonic() - self._started_ts) if active and self._started_ts else 0
            return {
                "available": bool(binary),
                "state": self._state,
                "active": active,
                "tunnel_url": t_url,
                "public_watch_url": pub_watch,
                "target_url": self._target_url,
                "uptime_sec": uptime,
                "error": self._error,
            }
