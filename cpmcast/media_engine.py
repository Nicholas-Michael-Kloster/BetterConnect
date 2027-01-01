"""BetterConnect v2.2 Media Engine: locked 1080p30 I420, MJPEG preview bus, gain sliders, 4-corner PiP, local .ts REC, and AF_UNIX BIOS IPC."""

from __future__ import annotations

import collections
import ctypes
import datetime
import inspect
import json
import math
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import cairo
import gi

gi.require_version("Gst", "1.0")
gi.require_version("GLib", "2.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib, Gst  # noqa: E402

from .config import (
    CONFIG_DIR,
    DEFAULT_IPC_SOCK,
    BroadcastConfig,
    load_config,
    load_stream_key,
    save_config,
    save_stream_key,
)
from .preflight import run_youtube_preflight
from .privacy_guard import PrivacyGuard
from .upload_transport import (
    UploadLiveIngest,
    auto_provision_local_upload_account,
    is_loopback_upload_url,
    normalize_upload_base_url,
    register_upload_account,
    verify_upload_account,
)
from .wayland_portal import WaylandScreenCastPortal
from .youtube_transport import YouTubeHlsIngest, YouTubeRtmpsDualIngest


Gst.init(None)

VALID_SCENES = ("standby", "screen_pip", "fullscreen", "shield")
VALID_ENCODER_PREFS = ("auto", "x264", "vaapi")

try:
    _pycapsule_get_ptr = ctypes.pythonapi.PyCapsule_GetPointer
    _pycapsule_get_ptr.argtypes = [ctypes.py_object, ctypes.c_char_p]
    _pycapsule_get_ptr.restype = ctypes.c_void_p
    _libgobject = ctypes.CDLL("libgobject-2.0.so.0")
    _g_object_set = _libgobject.g_object_set
    _libgstreamer = ctypes.CDLL("libgstreamer-1.0.so.0")
    _gst_element_set_state_fn = _libgstreamer.gst_element_set_state
    _gst_element_set_state_fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gst_element_set_state_fn.restype = ctypes.c_int
except Exception:
    _pycapsule_get_ptr = None
    _g_object_set = None
    _gst_element_set_state_fn = None


def _gst_set_property(obj: Any, prop: str, value: Any) -> None:
    """Set a GObject property with the Python GIL released via ctypes when supported.

    Prevents PyGObject GIL <-> GST_OBJECT_LOCK inversion deadlocks when GStreamer
    streaming threads drop Python-created GdkPixbuf toggle-refs while holding element locks.
    """
    if _g_object_set is not None and _pycapsule_get_ptr is not None and hasattr(obj, "__gpointer__"):
        try:
            ptr = _pycapsule_get_ptr(obj.__gpointer__, None)
            if isinstance(value, bool):
                _g_object_set(ctypes.c_void_p(ptr), prop.encode("utf-8"), ctypes.c_int(1 if value else 0), ctypes.c_void_p(None))
                return
            if isinstance(value, int):
                _g_object_set(ctypes.c_void_p(ptr), prop.encode("utf-8"), ctypes.c_int(value), ctypes.c_void_p(None))
                return
            if isinstance(value, float):
                _g_object_set(ctypes.c_void_p(ptr), prop.encode("utf-8"), ctypes.c_double(value), ctypes.c_void_p(None))
                return
            if hasattr(value, "__gpointer__"):
                vptr = _pycapsule_get_ptr(value.__gpointer__, None)
                _g_object_set(ctypes.c_void_p(ptr), prop.encode("utf-8"), ctypes.c_void_p(vptr), ctypes.c_void_p(None))
                return
        except Exception:
            pass
    obj.set_property(prop, value)


def _gst_set_state(elem: Gst.Element, state: Gst.State) -> Gst.StateChangeReturn:
    """Call gst_element_set_state with the Python GIL released."""
    if _gst_element_set_state_fn is not None and _pycapsule_get_ptr is not None and hasattr(elem, "__gpointer__"):
        try:
            ptr = _pycapsule_get_ptr(elem.__gpointer__, None)
            rc = _gst_element_set_state_fn(ctypes.c_void_p(ptr), int(state))
            return Gst.StateChangeReturn(rc)
        except Exception:
            pass
    return elem.set_state(state)


def _fit_font_size(
    ctx: cairo.Context,
    text: str,
    initial_size: float,
    max_width: float,
    min_size: float = 8.0,
) -> cairo.TextExtents:
    """Shrink Cairo font size smoothly until text fits inside max_width."""
    fs = float(initial_size)
    ctx.set_font_size(fs)
    ext = ctx.text_extents(text)
    if max_width > 0 and ext.width > max_width:
        fs = max(min_size, fs * (max_width / ext.width))
        ctx.set_font_size(fs)
        ext = ctx.text_extents(text)
        while ext.width > max_width and fs > min_size:
            fs = max(min_size, fs - 0.5)
            ctx.set_font_size(fs)
            ext = ctx.text_extents(text)
    return ext


def _probe_vaapi_encoder(elem_name: str, bitrate_kbps: int = 4000) -> bool:
    """Verify VA-API H.264 encoder element exists and transitions cleanly to PLAYING with NV12."""
    if Gst.ElementFactory.find(elem_name) is None:
        return False
    pipe = None
    try:
        pipe = Gst.Pipeline.new(f"probe-{elem_name}")
        src = Gst.ElementFactory.make("videotestsrc", "p_src")
        src.set_property("num-buffers", 1)
        in_caps = Gst.ElementFactory.make("capsfilter", "p_icaps")
        in_caps.set_property(
            "caps",
            Gst.Caps.from_string("video/x-raw,format=I420,width=320,height=240,framerate=30/1"),
        )
        conv = Gst.ElementFactory.make("videoconvert", "p_conv")
        nv12_caps = Gst.ElementFactory.make("capsfilter", "p_nv12")
        nv12_caps.set_property("caps", Gst.Caps.from_string("video/x-raw,format=NV12"))
        enc = Gst.ElementFactory.make(elem_name, "p_enc")
        sink = Gst.ElementFactory.make("fakesink", "p_sink")
        sink.set_property("sync", False)
        elems = (src, in_caps, conv, nv12_caps, enc, sink)
        if any(e is None for e in elems):
            return False
        if enc.find_property("bitrate") is not None:
            enc.set_property("bitrate", int(bitrate_kbps))
        for e in elems:
            pipe.add(e)
        if not (
            src.link(in_caps)
            and in_caps.link(conv)
            and conv.link(nv12_caps)
            and nv12_caps.link(enc)
            and enc.link(sink)
        ):
            return False
        ret = pipe.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            return False
        sret, _state, _pending = pipe.get_state(2 * Gst.SECOND)
        if sret == Gst.StateChangeReturn.FAILURE:
            return False
        bus = pipe.get_bus()
        if bus is not None and bus.pop_filtered(Gst.MessageType.ERROR) is not None:
            return False
        return True
    except Exception:
        return False
    finally:
        if pipe is not None:
            try:
                pipe.set_state(Gst.State.NULL)
            except Exception:
                pass


def detect_video_encoder(preference: str = "auto") -> Dict[str, Any]:
    """Probe VA-API H.264 encoders (vah264enc / vaapih264enc) with safe x264enc fallback."""
    pref = str(preference or "auto").strip().lower()
    if pref not in VALID_ENCODER_PREFS:
        pref = "auto"

    probed: Dict[str, bool] = {}
    if pref in ("auto", "vaapi"):
        for cand in ("vah264enc", "vaapih264enc"):
            ok = _probe_vaapi_encoder(cand)
            probed[cand] = ok
            if ok:
                return {
                    "encoder_backend": cand,
                    "encoder_hw": True,
                    "preference": pref,
                    "probed": probed,
                }
    return {
        "encoder_backend": "x264enc",
        "encoder_hw": False,
        "preference": pref,
        "probed": probed,
    }


def _cairo_surface_to_pixbuf(surf: cairo.ImageSurface) -> GdkPixbuf.Pixbuf:
    surf.flush()
    w = surf.get_width()
    h = surf.get_height()
    raw = bytes(surf.get_data())
    rgba = bytearray(len(raw))
    rgba[0::4] = raw[2::4]
    rgba[1::4] = raw[1::4]
    rgba[2::4] = raw[0::4]
    rgba[3::4] = raw[3::4]
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(bytes(rgba)),
        GdkPixbuf.Colorspace.RGB,
        True,
        8,
        w,
        h,
        w * 4,
    )


def _add_optical_border_rgba(raw: bytes, w: int, h: int) -> bytes:
    """Stamp a crisp 2px Rule-of-3 Blue/White/Pink top accent & dark hairline frame on webcam RGBA."""
    buf = bytearray(raw)
    stride = w * 4
    third = w // 3
    # Top 2 rows: Blue | White | Pink optical hairline
    for y in (0, 1):
        row_off = y * stride
        for x in range(w):
            o = row_off + x * 4
            if x < third:
                buf[o : o + 4] = b"\x3b\x82\xf6\xff"
            elif x < 2 * third:
                buf[o : o + 4] = b"\xe5\xe7\xeb\xff"
            else:
                buf[o : o + 4] = b"\xec\x48\x99\xff"
    # Bottom 2 rows & left/right 2px crisp obsidian-silver hairline
    for y in (h - 2, h - 1):
        row_off = y * stride
        for x in range(w):
            o = row_off + x * 4
            buf[o : o + 4] = b"\x37\x41\x51\xff"
    for y in range(2, h - 2):
        row_off = y * stride
        for x in (0, 1, w - 2, w - 1):
            o = row_off + x * 4
            buf[o : o + 4] = b"\x37\x41\x51\xff"
    return bytes(buf)


PIP_SIZES = {
    "sm": 0.16,
    "md": 0.21,
    "lg": 0.27,
}


class BroadcastMediaEngine:
    """
    Master BetterConnect broadcast pipeline:
      - Native I420 1920x1080@30fps compositor anchored to continuous video+audio master clock
      - Zero-overhead 960x540 MJPEG loopback preview bus for WebKit2GTK Obsidian Optical Studio UI
      - Live PipeWire Mic & Desktop/Zoe gain sliders (0%..150%) + Mute + Silent / All presets
      - Decoupled /dev/video0 Webcam PiP with 4-corner placement (tl/tr/bl/br), S/M/L sizing,
        optical border, and physical hardware LED shutdown under CAM OFF / SHIELD ON
      - Zero-extra-CPU local MPEG-TS broadcast archive recording (~/Videos/BetterConnect/)
      - Dual YouTube active-active transports (RTMPS Primary+Backup & Pure-RAM HLS PUT copy=0+1)
      - AF_UNIX BIOS IPC server bridging directly to ISO C99 bin/cpm-kernel ports 0x40..0x4A
    """

    def __init__(
        self,
        cfg: Optional[BroadcastConfig] = None,
        config_dir: Path = CONFIG_DIR,
        ipc_socket_path: str = DEFAULT_IPC_SOCK,
        headless: bool = False,
        enable_camera: bool = True,
        enable_audio_capture: bool = True,
        enable_mjpeg_preview: bool = True,
        recordings_dir: Optional[Path] = None,
        on_state_change: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.config_dir = config_dir
        self.cfg = cfg if cfg is not None else load_config(config_dir)
        self.ipc_socket_path = ipc_socket_path
        self.headless = headless
        self.enable_camera = enable_camera
        self.enable_audio_capture = enable_audio_capture
        self.enable_mjpeg_preview = enable_mjpeg_preview
        self.recordings_dir = recordings_dir or (Path.home() / "Videos" / "BetterConnect")
        self.on_state_change = on_state_change

        # Lock hierarchy:
        #   _pipe_op_lock: outer control-plane lock serializing pipeline graph changes
        #   _lock:         lightweight Python control state (never wraps GStreamer state/pad ops or .join())
        #   _ovl_lock:     Cairo + gdkpixbufoverlay property updates (never held by streaming callbacks)
        #   _rec_lock, _hist_lock, _transport_lock, _flv_hdr_lock, _portal_lock: strict leaf locks
        self._pipe_op_lock = threading.Lock()
        self._lock = threading.RLock()
        self._ovl_lock = threading.Lock()
        self._rec_lock = threading.Lock()
        self._hist_lock = threading.Lock()
        self._transport_lock = threading.Lock()
        self._flv_hdr_lock = threading.Lock()
        self._portal_lock = threading.Lock()
        self._cfg_lock = threading.Lock()

        self.live: bool = False
        self.shield: bool = False
        self.mic_on: bool = True
        self.desk_on: bool = True
        self.mic_gain: float = 1.0
        self.desk_gain: float = 1.0
        self.cam_on: bool = False
        self.pip_corner: str = "br"  # "tl" | "tr" | "bl" | "br"
        self.pip_size_key: str = "md"  # "sm" | "md" | "lg"
        self.scene: str = "standby"  # "standby" | "screen_pip" | "fullscreen" | "shield"
        self._hide_screen_layer: bool = False
        self._pre_shield_audio: Optional[Tuple[bool, bool]] = None
        self.transport_mode: str = "idle"  # "idle" | "rtmps" | "hls" | "dual"
        self.overlay_text: str = self.cfg.overlay_text
        self.show_overlay: bool = self.cfg.show_overlay
        self.audio_peak_pct: int = 0
        self.audio_peak_db: float = -60.0
        self.screen_attached: bool = False
        self.screen_label: str = "Obsidian Standby Canvas"
        self.dropped_frames: int = 0
        self._frame_count: int = 0
        self._fps_measured: int = 0
        self._last_fps_ts: float = time.monotonic()
        self._last_fps_frames: int = 0
        self._frame_times: Deque[float] = collections.deque(maxlen=90)
        self._live_start_ts: float = 0.0
        self.encoder_backend: str = "x264enc"
        self.encoder_hw: bool = False

        # Local broadcast archive recording (zero extra encode CPU, taps MPEG-TS stream)
        self.recording: bool = False
        self._rec_file = None
        self.recording_path: str = ""
        self.recording_bytes: int = 0
        self._rec_start_ts: float = 0.0

        # Cached FLV header + codec sequence tags for late-start RTMPS replay
        self._flv_headers: List[bytes] = []
        self._flv_seq_count: int = 0

        # Async Wayland portal picker guard
        self._portal_pick_inflight: bool = False
        self._last_portal_error: str = ""

        # 60-second telemetry history ring buffer (1 Hz samples)
        self._hist_fps: Deque[int] = collections.deque([0] * 60, maxlen=60)
        self._hist_kbps: Deque[int] = collections.deque([0] * 60, maxlen=60)
        self._hist_audio: Deque[int] = collections.deque([0] * 60, maxlen=60)
        self._last_hist_ts: float = 0.0

        # Latest MJPEG preview frame for zero-lag WebKit2GTK studio monitor
        self._jpeg_cond = threading.Condition()
        self._latest_jpeg: bytes = b""
        self._jpeg_seq: int = 0

        self.portal = WaylandScreenCastPortal(config_dir=config_dir)
        self.guard = PrivacyGuard(on_trip=self._on_privacy_guard_trip, config_dir=config_dir)
        self.hls_transport: Optional[YouTubeHlsIngest] = None
        self.rtmps_transport: Optional[YouTubeRtmpsDualIngest] = None
        self.upload_transport: Optional[UploadLiveIngest] = None
        self.last_upload_stream_id: str = ""
        self.last_upload_watch_url: str = ""
        self.last_upload_archive_url: str = ""

        self.pipeline: Optional[Gst.Pipeline] = None
        self.preview_sink: Optional[Gst.Element] = None
        self._compositor: Optional[Gst.Element] = None
        self._standby_ovl: Optional[Gst.Element] = None
        self._cam_ovl: Optional[Gst.Element] = None
        self._hud_ovl: Optional[Gst.Element] = None
        self._shield_ovl: Optional[Gst.Element] = None
        self._blank_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._standby_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._hud_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._shield_pixbuf: Optional[GdkPixbuf.Pixbuf] = None
        self._v_enc: Optional[Gst.Element] = None
        self._x264_enc: Optional[Gst.Element] = None
        self._cam_pipe: Optional[Gst.Pipeline] = None
        self._screen_bin: Optional[Gst.Element] = None
        self._screen_pad: Optional[Gst.Pad] = None
        self._mic_vol: Optional[Gst.Element] = None
        self._desk_vol: Optional[Gst.Element] = None

        self._ipc_sock: Optional[socket.socket] = None
        self._ipc_stop = threading.Event()
        self._ipc_thread: Optional[threading.Thread] = None

        self._build_pipeline()

    def _compute_cam_geometry(self) -> Tuple[int, int, int, int]:
        w, h = self.cfg.width, self.cfg.height
        frac = PIP_SIZES.get(self.pip_size_key, 0.21)
        cam_w = min(540, max(160, int(w * frac)))
        cam_h = int(round(cam_w * 9.0 / 16.0))
        cam_w -= cam_w % 2
        cam_h -= cam_h % 2
        pad_x = 28
        pad_top = 28
        pad_bot = 62 if self.show_overlay else 28
        if self.pip_corner == "tl":
            ox, oy = pad_x, pad_top
        elif self.pip_corner == "tr":
            ox, oy = w - cam_w - pad_x, pad_top
        elif self.pip_corner == "bl":
            ox, oy = pad_x, h - cam_h - pad_bot
        else:  # "br"
            ox, oy = w - cam_w - pad_x, h - cam_h - pad_bot
        return cam_w, cam_h, max(0, ox), max(0, oy)

    def _build_pipeline(self) -> None:
        w, h, fps = self.cfg.width, self.cfg.height, self.cfg.fps
        pipe = Gst.Pipeline.new("betterconnect-master")

        # 1. Continuous video clock anchor (Obsidian Black #05070B I420)
        bg_src = Gst.ElementFactory.make("videotestsrc", "bg_canvas")
        bg_src.set_property("is-live", True)
        bg_src.set_property("pattern", "solid-color")
        bg_src.set_property("foreground-color", 0xFF05070B)
        bg_caps = Gst.ElementFactory.make("capsfilter", "bg_caps")
        bg_caps.set_property(
            "caps",
            Gst.Caps.from_string(f"video/x-raw,format=I420,width={w},height={h},framerate={fps}/1"),
        )

        comp = Gst.ElementFactory.make("compositor", "comp")
        comp.set_property("background", 1)
        comp.set_property("ignore-inactive-pads", True)
        comp.set_property("latency", 40_000_000)
        self._compositor = comp

        comp_caps = Gst.ElementFactory.make("capsfilter", "comp_caps")
        comp_caps.set_property(
            "caps",
            Gst.Caps.from_string(f"video/x-raw,format=I420,width={w},height={h},framerate={fps}/1"),
        )

        # Standby Studio Card (centered lightweight overlay when no Wayland window attached yet)
        st_w = min(980, max(440, int(w * 0.52)))
        st_h = min(308, max(150, int(h * 0.29)))
        standby_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "standby_ovl")
        standby_ovl.set_property("offset-x", (w - st_w) // 2)
        standby_ovl.set_property("offset-y", (h - st_h) // 2)
        standby_ovl.set_property("alpha", 1.0)
        self._standby_ovl = standby_ovl
        self._standby_size = (st_w, st_h)

        # Decoupled Webcam PiP Overlay
        cam_w, cam_h, cam_x, cam_y = self._compute_cam_geometry()
        self._cam_size = (cam_w, cam_h)
        cam_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "cam_ovl")
        cam_ovl.set_property("offset-x", cam_x)
        cam_ovl.set_property("offset-y", cam_y)
        cam_ovl.set_property("alpha", 0.0)
        self._cam_ovl = cam_ovl

        # Lower-third Broadcast HUD Overlay (54px broadcast-crisp obsidian glass strip)
        hud_h = 54 if h >= 720 else 36
        self._hud_height = hud_h
        hud_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "hud_ovl")
        hud_ovl.set_property("offset-x", 0)
        hud_ovl.set_property("offset-y", max(0, h - hud_h))
        hud_ovl.set_property("alpha", 1.0 if self.show_overlay else 0.0)
        self._hud_ovl = hud_ovl

        # 1-Frame Privacy Shield Card (centered on zeroed Obsidian full canvas)
        card_w = min(980, max(440, int(w * 0.52)))
        card_h = min(308, max(150, int(h * 0.29)))
        shield_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "shield_ovl")
        shield_ovl.set_property("offset-x", (w - card_w) // 2)
        shield_ovl.set_property("offset-y", (h - card_h) // 2)
        shield_ovl.set_property("alpha", 1.0 if self.shield else 0.0)
        self._shield_ovl = shield_ovl
        self._shield_card_size = (card_w, card_h)

        # Cached 1x1 fully transparent pixbuf so hiding gdkpixbufoverlay is 1-frame exact with zero ghosting
        blank_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 2, 2)
        self._blank_pixbuf = _cairo_surface_to_pixbuf(blank_surf)

        shield_ovl.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_video_frame_probe)

        pre_tee = Gst.ElementFactory.make("tee", "preview_tee")

        # Preview Branch: MJPEG appsink for WebKit2GTK Obsidian Studio UI (or fakesink in headless tests)
        prev_q = Gst.ElementFactory.make("queue", "prev_q")
        prev_q.set_property("leaky", 2)
        prev_q.set_property("max-size-buffers", 1)
        prev_elements: List[Gst.Element] = [prev_q]
        if self.enable_mjpeg_preview and not self.headless:
            prev_scale = Gst.ElementFactory.make("videoscale", "prev_scale")
            prev_scale.set_property("n-threads", 2)
            prev_caps = Gst.ElementFactory.make("capsfilter", "prev_caps")
            pw = min(960, w)
            ph = min(540, h)
            prev_caps.set_property("caps", Gst.Caps.from_string(f"video/x-raw,format=I420,width={pw},height={ph}"))
            prev_jpeg = Gst.ElementFactory.make("jpegenc", "prev_jpeg")
            prev_jpeg.set_property("quality", 80)
            prev_sink = Gst.ElementFactory.make("appsink", "prev_sink")
            prev_sink.set_property("emit-signals", True)
            prev_sink.set_property("sync", False)
            prev_sink.set_property("async", False)
            prev_sink.set_property("drop", True)
            prev_sink.set_property("max-buffers", 1)
            prev_sink.connect("new-sample", self._on_jpeg_sample)
            prev_elements.extend([prev_scale, prev_caps, prev_jpeg, prev_sink])
        else:
            prev_sink = Gst.ElementFactory.make("fakesink", "prev_sink")
            prev_sink.set_property("sync", False)
            prev_sink.set_property("async", False)
            prev_elements.append(prev_sink)
        self.preview_sink = prev_sink

        # Encode-Once Video Master Branch (probed VA-API NV12 or x264 CBR)
        enc_q = Gst.ElementFactory.make("queue", "enc_v_q")
        enc_q.set_property("max-size-buffers", 4)
        enc_q.set_property("leaky", 2)

        enc_info = detect_video_encoder(getattr(self.cfg, "encoder_preference", "auto"))
        self.encoder_backend = str(enc_info["encoder_backend"])
        self.encoder_hw = bool(enc_info["encoder_hw"])

        v_conv: Optional[Gst.Element] = None
        nv12_caps: Optional[Gst.Element] = None
        if self.encoder_backend in ("vah264enc", "vaapih264enc"):
            v_conv = Gst.ElementFactory.make("videoconvert", "v_enc_conv")
            nv12_caps = Gst.ElementFactory.make("capsfilter", "v_nv12_caps")
            nv12_caps.set_property("caps", Gst.Caps.from_string("video/x-raw,format=NV12"))
            v_enc = Gst.ElementFactory.make(self.encoder_backend, "v_enc")
            if v_enc.find_property("bitrate") is not None:
                v_enc.set_property("bitrate", int(self.cfg.bitrate_kbps))
            if v_enc.find_property("key-int-max") is not None:
                v_enc.set_property("key-int-max", int(fps * 2))
            elif v_enc.find_property("keyframe-period") is not None:
                v_enc.set_property("keyframe-period", int(fps * 2))
            enc_chain = [v_conv, nv12_caps, v_enc]
        else:
            v_enc = Gst.ElementFactory.make("x264enc", "v_enc")
            v_enc.set_property("bitrate", int(self.cfg.bitrate_kbps))
            v_enc.set_property("pass", 0)
            v_enc.set_property("speed-preset", "superfast")
            v_enc.set_property("tune", "zerolatency")
            v_enc.set_property("threads", 4)
            v_enc.set_property("key-int-max", int(fps * 2))
            v_enc.set_property("vbv-buf-capacity", 2000)
            v_enc.set_property("aud", True)
            v_enc.set_property("option-string", "scenecut=0:repeat-headers=1")
            enc_chain = [v_enc]
        self._v_enc = v_enc
        self._x264_enc = v_enc

        h264_caps = Gst.ElementFactory.make("capsfilter", "h264_caps")
        h264_caps.set_property("caps", Gst.Caps.from_string("video/x-h264,profile=main"))
        h264_parse = Gst.ElementFactory.make("h264parse", "v_parse")
        h264_parse.set_property("config-interval", -1)
        v_tee = Gst.ElementFactory.make("tee", "v_enc_tee")

        # 2. Continuous Audio Mixer (Silent floor + Mic + Desktop/Zoe monitor)
        amix = Gst.ElementFactory.make("audiomixer", "amix")
        amix.set_property("ignore-inactive-pads", True)
        amix.set_property("latency", 40_000_000)

        sil_src = Gst.ElementFactory.make("audiotestsrc", "sil_floor")
        sil_src.set_property("is-live", True)
        sil_src.set_property("wave", 4)
        sil_caps = Gst.ElementFactory.make("capsfilter", "sil_caps")
        sil_caps.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=2"))

        a_caps = Gst.ElementFactory.make("capsfilter", "a_mix_caps")
        a_caps.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=2"))
        a_level = Gst.ElementFactory.make("level", "a_level")
        a_level.set_property("interval", 100_000_000)
        a_level.set_property("post-messages", True)
        a_conv = Gst.ElementFactory.make("audioconvert", "a_conv")
        a_enc = Gst.ElementFactory.make("avenc_aac", "a_enc")
        if a_enc is None:
            a_enc = Gst.ElementFactory.make("voaacenc", "a_enc")
        a_enc.set_property("bitrate", int(self.cfg.audio_bitrate_bps))
        a_parse = Gst.ElementFactory.make("aacparse", "a_parse")
        a_tee = Gst.ElementFactory.make("tee", "a_enc_tee")

        # 3. Muxer Branch A: MPEG-TS -> YouTube HLS PUT + Zero-CPU Local Archive Recorder
        ts_vq = Gst.ElementFactory.make("queue", "ts_vq")
        ts_vparse = Gst.ElementFactory.make("h264parse", "ts_vparse")
        ts_vparse.set_property("config-interval", -1)
        ts_vcaps = Gst.ElementFactory.make("capsfilter", "ts_vcaps")
        ts_vcaps.set_property("caps", Gst.Caps.from_string("video/x-h264,stream-format=byte-stream,alignment=au"))
        ts_aq = Gst.ElementFactory.make("queue", "ts_aq")
        ts_aparse = Gst.ElementFactory.make("aacparse", "ts_aparse")
        ts_mux = Gst.ElementFactory.make("mpegtsmux", "ts_mux")
        ts_mux.set_property("alignment", 7)
        ts_sink = Gst.ElementFactory.make("appsink", "ts_sink")
        ts_sink.set_property("emit-signals", True)
        ts_sink.set_property("sync", False)
        ts_sink.set_property("async", False)
        ts_sink.set_property("drop", True)
        ts_sink.set_property("max-buffers", 32)
        ts_sink.connect("new-sample", self._on_ts_sample)

        # 4. Muxer Branch B: FLV -> YouTube RTMPS Dual appsink
        flv_vq = Gst.ElementFactory.make("queue", "flv_vq")
        flv_vparse = Gst.ElementFactory.make("h264parse", "flv_vparse")
        flv_vcaps = Gst.ElementFactory.make("capsfilter", "flv_vcaps")
        flv_vcaps.set_property("caps", Gst.Caps.from_string("video/x-h264,stream-format=avc,alignment=au"))
        flv_aq = Gst.ElementFactory.make("queue", "flv_aq")
        flv_aparse = Gst.ElementFactory.make("aacparse", "flv_aparse")
        flv_mux = Gst.ElementFactory.make("flvmux", "flv_mux")
        flv_mux.set_property("streamable", True)
        flv_sink = Gst.ElementFactory.make("appsink", "flv_sink")
        flv_sink.set_property("emit-signals", True)
        flv_sink.set_property("sync", False)
        flv_sink.set_property("async", False)
        flv_sink.set_property("drop", True)
        flv_sink.set_property("max-buffers", 32)
        flv_sink.connect("new-sample", self._on_flv_sample)

        core_elements = [
            bg_src, bg_caps, comp, comp_caps, standby_ovl, cam_ovl, hud_ovl, shield_ovl, pre_tee,
            *prev_elements,
            enc_q, *enc_chain, h264_caps, h264_parse, v_tee,
            amix, sil_src, sil_caps, a_caps, a_level, a_conv, a_enc, a_parse, a_tee,
            ts_vq, ts_vparse, ts_vcaps, ts_aq, ts_aparse, ts_mux, ts_sink,
            flv_vq, flv_vparse, flv_vcaps, flv_aq, flv_aparse, flv_mux, flv_sink,
        ]
        for el in core_elements:
            assert el is not None, "Required GStreamer element failed to construct"
            pipe.add(el)

        # Link video chain
        assert bg_src.link(bg_caps)
        bg_pad = comp.request_pad_simple("sink_%u")
        bg_pad.set_property("zorder", 0)
        assert bg_caps.get_static_pad("src").link(bg_pad) == Gst.PadLinkReturn.OK

        assert comp.link(comp_caps)
        assert comp_caps.link(standby_ovl)
        assert standby_ovl.link(cam_ovl)
        assert cam_ovl.link(hud_ovl)
        assert hud_ovl.link(shield_ovl)
        assert shield_ovl.link(pre_tee)

        assert pre_tee.link(prev_elements[0])
        for a, b in zip(prev_elements, prev_elements[1:]):
            assert a.link(b)

        assert pre_tee.link(enc_q)
        prev_el = enc_q
        for el in enc_chain:
            assert prev_el.link(el)
            prev_el = el
        assert prev_el.link(h264_caps)
        assert h264_caps.link(h264_parse)
        assert h264_parse.link(v_tee)

        # Link audio chain
        assert sil_src.link(sil_caps)
        assert sil_caps.link(amix)
        assert amix.link(a_caps)
        assert a_caps.link(a_level)
        assert a_level.link(a_conv)
        assert a_conv.link(a_enc)
        assert a_enc.link(a_parse)
        assert a_parse.link(a_tee)

        # Link MPEG-TS branch
        assert v_tee.link(ts_vq)
        assert ts_vq.link(ts_vparse)
        assert ts_vparse.link(ts_vcaps)
        assert ts_vcaps.link(ts_mux)
        assert a_tee.link(ts_aq)
        assert ts_aq.link(ts_aparse)
        assert ts_aparse.link(ts_mux)
        assert ts_mux.link(ts_sink)

        # Link FLV branch
        assert v_tee.link(flv_vq)
        assert flv_vq.link(flv_vparse)
        assert flv_vparse.link(flv_vcaps)
        assert flv_vcaps.link(flv_mux)
        assert a_tee.link(flv_aq)
        assert flv_aq.link(flv_aparse)
        assert flv_aparse.link(flv_mux)
        assert flv_mux.link(flv_sink)

        # Optional live PipeWire Mic + Desktop Monitor inputs
        if self.enable_audio_capture:
            if self.cfg.mic_device:
                self._mic_vol = self._attach_pulse_audio(pipe, amix, "mic", self.cfg.mic_device, mute=not self.mic_on)
            if self.cfg.desktop_monitor_device:
                self._desk_vol = self._attach_pulse_audio(pipe, amix, "desk", self.cfg.desktop_monitor_device, mute=not self.desk_on)

        self._render_standby_pixbuf()
        self._render_hud_pixbuf()
        self._render_shield_pixbuf()

        bus = pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message::element", self._on_bus_element)
        bus.connect("message::error", self._on_bus_error)

        self.pipeline = pipe

    def _render_standby_pixbuf(self) -> None:
        if self._standby_ovl is None:
            return
        with self._lock:
            screen_attached = self.screen_attached
            shield = self.shield
            hide_screen = self._hide_screen_layer
        screen_visible = screen_attached and (not shield) and (not hide_screen)

        cw, ch = self._standby_size
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, cw, ch)
        ctx = cairo.Context(surf)

        # Rounded obsidian smoked-glass broadcast reference plate
        rad = min(20.0, ch * 0.14)
        ctx.new_sub_path()
        ctx.arc(cw - rad - 1, rad + 1, rad, -math.pi / 2, 0)
        ctx.arc(cw - rad - 1, ch - rad - 1, rad, 0, math.pi / 2)
        ctx.arc(rad + 1, ch - rad - 1, rad, math.pi / 2, math.pi)
        ctx.arc(rad + 1, rad + 1, rad, math.pi, 3 * math.pi / 2)
        ctx.close_path()

        bg_pat = cairo.LinearGradient(0, 0, cw, ch)
        bg_pat.add_color_stop_rgba(0.0, 0.047, 0.067, 0.118, 0.96)
        bg_pat.add_color_stop_rgba(0.5, 0.035, 0.047, 0.075, 0.98)
        bg_pat.add_color_stop_rgba(1.0, 0.075, 0.043, 0.082, 0.96)
        ctx.set_source(bg_pat)
        ctx.fill_preserve()

        ctx.set_line_width(1.25)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.14)
        ctx.stroke()

        # Subtle viewfinder corner reticle ticks (Blue left, Pink right)
        tk = max(10, int(ch * 0.075))
        pad = 14
        ctx.set_line_width(1.6)
        ctx.set_source_rgba(0.376, 0.647, 0.980, 0.62)
        ctx.move_to(pad, pad + tk); ctx.line_to(pad, pad); ctx.line_to(pad + tk, pad); ctx.stroke()
        ctx.move_to(pad, ch - pad - tk); ctx.line_to(pad, ch - pad); ctx.line_to(pad + tk, ch - pad); ctx.stroke()
        ctx.set_source_rgba(0.957, 0.447, 0.714, 0.62)
        ctx.move_to(cw - pad - tk, pad); ctx.line_to(cw - pad, pad); ctx.line_to(cw - pad, pad + tk); ctx.stroke()
        ctx.move_to(cw - pad - tk, ch - pad); ctx.line_to(cw - pad, ch - pad); ctx.line_to(cw - pad, ch - pad - tk); ctx.stroke()

        # Centered Rule-of-3 optical triad prism bar (Blue | Silver | Pink)
        seg_w = 42
        gap = 8
        rx = (cw - (seg_w * 3 + gap * 2)) / 2.0
        ry = ch * 0.21
        ctx.set_source_rgb(0.231, 0.510, 0.965)  # #3B82F6
        ctx.rectangle(rx, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.922, 0.933, 0.953)  # #EBF0F3
        ctx.rectangle(rx + seg_w + gap, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.925, 0.282, 0.600)  # #EC4899
        ctx.rectangle(rx + 2 * (seg_w + gap), ry, seg_w, 3)
        ctx.fill()

        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        title = "BetterConnect Studio"
        ext = _fit_font_size(ctx, title, max(24, int(cw * 0.048)), max_width=max(80, cw - 68))
        ctx.move_to((cw - ext.width) / 2.0, ch * 0.49)
        ctx.show_text(title)

        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_source_rgb(0.79, 0.82, 0.87)
        sub = "Pick a Wayland window below, or press Go Live to stream directly"
        ext2 = _fit_font_size(ctx, sub, max(13, int(cw * 0.022)), max_width=max(80, cw - 68))
        ctx.move_to((cw - ext2.width) / 2.0, ch * 0.66)
        ctx.show_text(sub)

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_source_rgba(0.60, 0.65, 0.72, 0.92)
        spec = f"{self.cfg.width}x{self.cfg.height}  |  {self.cfg.fps} FPS  |  48 kHz AAC-LC  |  CPM-CAST 2.2"
        ext3 = _fit_font_size(ctx, spec, max(11, int(cw * 0.017)), max_width=max(80, cw - 68))
        ctx.move_to((cw - ext3.width) / 2.0, ch * 0.83)
        ctx.show_text(spec)

        pb = _cairo_surface_to_pixbuf(surf)
        self._standby_pixbuf = pb
        visible = not (screen_visible or shield)
        with self._ovl_lock:
            _gst_set_property(self._standby_ovl, "alpha", 1.0 if visible else 0.0)
            _gst_set_property(self._standby_ovl, "pixbuf", pb if visible else (self._blank_pixbuf or pb))

    def _render_hud_pixbuf(self) -> None:
        if self._hud_ovl is None:
            return
        with self._transport_lock:
            live = self.live
            transport_mode = self.transport_mode
        with self._rec_lock:
            recording = self.recording
        with self._lock:
            overlay_text = self.overlay_text
            mic_on = self.mic_on
            desk_on = self.desk_on
            cam_on = self.cam_on
            show_overlay = self.show_overlay
            shield = self.shield

        w = self.cfg.width
        bar_h = getattr(self, "_hud_height", 54 if self.cfg.height >= 720 else 36)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, bar_h)
        ctx = cairo.Context(surf)

        ctx.set_source_rgba(0.039, 0.051, 0.078, 0.94)  # #0A0D14
        ctx.rectangle(0, 0, w, bar_h)
        ctx.fill()

        # Rule-of-3 top optical gradient bar
        pat = cairo.LinearGradient(0, 0, w, 0)
        pat.add_color_stop_rgb(0.00, 0.114, 0.306, 0.847)  # #1D4ED8
        pat.add_color_stop_rgb(0.28, 0.376, 0.647, 0.980)  # #60A5FA
        pat.add_color_stop_rgb(0.50, 0.898, 0.906, 0.922)  # #E5E7EB
        pat.add_color_stop_rgb(0.72, 0.957, 0.447, 0.714)  # #F472B6
        pat.add_color_stop_rgb(1.00, 0.925, 0.282, 0.600)  # #EC4899
        ctx.set_source(pat)
        ctx.rectangle(0, 0, w, 2.5)
        ctx.fill()

        cy = bar_h * 0.54
        base_y = bar_h * 0.66
        font_sz = 19 if w >= 1280 else 13
        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(font_sz)
        if live:
            ctx.set_source_rgba(0.925, 0.282, 0.600, 0.28)
            ctx.arc(28, cy, 10.0, 0, 2 * math.pi)
            ctx.fill()
            ctx.set_source_rgb(0.925, 0.282, 0.600)
            ctx.arc(28, cy, 6.0, 0, 2 * math.pi)
            ctx.fill()
            ctx.set_source_rgb(1.0, 1.0, 1.0)
            status_lbl = f"ON AIR  {transport_mode.upper()}"
            ctx.move_to(46, base_y)
            ctx.show_text(status_lbl)
        else:
            ctx.set_source_rgb(0.376, 0.647, 0.980)
            ctx.arc(28, cy, 6.0, 0, 2 * math.pi)
            ctx.fill()
            ctx.set_source_rgb(0.84, 0.87, 0.92)
            status_lbl = "STANDBY"
            ctx.move_to(46, base_y)
            ctx.show_text(status_lbl)

        st_ext = ctx.text_extents(status_lbl)
        title_x = max(int(46 + st_ext.x_advance + 24), min(240, int(w * 0.20)))
        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(font_sz)
        ctx.set_source_rgb(0.97, 0.98, 1.0)
        ctx.move_to(title_x, base_y)
        ctx.show_text(overlay_text[:80])

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(max(12, font_sz - 2))
        rec_tag = "   REC" if recording else ""
        badges = f"MIC:{'ON' if mic_on else '--'}   DESK:{'ON' if desk_on else '--'}   CAM:{'ON' if cam_on else '--'}{rec_tag}"
        bext = ctx.text_extents(badges)
        ctx.set_source_rgb(0.68, 0.72, 0.78)
        ctx.move_to(w - bext.width - 26, base_y)
        ctx.show_text(badges)

        pb = _cairo_surface_to_pixbuf(surf)
        self._hud_pixbuf = pb
        visible = bool(show_overlay and not shield)
        with self._ovl_lock:
            _gst_set_property(self._hud_ovl, "alpha", 1.0 if visible else 0.0)
            _gst_set_property(self._hud_ovl, "pixbuf", pb if visible else (self._blank_pixbuf or pb))

    def _render_shield_pixbuf(self) -> None:
        if self._shield_ovl is None:
            return
        with self._lock:
            shield = self.shield
        cw, ch = self._shield_card_size
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, cw, ch)
        ctx = cairo.Context(surf)

        rad = min(20.0, ch * 0.14)
        ctx.new_sub_path()
        ctx.arc(cw - rad - 1, rad + 1, rad, -math.pi / 2, 0)
        ctx.arc(cw - rad - 1, ch - rad - 1, rad, 0, math.pi / 2)
        ctx.arc(rad + 1, ch - rad - 1, rad, math.pi / 2, math.pi)
        ctx.arc(rad + 1, rad + 1, rad, math.pi, 3 * math.pi / 2)
        ctx.close_path()

        bg_pat = cairo.LinearGradient(0, 0, cw, ch)
        bg_pat.add_color_stop_rgba(0.0, 0.075, 0.039, 0.078, 0.98)
        bg_pat.add_color_stop_rgba(0.5, 0.043, 0.047, 0.082, 0.98)
        bg_pat.add_color_stop_rgba(1.0, 0.105, 0.035, 0.085, 0.98)
        ctx.set_source(bg_pat)
        ctx.fill_preserve()

        ctx.set_line_width(1.6)
        ctx.set_source_rgba(0.957, 0.447, 0.714, 0.58)
        ctx.stroke()

        # Luminous Pink lock corner reticles
        tk = max(12, int(ch * 0.08))
        pad = 16
        ctx.set_line_width(1.8)
        ctx.set_source_rgba(0.957, 0.447, 0.714, 0.85)
        ctx.move_to(pad, pad + tk); ctx.line_to(pad, pad); ctx.line_to(pad + tk, pad); ctx.stroke()
        ctx.move_to(pad, ch - pad - tk); ctx.line_to(pad, ch - pad); ctx.line_to(pad + tk, ch - pad); ctx.stroke()
        ctx.move_to(cw - pad - tk, pad); ctx.line_to(cw - pad, pad); ctx.line_to(cw - pad, pad + tk); ctx.stroke()
        ctx.move_to(cw - pad - tk, ch - pad); ctx.line_to(cw - pad, ch - pad); ctx.line_to(cw - pad, ch - pad - tk); ctx.stroke()

        # Centered Rule-of-3 prism beam
        seg_w = 42
        gap = 8
        rx = (cw - (seg_w * 3 + gap * 2)) / 2.0
        ry = ch * 0.21
        ctx.set_source_rgb(0.231, 0.510, 0.965)
        ctx.rectangle(rx, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.922, 0.933, 0.953)
        ctx.rectangle(rx + seg_w + gap, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.925, 0.282, 0.600)
        ctx.rectangle(rx + 2 * (seg_w + gap), ry, seg_w, 3)
        ctx.fill()

        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        title = "PRIVACY SHIELD ENGAGED"
        ext = _fit_font_size(ctx, title, max(24, int(cw * 0.045)), max_width=max(80, cw - 68))
        ctx.move_to((cw - ext.width) / 2.0, ch * 0.49)
        ctx.show_text(title)

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_source_rgb(0.75, 0.78, 0.84)
        sub = "BetterConnect  |  Nuclide Research |||  VIDEO, CAMERA LED & AUDIO PROTECTED"
        ext2 = _fit_font_size(ctx, sub, max(12, int(cw * 0.019)), max_width=max(80, cw - 68))
        ctx.move_to((cw - ext2.width) / 2.0, ch * 0.68)
        ctx.show_text(sub)

        if self.guard.tripped and self.guard.last_trip_reason:
            ctx.set_source_rgb(0.957, 0.447, 0.714)
            reason = f"MONO FIREWALL AUTO-LATCH: {self.guard.last_trip_reason}"
            ext3 = _fit_font_size(ctx, reason, max(11, int(cw * 0.018)), max_width=max(80, cw - 68))
            ctx.move_to((cw - ext3.width) / 2.0, ch * 0.85)
            ctx.show_text(reason)

        pb = _cairo_surface_to_pixbuf(surf)
        self._shield_pixbuf = pb
        with self._ovl_lock:
            _gst_set_property(self._shield_ovl, "alpha", 1.0 if shield else 0.0)
            _gst_set_property(self._shield_ovl, "pixbuf", pb if shield else (self._blank_pixbuf or pb))

    def _sync_layer_alphas(self) -> None:
        with self._lock:
            shield = self.shield
            screen_attached = self.screen_attached
            hide_screen = self._hide_screen_layer
            cam_on = self.cam_on
            show_overlay = self.show_overlay
        screen_visible = screen_attached and (not shield) and (not hide_screen)
        want_cam = bool(cam_on and (not shield) and self.enable_camera)
        standby_visible = not (screen_visible or shield)
        hud_visible = bool(show_overlay and not shield)

        with self._ovl_lock:
            if self._screen_pad is not None:
                _gst_set_property(self._screen_pad, "alpha", 1.0 if screen_visible else 0.0)
            if self._standby_ovl is not None:
                _gst_set_property(self._standby_ovl, "alpha", 1.0 if standby_visible else 0.0)
                if standby_visible and self._standby_pixbuf is not None:
                    _gst_set_property(self._standby_ovl, "pixbuf", self._standby_pixbuf)
                elif not standby_visible and self._blank_pixbuf is not None:
                    _gst_set_property(self._standby_ovl, "pixbuf", self._blank_pixbuf)
            if self._cam_ovl is not None:
                _gst_set_property(self._cam_ovl, "alpha", 1.0 if want_cam else 0.0)
                if not want_cam and self._blank_pixbuf is not None:
                    _gst_set_property(self._cam_ovl, "pixbuf", self._blank_pixbuf)
            if self._hud_ovl is not None:
                _gst_set_property(self._hud_ovl, "alpha", 1.0 if hud_visible else 0.0)
                if hud_visible and self._hud_pixbuf is not None:
                    _gst_set_property(self._hud_ovl, "pixbuf", self._hud_pixbuf)
                elif not hud_visible and self._blank_pixbuf is not None:
                    _gst_set_property(self._hud_ovl, "pixbuf", self._blank_pixbuf)
            if self._shield_ovl is not None:
                _gst_set_property(self._shield_ovl, "alpha", 1.0 if shield else 0.0)
                if shield and self._shield_pixbuf is not None:
                    _gst_set_property(self._shield_ovl, "pixbuf", self._shield_pixbuf)
                elif not shield and self._blank_pixbuf is not None:
                    _gst_set_property(self._shield_ovl, "pixbuf", self._blank_pixbuf)

        if want_cam:
            self._start_camera_pip()
        else:
            self._stop_camera_pip()

    def _on_video_frame_probe(self, _pad, _info) -> Gst.PadProbeReturn:
        now = time.monotonic()
        fps_measured = None
        need_hist = False
        audio_peak = 0
        with self._hist_lock:
            self._frame_count += 1
            self._frame_times.append(now)
            cutoff = now - 2.0
            while len(self._frame_times) > 2 and self._frame_times[0] < cutoff:
                self._frame_times.popleft()
            dt = now - self._last_fps_ts
            if dt >= 0.5:
                span = self._frame_times[-1] - self._frame_times[0] if len(self._frame_times) >= 2 else 0.0
                if span >= 0.45 and len(self._frame_times) >= 4:
                    raw_fps = (len(self._frame_times) - 1) / span
                else:
                    raw_fps = (self._frame_count - self._last_fps_frames) / max(dt, 0.001)
                self._fps_measured = int(round(raw_fps))
                self._last_fps_frames = self._frame_count
                self._last_fps_ts = now
                fps_measured = self._fps_measured
                if now - self._last_hist_ts >= 0.95:
                    self._last_hist_ts = now
                    need_hist = True
                    audio_peak = self.audio_peak_pct

        if need_hist and fps_measured is not None:
            with self._transport_lock:
                hls = self.hls_transport
                rtmps = self.rtmps_transport
                upl = self.upload_transport
            kbps = 0
            if upl is not None:
                kbps = int(upl.telemetry().get("kbps", 0))
            elif hls is not None:
                kbps = int(hls.telemetry().get("kbps", 0))
            elif rtmps is not None:
                kbps = int(rtmps.telemetry().get("kbps", 0))
            with self._hist_lock:
                self._hist_fps.append(fps_measured)
                self._hist_kbps.append(kbps)
                self._hist_audio.append(audio_peak)
        return Gst.PadProbeReturn.OK

    def _on_jpeg_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                data = bytes(mapinfo.data)
            finally:
                buf.unmap(mapinfo)
            with self._jpeg_cond:
                self._latest_jpeg = data
                self._jpeg_seq += 1
                self._jpeg_cond.notify_all()
        return Gst.FlowReturn.OK

    def wait_next_jpeg(self, last_seq: int, timeout_sec: float = 0.5) -> Tuple[int, bytes]:
        with self._jpeg_cond:
            if self._jpeg_seq == last_seq:
                self._jpeg_cond.wait(timeout=timeout_sec)
            return self._jpeg_seq, self._latest_jpeg

    def _attach_pulse_audio(
        self,
        pipe: Gst.Pipeline,
        amix: Gst.Element,
        tag: str,
        device: str,
        mute: bool,
    ) -> Optional[Gst.Element]:
        try:
            src = Gst.ElementFactory.make("pulsesrc", f"{tag}_src")
            src.set_property("device", device)
            src.set_property("do-timestamp", True)
            q = Gst.ElementFactory.make("queue", f"{tag}_q")
            q.set_property("leaky", 2)
            conv = Gst.ElementFactory.make("audioconvert", f"{tag}_conv")
            res = Gst.ElementFactory.make("audioresample", f"{tag}_res")
            caps = Gst.ElementFactory.make("capsfilter", f"{tag}_caps")
            caps.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=S16LE,rate=48000,channels=2"))
            vol = Gst.ElementFactory.make("volume", f"{tag}_vol")
            vol.set_property("mute", bool(mute))
            vol.set_property("volume", 1.0)
            for el in (src, q, conv, res, caps, vol):
                pipe.add(el)
            assert src.link(q) and q.link(conv) and conv.link(res) and res.link(caps) and caps.link(vol)
            assert vol.link(amix)
            return vol
        except Exception:
            return None

    def _start_camera_pip(self) -> None:
        if self._cam_pipe is not None or not self.enable_camera:
            return
        if not os.path.exists(self.cfg.camera_device):
            return
        cpipe = None
        try:
            with self._lock:
                cam_w, cam_h, cam_x, cam_y = self._compute_cam_geometry()
                self._cam_size = (cam_w, cam_h)
            if self._cam_ovl is not None:
                with self._ovl_lock:
                    _gst_set_property(self._cam_ovl, "offset-x", cam_x)
                    _gst_set_property(self._cam_ovl, "offset-y", cam_y)

            cpipe = Gst.Pipeline.new("betterconnect-camera-pip")
            src = Gst.ElementFactory.make("v4l2src", "cam_src")
            src_caps = Gst.ElementFactory.make("capsfilter", "cam_src_caps")
            q = Gst.ElementFactory.make("queue", "cam_q")
            conv = Gst.ElementFactory.make("videoconvert", "cam_conv")
            scale = Gst.ElementFactory.make("videoscale", "cam_scale")
            out_caps = Gst.ElementFactory.make("capsfilter", "cam_out_caps")
            sink = Gst.ElementFactory.make("appsink", "cam_sink")

            elems = (src, src_caps, q, conv, scale, out_caps, sink)
            if any(el is None for el in elems):
                self._cam_pipe = None
                return

            src.set_property("device", str(self.cfg.camera_device))
            src_caps.set_property("caps", Gst.Caps.from_string("video/x-raw,width=640,height=360"))
            q.set_property("leaky", 2)
            q.set_property("max-size-buffers", 1)
            conv.set_property("n-threads", 2)
            scale.set_property("n-threads", 2)
            out_caps.set_property(
                "caps",
                Gst.Caps.from_string(f"video/x-raw,format=RGBA,width={cam_w},height={cam_h}"),
            )
            sink.set_property("emit-signals", True)
            sink.set_property("sync", False)
            sink.set_property("drop", True)
            sink.set_property("max-buffers", 1)

            for el in elems:
                cpipe.add(el)
            if not (
                src.link(src_caps)
                and src_caps.link(q)
                and q.link(conv)
                and conv.link(scale)
                and scale.link(out_caps)
                and out_caps.link(sink)
            ):
                cpipe.set_state(Gst.State.NULL)
                self._cam_pipe = None
                return

            sink.connect("new-sample", self._on_cam_sample)
            ret = _gst_set_state(cpipe, Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                _gst_set_state(cpipe, Gst.State.NULL)
                self._cam_pipe = None
                return
            self._cam_pipe = cpipe
        except Exception:
            if cpipe is not None:
                try:
                    _gst_set_state(cpipe, Gst.State.NULL)
                except Exception:
                    pass
            self._cam_pipe = None

    def _stop_camera_pip(self) -> None:
        cpipe = self._cam_pipe
        self._cam_pipe = None
        if cpipe is not None:
            try:
                _gst_set_state(cpipe, Gst.State.NULL)
            except Exception:
                pass

    def _on_cam_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None or self._cam_ovl is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                cam_w, cam_h = self._cam_size
                raw = bytes(mapinfo.data)
                if len(raw) != cam_w * cam_h * 4:
                    return Gst.FlowReturn.OK
                framed = _add_optical_border_rgba(raw, cam_w, cam_h)
                pb = GdkPixbuf.Pixbuf.new_from_bytes(
                    GLib.Bytes.new(framed),
                    GdkPixbuf.Colorspace.RGB,
                    True,
                    8,
                    cam_w,
                    cam_h,
                    cam_w * 4,
                )
                _gst_set_property(self._cam_ovl, "pixbuf", pb)
            finally:
                buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    def _on_ts_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        with self._transport_lock:
            transport = self.hls_transport
            upload_tr = self.upload_transport
        with self._rec_lock:
            has_rec = self._rec_file is not None
        if transport is None and upload_tr is None and not has_rec:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                payload = bytes(mapinfo.data)
                is_delta = bool(buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
            finally:
                buf.unmap(mapinfo)
            with self._rec_lock:
                rec_f = self._rec_file
                if rec_f is not None:
                    try:
                        rec_f.write(payload)
                        self.recording_bytes += len(payload)
                    except Exception:
                        pass
            if transport is not None:
                transport.push_ts_chunk(payload, is_keyframe=(not is_delta))
            if upload_tr is not None:
                upload_tr.push_ts_chunk(payload, is_keyframe=(not is_delta))
        return Gst.FlowReturn.OK

    def _on_flv_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            payload = bytes(mapinfo.data)
            is_delta = bool(buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
            is_header = bool(buf.has_flags(Gst.BufferFlags.HEADER))
        finally:
            buf.unmap(mapinfo)

        # Always cache FLV file header + onMetaData + AVC/AAC sequence tags under _flv_hdr_lock
        # even when rtmps_transport is not yet attached (fixes late-start RTMPS handshake).
        with self._flv_hdr_lock:
            seq_idx = self._flv_seq_count
            self._flv_seq_count += 1
            if is_header or (seq_idx == 0 and payload.startswith(b"FLV")):
                is_header = True
                if len(self._flv_headers) < 8:
                    self._flv_headers.append(payload)

        with self._transport_lock:
            transport = self.rtmps_transport
        if transport is not None:
            try:
                transport.push_flv_chunk(payload, is_delta=is_delta, is_header=is_header)
            except TypeError as exc:
                if "is_header" in str(exc):
                    transport.push_flv_chunk(payload, is_delta=is_delta)
                else:
                    raise
        return Gst.FlowReturn.OK

    def _on_bus_element(self, _bus, msg: Gst.Message) -> None:
        st = msg.get_structure()
        if st and st.get_name() == "level":
            peaks = st.get_value("peak")
            if peaks:
                db = max(float(p) for p in peaks)
                clamped_db = max(-60.0, min(0.0, db))
                pct = int(max(0, min(100, round((clamped_db + 60.0) * (100.0 / 60.0)))))
                with self._hist_lock:
                    self.audio_peak_db = clamped_db
                    self.audio_peak_pct = pct

    def _on_bus_error(self, _bus, msg: Gst.Message) -> None:
        _err, _dbg = msg.parse_error()
        with self._hist_lock:
            self.dropped_frames = min(255, self.dropped_frames + 1)

    def _on_privacy_guard_trip(self, reason: str) -> None:
        if self.cfg.auto_guard_shield:
            self.set_shield(True, reason=reason)

    def start(self) -> None:
        assert self.pipeline is not None
        _gst_set_state(self.pipeline, Gst.State.PLAYING)
        self.guard.start_watchdog()
        self._start_ipc_server()

    def stop(self) -> None:
        self._stop_ipc_server()
        self.guard.stop_watchdog()
        self.stop_live()
        self.stop_recording()
        with self._pipe_op_lock:
            self._stop_camera_pip()
            self._detach_screen_source()
        self.guard.restore_dnd()
        self.portal.close()
        if self.pipeline is not None:
            _gst_set_state(self.pipeline, Gst.State.NULL)

    def _detach_screen_source(self) -> None:
        sbin = self._screen_bin
        spad = self._screen_pad
        self._screen_bin = None
        self._screen_pad = None
        if sbin is not None and self.pipeline is not None:
            try:
                _gst_set_state(sbin, Gst.State.NULL)
                if spad is not None and self._compositor is not None:
                    src_pad = sbin.get_static_pad("src")
                    if src_pad and src_pad.is_linked():
                        src_pad.unlink(spad)
                    self._compositor.release_request_pad(spad)
                self.pipeline.remove(sbin)
            except Exception:
                pass
        with self._lock:
            self.screen_attached = False

    def attach_wayland_window(self, use_restore: bool = False) -> str:
        old_grant = self.portal.current_grant
        grant = self.portal.pick_source(
            allow_monitor=True,
            allow_window=True,
            use_restore=use_restore,
            close_previous=False,
        )
        w, h, fps = self.cfg.width, self.cfg.height, self.cfg.fps
        with self._pipe_op_lock:
            self._detach_screen_source()
            if old_grant is not None and old_grant is not grant:
                self.portal.close_grant(old_grant)

            assert self.pipeline is not None and self._compositor is not None
            sbin = Gst.Bin.new("wayland_screen_bin")
            src = Gst.ElementFactory.make("pipewiresrc", "pw_screen")
            src.set_property("fd", grant.pipewire_fd)
            src.set_property("path", str(grant.node_id))
            src.set_property("do-timestamp", True)
            src.set_property("keepalive-time", 1000)
            src.set_property("resend-last", True)

            q = Gst.ElementFactory.make("queue", "pw_q")
            q.set_property("leaky", 2)
            q.set_property("max-size-buffers", 3)
            conv = Gst.ElementFactory.make("videoconvert", "pw_conv")
            conv.set_property("n-threads", 4)
            scale = Gst.ElementFactory.make("videoscale", "pw_scale")
            scale.set_property("n-threads", 4)
            scale.set_property("add-borders", True)
            rate = Gst.ElementFactory.make("videorate", "pw_rate")
            caps = Gst.ElementFactory.make("capsfilter", "pw_caps")
            caps.set_property(
                "caps",
                Gst.Caps.from_string(f"video/x-raw,format=I420,width={w},height={h},framerate={fps}/1"),
            )

            for el in (src, q, conv, scale, rate, caps):
                assert el is not None, "Failed to construct Wayland screen element"
                sbin.add(el)
            assert src.link(q) and q.link(conv) and conv.link(scale) and scale.link(rate) and rate.link(caps)

            ghost = Gst.GhostPad.new("src", caps.get_static_pad("src"))
            sbin.add_pad(ghost)

            with self._lock:
                shield = self.shield
                cam_on = self.cam_on

            self.pipeline.add(sbin)
            pad = self._compositor.request_pad_simple("sink_%u")
            pad.set_property("zorder", 1)
            pad.set_property("alpha", 0.0 if shield else 1.0)
            assert ghost.link(pad) == Gst.PadLinkReturn.OK
            sbin.sync_state_with_parent()

            kind_str = "Monitor" if grant.source_type == 1 else "Window"
            label = f"Wayland {kind_str} ({grant.width}x{grant.height})"
            with self._lock:
                self._screen_bin = sbin
                self._screen_pad = pad
                self.screen_attached = True
                self._hide_screen_layer = False
                self.screen_label = label
                if not self.shield:
                    self.scene = "screen_pip" if cam_on else "fullscreen"
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return f"WAYLAND PORTAL ATTACHED: {label}\r\n"

    def _set_shield_locked_ops(self, enabled: bool, reason: str = "") -> str:
        with self._lock:
            prev = self.shield
            self.shield = bool(enabled)
            if self.shield and not prev:
                self._pre_shield_audio = (self.mic_on, self.desk_on)
                self.mic_on = False
                self.desk_on = False
                self.scene = "shield"
            elif not self.shield and prev:
                self.guard.reset_trip()
                if self._pre_shield_audio is not None:
                    m, d = self._pre_shield_audio
                    self._pre_shield_audio = None
                    self.mic_on = m
                    self.desk_on = d
                if self._hide_screen_layer or not self.screen_attached:
                    self.scene = "standby"
                else:
                    self.scene = "screen_pip" if self.cam_on else "fullscreen"
            mic_on = self.mic_on
            desk_on = self.desk_on
            shield_now = self.shield

        self._apply_audio_mutes_props(mic_on=mic_on, desk_on=desk_on)
        self._render_shield_pixbuf()
        self._render_hud_pixbuf()
        self._sync_layer_alphas()
        self._notify()
        if shield_now:
            suffix = f" ({reason})" if reason else ""
            return f"PRIVACY SHIELD ENGAGED: 1-FRAME SLATE + CAMERA LED OFF + AUDIO MUTED{suffix}\r\n"
        return "PRIVACY SHIELD DISENGAGED: LIVE CANVAS + AUDIO RESTORED\r\n"

    def set_shield(self, enabled: bool, reason: str = "") -> str:
        with self._pipe_op_lock:
            return self._set_shield_locked_ops(enabled, reason=reason)

    def set_scene(self, scene: str) -> str:
        norm = str(scene or "").strip().lower()
        if norm not in VALID_SCENES:
            raise ValueError(f"Unknown scene {scene!r}; expected one of {VALID_SCENES}")
        if norm == "shield":
            return self.set_shield(True)

        with self._pipe_op_lock:
            with self._lock:
                if self.shield:
                    self.shield = False
                    self.guard.reset_trip()
                    if self._pre_shield_audio is not None:
                        m, d = self._pre_shield_audio
                        self._pre_shield_audio = None
                        self.mic_on = m
                        self.desk_on = d

                if norm == "standby":
                    self.cam_on = False
                    self._hide_screen_layer = True
                    self.scene = "standby"
                elif norm == "screen_pip":
                    self._hide_screen_layer = False
                    self.cam_on = True
                    self.scene = "screen_pip"
                else:  # "fullscreen"
                    self._hide_screen_layer = False
                    self.cam_on = False
                    self.scene = "fullscreen"

                mic_on = self.mic_on
                desk_on = self.desk_on
                screen_attached = self.screen_attached

            self._apply_audio_mutes_props(mic_on=mic_on, desk_on=desk_on)
            self._render_shield_pixbuf()
            self._render_standby_pixbuf()
            self._render_hud_pixbuf()
            self._sync_layer_alphas()
            self._notify()
            portal_state = "ATTACHED" if screen_attached else "NONE"
            return f"SCENE: {norm.upper()} (PORTAL={portal_state})\r\n"

    def _apply_audio_mutes_props(self, mic_on: bool, desk_on: bool) -> None:
        if self._mic_vol is not None:
            _gst_set_property(self._mic_vol, "mute", not mic_on)
        if self._desk_vol is not None:
            _gst_set_property(self._desk_vol, "mute", not desk_on)

    def set_mic(self, on: bool) -> str:
        with self._pipe_op_lock:
            with self._lock:
                self.mic_on = bool(on)
                desk_on = self.desk_on
            self._apply_audio_mutes_props(mic_on=bool(on), desk_on=desk_on)
            self._render_hud_pixbuf()
            self._notify()
            return f"MIXER: MICROPHONE {'ON' if on else 'MUTED'}\r\n"

    def set_desk(self, on: bool) -> str:
        with self._pipe_op_lock:
            with self._lock:
                self.desk_on = bool(on)
                mic_on = self.mic_on
            self._apply_audio_mutes_props(mic_on=mic_on, desk_on=bool(on))
            self._render_hud_pixbuf()
            self._notify()
            return f"MIXER: DESKTOP/ZOE AUDIO {'ON' if on else 'OFF'}\r\n"

    def set_mic_gain(self, gain: float) -> str:
        clamped = max(0.0, min(1.5, float(gain)))
        with self._lock:
            self.mic_gain = clamped
        if self._mic_vol is not None:
            _gst_set_property(self._mic_vol, "volume", clamped)
        self._notify()
        return f"MIXER: MIC GAIN {int(round(clamped * 100))}%\r\n"

    def set_desk_gain(self, gain: float) -> str:
        clamped = max(0.0, min(1.5, float(gain)))
        with self._lock:
            self.desk_gain = clamped
        if self._desk_vol is not None:
            _gst_set_property(self._desk_vol, "volume", clamped)
        self._notify()
        return f"MIXER: DESKTOP GAIN {int(round(clamped * 100))}%\r\n"

    def set_cam(self, on: bool) -> str:
        with self._pipe_op_lock:
            with self._lock:
                self.cam_on = bool(on)
                if not self.shield and not self._hide_screen_layer:
                    self.scene = "screen_pip" if self.cam_on else ("fullscreen" if self.screen_attached else "standby")
                cam_now = self.cam_on
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            if not os.path.exists(self.cfg.camera_device) and on:
                return "MIXER: CAMERA REQUESTED (NO /dev/video0 ATTACHED)\r\n"
            return f"MIXER: HP HD CAMERA PIP {'ON' if cam_now else 'OFF (LED OFF)'}\r\n"

    def set_pip_layout(self, corner: Optional[str] = None, size_key: Optional[str] = None) -> str:
        with self._pipe_op_lock:
            with self._lock:
                need_restart = False
                if corner in ("tl", "tr", "bl", "br"):
                    self.pip_corner = corner
                if size_key in PIP_SIZES and size_key != self.pip_size_key:
                    self.pip_size_key = size_key
                    need_restart = True
                cam_w, cam_h, cam_x, cam_y = self._compute_cam_geometry()
                self._cam_size = (cam_w, cam_h)
                cur_corner = self.pip_corner
                cur_size = self.pip_size_key
            if self._cam_ovl is not None:
                with self._ovl_lock:
                    _gst_set_property(self._cam_ovl, "offset-x", cam_x)
                    _gst_set_property(self._cam_ovl, "offset-y", cam_y)
            if need_restart and self._cam_pipe is not None:
                self._stop_camera_pip()
                self._start_camera_pip()
            self._notify()
            return f"PIP LAYOUT: corner={cur_corner.upper()} size={cur_size.upper()} ({cam_w}x{cam_h})\r\n"

    def set_bitrate_kbps(self, kbps: int) -> str:
        clamped = max(1500, min(14000, int(kbps)))
        with self._lock:
            self.cfg.bitrate_kbps = clamped
        enc = self._v_enc or self._x264_enc
        if enc is not None and enc.find_property("bitrate") is not None:
            _gst_set_property(enc, "bitrate", clamped)
        with self._cfg_lock:
            save_config(self.cfg, self.config_dir)
        self._notify()
        return f"ENCODER: CBR BITRATE SET TO {clamped} kbps\r\n"

    def start_recording(self) -> str:
        with self._rec_lock:
            if self.recording:
                return f"REC ALREADY ACTIVE: {self.recording_path}\r\n"
            self.recordings_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = self.recordings_dir / f"BetterConnect_{stamp}.ts"
            self._rec_file = open(out_path, "wb")
            self.recording = True
            self.recording_path = str(out_path)
            self.recording_bytes = 0
            self._rec_start_ts = time.monotonic()
            rec_path = self.recording_path
        self._render_hud_pixbuf()
        self._notify()
        return f"REC STARTED (ZERO EXTRA CPU): {rec_path}\r\n"

    def stop_recording(self) -> str:
        with self._rec_lock:
            if not self.recording:
                return "REC ALREADY IDLE\r\n"
            self.recording = False
            f = self._rec_file
            self._rec_file = None
            rec_bytes = self.recording_bytes
            path = self.recording_path
        if f is not None:
            try:
                f.flush()
                f.close()
            except Exception:
                pass
        mb = rec_bytes / (1024.0 * 1024.0)
        self._render_hud_pixbuf()
        self._notify()
        return f"REC SAVED ({mb:.2f} MB): {path}\r\n"

    def set_silent_mode(self) -> str:
        with self._pipe_op_lock:
            with self._lock:
                self.mic_on = False
                self.desk_on = False
                self.cam_on = False
                if not self.shield and not self._hide_screen_layer:
                    self.scene = "fullscreen" if self.screen_attached else "standby"
            self._apply_audio_mutes_props(mic_on=False, desk_on=False)
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return "MIXER: SILENT STREAM MODE ACTIVE (MIC=OFF DESK=OFF CAM=OFF)\r\n"

    def set_all_inputs(self) -> str:
        with self._pipe_op_lock:
            with self._lock:
                self.mic_on = True
                self.desk_on = True
                self.cam_on = True
                if not self.shield and not self._hide_screen_layer:
                    self.scene = "screen_pip"
            self._apply_audio_mutes_props(mic_on=True, desk_on=True)
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return "MIXER: ALL INPUTS ACTIVE (MIC=ON DESK=ON CAM=ON)\r\n"

    def set_overlay_text(self, text: str) -> str:
        with self._pipe_op_lock:
            cleaned = text.strip().replace("\u2014", "-")
            if not cleaned:
                with self._lock:
                    cur = self.overlay_text
                return f"OVERLAY: {cur}\r\n"
            if cleaned.upper() == "OFF":
                with self._lock:
                    self.show_overlay = False
                self._sync_layer_alphas()
                self._notify()
                return "OVERLAY: HIDDEN\r\n"
            if cleaned.upper() == "ON":
                with self._lock:
                    self.show_overlay = True
                self._render_hud_pixbuf()
                self._sync_layer_alphas()
                self._notify()
                return "OVERLAY: VISIBLE\r\n"

            with self._lock:
                changed = cleaned != self.overlay_text
                self.overlay_text = cleaned
                self.show_overlay = True
                self.cfg.overlay_text = cleaned
            if changed:
                with self._cfg_lock:
                    save_config(self.cfg, self.config_dir)
            self._render_hud_pixbuf()
            self._sync_layer_alphas()
            self._notify()
            return f"OVERLAY: {cleaned}\r\n"

    def _create_rtmps_transport(self, rtmps_key: str, initial_headers: List[bytes]) -> YouTubeRtmpsDualIngest:
        sig = inspect.signature(YouTubeRtmpsDualIngest.__init__)
        if "initial_headers" in sig.parameters:
            return YouTubeRtmpsDualIngest(
                stream_key=rtmps_key,
                enable_backup=self.cfg.backup_ingest_enabled,
                initial_headers=initial_headers,
            )
        tr = YouTubeRtmpsDualIngest(
            stream_key=rtmps_key,
            enable_backup=self.cfg.backup_ingest_enabled,
        )
        if initial_headers:
            for ep in (getattr(tr, "primary", None), getattr(tr, "backup", None)):
                if ep is not None and hasattr(ep, "_headers_cache"):
                    with ep._lock:
                        ep._headers_cache = list(initial_headers[:6])
        return tr

    def _stop_live_internal(self) -> bool:
        with self._transport_lock:
            was_live = self.live
            old_hls = self.hls_transport
            old_rtmps = self.rtmps_transport
            old_upload = self.upload_transport
            self.hls_transport = None
            self.rtmps_transport = None
            self.upload_transport = None
            self.live = False
            self.transport_mode = "idle"
            self._live_start_ts = 0.0

        # Blocking transport .join() runs strictly outside _transport_lock and _lock
        if old_upload is not None:
            old_upload.stop()
            if old_upload.archive_watch_url:
                with self._lock:
                    self.last_upload_archive_url = old_upload.archive_watch_url
        if old_hls is not None:
            old_hls.stop()
        if old_rtmps is not None:
            old_rtmps.stop()
        if self.cfg.auto_dnd:
            self.guard.restore_dnd()
        return was_live

    def configure_upload(
        self,
        *,
        base_url: Optional[str] = None,
        title: Optional[str] = None,
        auto_archive: Optional[bool] = None,
    ) -> str:
        with self._lock:
            if base_url is not None:
                self.cfg.upload_base_url = normalize_upload_base_url(base_url)
            if title is not None:
                clean_title = title.strip().replace("\u2014", "-")[:160]
                if clean_title:
                    self.cfg.upload_stream_title = clean_title
            if auto_archive is not None:
                self.cfg.upload_auto_archive = bool(auto_archive)
            cur_url = self.cfg.upload_base_url
            cur_title = self.cfg.upload_stream_title
        with self._cfg_lock:
            save_config(self.cfg, self.config_dir)
        self._notify()
        return f"UPLOAD CONFIG SAVED: {cur_url} | {cur_title}\r\n"

    def connect_upload_account(
        self,
        *,
        api_key: str,
        base_url: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_url = normalize_upload_base_url(base_url if base_url is not None else self.cfg.upload_base_url)
        creator = verify_upload_account(target_url, api_key)
        save_stream_key(api_key, kind="upload", config_dir=self.config_dir)
        with self._lock:
            self.cfg.upload_base_url = target_url
            self.cfg.upload_handle = str(creator.get("handle", ""))
            self.cfg.upload_display_name = str(creator.get("display_name", ""))
            if title is not None and title.strip():
                self.cfg.upload_stream_title = title.strip().replace("\u2014", "-")[:160]
        with self._cfg_lock:
            save_config(self.cfg, self.config_dir)
        self._notify()
        return creator

    def register_upload_channel(
        self,
        *,
        handle: str,
        display_name: str,
        base_url: Optional[str] = None,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_url = normalize_upload_base_url(base_url if base_url is not None else self.cfg.upload_base_url)
        reg = register_upload_account(target_url, handle=handle, display_name=display_name, creator_type="human")
        save_stream_key(reg["api_key"], kind="upload", config_dir=self.config_dir)
        creator = reg["creator"]
        with self._lock:
            self.cfg.upload_base_url = target_url
            self.cfg.upload_handle = str(creator.get("handle", ""))
            self.cfg.upload_display_name = str(creator.get("display_name", ""))
            if title is not None and title.strip():
                self.cfg.upload_stream_title = title.strip().replace("\u2014", "-")[:160]
        with self._cfg_lock:
            save_config(self.cfg, self.config_dir)
        self._notify()
        return creator

    def start_live(self, mode: str = "upload") -> str:
        mode = mode.lower().strip()
        if mode not in ("upload", "rtmps", "hls", "dual"):
            mode = "upload"

        with self._pipe_op_lock:
            self._stop_live_internal()

            if mode == "upload":
                try:
                    base_url = normalize_upload_base_url(self.cfg.upload_base_url)
                except ValueError as exc:
                    return f"ERROR: INVALID UPLOAD SERVER URL ({exc})\r\n"

                try:
                    upload_key = load_stream_key("upload", self.config_dir)
                except (ValueError, OSError) as exc:
                    return f"ERROR: INVALID UPLOAD API KEY ({exc})\r\n"

                auto_msg = ""
                if not upload_key:
                    if is_loopback_upload_url(base_url):
                        try:
                            prov = auto_provision_local_upload_account(base_url)
                            upload_key = prov["api_key"]
                            creator = prov["creator"]
                            save_stream_key(upload_key, kind="upload", config_dir=self.config_dir)
                            with self._lock:
                                self.cfg.upload_handle = str(creator.get("handle", ""))
                                self.cfg.upload_display_name = str(creator.get("display_name", ""))
                            with self._cfg_lock:
                                save_config(self.cfg, self.config_dir)
                            auto_msg = f" (LINKED @{self.cfg.upload_handle})"
                        except Exception as exc:
                            return f"ERROR: UPLOAD SERVER UNAVAILABLE AT {base_url} ({exc})\r\n"
                    else:
                        return "ERROR: NO UPLOAD API KEY IN ~/.config/cpm-cast/upload.key (LINK IN CONNECT TAB OR RUN 'betterconnect key set --kind upload')\r\n"

                with self._lock:
                    stream_title = self.cfg.upload_stream_title or "Live from BetterConnect"
                    auto_archive = bool(self.cfg.upload_auto_archive)
                    w, h, fps, br = self.cfg.width, self.cfg.height, self.cfg.fps, self.cfg.bitrate_kbps

                try:
                    new_upload = UploadLiveIngest(
                        base_url=base_url,
                        api_key=upload_key,
                        title=stream_title,
                        description="Live stream directly from BetterConnect (Nuclide Research |||).",
                        width=w,
                        height=h,
                        fps=float(fps),
                        bitrate_kbps=br,
                        auto_archive=auto_archive,
                    )
                except Exception as exc:
                    return f"ERROR: UPLOAD LIVE START FAILED ({exc})\r\n"

                if self.cfg.auto_dnd:
                    self.guard.engage_dnd()

                with self._lock:
                    if new_upload.creator_handle:
                        self.cfg.upload_handle = new_upload.creator_handle
                    if new_upload.creator_display_name:
                        self.cfg.upload_display_name = new_upload.creator_display_name
                    self.last_upload_stream_id = new_upload.stream_id
                    self.last_upload_watch_url = new_upload.watch_url
                    self.last_upload_archive_url = ""
                    handle = self.cfg.upload_handle or "upload"
                with self._cfg_lock:
                    save_config(self.cfg, self.config_dir)

                with self._transport_lock:
                    self.upload_transport = new_upload
                    self.live = True
                    self.transport_mode = "upload"
                    self._live_start_ts = time.monotonic()

                self._render_hud_pixbuf()
                self._notify()
                return (
                    f"UPLOAD LIVE STARTED [@{handle}]{auto_msg} -> {new_upload.watch_url} "
                    f"(GNOME DND LOCKED, KEY REDACTED)\r\n"
                )

            rtmps_key: Optional[str] = None
            hls_key: Optional[str] = None
            if mode in ("rtmps", "dual"):
                try:
                    rtmps_key = load_stream_key("rtmps", self.config_dir)
                except (ValueError, OSError) as exc:
                    return f"ERROR: INVALID RTMPS STREAM KEY ({exc})\r\n"
                if not rtmps_key:
                    return "ERROR: NO YOUTUBE STREAM KEY IN ~/.config/cpm-cast/youtube.key (SAVE IN CONNECT TAB OR RUN 'betterconnect key set')\r\n"
            if mode in ("hls", "dual"):
                try:
                    hls_key = load_stream_key("hls", self.config_dir)
                except (ValueError, OSError) as exc:
                    return f"ERROR: INVALID HLS STREAM KEY ({exc})\r\n"
                if not hls_key:
                    return "ERROR: NO YOUTUBE HLS STREAM KEY IN ~/.config/cpm-cast/youtube.key (OR youtube_hls.key)\r\n"

            if self.cfg.auto_dnd:
                self.guard.engage_dnd()

            new_rtmps: Optional[YouTubeRtmpsDualIngest] = None
            new_hls: Optional[YouTubeHlsIngest] = None
            if mode in ("rtmps", "dual") and rtmps_key:
                with self._flv_hdr_lock:
                    cached_headers = list(self._flv_headers)
                new_rtmps = self._create_rtmps_transport(rtmps_key, cached_headers)
            if mode in ("hls", "dual") and hls_key:
                new_hls = YouTubeHlsIngest(
                    stream_key=hls_key,
                    enable_backup=self.cfg.backup_ingest_enabled,
                )

            with self._transport_lock:
                self.rtmps_transport = new_rtmps
                self.hls_transport = new_hls
                self.live = True
                self.transport_mode = mode
                self._live_start_ts = time.monotonic()

            self._render_hud_pixbuf()
            self._notify()
            return (
                f"YOUTUBE PUBLIC LIVE STARTED [{mode.upper()}] "
                f"(PRIMARY+BACKUP ACTIVE, GNOME DND LOCKED, KEY REDACTED)\r\n"
            )

    def stop_live(self) -> str:
        with self._pipe_op_lock:
            with self._transport_lock:
                prev_mode = self.transport_mode
            was_live = self._stop_live_internal()
            self._render_hud_pixbuf()
            self._notify()
            if not was_live:
                return "STREAM ALREADY IDLE\r\n"
            if prev_mode == "upload":
                return "UPLOAD LIVE STREAM STOPPED GRACEFULLY (VOD ARCHIVING) & GNOME DND RESTORED\r\n"
            return "YOUTUBE STREAM STOPPED GRACEFULLY & GNOME DND RESTORED\r\n"

    def trigger_yt_failover(self) -> str:
        with self._transport_lock:
            hls = self.hls_transport
            rtmps = self.rtmps_transport
        msgs = []
        if hls is not None:
            msgs.append(hls.trigger_failover_probe())
        if rtmps is not None:
            msgs.append(rtmps.trigger_failover_probe())
        if not msgs:
            return "YT FAILOVER: STREAM IS IDLE (START WITH LIVE RTMPS | LIVE HLS | LIVE DUAL)\r\n"
        self._notify()
        return "\r\n".join(msgs) + "\r\n"

    def youtube_status_text(self) -> str:
        t = self.snapshot()
        lines = [
            f"YOUTUBE TRANSPORT: {t['transport_mode'].upper()}  LIVE={'YES' if t['live'] else 'NO'}",
            f"  PRIMARY: {'OK' if t['primary_ok'] else '--'} ({t['primary_status']})  RTT={t['primary_rtt_ms']}ms",
            f"  BACKUP:  {'OK' if t['backup_ok'] else '--'} ({t['backup_status']})  RTT={t['backup_rtt_ms']}ms",
            f"  BITRATE: {t['kbps']} kbps (target {t['target_bitrate_kbps']}k)  FPS={t['fps']}  SEGMENTS={t['segments_sent']}  UPTIME={t['uptime_sec']}s",
            f"  SOURCE:  {t['screen_label']}",
        ]
        return "\r\n".join(lines) + "\r\n"

    def _is_vault_ready(self) -> bool:
        for kind in ("default", "rtmps", "hls", "upload"):
            try:
                if load_stream_key(kind, self.config_dir):
                    return True
            except Exception:
                continue
        return False

    def snapshot(self) -> Dict[str, Any]:
        with self._transport_lock:
            live = self.live
            transport_mode = self.transport_mode
            live_start_ts = self._live_start_ts
            hls = self.hls_transport
            rtmps = self.rtmps_transport
            upl = self.upload_transport

        with self._rec_lock:
            recording = self.recording
            rec_bytes = self.recording_bytes
            rec_path = self.recording_path
            rec_start_ts = self._rec_start_ts

        with self._hist_lock:
            fps_measured = self._fps_measured
            dropped = self.dropped_frames
            audio_peak = self.audio_peak_pct
            audio_peak_db = self.audio_peak_db
            hist_fps = list(self._hist_fps)
            hist_kbps = list(self._hist_kbps)
            hist_audio = list(self._hist_audio)

        with self._lock:
            shield = self.shield
            mic_on = self.mic_on
            desk_on = self.desk_on
            mic_gain = self.mic_gain
            desk_gain = self.desk_gain
            cam_on = self.cam_on
            pip_corner = self.pip_corner
            pip_size = self.pip_size_key
            scene = self.scene
            screen_attached = self.screen_attached
            screen_label = self.screen_label
            overlay_text = self.overlay_text
            show_overlay = self.show_overlay
            target_bitrate = self.cfg.bitrate_kbps
            encoder_backend = self.encoder_backend
            encoder_hw = self.encoder_hw
            default_transport = self.cfg.default_transport
            upload_base_url = self.cfg.upload_base_url
            upload_handle = self.cfg.upload_handle
            upload_display_name = self.cfg.upload_display_name
            upload_stream_title = self.cfg.upload_stream_title
            upload_auto_archive = bool(self.cfg.upload_auto_archive)
            upload_stream_id = self.last_upload_stream_id if live and transport_mode == "upload" else ""
            upload_watch_url = self.last_upload_watch_url
            upload_archive_url = self.last_upload_archive_url
            upload_hls_url = ""

        primary_ok = False
        backup_ok = False
        primary_status = "IDLE"
        backup_status = "IDLE"
        primary_rtt = 0.0
        backup_rtt = 0.0
        kbps = 0
        segments_sent = 0
        retries = 0
        primary_bytes = 0
        backup_bytes = 0
        active_role = "IDLE"

        now = time.monotonic()
        uptime = int(now - live_start_ts) if live and live_start_ts else 0
        rec_sec = int(now - rec_start_ts) if recording and rec_start_ts else 0

        ht: Optional[Dict[str, Any]] = None
        rt: Optional[Dict[str, Any]] = None
        ut: Optional[Dict[str, Any]] = None
        if upl is not None:
            ut = upl.telemetry()
            primary_ok = bool(ut.get("primary_ok", False))
            backup_ok = False
            primary_status = str(ut.get("primary_status", "IDLE"))
            backup_status = "UPLOAD_DIRECT"
            primary_rtt = float(ut.get("primary_rtt_ms", 0.0))
            kbps = int(ut.get("kbps", 0))
            segments_sent = int(ut.get("segments_sent", 0))
            retries += int(ut.get("retries", 0))
            primary_bytes += int(ut.get("primary_bytes", 0))
            upload_stream_id = str(ut.get("upload_stream_id", upload_stream_id))
            upload_watch_url = str(ut.get("upload_watch_url", upload_watch_url))
            upload_hls_url = str(ut.get("upload_hls_url", ""))
            if ut.get("upload_handle"):
                upload_handle = str(ut["upload_handle"])

        if hls is not None:
            ht = hls.telemetry()
            primary_ok = bool(ht.get("primary_ok", False))
            backup_ok = bool(ht.get("backup_ok", False))
            primary_status = str(ht.get("primary_status", "IDLE"))
            backup_status = str(ht.get("backup_status", "IDLE"))
            primary_rtt = float(ht.get("primary_rtt_ms", 0.0))
            backup_rtt = float(ht.get("backup_rtt_ms", 0.0))
            kbps = int(ht.get("kbps", 0))
            segments_sent = int(ht.get("segments_sent", 0))
            retries += int(ht.get("retries", 0))
            primary_bytes += int(ht.get("primary_bytes", getattr(hls.primary.stats, "bytes_sent", 0)))
            if hls.backup is not None:
                backup_bytes += int(ht.get("backup_bytes", getattr(hls.backup.stats, "bytes_sent", 0)))
            else:
                backup_bytes += int(ht.get("backup_bytes", 0))

        if rtmps is not None:
            rt = rtmps.telemetry()
            primary_ok = primary_ok or bool(rt.get("primary_ok", False))
            backup_ok = backup_ok or bool(rt.get("backup_ok", False))
            if hls is None:
                primary_status = str(rt.get("primary_status", "IDLE"))
                backup_status = str(rt.get("backup_status", "IDLE"))
                primary_rtt = float(rt.get("primary_rtt_ms", 0.0))
                backup_rtt = float(rt.get("backup_rtt_ms", 0.0))
                kbps = int(rt.get("kbps", 0))
            elif kbps == 0:
                kbps = int(rt.get("kbps", 0))
            retries += int(rt.get("retries", 0))
            primary_bytes += int(rt.get("primary_bytes", getattr(rtmps.primary.stats, "bytes_sent", 0)))
            if rtmps.backup is not None:
                backup_bytes += int(rt.get("backup_bytes", getattr(rtmps.backup.stats, "bytes_sent", 0)))
            else:
                backup_bytes += int(rt.get("backup_bytes", 0))

        if live or hls is not None or rtmps is not None or upl is not None:
            if primary_ok and backup_ok:
                active_role = "DUAL"
            elif primary_ok:
                active_role = "UPLOAD" if upl is not None else "PRIMARY"
            elif backup_ok:
                active_role = "BACKUP"
            elif ut is not None and "active_ingest_role" in ut:
                active_role = str(ut["active_ingest_role"])
            elif ht is not None and "active_ingest_role" in ht:
                active_role = str(ht["active_ingest_role"])
            elif rt is not None and "active_ingest_role" in rt:
                active_role = str(rt["active_ingest_role"])

        tcode = {"idle": 0, "rtmps": 1, "hls": 2, "dual": 3, "upload": 4}.get(transport_mode, 0)
        return {
            "live": live,
            "shield": shield,
            "mic": mic_on,
            "desktop": desk_on,
            "mic_gain": round(mic_gain, 2),
            "desk_gain": round(desk_gain, 2),
            "camera": cam_on,
            "camera_led_on": self._cam_pipe is not None,
            "pip_corner": pip_corner,
            "pip_size": pip_size,
            "scene": scene,
            "encoder_backend": encoder_backend,
            "encoder_hw": encoder_hw,
            "dnd_locked": bool(self.guard.dnd_locked),
            "vault_ready": self._is_vault_ready(),
            "primary_ok": primary_ok,
            "backup_ok": backup_ok,
            "primary_status": primary_status,
            "backup_status": backup_status,
            "primary_rtt_ms": primary_rtt,
            "backup_rtt_ms": backup_rtt,
            "active_ingest_role": active_role,
            "primary_bytes": primary_bytes,
            "backup_bytes": backup_bytes,
            "guard_tripped": self.guard.tripped,
            "guard_reason": self.guard.last_trip_reason,
            "fps": fps_measured,
            "target_fps": self.cfg.fps,
            "resolution": f"{self.cfg.width}x{self.cfg.height}",
            "kbps": kbps,
            "target_bitrate_kbps": target_bitrate,
            "dropped": dropped,
            "transport_mode": transport_mode,
            "transport_code": tcode,
            "default_transport": default_transport,
            "upload_base_url": upload_base_url,
            "upload_handle": upload_handle,
            "upload_display_name": upload_display_name,
            "upload_stream_title": upload_stream_title,
            "upload_auto_archive": upload_auto_archive,
            "upload_stream_id": upload_stream_id,
            "upload_watch_url": upload_watch_url,
            "upload_hls_url": upload_hls_url,
            "upload_archive_url": upload_archive_url,
            "audio_peak": audio_peak,
            "audio_peak_db": round(audio_peak_db, 1),
            "segments_sent": segments_sent,
            "retries": retries,
            "uptime_sec": uptime,
            "screen_attached": screen_attached,
            "screen_label": screen_label,
            "overlay_text": overlay_text,
            "show_overlay": show_overlay,
            "recording": recording,
            "recording_sec": rec_sec,
            "recording_mb": round(rec_bytes / (1024.0 * 1024.0), 2),
            "recording_path": rec_path,
            "history": {
                "fps": hist_fps,
                "kbps": hist_kbps,
                "audio": hist_audio,
            },
        }

    def _notify(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change(self.snapshot())
            except Exception:
                pass

    def _dispatch_wayland_picker_async(self, use_restore: bool) -> str:
        with self._portal_lock:
            if self._portal_pick_inflight:
                return "WAYLAND PICKER: ALREADY IN PROGRESS\r\n"
            self._portal_pick_inflight = True
            self._last_portal_error = ""

        def _worker() -> None:
            try:
                self.attach_wayland_window(use_restore=use_restore)
            except Exception as exc:
                self._last_portal_error = str(exc)
            finally:
                with self._portal_lock:
                    self._portal_pick_inflight = False

        threading.Thread(
            target=_worker,
            name="bc-wayland-portal-pick",
            daemon=True,
        ).start()
        if use_restore:
            return "WAYLAND RESTORE: DISPATCHED ASYNC\r\n"
        return "WAYLAND PICKER: DISPATCHED ASYNC (SELECT SOURCE IN PORTAL DIALOG)\r\n"

    def restore_window_async(self) -> str:
        """Dispatch Wayland ScreenCast restore asynchronously without blocking HTTP or IPC callers."""
        return self._dispatch_wayland_picker_async(use_restore=True)

    def _parse_pip_layout_arg(self, arg: str) -> Tuple[Optional[str], Optional[str]]:
        corner_map = {"TL": "tl", "TR": "tr", "BL": "bl", "BR": "br"}
        size_map = {
            "S": "sm",
            "SM": "sm",
            "SMALL": "sm",
            "M": "md",
            "MD": "md",
            "MED": "md",
            "MEDIUM": "md",
            "L": "lg",
            "LG": "lg",
            "LARGE": "lg",
        }
        corner: Optional[str] = None
        size_key: Optional[str] = None
        for tok in arg.strip().upper().replace(",", " ").split():
            if tok in corner_map:
                corner = corner_map[tok]
            elif tok in size_map:
                size_key = size_map[tok]
        return corner, size_key

    def handle_bios_command(self, cmd: str, arg: str = "") -> Dict[str, Any]:
        msg = ""
        if cmd == "sync":
            with self._lock:
                lbl = self.screen_label
            msg = f"BIOS LINKED: {lbl}\r\n"
        elif cmd == "live_upload":
            msg = self.start_live("upload")
        elif cmd == "live_rtmps":
            msg = self.start_live("rtmps")
        elif cmd == "live_hls":
            msg = self.start_live("hls")
        elif cmd == "live_dual":
            msg = self.start_live("dual")
        elif cmd == "stop":
            msg = self.stop_live()
        elif cmd == "shield_on":
            msg = self.set_shield(True)
        elif cmd == "shield_off":
            msg = self.set_shield(False)
        elif cmd == "shield_toggle":
            with self._lock:
                cur_shield = self.shield
            msg = self.set_shield(not cur_shield)
        elif cmd == "mic_on":
            msg = self.set_mic(True)
        elif cmd == "mic_off":
            msg = self.set_mic(False)
        elif cmd == "desk_on":
            msg = self.set_desk(True)
        elif cmd == "desk_off":
            msg = self.set_desk(False)
        elif cmd == "cam_on":
            msg = self.set_cam(True)
        elif cmd == "cam_off":
            msg = self.set_cam(False)
        elif cmd == "silent":
            msg = self.set_silent_mode()
        elif cmd == "all_inputs":
            msg = self.set_all_inputs()
        elif cmd == "pick_window":
            msg = self._dispatch_wayland_picker_async(use_restore=False)
        elif cmd == "restore_window":
            msg = self._dispatch_wayland_picker_async(use_restore=True)
        elif cmd == "rec_start":
            msg = self.start_recording()
        elif cmd == "rec_stop":
            msg = self.stop_recording()
        elif cmd == "rec_status":
            with self._rec_lock:
                rec = self.recording
                rec_bytes = self.recording_bytes
                rec_path = self.recording_path
                rec_start = self._rec_start_ts
            mb = rec_bytes / (1024.0 * 1024.0)
            sec = int(time.monotonic() - rec_start) if rec and rec_start else 0
            if rec:
                msg = f"REC: ACTIVE ({mb:.2f} MB, {sec}s) -> {rec_path}\r\n"
            else:
                msg = f"REC: IDLE (LAST={rec_path or 'NONE'})\r\n"
        elif cmd == "pip_layout":
            corner, size_key = self._parse_pip_layout_arg(arg)
            if corner is not None or size_key is not None:
                msg = self.set_pip_layout(corner=corner, size_key=size_key)
            elif not arg.strip():
                with self._lock:
                    cur_c = self.pip_corner
                    cur_s = self.pip_size_key
                cam_w, cam_h, _x, _y = self._compute_cam_geometry()
                msg = f"PIP LAYOUT: corner={cur_c.upper()} size={cur_s.upper()} ({cam_w}x{cam_h})\r\n"
            else:
                msg = "PIP USAGE: PIP [TL|TR|BL|BR] [S|M|L]\r\n"
        elif cmd == "probe":
            pf = run_youtube_preflight(timeout_sec=2.5)
            rec_ascii = str(pf.get("recommendation", "")).replace("\u00b7", "|")
            lines = [f"YOUTUBE 4-POP TLS PREFLIGHT ({rec_ascii}):"]
            for ep in pf.get("endpoints", []):
                st_str = (
                    f"OK {ep['rtt_ms']}ms {ep['tls_version']}"
                    if ep.get("ok")
                    else f"ERR ({ep.get('error', 'FAIL')})"
                )
                lines.append(f"  {ep['label']:<24} {ep['host']}:443  {st_str}")
            lines.append(
                f"  RECOMMENDED: {str(pf.get('recommended_protocol', 'rtmps')).upper()} "
                f"@ {pf.get('recommended_bitrate_kbps', 6000)}k"
            )
            msg = "\r\n".join(lines) + "\r\n"
        elif cmd == "yt_failover":
            msg = self.trigger_yt_failover()
        elif cmd == "yt_status":
            msg = self.youtube_status_text()
        elif cmd == "audit":
            msg = self.guard.format_audit_report()
        elif cmd == "set_overlay":
            msg = self.set_overlay_text(arg)
        else:
            msg = f"BIOS: UNKNOWN CMD {cmd}\r\n"

        snap = self.snapshot()
        snap["message"] = msg
        return snap

    def _start_ipc_server(self) -> None:
        if not self.ipc_socket_path:
            return
        try:
            if os.path.exists(self.ipc_socket_path):
                os.unlink(self.ipc_socket_path)
        except OSError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.ipc_socket_path)
        os.chmod(self.ipc_socket_path, 0o600)
        srv.listen(8)
        srv.settimeout(0.5)
        self._ipc_sock = srv
        self._ipc_stop.clear()
        self._ipc_thread = threading.Thread(target=self._ipc_loop, name="cpm-bios-ipc", daemon=True)
        self._ipc_thread.start()

    def _ipc_loop(self) -> None:
        assert self._ipc_sock is not None
        while not self._ipc_stop.is_set():
            try:
                conn, _ = self._ipc_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._ipc_stop.is_set():
                try:
                    conn.close()
                except Exception:
                    pass
                break
            try:
                conn.settimeout(2.0)
                raw = b""
                while b"\n" not in raw and len(raw) < 4096:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    raw += chunk
                req = json.loads(raw.decode("utf-8", errors="ignore").strip() or "{}")
                resp = self.handle_bios_command(str(req.get("cmd", "sync")), str(req.get("arg", "")))
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except Exception as exc:
                try:
                    conn.sendall((json.dumps({"message": f"IPC ERR: {exc}\r\n"}) + "\n").encode("utf-8"))
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _stop_ipc_server(self) -> None:
        self._ipc_stop.set()
        if self._ipc_sock is not None:
            try:
                self._ipc_sock.close()
            except Exception:
                pass
            self._ipc_sock = None
        if self._ipc_thread and self._ipc_thread.is_alive():
            self._ipc_thread.join(timeout=2.0)
        try:
            if self.ipc_socket_path and os.path.exists(self.ipc_socket_path):
                os.unlink(self.ipc_socket_path)
        except OSError:
            pass
