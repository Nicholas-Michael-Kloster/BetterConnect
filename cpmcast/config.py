"""Secure configuration, 0600 YouTube Stream Key Vault, and PipeWire device discovery."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


CONFIG_DIR = Path(os.environ.get("CPMCAST_CONFIG_DIR", str(Path.home() / ".config" / "cpm-cast")))
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
DEFAULT_IPC_SOCK = str(RUNTIME_DIR / f"cpm-cast-{os.getuid()}.sock")


@dataclass
class BroadcastConfig:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    bitrate_kbps: int = 6000
    audio_bitrate_bps: int = 128000
    default_transport: str = "rtmps"  # "rtmps" | "hls" | "dual"
    overlay_text: str = "Nuclide Research |||  CPM-CAST 2.2 LIVE"
    show_overlay: bool = True
    mic_device: str = ""
    desktop_monitor_device: str = ""
    camera_device: str = "/dev/video0"
    backup_ingest_enabled: bool = True
    auto_dnd: bool = True
    auto_guard_shield: bool = True


def ensure_secure_dir(path: Path = CONFIG_DIR) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def detect_pipewire_audio_devices() -> Tuple[str, str]:
    """Auto-detect default PipeWire Pulse microphone and speaker monitor node names."""
    mic = ""
    desk = ""
    try:
        raw = subprocess.check_output(["pw-dump"], text=True, timeout=4)
        nodes = json.loads(raw)
        sinks = []
        sources = []
        for obj in nodes:
            props = (obj.get("info") or {}).get("props") or {}
            mc = props.get("media.class", "")
            nname = props.get("node.name", "")
            if not nname:
                continue
            if mc == "Audio/Source":
                sources.append(nname)
            elif mc == "Audio/Sink":
                sinks.append(nname)
        for s in sources:
            if "Mic1" in s or "Digital" in s:
                mic = s
                break
        if not mic and sources:
            mic = sources[0]
        for s in sinks:
            if "Speaker" in s or "analog" in s:
                desk = f"{s}.monitor"
                break
        if not desk and sinks:
            desk = f"{sinks[0]}.monitor"
    except Exception:
        pass
    return mic, desk


def load_config(config_dir: Path = CONFIG_DIR) -> BroadcastConfig:
    ensure_secure_dir(config_dir)
    cfg_file = config_dir / "config.json"
    cfg = BroadcastConfig()
    if cfg_file.exists():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            for k, v in data.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
        except Exception:
            pass
    if not cfg.mic_device or not cfg.desktop_monitor_device:
        mic, desk = detect_pipewire_audio_devices()
        if not cfg.mic_device:
            cfg.mic_device = mic
        if not cfg.desktop_monitor_device:
            cfg.desktop_monitor_device = desk
    return cfg


def save_config(cfg: BroadcastConfig, config_dir: Path = CONFIG_DIR) -> Path:
    ensure_secure_dir(config_dir)
    cfg_file = config_dir / "config.json"
    cfg_file.write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")
    os.chmod(cfg_file, 0o600)
    return cfg_file


def _key_file(kind: str, config_dir: Path = CONFIG_DIR) -> Path:
    if kind == "hls":
        return config_dir / "youtube_hls.key"
    if kind == "rtmps":
        return config_dir / "youtube_rtmps.key"
    return config_dir / "youtube.key"


def save_stream_key(key: str, kind: str = "default", config_dir: Path = CONFIG_DIR) -> Path:
    """Persist YouTube stream key with strict 0600 permissions outside any git repository."""
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("Stream key cannot be empty")
    ensure_secure_dir(config_dir)
    kf = _key_file(kind, config_dir)
    fd = os.open(str(kf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (cleaned + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(kf, 0o600)
    return kf


def load_stream_key(kind: str = "default", config_dir: Path = CONFIG_DIR) -> Optional[str]:
    """Load stream key from 0600 local vault (never from process argv)."""
    candidates = [_key_file(kind, config_dir)]
    if kind in ("hls", "rtmps"):
        candidates.append(_key_file("default", config_dir))
    for kf in candidates:
        if kf.exists():
            val = kf.read_text(encoding="utf-8").strip()
            if val:
                return val
    return None


def key_vault_status(config_dir: Path = CONFIG_DIR) -> Dict[str, Any]:
    """Return safe redacted key-vault audit metadata (never exposes key text)."""
    out: Dict[str, Any] = {"config_dir": str(config_dir), "keys": {}}
    for kind in ("default", "rtmps", "hls"):
        kf = _key_file(kind, config_dir)
        if kf.exists():
            st = kf.stat()
            mode_oct = oct(stat.S_IMODE(st.st_mode))
            val = kf.read_text(encoding="utf-8").strip()
            out["keys"][kind] = {
                "present": bool(val),
                "mode": mode_oct,
                "mode_ok": stat.S_IMODE(st.st_mode) == 0o600,
                "length": len(val),
                "masked": f"{'*' * max(0, len(val) - 4)}{val[-4:]}" if len(val) >= 4 else "****",
            }
        else:
            out["keys"][kind] = {"present": False, "mode": None, "mode_ok": True, "length": 0, "masked": ""}
    out["any_key_ready"] = any(v["present"] for v in out["keys"].values())
    return out


def load_portal_restore_token(config_dir: Path = CONFIG_DIR) -> str:
    p = config_dir / "portal_restore.json"
    if not p.exists():
        return ""
    try:
        return str(json.loads(p.read_text(encoding="utf-8")).get("restore_token", ""))
    except Exception:
        return ""


def save_portal_restore_token(token: str, config_dir: Path = CONFIG_DIR) -> None:
    if not token:
        return
    ensure_secure_dir(config_dir)
    p = config_dir / "portal_restore.json"
    p.write_text(json.dumps({"restore_token": token}, indent=2) + "\n", encoding="utf-8")
    os.chmod(p, 0o600)
