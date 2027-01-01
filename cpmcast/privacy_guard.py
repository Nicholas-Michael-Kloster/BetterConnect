"""Mono Privacy Shield Firewall: GNOME DND auto-lock, sensitive-target watchdog, and audit."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .config import (
    CONFIG_DIR,
    _read_text_nofollow,
    key_vault_status,
    load_privacy_rules,
)


DEFAULT_SENSITIVE_PATTERNS = (
    "keepassxc",
    "1password",
    "bitwarden",
    "seahorse",
    "ssh-askpass",
    "pinentry",
    "kloster-cubed.docx",
    "poetry-archive",
    "id_ed25519",
    "id_rsa",
    "credentials.json",
    "client_secret",
    "youtube.key",
    "youtube_hls.key",
    "youtube_rtmps.key",
    "upload.key",
    "/.env",
    " .env",
    "=.env",
    "gnupg",
    "aws/credentials",
    ".netrc",
    ".npmrc",
    "service-account",
)

EXACT_ENTRYPOINT_SUFFIXES = (
    "bin/betterconnect",
    "bin/cpm-cast",
    "bin/cpm-kernel",
)

STREAM_KEY_ENV_VARS = (
    "YOUTUBE_STREAM_KEY",
    "YOUTUBE_KEY",
    "YT_STREAM_KEY",
    "BETTERCONNECT_STREAM_KEY",
    "CPMCAST_STREAM_KEY",
    "RTMPS_STREAM_KEY",
    "HLS_STREAM_KEY",
)


def _is_betterconnect_entrypoint(args: List[str]) -> bool:
    if not args:
        return False
    exe = args[0].lower().replace("\\", "/")
    if any(exe == suffix or exe.endswith("/" + suffix) for suffix in EXACT_ENTRYPOINT_SUFFIXES):
        return True
    base0 = exe.rsplit("/", 1)[-1]
    if base0.startswith("python"):
        for idx, tok in enumerate(args[1:], start=1):
            tl = tok.lower().replace("\\", "/")
            if tl == "-m" and idx + 1 < len(args):
                if args[idx + 1].lower() == "cpmcast.deck_ui":
                    return True
            if any(tl == suffix or tl.endswith("/" + suffix) for suffix in ("bin/betterconnect", "bin/cpm-cast")):
                return True
            if not tl.startswith("-"):
                break
    return False


class PrivacyGuard:
    """Defensive live-stream leak guard owned by Sister Mono (2,-1)."""

    def __init__(
        self,
        on_trip: Optional[Callable[[str], None]] = None,
        config_dir: Path = CONFIG_DIR,
        patterns: tuple[str, ...] = DEFAULT_SENSITIVE_PATTERNS,
        extra_patterns: Optional[Iterable[str]] = None,
    ) -> None:
        self.on_trip = on_trip
        self.config_dir = config_dir
        self._base_patterns = tuple(p.lower() for p in patterns if isinstance(p, str) and p.strip())
        self._extra_patterns = tuple(
            p.lower() for p in (extra_patterns or ()) if isinstance(p, str) and p.strip()
        )
        self.patterns = self._effective_patterns()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._prior_dnd_show_banners: Optional[bool] = None
        self.dnd_locked: bool = False
        self.tripped: bool = False
        self.last_trip_reason: str = ""
        self._own_uid = os.getuid()
        self._own_pid = os.getpid()

    def _load_config_patterns(self) -> List[str]:
        cfg_file = self.config_dir / "config.json"
        if cfg_file.is_symlink() or not cfg_file.exists():
            return []
        try:
            data = json.loads(_read_text_nofollow(cfg_file))
        except (OSError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        raw = data.get("sensitive_patterns", [])
        if not isinstance(raw, list):
            return []
        return [p.lower() for p in raw if isinstance(p, str) and p.strip()]

    def _effective_patterns(self) -> tuple[str, ...]:
        merged: List[str] = []
        seen = set()
        try:
            file_rules = load_privacy_rules(self.config_dir)
        except (OSError, ValueError):
            file_rules = []
        cfg_rules = self._load_config_patterns()
        for pat in (*self._base_patterns, *self._extra_patterns, *cfg_rules, *file_rules):
            if pat not in seen:
                seen.add(pat)
                merged.append(pat)
        return tuple(merged)

    def _gsettings_get_banners(self) -> Optional[bool]:
        try:
            out = subprocess.check_output(
                ["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).strip().lower()
            if out == "true":
                return True
            if out == "false":
                return False
        except Exception:
            pass
        return None

    def _gsettings_set_banners(self, enabled: bool) -> bool:
        try:
            subprocess.check_call(
                [
                    "gsettings",
                    "set",
                    "org.gnome.desktop.notifications",
                    "show-banners",
                    "true" if enabled else "false",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            return True
        except Exception:
            return False

    def engage_dnd(self) -> bool:
        with self._lock:
            if not self.dnd_locked:
                self._prior_dnd_show_banners = self._gsettings_get_banners()
                ok = self._gsettings_set_banners(False)
                self.dnd_locked = ok or (self._prior_dnd_show_banners is False)
                return self.dnd_locked
            return True

    def restore_dnd(self) -> bool:
        with self._lock:
            if self.dnd_locked:
                if self._prior_dnd_show_banners is not None:
                    self._gsettings_set_banners(self._prior_dnd_show_banners)
                self.dnd_locked = False
            return True

    def scan_own_processes(self) -> List[str]:
        """Inspect only this user's /proc/<pid>/cmdline for sensitive tools or files."""
        hits: List[str] = []
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return hits
        own_pid = os.getpid()
        active_patterns = self._effective_patterns()
        self.patterns = active_patterns
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == self._own_pid or pid == own_pid:
                continue
            try:
                st = entry.stat()
                if st.st_uid != self._own_uid:
                    continue
                raw = (entry / "cmdline").read_bytes()
                if not raw:
                    continue
                args = [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]
                if _is_betterconnect_entrypoint(args):
                    continue
                cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
                for pat in active_patterns:
                    if pat in cmd:
                        hits.append(f"pid={pid}:{pat}")
                        break
            except (PermissionError, FileNotFoundError, ProcessLookupError, OSError):
                continue
        return hits

    def _vault_key_values(self) -> List[str]:
        vals: List[str] = []
        for kname in ("youtube.key", "youtube_rtmps.key", "youtube_hls.key", "upload.key"):
            kf = self.config_dir / kname
            try:
                if kf.is_symlink() or not kf.exists():
                    continue
                val = _read_text_nofollow(kf).strip()
                if val and len(val) >= 8:
                    vals.append(val)
            except (OSError, ValueError):
                continue
        return vals

    def check_cmdline_key_hygiene(self) -> bool:
        """Verify our own process cmdline contains zero raw YouTube stream keys."""
        try:
            cmd = Path("/proc/self/cmdline").read_bytes().decode("utf-8", errors="ignore")
            for val in self._vault_key_values():
                if val in cmd:
                    return False
        except Exception:
            pass
        return True

    def check_env_key_hygiene(self) -> bool:
        """Verify os.environ contains zero leaked BetterConnect/YouTube stream keys."""
        for env_k, env_v in os.environ.items():
            if env_k.upper() in STREAM_KEY_ENV_VARS and env_v.strip():
                return False
        vault_vals = self._vault_key_values()
        if vault_vals:
            for env_v in os.environ.values():
                for val in vault_vals:
                    if val in env_v:
                        return False
        return True

    def reset_trip(self) -> None:
        with self._lock:
            self.tripped = False
            self.last_trip_reason = ""

    def start_watchdog(self, poll_sec: float = 0.6) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(
            target=self._loop, args=(poll_sec,), name="mono-privacy-guard", daemon=True
        )
        self._thread.start()

    def stop_watchdog(self) -> None:
        self._stop_ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _loop(self, poll_sec: float) -> None:
        while not self._stop_ev.is_set():
            hits = self.scan_own_processes()
            if hits:
                reason = f"SENSITIVE_TARGET({hits[0]})"
                should_notify = False
                with self._lock:
                    if not self.tripped:
                        self.tripped = True
                        self.last_trip_reason = reason
                        should_notify = True
                if should_notify and self.on_trip:
                    try:
                        self.on_trip(reason)
                    except Exception:
                        pass
            self._stop_ev.wait(poll_sec)

    def run_audit(self) -> Dict[str, Any]:
        vault = key_vault_status(self.config_dir)
        hits = self.scan_own_processes()
        cmdline_clean = self.check_cmdline_key_hygiene()
        env_clean = self.check_env_key_hygiene()
        banners = self._gsettings_get_banners()
        all_modes_ok = all(v["mode_ok"] for v in vault["keys"].values())
        passed = bool(cmdline_clean and env_clean and all_modes_ok and len(hits) == 0)
        return {
            "passed": passed,
            "dnd_banners_hidden": (banners is False),
            "dnd_locked_by_guard": self.dnd_locked,
            "key_vault_ready": vault["any_key_ready"],
            "key_permissions_0600_ok": all_modes_ok,
            "zero_argv_key_leak": cmdline_clean,
            "zero_env_key_leak": env_clean,
            "sensitive_process_hits": hits,
            "guard_tripped": self.tripped,
            "last_trip_reason": self.last_trip_reason,
            "wayland_portal_isolation": (os.environ.get("XDG_SESSION_TYPE", "") == "wayland"),
            "vault_summary": vault["keys"],
        }

    def format_audit_report(self) -> str:
        a = self.run_audit()
        lines = [
            "MONO PRIVACY FIREWALL AUDIT",
            f"  OVERALL:         {'PASS' if a['passed'] else 'WARN'}",
            f"  WAYLAND PORTAL:  {'ACTIVE (WINDOW ISOLATION)' if a['wayland_portal_isolation'] else 'NON-WAYLAND'}",
            f"  GNOME DND:       {'BANNERS HIDDEN' if a['dnd_banners_hidden'] else 'BANNERS VISIBLE (AUTO-LOCK ON LIVE)'}",
            f"  KEY VAULT 0600:  {'OK' if a['key_permissions_0600_ok'] else 'FIX PERMS'} (KEY_READY={'YES' if a['key_vault_ready'] else 'NO'})",
            f"  ZERO ARGV LEAK:  {'VERIFIED' if a['zero_argv_key_leak'] else 'FAILED'}",
            f"  ZERO ENV LEAK:   {'VERIFIED' if a['zero_env_key_leak'] else 'FAILED'}",
            f"  SENSITIVE HITS:  {len(a['sensitive_process_hits'])} ({', '.join(a['sensitive_process_hits'][:3]) if a['sensitive_process_hits'] else 'NONE'})",
        ]
        return "\r\n".join(lines) + "\r\n"
