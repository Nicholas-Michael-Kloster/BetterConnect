"""Native GTK3 / Cairo GEM Broadcast Deck with live video preview, 4-mode mixer, and CP/M A> console."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .config import CONFIG_DIR, DEFAULT_IPC_SOCK, key_vault_status, save_stream_key
from .cpm_bridge import exec_cpm_command
from .media_engine import BroadcastMediaEngine


CSS = b"""
window, .deck-root {
    background-color: #0b0b0d;
    color: #f8fafc;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace;
}
.deck-header {
    background-color: #111217;
    border-bottom: 2px solid #2563eb;
    padding: 8px 14px;
}
.brand-title {
    font-size: 16px;
    font-weight: 700;
    color: #f8fafc;
}
.panel-card {
    background-color: #12131a;
    border: 1px solid #232635;
    border-radius: 6px;
    padding: 10px;
}
.panel-title {
    font-size: 11px;
    font-weight: 700;
    color: #60a5fa;
    letter-spacing: 1px;
}
.btn-live {
    background-image: none;
    background-color: #2563eb;
    color: #ffffff;
    font-weight: 700;
    border-radius: 4px;
    padding: 8px 12px;
}
.btn-stop {
    background-image: none;
    background-color: #1f2433;
    color: #e2e8f0;
    border: 1px solid #3b4259;
    border-radius: 4px;
    padding: 8px 12px;
}
.btn-shield {
    background-image: none;
    background-color: #ec4899;
    color: #0b0b0d;
    font-weight: 800;
    border-radius: 4px;
    padding: 10px 12px;
}
.btn-shield-active {
    background-image: none;
    background-color: #f43f5e;
    color: #ffffff;
    font-weight: 800;
    border: 2px solid #ffffff;
    border-radius: 4px;
    padding: 10px 12px;
}
.btn-subtle {
    background-image: none;
    background-color: #181a24;
    color: #e2e8f0;
    border: 1px solid #2e3347;
    border-radius: 4px;
    padding: 6px 10px;
}
.console-view, .console-view text {
    background-color: #07080b;
    color: #93c5fd;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace;
    font-size: 12px;
}
entry {
    background-color: #090a0e;
    color: #f8fafc;
    border: 1px solid #2e3347;
    border-radius: 4px;
    padding: 6px 8px;
}
.metric-val {
    font-size: 13px;
    font-weight: 700;
    color: #f8fafc;
}
.badge-ok { color: #34d399; font-weight: 700; }
.badge-warn { color: #f472b6; font-weight: 700; }
.badge-idle { color: #94a3b8; }
"""


class BroadcastDeckWindow(Gtk.Window):
    def __init__(self, config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
        super().__init__(title="Nuclide Research |||  CPM-CAST 2.2 Broadcast Deck")
        self.set_default_size(1340, 820)
        self.config_dir = config_dir
        self.ipc_sock = ipc_sock

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.engine = BroadcastMediaEngine(
            config_dir=config_dir,
            ipc_socket_path=ipc_sock,
            headless=False,
            on_state_change=self._schedule_refresh,
        )

        self._build_ui()
        self.connect("key-press-event", self._on_key_press)
        self.connect("destroy", self._on_destroy)

        self.engine.start()
        self._append_console("64K CP/M 2.2 BROADCAST OS  [CPM-CAST v1.0.0]\n")
        self._append_console("Z80 CPU + BDOS 2.2 + BIOS 0x40..0x4A linked to Media Engine.\n")
        self._append_console("Press F12 anytime for 1-frame Privacy Shield. Type HELP below.\n")
        self._refresh_ui(self.engine.snapshot())
        GLib.timeout_add(350, self._poll_ui)

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.get_style_context().add_class("deck-root")
        self.add(root)

        # Header masthead
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        hdr.get_style_context().add_class("deck-header")
        brand = Gtk.Label(label="Nuclide Research |||   CPM-CAST 2.2  (Z80 CP/M Broadcast OS)")
        brand.get_style_context().add_class("brand-title")
        brand.set_xalign(0)
        hdr.pack_start(brand, True, True, 0)

        self.lbl_status_pill = Gtk.Label(label="STANDBY")
        self.lbl_status_pill.get_style_context().add_class("badge-idle")
        hdr.pack_end(self.lbl_status_pill, False, False, 4)
        root.pack_start(hdr, False, False, 0)

        # Middle split: Live Preview + Right Control Rack
        mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        mid.set_margin_start(10)
        mid.set_margin_end(10)

        # Live video preview frame
        prev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        prev_frame = Gtk.AspectFrame(label=None, xalign=0.5, yalign=0.5, ratio=16.0 / 9.0, obey_child=False)
        prev_frame.set_shadow_type(Gtk.ShadowType.NONE)
        if self.engine.preview_sink is not None and hasattr(self.engine.preview_sink.props, "widget"):
            prev_widget = self.engine.preview_sink.props.widget
            prev_widget.set_size_request(760, 428)
            prev_frame.add(prev_widget)
        else:
            prev_frame.add(Gtk.Label(label="Live Preview Unavailable (Headless Sink)"))
        prev_box.pack_start(prev_frame, True, True, 0)

        # Telemetry bar under preview
        tele = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        tele.get_style_context().add_class("panel-card")
        self.lbl_fps = Gtk.Label(label="FPS: 0")
        self.lbl_kbps = Gtk.Label(label="KBPS: 0")
        self.lbl_pri = Gtk.Label(label="PRIMARY: --")
        self.lbl_bak = Gtk.Label(label="BACKUP: --")
        self.lbl_source = Gtk.Label(label="SOURCE: STANDBY")
        for w in (self.lbl_fps, self.lbl_kbps, self.lbl_pri, self.lbl_bak, self.lbl_source):
            w.get_style_context().add_class("metric-val")
            tele.pack_start(w, False, False, 4)
        prev_box.pack_start(tele, False, False, 0)
        mid.pack_start(prev_box, True, True, 0)

        # Right Control Rack
        rack = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        rack.set_size_request(390, -1)

        # 1. Privacy Shield & Capture card
        p_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        p_card.get_style_context().add_class("panel-card")
        t1 = Gtk.Label(label="MONO PRIVACY SHIELD & WAYLAND CAPTURE")
        t1.get_style_context().add_class("panel-title")
        t1.set_xalign(0)
        p_card.pack_start(t1, False, False, 0)

        self.btn_shield = Gtk.Button(label="PRIVACY SHIELD  [F12]")
        self.btn_shield.get_style_context().add_class("btn-shield")
        self.btn_shield.connect("clicked", lambda *_: self._run_cpm_async("SHIELD TOGGLE"))
        p_card.pack_start(self.btn_shield, False, False, 0)

        row_cap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_win = Gtk.Button(label="Pick Window / Workspace")
        btn_win.get_style_context().add_class("btn-subtle")
        btn_win.connect("clicked", lambda *_: self._run_cpm_async("WINDOW"))
        btn_aud = Gtk.Button(label="Mono Audit")
        btn_aud.get_style_context().add_class("btn-subtle")
        btn_aud.connect("clicked", lambda *_: self._run_cpm_async("AUDIT"))
        row_cap.pack_start(btn_win, True, True, 0)
        row_cap.pack_start(btn_aud, False, False, 0)
        p_card.pack_start(row_cap, False, False, 0)
        rack.pack_start(p_card, False, False, 0)

        # 2. 4-Mode Audio & Camera Mixer card
        m_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        m_card.get_style_context().add_class("panel-card")
        t2 = Gtk.Label(label="LUMEN AUDIO & CAMERA PIP MIXER")
        t2.get_style_context().add_class("panel-title")
        t2.set_xalign(0)
        m_card.pack_start(t2, False, False, 0)

        grid = Gtk.Grid(column_spacing=6, row_spacing=6)
        self.chk_mic = Gtk.CheckButton(label="Microphone")
        self.chk_desk = Gtk.CheckButton(label="Desktop / Zoe Audio")
        self.chk_cam = Gtk.CheckButton(label="Webcam PiP (HP HD)")
        self._syncing_checks = True
        self.chk_mic.set_active(True)
        self.chk_desk.set_active(True)
        self.chk_cam.set_active(False)
        self._syncing_checks = False

        self.chk_mic.connect("toggled", self._on_mic_toggled)
        self.chk_desk.connect("toggled", self._on_desk_toggled)
        self.chk_cam.connect("toggled", self._on_cam_toggled)

        grid.attach(self.chk_mic, 0, 0, 1, 1)
        grid.attach(self.chk_desk, 1, 0, 1, 1)
        grid.attach(self.chk_cam, 0, 1, 2, 1)
        m_card.pack_start(grid, False, False, 0)

        row_pre = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_sil = Gtk.Button(label="Silent Mode (All Off)")
        btn_sil.get_style_context().add_class("btn-subtle")
        btn_sil.connect("clicked", lambda *_: self._run_cpm_async("MIXER SILENT"))
        btn_all = Gtk.Button(label="All Inputs On")
        btn_all.get_style_context().add_class("btn-subtle")
        btn_all.connect("clicked", lambda *_: self._run_cpm_async("MIXER ALL"))
        row_pre.pack_start(btn_sil, True, True, 0)
        row_pre.pack_start(btn_all, True, True, 0)
        m_card.pack_start(row_pre, False, False, 0)

        self.vu_bar = Gtk.ProgressBar()
        self.vu_bar.set_show_text(True)
        self.vu_bar.set_text("AUDIO PEAK: -60 dB")
        m_card.pack_start(self.vu_bar, False, False, 0)
        rack.pack_start(m_card, False, False, 0)

        # 3. YouTube Live Dual-Path Ingest card
        y_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        y_card.get_style_context().add_class("panel-card")
        t3 = Gtk.Label(label="YOUTUBE PUBLIC LIVE (PRIMARY + BACKUP)")
        t3.get_style_context().add_class("panel-title")
        t3.set_xalign(0)
        y_card.pack_start(t3, False, False, 0)

        self.cmb_proto = Gtk.ComboBoxText()
        self.cmb_proto.append("rtmps", "RTMPS Dual (Primary + Backup, Standard YT Key)")
        self.cmb_proto.append("hls", "HLS HTTPS PUT Dual (copy=0+1, HLS YT Key)")
        self.cmb_proto.append("dual", "DUAL (Simultaneous HLS + RTMPS)")
        self.cmb_proto.set_active_id("rtmps")
        y_card.pack_start(self.cmb_proto, False, False, 0)

        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.ent_key = Gtk.Entry()
        self.ent_key.set_visibility(False)
        self.ent_key.set_placeholder_text("Paste YouTube Stream Key (stored 0600)")
        btn_save_key = Gtk.Button(label="Save Key")
        btn_save_key.get_style_context().add_class("btn-subtle")
        btn_save_key.connect("clicked", self._on_save_key)
        key_row.pack_start(self.ent_key, True, True, 0)
        key_row.pack_start(btn_save_key, False, False, 0)
        y_card.pack_start(key_row, False, False, 0)

        self.lbl_key_status = Gtk.Label(label=self._key_status_text())
        self.lbl_key_status.set_xalign(0)
        y_card.pack_start(self.lbl_key_status, False, False, 0)

        live_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_live = Gtk.Button(label="GO LIVE (PUBLIC)")
        self.btn_live.get_style_context().add_class("btn-live")
        self.btn_live.connect("clicked", self._on_go_live)
        self.btn_stop = Gtk.Button(label="STOP")
        self.btn_stop.get_style_context().add_class("btn-stop")
        self.btn_stop.connect("clicked", lambda *_: self._run_cpm_async("STOP"))
        self.btn_fail = Gtk.Button(label="Failover")
        self.btn_fail.get_style_context().add_class("btn-subtle")
        self.btn_fail.connect("clicked", lambda *_: self._run_cpm_async("YT FAILOVER"))
        live_row.pack_start(self.btn_live, True, True, 0)
        live_row.pack_start(self.btn_stop, False, False, 0)
        live_row.pack_start(self.btn_fail, False, False, 0)
        y_card.pack_start(live_row, False, False, 0)
        rack.pack_start(y_card, False, False, 0)

        mid.pack_start(rack, False, False, 0)
        root.pack_start(mid, True, True, 0)

        # Bottom Docked Authentic CP/M 2.2 A> Console
        con_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        con_card.get_style_context().add_class("panel-card")
        con_card.set_margin_start(10)
        con_card.set_margin_end(10)
        con_card.set_margin_bottom(10)

        sw = Gtk.ScrolledWindow()
        sw.set_min_content_height(150)
        self.txt_console = Gtk.TextView()
        self.txt_console.set_editable(False)
        self.txt_console.set_cursor_visible(False)
        self.txt_console.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.txt_console.get_style_context().add_class("console-view")
        sw.add(self.txt_console)
        con_card.pack_start(sw, True, True, 0)

        prompt_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        prompt_lbl = Gtk.Label(label="A>")
        self.ent_cpm = Gtk.Entry()
        self.ent_cpm.set_placeholder_text("CP/M 2.2 command (DIR, STATUS, WINDOW, LIVE RTMPS, LIVE HLS, SHIELD ON, MIXER ALL, AUDIT, HELP)")
        self.ent_cpm.connect("activate", self._on_cpm_enter)
        btn_run = Gtk.Button(label="RUN .COM")
        btn_run.get_style_context().add_class("btn-subtle")
        btn_run.connect("clicked", self._on_cpm_enter)
        prompt_row.pack_start(prompt_lbl, False, False, 2)
        prompt_row.pack_start(self.ent_cpm, True, True, 0)
        prompt_row.pack_start(btn_run, False, False, 0)
        con_card.pack_start(prompt_row, False, False, 0)
        root.pack_start(con_card, False, False, 0)

    def _key_status_text(self) -> str:
        st = key_vault_status(self.config_dir)
        if st["any_key_ready"]:
            for k in ("default", "rtmps", "hls"):
                if st["keys"][k]["present"]:
                    return f"Key Vault (0600): READY [{k}: {st['keys'][k]['masked']}]"
        return "Key Vault (0600): NOT SET (paste key above or run 'cpm-cast key set')"

    def _on_save_key(self, *_args) -> None:
        raw = self.ent_key.get_text().strip()
        if not raw:
            self._append_console("KEY VAULT: enter a stream key first.\n")
            return
        proto = self.cmb_proto.get_active_id() or "rtmps"
        kind = "hls" if proto == "hls" else "default"
        save_stream_key(raw, kind=kind, config_dir=self.config_dir)
        self.ent_key.set_text("")
        self.lbl_key_status.set_text(self._key_status_text())
        self._append_console(f"KEY VAULT: saved ({kind}) with mode 0600 (never displayed or passed via argv).\n")

    def _on_go_live(self, *_args) -> None:
        proto = (self.cmb_proto.get_active_id() or "rtmps").upper()
        self._run_cpm_async(f"LIVE {proto}")

    def _on_mic_toggled(self, btn: Gtk.CheckButton) -> None:
        if not self._syncing_checks:
            self._run_cpm_async("MIXER MIC ON" if btn.get_active() else "MIXER MIC OFF")

    def _on_desk_toggled(self, btn: Gtk.CheckButton) -> None:
        if not self._syncing_checks:
            self._run_cpm_async("MIXER DESK ON" if btn.get_active() else "MIXER DESK OFF")

    def _on_cam_toggled(self, btn: Gtk.CheckButton) -> None:
        if not self._syncing_checks:
            self._run_cpm_async("MIXER CAM ON" if btn.get_active() else "MIXER CAM OFF")

    def _on_cpm_enter(self, *_args) -> None:
        cmd = self.ent_cpm.get_text().strip()
        if not cmd:
            return
        self.ent_cpm.set_text("")
        self._run_cpm_async(cmd)

    def _on_key_press(self, _w, ev: Gdk.EventKey) -> bool:
        if ev.keyval == Gdk.KEY_F12:
            self._run_cpm_async("SHIELD TOGGLE")
            return True
        return False

    def _run_cpm_async(self, cmdline: str) -> None:
        self._append_console(f"A>{cmdline}\n")

        def worker():
            try:
                res = exec_cpm_command(cmdline, ipc_sock=self.ipc_sock)
                out = res.get("output", "")
                meta = f"[Z80 steps={res.get('steps', 0)} cycles={res.get('cycles', 0)}]\n"
                GLib.idle_add(self._append_console, out + meta)
            except Exception as exc:
                GLib.idle_add(self._append_console, f"CP/M ERROR: {exc}\n")

        threading.Thread(target=worker, daemon=True).start()

    def _append_console(self, text: str) -> bool:
        buf = self.txt_console.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        mark = buf.create_mark(None, buf.get_end_iter(), False)
        self.txt_console.scroll_to_mark(mark, 0.0, True, 0.0, 1.0)
        return False

    def _schedule_refresh(self, snap: Dict[str, Any]) -> None:
        GLib.idle_add(self._refresh_ui, snap)

    def _poll_ui(self) -> bool:
        self._refresh_ui(self.engine.snapshot())
        return True

    def _refresh_ui(self, snap: Dict[str, Any]) -> bool:
        self.lbl_fps.set_text(f"FPS: {snap['fps']}")
        self.lbl_kbps.set_text(f"KBPS: {snap['kbps']}")
        self.lbl_pri.set_text(f"PRI: {'OK' if snap['primary_ok'] else snap['primary_status']}")
        self.lbl_bak.set_text(f"BAK: {'OK' if snap['backup_ok'] else snap['backup_status']}")
        self.lbl_source.set_text(f"SRC: {snap['screen_label'][:36]}")

        if snap["live"]:
            self.lbl_status_pill.set_text(f"LIVE [{snap['transport_mode'].upper()}]  {snap['uptime_sec']}s")
        elif snap["shield"]:
            self.lbl_status_pill.set_text("SHIELD ENGAGED")
        else:
            self.lbl_status_pill.set_text("STANDBY")

        sc = self.btn_shield.get_style_context()
        if snap["shield"]:
            self.btn_shield.set_label("SHIELD ACTIVE | CLICK OR F12 TO RESUME")
            sc.remove_class("btn-shield")
            sc.add_class("btn-shield-active")
        else:
            self.btn_shield.set_label("PRIVACY SHIELD  [F12]")
            sc.remove_class("btn-shield-active")
            sc.add_class("btn-shield")

        self._syncing_checks = True
        self.chk_mic.set_active(bool(snap["mic"]))
        self.chk_desk.set_active(bool(snap["desktop"]))
        self.chk_cam.set_active(bool(snap["camera"]))
        self._syncing_checks = False

        self.vu_bar.set_fraction(max(0.0, min(1.0, snap["audio_peak"] / 100.0)))
        self.vu_bar.set_text(f"AUDIO PEAK: {snap['audio_peak_db']:.1f} dB ({snap['audio_peak']}%)")
        return False

    def _on_destroy(self, *_args) -> None:
        self.engine.stop()
        Gtk.main_quit()


def run_deck(config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
    win = BroadcastDeckWindow(config_dir=config_dir, ipc_sock=ipc_sock)
    win.show_all()
    Gtk.main()
