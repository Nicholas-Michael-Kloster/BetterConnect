"""Secure configuration, 0600 YouTube Stream Key Vault, and PipeWire device discovery."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


CONFIG_DIR = Path(os.environ.get("CPMCAST_CONFIG_DIR", str(Path.home() / ".config" / "cpm-cast")))
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
DEFAULT_IPC_SOCK = str(RUNTIME_DIR / f"cpm-cast-{os.getuid()}.sock")
VALID_ENCODER_PREFERENCES = ("auto", "x264", "vaapi")


@dataclass
class BroadcastConfig:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    bitrate_kbps: int = 6000
    audio_bitrate_bps: int = 128000
    default_transport: str = "upload"  # "upload" | "rtmps" | "hls" | "dual"
    encoder_preference: str = "auto"  # "auto" | "x264" | "vaapi"
    overlay_text: str = "BetterConnect  |  Nuclide Research |||"
    show_overlay: bool = True
    mic_device: str = ""
    desktop_monitor_device: str = ""
    camera_device: str = "/dev/video0"
    mic_dsp_enabled: bool = True
    mic_hpf_hz: int = 80
    scene_crossfade_ms: int = 200
    backup_ingest_enabled: bool = True
    auto_dnd: bool = True
    auto_guard_shield: bool = True
    upload_base_url: str = "http://127.0.0.1:8800"
    upload_stream_title: str = "Live from BetterConnect"
    upload_handle: str = ""
    upload_display_name: str = ""
    upload_auto_archive: bool = True
    sensitive_patterns: List[str] = field(default_factory=list)


def ensure_secure_dir(path: Path = CONFIG_DIR) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlinked security file: {path}")


def _read_text_nofollow(path: Path) -> str:
    _assert_not_symlink(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {path}")
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _write_text_nofollow_0600(path: Path, content: str, config_dir: Path) -> Path:
    ensure_secure_dir(config_dir)
    _assert_not_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {path}")
        os.fchmod(fd, 0o600)
        data = content.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)
    return path


def _pick_audio_devices(sources: List[str], monitors: List[str]) -> Tuple[str, str]:
    mic = ""
    desk = ""
    for s in sources:
        if "Mic1" in s or "Digital" in s:
            mic = s
            break
    if not mic and sources:
        mic = sources[0]
    for m in monitors:
        if "Speaker" in m or "analog" in m:
            desk = m
            break
    if not desk and monitors:
        desk = monitors[0]
    return mic, desk


def detect_pipewire_audio_devices() -> Tuple[str, str]:
    """Auto-detect default PipeWire Pulse microphone and speaker monitor node names."""
    sources: List[str] = []
    monitors: List[str] = []
    try:
        raw = subprocess.check_output(["pw-dump"], text=True, timeout=4)
        nodes = json.loads(raw)
        if isinstance(nodes, list):
            for obj in nodes:
                props = (obj.get("info") or {}).get("props") or {}
                mc = props.get("media.class", "")
                nname = props.get("node.name", "")
                if not nname:
                    continue
                if mc == "Audio/Source":
                    if nname.endswith(".monitor") or props.get("device.class") == "monitor":
                        continue
                    sources.append(nname)
                elif mc == "Audio/Sink":
                    monitors.append(f"{nname}.monitor")
    except Exception:
        pass

    if not sources or not monitors:
        try:
            pactl_out = subprocess.check_output(["pactl", "list", "short", "sources"], text=True, timeout=4)
            p_sources: List[str] = []
            p_monitors: List[str] = []
            for line in pactl_out.splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                sname = parts[1].strip()
                if not sname:
                    continue
                if sname.endswith(".monitor"):
                    p_monitors.append(sname)
                else:
                    p_sources.append(sname)
            if not sources:
                sources = p_sources
            if not monitors:
                monitors = p_monitors
        except Exception:
            pass

    return _pick_audio_devices(sources, monitors)


def list_media_devices() -> Dict[str, List[Dict[str, str]]]:
    """Enumerate live PipeWire/PulseAudio microphones, desktop monitors, and V4L2 cameras."""
    mics: List[Dict[str, str]] = []
    desks: List[Dict[str, str]] = []
    cams: List[Dict[str, str]] = []
    seen_mics: set[str] = set()
    seen_desks: set[str] = set()

    try:
        raw = subprocess.check_output(["pw-dump"], text=True, timeout=3)
        nodes = json.loads(raw)
        if isinstance(nodes, list):
            for obj in nodes:
                props = (obj.get("info") or {}).get("props") or {}
                mc = str(props.get("media.class", ""))
                nname = str(props.get("node.name", "")).strip()
                desc = str(props.get("node.description") or props.get("node.nick") or nname).strip()
                if not nname:
                    continue
                if mc == "Audio/Source" and not nname.endswith(".monitor") and props.get("device.class") != "monitor":
                    if nname not in seen_mics:
                        seen_mics.add(nname)
                        mics.append({"id": nname, "label": desc[:56]})
                elif mc == "Audio/Sink":
                    mon = f"{nname}.monitor"
                    if mon not in seen_desks:
                        seen_desks.add(mon)
                        desks.append({"id": mon, "label": f"{desc[:46]} (Monitor)"})
    except Exception:
        pass

    if not mics or not desks:
        try:
            pactl_out = subprocess.check_output(["pactl", "list", "short", "sources"], text=True, timeout=3)
            for line in pactl_out.splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                sname = parts[1].strip()
                if not sname:
                    continue
                if sname.endswith(".monitor"):
                    if sname not in seen_desks:
                        seen_desks.add(sname)
                        desks.append({"id": sname, "label": sname[:56]})
                elif sname not in seen_mics:
                    seen_mics.add(sname)
                    mics.append({"id": sname, "label": sname[:56]})
        except Exception:
            pass

    for dev in sorted(Path("/dev").glob("video*")):
        dev_str = str(dev)
        vname = dev.name
        label = dev_str
        sys_name = Path("/sys/class/video4linux") / vname / "name"
        try:
            if sys_name.is_file():
                lbl = sys_name.read_text(encoding="utf-8", errors="ignore").strip()
                if lbl:
                    label = f"{lbl[:40]} ({vname})"
        except Exception:
            pass
        cams.append({"id": dev_str, "label": label})

    return {
        "mic_devices": mics[:24],
        "desktop_devices": desks[:24],
        "camera_devices": cams[:16],
    }


def load_config(config_dir: Path = CONFIG_DIR) -> BroadcastConfig:
    ensure_secure_dir(config_dir)
    cfg_file = config_dir / "config.json"
    _assert_not_symlink(cfg_file)
    cfg = BroadcastConfig()
    if cfg_file.exists():
        raw_text = _read_text_nofollow(cfg_file)
        try:
            data = json.loads(raw_text)
            if isinstance(data, dict):
                for k, v in data.items():
                    if k == "sensitive_patterns" and isinstance(v, list):
                        cfg.sensitive_patterns = [str(item) for item in v if isinstance(item, str) and item]
                    elif k == "encoder_preference" and isinstance(v, str):
                        pref = v.strip().lower()
                        cfg.encoder_preference = pref if pref in VALID_ENCODER_PREFERENCES else "auto"
                    elif hasattr(cfg, k):
                        setattr(cfg, k, v)
        except json.JSONDecodeError:
            pass
    if not cfg.mic_device or not cfg.desktop_monitor_device:
        mic, desk = detect_pipewire_audio_devices()
        if not cfg.mic_device:
            cfg.mic_device = mic
        if not cfg.desktop_monitor_device:
            cfg.desktop_monitor_device = desk
    return cfg


def save_config(cfg: BroadcastConfig, config_dir: Path = CONFIG_DIR) -> Path:
    cfg_file = config_dir / "config.json"
    return _write_text_nofollow_0600(cfg_file, json.dumps(asdict(cfg), indent=2) + "\n", config_dir)


def _key_file(kind: str, config_dir: Path = CONFIG_DIR) -> Path:
    if kind == "upload":
        return config_dir / "upload.key"
    if kind == "hls":
        return config_dir / "youtube_hls.key"
    if kind == "rtmps":
        return config_dir / "youtube_rtmps.key"
    return config_dir / "youtube.key"


def validate_stream_key(key: str) -> str:
    if not isinstance(key, str) or not key:
        raise ValueError("Stream key cannot be empty")
    if "\r" in key or "\n" in key or "\x00" in key or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise ValueError("Stream key cannot contain CRLF, NUL, control characters, or whitespace")
    return key


def save_stream_key(key: str, kind: str = "default", config_dir: Path = CONFIG_DIR) -> Path:
    """Persist YouTube stream key with strict 0600 permissions outside any git repository."""
    cleaned = validate_stream_key(key)
    kf = _key_file(kind, config_dir)
    return _write_text_nofollow_0600(kf, cleaned + "\n", config_dir)


def load_stream_key(kind: str = "default", config_dir: Path = CONFIG_DIR) -> Optional[str]:
    """Load stream key from 0600 local vault (never from process argv)."""
    candidates = [_key_file(kind, config_dir)]
    if kind in ("hls", "rtmps"):
        candidates.append(_key_file("default", config_dir))
    for kf in candidates:
        _assert_not_symlink(kf)
        if kf.exists():
            val = _read_text_nofollow(kf).strip()
            if val:
                return val
    return None


def key_vault_status(config_dir: Path = CONFIG_DIR) -> Dict[str, Any]:
    """Return safe redacted key-vault audit metadata (never exposes key text)."""
    out: Dict[str, Any] = {"config_dir": str(config_dir), "keys": {}}
    for kind in ("default", "rtmps", "hls", "upload"):
        kf = _key_file(kind, config_dir)
        if kf.is_symlink():
            out["keys"][kind] = {
                "present": False,
                "mode": None,
                "mode_ok": False,
                "symlink_rejected": True,
                "length": 0,
                "masked": "",
            }
            continue
        if kf.exists():
            try:
                st = kf.lstat()
                mode_oct = oct(stat.S_IMODE(st.st_mode))
                val = _read_text_nofollow(kf).strip()
                out["keys"][kind] = {
                    "present": bool(val),
                    "mode": mode_oct,
                    "mode_ok": stat.S_IMODE(st.st_mode) == 0o600,
                    "length": len(val),
                    "masked": f"{'*' * (len(val) - 4)}{val[-4:]}" if len(val) >= 8 else "****",
                }
            except (OSError, ValueError):
                out["keys"][kind] = {
                    "present": False,
                    "mode": None,
                    "mode_ok": False,
                    "length": 0,
                    "masked": "",
                }
        else:
            out["keys"][kind] = {"present": False, "mode": None, "mode_ok": True, "length": 0, "masked": ""}
    out["upload_key_ready"] = bool(out["keys"]["upload"]["present"])
    out["any_key_ready"] = any(v["present"] for v in out["keys"].values())
    return out


def load_portal_restore_token(config_dir: Path = CONFIG_DIR) -> str:
    p = config_dir / "portal_restore.json"
    _assert_not_symlink(p)
    if not p.exists():
        return ""
    raw_text = _read_text_nofollow(p)
    try:
        data = json.loads(raw_text)
        return str(data.get("restore_token", "")) if isinstance(data, dict) else ""
    except json.JSONDecodeError:
        return ""


def save_portal_restore_token(token: str, config_dir: Path = CONFIG_DIR) -> None:
    p = config_dir / "portal_restore.json"
    _assert_not_symlink(p)
    if not token:
        return
    _write_text_nofollow_0600(p, json.dumps({"restore_token": token}, indent=2) + "\n", config_dir)


def load_privacy_rules(config_dir: Path = CONFIG_DIR) -> List[str]:
    p = config_dir / "privacy_rules.json"
    _assert_not_symlink(p)
    if not p.exists():
        return []
    raw_text = _read_text_nofollow(p)
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    items = data.get("patterns", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    cleaned: List[str] = []
    seen = set()
    for item in items:
        if isinstance(item, str) and item.strip():
            norm = item.lower()
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
    return cleaned


def save_privacy_rules(patterns: Iterable[str], config_dir: Path = CONFIG_DIR) -> Path:
    p = config_dir / "privacy_rules.json"
    cleaned: List[str] = []
    seen = set()
    for item in patterns:
        if isinstance(item, str) and item.strip():
            norm = item.lower()
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
    return _write_text_nofollow_0600(p, json.dumps({"patterns": cleaned}, indent=2) + "\n", config_dir)
