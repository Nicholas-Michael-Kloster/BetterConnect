"""BetterConnect v2.0 Media Engine: locked 1080p30 I420, MJPEG preview bus, gain sliders, 4-corner PiP, local .ts REC, and AF_UNIX BIOS IPC."""

from __future__ import annotations

import collections
import datetime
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
)
from .privacy_guard import PrivacyGuard
from .wayland_portal import WaylandScreenCastPortal
from .youtube_transport import YouTubeHlsIngest, YouTubeRtmpsDualIngest


Gst.init(None)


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

        self._lock = threading.RLock()
        self.live: bool = False
        self.shield: bool = False
        self.mic_on: bool = True
        self.desk_on: bool = True
        self.mic_gain: float = 1.0
        self.desk_gain: float = 1.0
        self.cam_on: bool = False
        self.pip_corner: str = "br"  # "tl" | "tr" | "bl" | "br"
        self.pip_size_key: str = "md"  # "sm" | "md" | "lg"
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
        self._live_start_ts: float = 0.0

        # Local broadcast archive recording (zero extra encode CPU, taps MPEG-TS stream)
        self.recording: bool = False
        self._rec_file = None
        self.recording_path: str = ""
        self.recording_bytes: int = 0
        self._rec_start_ts: float = 0.0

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

        self.pipeline: Optional[Gst.Pipeline] = None
        self.preview_sink: Optional[Gst.Element] = None
        self._compositor: Optional[Gst.Element] = None
        self._standby_ovl: Optional[Gst.Element] = None
        self._cam_ovl: Optional[Gst.Element] = None
        self._hud_ovl: Optional[Gst.Element] = None
        self._shield_ovl: Optional[Gst.Element] = None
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
        st_w = min(760, max(380, int(w * 0.42)))
        st_h = min(210, max(120, int(h * 0.21)))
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

        # Lower-third Broadcast HUD Overlay (42px obsidian glass strip)
        hud_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "hud_ovl")
        hud_ovl.set_property("offset-x", 0)
        hud_ovl.set_property("offset-y", max(0, h - 42))
        hud_ovl.set_property("alpha", 1.0 if self.show_overlay else 0.0)
        self._hud_ovl = hud_ovl

        # 1-Frame Privacy Shield Card (centered on zeroed Obsidian full canvas)
        card_w = min(920, max(420, int(w * 0.48)))
        card_h = min(220, max(120, int(h * 0.22)))
        shield_ovl = Gst.ElementFactory.make("gdkpixbufoverlay", "shield_ovl")
        shield_ovl.set_property("offset-x", (w - card_w) // 2)
        shield_ovl.set_property("offset-y", (h - card_h) // 2)
        shield_ovl.set_property("alpha", 1.0 if self.shield else 0.0)
        self._shield_ovl = shield_ovl
        self._shield_card_size = (card_w, card_h)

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
            prev_sink.set_property("drop", True)
            prev_sink.set_property("max-buffers", 1)
            prev_sink.connect("new-sample", self._on_jpeg_sample)
            prev_elements.extend([prev_scale, prev_caps, prev_jpeg, prev_sink])
        else:
            prev_sink = Gst.ElementFactory.make("fakesink", "prev_sink")
            prev_sink.set_property("sync", False)
            prev_elements.append(prev_sink)
        self.preview_sink = prev_sink

        # Encode-Once Video Master Branch (direct I420 -> x264 CBR, zero conversion)
        enc_q = Gst.ElementFactory.make("queue", "enc_v_q")
        enc_q.set_property("max-size-buffers", 4)
        enc_q.set_property("leaky", 2)

        x264 = Gst.ElementFactory.make("x264enc", "v_enc")
        x264.set_property("bitrate", int(self.cfg.bitrate_kbps))
        x264.set_property("pass", 0)
        x264.set_property("speed-preset", "superfast")
        x264.set_property("tune", "zerolatency")
        x264.set_property("threads", 4)
        x264.set_property("key-int-max", int(fps * 2))
        x264.set_property("vbv-buf-capacity", 2000)
        x264.set_property("aud", True)
        x264.set_property("option-string", "scenecut=0:repeat-headers=1")
        self._x264_enc = x264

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
        flv_sink.set_property("drop", True)
        flv_sink.set_property("max-buffers", 32)
        flv_sink.connect("new-sample", self._on_flv_sample)

        core_elements = [
            bg_src, bg_caps, comp, comp_caps, standby_ovl, cam_ovl, hud_ovl, shield_ovl, pre_tee,
            *prev_elements,
            enc_q, x264, h264_caps, h264_parse, v_tee,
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
        assert enc_q.link(x264)
        assert x264.link(h264_caps)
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
        cw, ch = self._standby_size
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, cw, ch)
        ctx = cairo.Context(surf)

        # Obsidian Optical Studio smoked card
        ctx.set_source_rgba(0.039, 0.051, 0.078, 0.96)  # #0A0D14
        ctx.rectangle(0, 0, cw, ch)
        ctx.fill()
        ctx.set_line_width(1.5)
        ctx.set_source_rgba(1.0, 1.0, 1.0, 0.14)
        ctx.rectangle(1, 1, cw - 2, ch - 2)
        ctx.stroke()

        # Centered Rule-of-3 optical triad rule (Blue | Silver | Pink)
        seg_w = 34
        gap = 8
        rx = (cw - (seg_w * 3 + gap * 2)) / 2.0
        ry = ch * 0.22
        ctx.set_source_rgb(0.231, 0.510, 0.965)  # #3B82F6
        ctx.rectangle(rx, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.898, 0.906, 0.922)  # #E5E7EB
        ctx.rectangle(rx + seg_w + gap, ry, seg_w, 3)
        ctx.fill()
        ctx.set_source_rgb(0.925, 0.282, 0.600)  # #EC4899
        ctx.rectangle(rx + 2 * (seg_w + gap), ry, seg_w, 3)
        ctx.fill()

        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(max(20, int(cw * 0.044)))
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        title = "BetterConnect  |  Ready to Capture"
        ext = ctx.text_extents(title)
        ctx.move_to((cw - ext.width) / 2.0, ch * 0.52)
        ctx.show_text(title)

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(max(11, int(cw * 0.020)))
        ctx.set_source_rgb(0.557, 0.588, 0.643)  # #8E96A4
        sub = "Click Pick Window or run A>WINDOW to attach a Wayland source"
        ext2 = ctx.text_extents(sub)
        ctx.move_to((cw - ext2.width) / 2.0, ch * 0.74)
        ctx.show_text(sub)

        self._standby_ovl.set_property("pixbuf", _cairo_surface_to_pixbuf(surf))
        self._standby_ovl.set_property("alpha", 0.0 if (self.screen_attached or self.shield) else 1.0)

    def _render_hud_pixbuf(self) -> None:
        if self._hud_ovl is None:
            return
        w, bar_h = self.cfg.width, 42
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, bar_h)
        ctx = cairo.Context(surf)

        ctx.set_source_rgba(0.039, 0.051, 0.078, 0.92)  # #0A0D14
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
        ctx.rectangle(0, 0, w, 2)
        ctx.fill()

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(14 if w >= 1280 else 12)
        if self.live:
            ctx.set_source_rgb(0.925, 0.282, 0.600)
            ctx.arc(22, 22, 5.5, 0, 2 * math.pi)
            ctx.fill()
            ctx.set_source_rgb(1.0, 1.0, 1.0)
            ctx.move_to(36, 27)
            ctx.show_text(f"ON AIR  {self.transport_mode.upper()}")
        else:
            ctx.set_source_rgb(0.376, 0.647, 0.980)
            ctx.arc(22, 22, 5.5, 0, 2 * math.pi)
            ctx.fill()
            ctx.set_source_rgb(0.784, 0.804, 0.839)
            ctx.move_to(36, 27)
            ctx.show_text("STANDBY")

        ctx.set_source_rgb(0.95, 0.96, 0.99)
        ctx.move_to(min(215, int(w * 0.2)), 27)
        ctx.show_text(self.overlay_text[:80])

        rec_tag = "  REC" if self.recording else ""
        badges = f"MIC:{'ON' if self.mic_on else '--'}  DESK:{'ON' if self.desk_on else '--'}  CAM:{'ON' if self.cam_on else '--'}{rec_tag}"
        bext = ctx.text_extents(badges)
        ctx.set_source_rgb(0.557, 0.588, 0.643)
        ctx.move_to(w - bext.width - 20, 27)
        ctx.show_text(badges)

        self._hud_ovl.set_property("pixbuf", _cairo_surface_to_pixbuf(surf))
        self._hud_ovl.set_property("alpha", 1.0 if (self.show_overlay and not self.shield) else 0.0)

    def _render_shield_pixbuf(self) -> None:
        if self._shield_ovl is None:
            return
        cw, ch = self._shield_card_size
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, cw, ch)
        ctx = cairo.Context(surf)

        ctx.set_source_rgb(0.039, 0.051, 0.078)
        ctx.rectangle(0, 0, cw, ch)
        ctx.fill()
        ctx.set_line_width(1.5)
        ctx.set_source_rgba(0.957, 0.447, 0.714, 0.45)
        ctx.rectangle(1, 1, cw - 2, ch - 2)
        ctx.stroke()

        pat = cairo.LinearGradient(0, 0, cw, 0)
        pat.add_color_stop_rgb(0.0, 0.114, 0.306, 0.847)
        pat.add_color_stop_rgb(0.5, 0.90, 0.91, 0.92)
        pat.add_color_stop_rgb(1.0, 0.925, 0.282, 0.600)
        ctx.set_source(pat)
        ctx.rectangle(0, 0, cw, 3)
        ctx.fill()

        ctx.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(max(20, int(cw * 0.043)))
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        title = "PRIVACY SHIELD ENGAGED"
        ext = ctx.text_extents(title)
        ctx.move_to((cw - ext.width) / 2.0, ch * 0.45)
        ctx.show_text(title)

        ctx.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(max(11, int(cw * 0.020)))
        ctx.set_source_rgb(0.557, 0.588, 0.643)
        sub = "BetterConnect  |  Nuclide Research |||  VIDEO, CAMERA LED & AUDIO PROTECTED"
        ext2 = ctx.text_extents(sub)
        ctx.move_to((cw - ext2.width) / 2.0, ch * 0.67)
        ctx.show_text(sub)

        if self.guard.tripped and self.guard.last_trip_reason:
            ctx.set_font_size(max(10, int(cw * 0.018)))
            ctx.set_source_rgb(0.957, 0.447, 0.714)
            reason = f"MONO FIREWALL AUTO-LATCH: {self.guard.last_trip_reason}"
            ext3 = ctx.text_extents(reason)
            ctx.move_to((cw - ext3.width) / 2.0, ch * 0.85)
            ctx.show_text(reason)

        self._shield_ovl.set_property("pixbuf", _cairo_surface_to_pixbuf(surf))
        self._shield_ovl.set_property("alpha", 1.0 if self.shield else 0.0)

    def _sync_layer_alphas(self) -> None:
        if self._screen_pad is not None:
            self._screen_pad.set_property("alpha", 0.0 if self.shield else 1.0)
        if self._standby_ovl is not None:
            self._standby_ovl.set_property("alpha", 0.0 if (self.screen_attached or self.shield) else 1.0)
        want_cam = bool(self.cam_on and not self.shield and self.enable_camera)
        if want_cam:
            self._start_camera_pip()
        else:
            self._stop_camera_pip()
        if self._cam_ovl is not None:
            self._cam_ovl.set_property("alpha", 1.0 if want_cam else 0.0)
        if self._hud_ovl is not None:
            self._hud_ovl.set_property("alpha", 1.0 if (self.show_overlay and not self.shield) else 0.0)
        if self._shield_ovl is not None:
            self._shield_ovl.set_property("alpha", 1.0 if self.shield else 0.0)

    def _on_video_frame_probe(self, _pad, _info) -> Gst.PadProbeReturn:
        self._frame_count += 1
        now = time.monotonic()
        dt = now - self._last_fps_ts
        if dt >= 1.0:
            self._fps_measured = int(round((self._frame_count - self._last_fps_frames) / dt))
            self._last_fps_frames = self._frame_count
            self._last_fps_ts = now
            self._record_telemetry_point(now)
        return Gst.PadProbeReturn.OK

    def _record_telemetry_point(self, now: float) -> None:
        if now - self._last_hist_ts < 0.9:
            return
        self._last_hist_ts = now
        kbps = 0
        if self.hls_transport is not None:
            kbps = int(self.hls_transport.telemetry().get("kbps", 0))
        elif self.rtmps_transport is not None:
            kbps = int(self.rtmps_transport.telemetry().get("kbps", 0))
        self._hist_fps.append(self._fps_measured)
        self._hist_kbps.append(kbps)
        self._hist_audio.append(self.audio_peak_pct)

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
        try:
            cam_w, cam_h, cam_x, cam_y = self._compute_cam_geometry()
            self._cam_size = (cam_w, cam_h)
            if self._cam_ovl is not None:
                self._cam_ovl.set_property("offset-x", cam_x)
                self._cam_ovl.set_property("offset-y", cam_y)
            desc = (
                f"v4l2src device={self.cfg.camera_device} ! "
                f"video/x-raw,width=640,height=360 ! "
                f"queue leaky=downstream max-size-buffers=1 ! "
                f"videoconvert n-threads=2 ! videoscale n-threads=2 ! "
                f"video/x-raw,format=RGBA,width={cam_w},height={cam_h} ! "
                f"appsink name=cam_sink emit-signals=true sync=false drop=true max-buffers=1"
            )
            cpipe = Gst.parse_launch(desc)
            sink = cpipe.get_by_name("cam_sink")
            sink.connect("new-sample", self._on_cam_sample)
            cpipe.set_state(Gst.State.PLAYING)
            self._cam_pipe = cpipe
        except Exception:
            self._cam_pipe = None

    def _stop_camera_pip(self) -> None:
        if self._cam_pipe is not None:
            try:
                self._cam_pipe.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._cam_pipe = None

    def _on_cam_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None or self._cam_ovl is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                cam_w, cam_h = self._cam_size
                framed = _add_optical_border_rgba(bytes(mapinfo.data), cam_w, cam_h)
                pb = GdkPixbuf.Pixbuf.new_from_bytes(
                    GLib.Bytes.new(framed),
                    GdkPixbuf.Colorspace.RGB,
                    True,
                    8,
                    cam_w,
                    cam_h,
                    cam_w * 4,
                )
                self._cam_ovl.set_property("pixbuf", pb)
            finally:
                buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    def _on_ts_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        transport = self.hls_transport
        rec_f = self._rec_file
        if transport is None and rec_f is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                payload = bytes(mapinfo.data)
                is_delta = bool(buf.get_flags() & Gst.BufferFlags.DELTA_UNIT)
            finally:
                buf.unmap(mapinfo)
            if rec_f is not None:
                try:
                    rec_f.write(payload)
                    self.recording_bytes += len(payload)
                except Exception:
                    pass
            if transport is not None:
                transport.push_ts_chunk(payload, is_keyframe=(not is_delta))
        return Gst.FlowReturn.OK

    def _on_flv_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        transport = self.rtmps_transport
        if transport is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                is_delta = bool(buf.get_flags() & Gst.BufferFlags.DELTA_UNIT)
                transport.push_flv_chunk(bytes(mapinfo.data), is_delta=is_delta)
            finally:
                buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    def _on_bus_element(self, _bus, msg: Gst.Message) -> None:
        st = msg.get_structure()
        if st and st.get_name() == "level":
            peaks = st.get_value("peak")
            if peaks:
                db = max(float(p) for p in peaks)
                self.audio_peak_db = max(-60.0, min(0.0, db))
                self.audio_peak_pct = int(max(0, min(100, round((self.audio_peak_db + 60.0) * (100.0 / 60.0)))))

    def _on_bus_error(self, _bus, msg: Gst.Message) -> None:
        _err, _dbg = msg.parse_error()
        self.dropped_frames = min(255, self.dropped_frames + 1)

    def _on_privacy_guard_trip(self, reason: str) -> None:
        if self.cfg.auto_guard_shield:
            self.set_shield(True, reason=reason)

    def start(self) -> None:
        assert self.pipeline is not None
        self.pipeline.set_state(Gst.State.PLAYING)
        self.guard.start_watchdog()
        self._start_ipc_server()

    def stop(self) -> None:
        self.stop_live()
        self.stop_recording()
        self._stop_camera_pip()
        self._stop_ipc_server()
        self.guard.stop_watchdog()
        self.guard.restore_dnd()
        self._detach_screen_source()
        self.portal.close()
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)

    def _detach_screen_source(self) -> None:
        if self._screen_bin is not None and self.pipeline is not None:
            try:
                self._screen_bin.set_state(Gst.State.NULL)
                if self._screen_pad is not None and self._compositor is not None:
                    src_pad = self._screen_bin.get_static_pad("src")
                    if src_pad and src_pad.is_linked():
                        src_pad.unlink(self._screen_pad)
                    self._compositor.release_request_pad(self._screen_pad)
                self.pipeline.remove(self._screen_bin)
            except Exception:
                pass
        self._screen_bin = None
        self._screen_pad = None
        self.screen_attached = False

    def attach_wayland_window(self, use_restore: bool = False) -> str:
        grant = self.portal.pick_source(allow_monitor=True, allow_window=True, use_restore=use_restore)
        w, h, fps = self.cfg.width, self.cfg.height, self.cfg.fps
        with self._lock:
            self._detach_screen_source()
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
                sbin.add(el)
            assert src.link(q) and q.link(conv) and conv.link(scale) and scale.link(rate) and rate.link(caps)

            ghost = Gst.GhostPad.new("src", caps.get_static_pad("src"))
            sbin.add_pad(ghost)

            self.pipeline.add(sbin)
            pad = self._compositor.request_pad_simple("sink_%u")
            pad.set_property("zorder", 1)
            pad.set_property("alpha", 0.0 if self.shield else 1.0)
            assert ghost.link(pad) == Gst.PadLinkReturn.OK
            sbin.sync_state_with_parent()

            self._screen_bin = sbin
            self._screen_pad = pad
            self.screen_attached = True
            kind_str = "Monitor" if grant.source_type == 1 else "Window"
            self.screen_label = f"Wayland {kind_str} ({grant.width}x{grant.height})"
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return f"WAYLAND PORTAL ATTACHED: {self.screen_label}\r\n"

    def set_shield(self, enabled: bool, reason: str = "") -> str:
        with self._lock:
            prev = self.shield
            self.shield = bool(enabled)
            if self.shield and not prev:
                self._pre_shield_audio = (self.mic_on, self.desk_on)
                self._apply_audio_mutes(mic_on=False, desk_on=False)
            elif not self.shield and prev:
                self.guard.reset_trip()
                if self._pre_shield_audio is not None:
                    m, d = self._pre_shield_audio
                    self._pre_shield_audio = None
                    self._apply_audio_mutes(mic_on=m, desk_on=d)
            self._render_shield_pixbuf()
            self._render_hud_pixbuf()
            self._sync_layer_alphas()
            self._notify()
            if self.shield:
                suffix = f" ({reason})" if reason else ""
                return f"PRIVACY SHIELD ENGAGED: 1-FRAME SLATE + CAMERA LED OFF + AUDIO MUTED{suffix}\r\n"
            return "PRIVACY SHIELD DISENGAGED: LIVE CANVAS + AUDIO RESTORED\r\n"

    def _apply_audio_mutes(self, mic_on: bool, desk_on: bool) -> None:
        self.mic_on = mic_on
        self.desk_on = desk_on
        if self._mic_vol is not None:
            self._mic_vol.set_property("mute", not mic_on)
        if self._desk_vol is not None:
            self._desk_vol.set_property("mute", not desk_on)

    def set_mic(self, on: bool) -> str:
        with self._lock:
            self._apply_audio_mutes(mic_on=on, desk_on=self.desk_on)
            self._render_hud_pixbuf()
            self._notify()
            return f"MIXER: MICROPHONE {'ON' if on else 'MUTED'}\r\n"

    def set_desk(self, on: bool) -> str:
        with self._lock:
            self._apply_audio_mutes(mic_on=self.mic_on, desk_on=on)
            self._render_hud_pixbuf()
            self._notify()
            return f"MIXER: DESKTOP/ZOE AUDIO {'ON' if on else 'OFF'}\r\n"

    def set_mic_gain(self, gain: float) -> str:
        with self._lock:
            self.mic_gain = max(0.0, min(1.5, float(gain)))
            if self._mic_vol is not None:
                self._mic_vol.set_property("volume", self.mic_gain)
            self._notify()
            return f"MIXER: MIC GAIN {int(round(self.mic_gain * 100))}%\r\n"

    def set_desk_gain(self, gain: float) -> str:
        with self._lock:
            self.desk_gain = max(0.0, min(1.5, float(gain)))
            if self._desk_vol is not None:
                self._desk_vol.set_property("volume", self.desk_gain)
            self._notify()
            return f"MIXER: DESKTOP GAIN {int(round(self.desk_gain * 100))}%\r\n"

    def set_cam(self, on: bool) -> str:
        with self._lock:
            self.cam_on = bool(on)
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            if not os.path.exists(self.cfg.camera_device) and on:
                return "MIXER: CAMERA REQUESTED (NO /dev/video0 ATTACHED)\r\n"
            return f"MIXER: HP HD CAMERA PIP {'ON' if self.cam_on else 'OFF (LED OFF)'}\r\n"

    def set_pip_layout(self, corner: Optional[str] = None, size_key: Optional[str] = None) -> str:
        with self._lock:
            need_restart = False
            if corner in ("tl", "tr", "bl", "br"):
                self.pip_corner = corner
            if size_key in PIP_SIZES and size_key != self.pip_size_key:
                self.pip_size_key = size_key
                need_restart = True
            cam_w, cam_h, cam_x, cam_y = self._compute_cam_geometry()
            self._cam_size = (cam_w, cam_h)
            if self._cam_ovl is not None:
                self._cam_ovl.set_property("offset-x", cam_x)
                self._cam_ovl.set_property("offset-y", cam_y)
            if need_restart and self._cam_pipe is not None:
                self._stop_camera_pip()
                self._start_camera_pip()
            self._notify()
            return f"PIP LAYOUT: corner={self.pip_corner.upper()} size={self.pip_size_key.upper()} ({cam_w}x{cam_h})\r\n"

    def set_bitrate_kbps(self, kbps: int) -> str:
        with self._lock:
            clamped = max(1500, min(14000, int(kbps)))
            self.cfg.bitrate_kbps = clamped
            if self._x264_enc is not None:
                self._x264_enc.set_property("bitrate", clamped)
            save_config(self.cfg, self.config_dir)
            self._notify()
            return f"ENCODER: CBR BITRATE SET TO {clamped} kbps\r\n"

    def start_recording(self) -> str:
        with self._lock:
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
            self._render_hud_pixbuf()
            self._notify()
            return f"REC STARTED (ZERO EXTRA CPU): {self.recording_path}\r\n"

    def stop_recording(self) -> str:
        with self._lock:
            if not self.recording:
                return "REC ALREADY IDLE\r\n"
            self.recording = False
            f = self._rec_file
            self._rec_file = None
            if f is not None:
                try:
                    f.flush()
                    f.close()
                except Exception:
                    pass
            mb = self.recording_bytes / (1024.0 * 1024.0)
            path = self.recording_path
            self._render_hud_pixbuf()
            self._notify()
            return f"REC SAVED ({mb:.2f} MB): {path}\r\n"

    def set_silent_mode(self) -> str:
        with self._lock:
            self._apply_audio_mutes(mic_on=False, desk_on=False)
            self.cam_on = False
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return "MIXER: SILENT STREAM MODE ACTIVE (MIC=OFF DESK=OFF CAM=OFF)\r\n"

    def set_all_inputs(self) -> str:
        with self._lock:
            self._apply_audio_mutes(mic_on=True, desk_on=True)
            self.cam_on = True
            self._sync_layer_alphas()
            self._render_hud_pixbuf()
            self._notify()
            return "MIXER: ALL INPUTS ACTIVE (MIC=ON DESK=ON CAM=ON)\r\n"

    def set_overlay_text(self, text: str) -> str:
        with self._lock:
            cleaned = text.strip().replace("\u2014", "-")
            if cleaned.upper() == "OFF":
                self.show_overlay = False
                self._sync_layer_alphas()
                self._notify()
                return "OVERLAY: HIDDEN\r\n"
            if cleaned.upper() == "ON":
                self.show_overlay = True
                self._sync_layer_alphas()
                self._notify()
                return "OVERLAY: VISIBLE\r\n"
            if cleaned:
                self.overlay_text = cleaned
                self.show_overlay = True
                self.cfg.overlay_text = cleaned
                save_config(self.cfg, self.config_dir)
            self._render_hud_pixbuf()
            self._sync_layer_alphas()
            self._notify()
            return f"OVERLAY: {self.overlay_text}\r\n"

    def start_live(self, mode: str = "rtmps") -> str:
        mode = mode.lower().strip()
        if mode not in ("rtmps", "hls", "dual"):
            mode = "rtmps"

        with self._lock:
            self.stop_live()
            rtmps_key = load_stream_key("rtmps", self.config_dir)
            hls_key = load_stream_key("hls", self.config_dir)

            if mode in ("rtmps", "dual") and not rtmps_key:
                return "ERROR: NO YOUTUBE STREAM KEY IN ~/.config/cpm-cast/youtube.key (SAVE IN CONNECT TAB OR RUN 'betterconnect key set')\r\n"
            if mode in ("hls", "dual") and not hls_key:
                return "ERROR: NO YOUTUBE HLS STREAM KEY IN ~/.config/cpm-cast/youtube.key (OR youtube_hls.key)\r\n"

            if self.cfg.auto_dnd:
                self.guard.engage_dnd()

            if mode in ("rtmps", "dual") and rtmps_key:
                self.rtmps_transport = YouTubeRtmpsDualIngest(
                    stream_key=rtmps_key,
                    enable_backup=self.cfg.backup_ingest_enabled,
                )
            if mode in ("hls", "dual") and hls_key:
                self.hls_transport = YouTubeHlsIngest(
                    stream_key=hls_key,
                    enable_backup=self.cfg.backup_ingest_enabled,
                )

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
        with self._lock:
            was_live = self.live
            self.live = False
            self.transport_mode = "idle"
            if self.hls_transport is not None:
                self.hls_transport.stop()
                self.hls_transport = None
            if self.rtmps_transport is not None:
                self.rtmps_transport.stop()
                self.rtmps_transport = None
            if self.cfg.auto_dnd:
                self.guard.restore_dnd()
            self._render_hud_pixbuf()
            self._notify()
            return (
                "YOUTUBE STREAM STOPPED GRACEFULLY & GNOME DND RESTORED\r\n"
                if was_live
                else "STREAM ALREADY IDLE\r\n"
            )

    def trigger_yt_failover(self) -> str:
        msgs = []
        if self.hls_transport is not None:
            msgs.append(self.hls_transport.trigger_failover_probe())
        if self.rtmps_transport is not None:
            msgs.append(self.rtmps_transport.trigger_failover_probe())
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

    def snapshot(self) -> Dict[str, Any]:
        primary_ok = False
        backup_ok = False
        primary_status = "IDLE"
        backup_status = "IDLE"
        primary_rtt = 0.0
        backup_rtt = 0.0
        kbps = 0
        segments_sent = 0
        retries = 0
        uptime = int(time.monotonic() - self._live_start_ts) if self.live and self._live_start_ts else 0
        rec_sec = int(time.monotonic() - self._rec_start_ts) if self.recording and self._rec_start_ts else 0

        if self.hls_transport is not None:
            ht = self.hls_transport.telemetry()
            primary_ok = bool(ht["primary_ok"])
            backup_ok = bool(ht["backup_ok"])
            primary_status = str(ht["primary_status"])
            backup_status = str(ht["backup_status"])
            primary_rtt = float(ht["primary_rtt_ms"])
            backup_rtt = float(ht["backup_rtt_ms"])
            kbps = int(ht["kbps"])
            segments_sent = int(ht["segments_sent"])
            retries += int(ht["retries"])

        if self.rtmps_transport is not None:
            rt = self.rtmps_transport.telemetry()
            primary_ok = primary_ok or bool(rt["primary_ok"])
            backup_ok = backup_ok or bool(rt["backup_ok"])
            if self.hls_transport is None:
                primary_status = str(rt["primary_status"])
                backup_status = str(rt["backup_status"])
                kbps = int(rt["kbps"])
            retries += int(rt["retries"])

        tcode = {"idle": 0, "rtmps": 1, "hls": 2, "dual": 3}.get(self.transport_mode, 0)
        return {
            "live": self.live,
            "shield": self.shield,
            "mic": self.mic_on,
            "desktop": self.desk_on,
            "mic_gain": round(self.mic_gain, 2),
            "desk_gain": round(self.desk_gain, 2),
            "camera": self.cam_on,
            "camera_led_on": self._cam_pipe is not None,
            "pip_corner": self.pip_corner,
            "pip_size": self.pip_size_key,
            "primary_ok": primary_ok,
            "backup_ok": backup_ok,
            "primary_status": primary_status,
            "backup_status": backup_status,
            "primary_rtt_ms": primary_rtt,
            "backup_rtt_ms": backup_rtt,
            "guard_tripped": self.guard.tripped,
            "guard_reason": self.guard.last_trip_reason,
            "fps": self._fps_measured,
            "target_fps": self.cfg.fps,
            "resolution": f"{self.cfg.width}x{self.cfg.height}",
            "kbps": kbps,
            "target_bitrate_kbps": self.cfg.bitrate_kbps,
            "dropped": self.dropped_frames,
            "transport_mode": self.transport_mode,
            "transport_code": tcode,
            "audio_peak": self.audio_peak_pct,
            "audio_peak_db": round(self.audio_peak_db, 1),
            "segments_sent": segments_sent,
            "retries": retries,
            "uptime_sec": uptime,
            "screen_attached": self.screen_attached,
            "screen_label": self.screen_label,
            "overlay_text": self.overlay_text,
            "show_overlay": self.show_overlay,
            "recording": self.recording,
            "recording_sec": rec_sec,
            "recording_mb": round(self.recording_bytes / (1024.0 * 1024.0), 2),
            "recording_path": self.recording_path,
            "history": {
                "fps": list(self._hist_fps),
                "kbps": list(self._hist_kbps),
                "audio": list(self._hist_audio),
            },
        }

    def _notify(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change(self.snapshot())
            except Exception:
                pass

    def handle_bios_command(self, cmd: str, arg: str = "") -> Dict[str, Any]:
        msg = ""
        if cmd == "sync":
            msg = f"BIOS LINKED: {self.screen_label}\r\n"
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
            msg = self.set_shield(not self.shield)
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
            try:
                msg = self.attach_wayland_window(use_restore=False)
            except Exception as exc:
                msg = f"WAYLAND PICKER: {exc}\r\n"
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
