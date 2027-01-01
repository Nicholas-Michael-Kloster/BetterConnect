"""BetterConnect: Native GTK3/Cairo Desktop Application (com.nuclide.betterconnect) powered by CPM-CAST 2.2."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from .config import CONFIG_DIR, DEFAULT_IPC_SOCK, key_vault_status, save_stream_key
from .cpm_bridge import REPO_ROOT, exec_cpm_command
from .media_engine import BroadcastMediaEngine
from .preflight import run_youtube_preflight


APP_ID = "com.nuclide.betterconnect"
ICON_PATH = REPO_ROOT / "assets" / "com.nuclide.betterconnect.svg"

CSS = b"""
window, .deck-root {
    background-color: #0b0b0d;
    color: #f8fafc;
    font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace;
}
.deck-header {
    background-color: #111217;
    border-bottom: 2px solid #2563eb;
    padding: 10px 16px;
}
.brand-title {
    font-size: 17px;
    font-weight: 800;
    color: #f8fafc;
}
.brand-sub {
    font-size: 11px;
    color: #94a3b8;
}
.ready-strip {
    background-color: #0e1017;
    border-bottom: 1px solid #1e2230;
    padding: 6px 16px;
}
.step-pill {
    background-color: #161925;
    border: 1px solid #282e42;
    border-radius: 12px;
    padding: 4px 10px;
    font-size: 11px;
    color: #cbd5e1;
}
.step-pill-ok {
    background-color: #0e241d;
    border: 1px solid #10b981;
    border-radius: 12px;
    padding: 4px 10px;
    font-size: 11px;
    font-weight: 700;
    color: #34d399;
}
.panel-card {
    background-color: #12131a;
    border: 1px solid #232635;
    border-radius: 8px;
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
    font-weight: 800;
    border-radius: 6px;
    padding: 10px 14px;
}
.btn-stop {
    background-image: none;
    background-color: #1f2433;
    color: #e2e8f0;
    border: 1px solid #3b4259;
    border-radius: 6px;
    padding: 10px 12px;
}
.btn-shield {
    background-image: none;
    background-color: #ec4899;
    color: #0b0b0d;
    font-weight: 800;
    border-radius: 6px;
    padding: 10px 14px;
}
.btn-shield-active {
    background-image: none;
    background-color: #f43f5e;
    color: #ffffff;
    font-weight: 800;
    border: 2px solid #ffffff;
    border-radius: 6px;
    padding: 10px 14px;
}
.btn-subtle {
    background-image: none;
    background-color: #181a24;
    color: #e2e8f0;
    border: 1px solid #2e3347;
    border-radius: 6px;
    padding: 7px 10px;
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
    border-radius: 6px;
    padding: 7px 10px;
}
.metric-val {
    font-size: 12px;
    font-weight: 700;
    color: #f8fafc;
}
.preflight-text {
    font-size: 11px;
    color: #93c5fd;
}
.badge-live { color: #f472b6; font-weight: 800; }
.badge-ok { color: #34d399; font-weight: 700; }
.badge-idle { color: #94a3b8; font-weight: 700; }
"""


class BroadcastDeckWindow(Gtk.ApplicationWindow):
    def __init__(
        self,
        application: Optional[Gtk.Application] = None,
        config_dir: Path = CONFIG_DIR,
        ipc_sock: str = DEFAULT_IPC_SOCK,
    ) -> None:
        super().__init__(
            application=application,
            title="BetterConnect | Nuclide Research |||",
        )
        self.set_default_size(1360, 850)
        self.set_wmclass(APP_ID, "BetterConnect")
        if ICON_PATH.exists():
            try:
                self.set_icon_from_file(str(ICON_PATH))
            except Exception:
                pass

        self.config_dir = config_dir
        self.ipc_sock = ipc_sock
        self._preflight_ok = False
        self._preflight_summary = "Probing YouTube Primary + Backup ingest servers..."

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
        self._append_console("BetterConnect v1.0.0  [Nuclide Research |||]\n")
        self._append_console("Engine: 64K Z80 CP/M 2.2 Kernel + BIOS 0x40..0x4A + Locked 1080p30 I420\n")
        self._append_console("Press F12 anytime for 1-frame Privacy Shield. Type HELP for Drive A: .COM commands.\n")
        self._refresh_ui(self.engine.snapshot())
        self._run_preflight_async()
        GLib.timeout_add(350, self._poll_ui)

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.get_style_context().add_class("deck-root")
        self.add(root)

        # Masthead
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        hdr.get_style_context().add_class("deck-header")

        brand_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        brand = Gtk.Label(label="BetterConnect")
        brand.get_style_context().add_class("brand-title")
        brand.set_xalign(0)
        sub = Gtk.Label(label="Nuclide Research |||   Active-Active YouTube Live Engine (CP/M 2.2 Kernel)")
        sub.get_style_context().add_class("brand-sub")
        sub.set_xalign(0)
        brand_box.pack_start(brand, False, False, 0)
        brand_box.pack_start(sub, False, False, 0)
        hdr.pack_start(brand_box, True, True, 0)

        btn_cpm_tog = Gtk.ToggleButton(label="CP/M A> Console")
        btn_cpm_tog.set_active(True)
        btn_cpm_tog.get_style_context().add_class("btn-subtle")
        btn_cpm_tog.connect("toggled", self._on_toggle_console)
        hdr.pack_end(btn_cpm_tog, False, False, 4)

        self.lbl_status_pill = Gtk.Label(label="STANDBY")
        self.lbl_status_pill.get_style_context().add_class("badge-idle")
        hdr.pack_end(self.lbl_status_pill, False, False, 10)
        root.pack_start(hdr, False, False, 0)

        # Guided 3-Step Connect Readiness Strip
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        strip.get_style_context().add_class("ready-strip")
        self.pill_step1 = Gtk.Label(label="1. Source: Standby Canvas")
        self.pill_step2 = Gtk.Label(label="2. YouTube Key: Not Set")
        self.pill_step3 = Gtk.Label(label="3. YouTube Ingest: Probing...")
        for p in (self.pill_step1, self.pill_step2, self.pill_step3):
            p.get_style_context().add_class("step-pill")
            strip.pack_start(p, False, False, 0)

        btn_probe = Gtk.Button(label="Test Connection")
        btn_probe.get_style_context().add_class("btn-subtle")
        btn_probe.connect("clicked", lambda *_: self._run_preflight_async())
        strip.pack_end(btn_probe, False, False, 0)

        btn_studio = Gtk.Button(label="Open YouTube Studio")
        btn_studio.get_style_context().add_class("btn-subtle")
        btn_studio.connect("clicked", self._on_open_youtube_studio)
        strip.pack_end(btn_studio, False, False, 4)
        root.pack_start(strip, False, False, 0)

        # Body content
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.set_margin_top(10)
        body.set_margin_start(10)
        body.set_margin_end(10)
        body.set_margin_bottom(10)
        root.pack_start(body, True, True, 0)

        # Middle split: Live Preview + Right Control Rack
        mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        prev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        prev_frame = Gtk.AspectFrame(label=None, xalign=0.5, yalign=0.5, ratio=16.0 / 9.0, obey_child=False)
        prev_frame.set_shadow_type(Gtk.ShadowType.NONE)
        if self.engine.preview_sink is not None and hasattr(self.engine.preview_sink.props, "widget"):
            prev_widget = self.engine.preview_sink.props.widget
            prev_widget.set_size_request(760, 428)
            prev_frame.add(prev_widget)
        else:
            prev_frame.add(Gtk.Label(label="Live Preview Unavailable (Headless Sink)"))
        prev_box.pack_start(prev_frame, True, True, 0)

        tele = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        tele.get_style_context().add_class("panel-card")
        self.lbl_fps = Gtk.Label(label="FPS: 0")
        self.lbl_kbps = Gtk.Label(label="KBPS: 0")
        self.lbl_pri = Gtk.Label(label="PRIMARY: --")
        self.lbl_bak = Gtk.Label(label="BACKUP: --")
        self.lbl_source = Gtk.Label(label="SOURCE: STANDBY")
        for w in (self.lbl_fps, self.lbl_kbps, self.lbl_pri, self.lbl_bak, self.lbl_source):
            w.get_style_context().add_class("metric-val")
            tele.pack_start(w, False, False, 2)
        prev_box.pack_start(tele, False, False, 0)
        mid.pack_start(prev_box, True, True, 0)

        # Right Control Rack
        rack = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        rack.set_size_request(410, -1)

        # 1. Privacy Shield & Capture card
        p_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        p_card.get_style_context().add_class("panel-card")
        t1 = Gtk.Label(label="PRIVACY SHIELD & WAYLAND CAPTURE")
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
        btn_aud = Gtk.Button(label="Privacy Audit")
        btn_aud.get_style_context().add_class("btn-subtle")
        btn_aud.connect("clicked", lambda *_: self._run_cpm_async("AUDIT"))
        row_cap.pack_start(btn_win, True, True, 0)
        row_cap.pack_start(btn_aud, False, False, 0)
        p_card.pack_start(row_cap, False, False, 0)
        rack.pack_start(p_card, False, False, 0)

        # 2. 4-Mode Audio & Camera Mixer card
        m_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        m_card.get_style_context().add_class("panel-card")
        t2 = Gtk.Label(label="AUDIO & CAMERA PIP MIXER")
        t2.get_style_context().add_class("panel-title")
        t2.set_xalign(0)
        m_card.pack_start(t2, False, False, 0)

        grid = Gtk.Grid(column_spacing=8, row_spacing=6)
        self.chk_mic = Gtk.CheckButton(label="Microphone")
        self.chk_desk = Gtk.CheckButton(label="Desktop / Zoe Audio")
        self.chk_cam = Gtk.CheckButton(label="Webcam PiP (HP HD Camera)")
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
        btn_sil = Gtk.Button(label="Silent Mode")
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

        # 3. YouTube Live Dual-Path Connection card
        y_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        y_card.get_style_context().add_class("panel-card")
        t3 = Gtk.Label(label="YOUTUBE LIVE DUAL-PATH CONNECT")
        t3.get_style_context().add_class("panel-title")
        t3.set_xalign(0)
        y_card.pack_start(t3, False, False, 0)

        self.lbl_preflight = Gtk.Label(label=self._preflight_summary)
        self.lbl_preflight.get_style_context().add_class("preflight-text")
        self.lbl_preflight.set_xalign(0)
        self.lbl_preflight.set_line_wrap(True)
        y_card.pack_start(self.lbl_preflight, False, False, 0)

        self.cmb_proto = Gtk.ComboBoxText()
        self.cmb_proto.append("rtmps", "RTMPS Dual (Primary + Backup, Standard YT Key)")
        self.cmb_proto.append("hls", "HLS HTTPS PUT Dual (copy=0+1, HLS YT Key)")
        self.cmb_proto.append("dual", "DUAL (Simultaneous HLS + RTMPS)")
        self.cmb_proto.set_active_id("rtmps")
        y_card.pack_start(self.cmb_proto, False, False, 0)

        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.ent_key = Gtk.Entry()
        self.ent_key.set_visibility(False)
        self.ent_key.set_placeholder_text("Paste YouTube Stream Key (0600 Vault)")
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
        body.pack_start(mid, True, True, 0)

        # Bottom Docked Authentic CP/M 2.2 A> Console (collapsible)
        self.con_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.con_card.get_style_context().add_class("panel-card")

        sw = Gtk.ScrolledWindow()
        sw.set_min_content_height(135)
        self.txt_console = Gtk.TextView()
        self.txt_console.set_editable(False)
        self.txt_console.set_cursor_visible(False)
        self.txt_console.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.txt_console.get_style_context().add_class("console-view")
        sw.add(self.txt_console)
        self.con_card.pack_start(sw, True, True, 0)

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
        self.con_card.pack_start(prompt_row, False, False, 0)
        body.pack_start(self.con_card, False, False, 0)

    def _on_toggle_console(self, btn: Gtk.ToggleButton) -> None:
        self.con_card.set_visible(btn.get_active())

    def _on_open_youtube_studio(self, *_args) -> None:
        try:
            Gtk.show_uri_on_window(self, "https://studio.youtube.com/", Gdk.CURRENT_TIME)
            self._append_console("Opened YouTube Studio in browser to copy Stream Key.\n")
        except Exception as exc:
            self._append_console(f"Open https://studio.youtube.com/ manually ({exc}).\n")

    def _run_preflight_async(self) -> None:
        self.pill_step3.set_text("3. YouTube Ingest: Probing...")
        self.lbl_preflight.set_text("Probing YouTube Primary + Backup RTMPS & HLS TLS endpoints...")

        def worker():
            res = run_youtube_preflight(timeout_sec=3.5)
            GLib.idle_add(self._apply_preflight, res)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_preflight(self, res: Dict[str, Any]) -> bool:
        eps = {e["key"]: e for e in res["endpoints"]}
        rp = eps["rtmps_primary"]
        rb = eps["rtmps_backup"]
        hp = eps["hls_primary"]
        hb = eps["hls_backup"]
        self._preflight_ok = bool(res["rtmps_dual_ok"] or res["hls_dual_ok"])
        summary = (
            f"RTMPS Pri: {'OK ' + str(rp['rtt_ms']) + 'ms' if rp['ok'] else 'ERR'}  |  "
            f"Bak: {'OK ' + str(rb['rtt_ms']) + 'ms' if rb['ok'] else 'ERR'}\n"
            f"HLS   Pri: {'OK ' + str(hp['rtt_ms']) + 'ms' if hp['ok'] else 'ERR'}  |  "
            f"Bak: {'OK ' + str(hb['rtt_ms']) + 'ms' if hb['ok'] else 'ERR'}\n"
            f"Status: {res['recommendation']}"
        )
        self._preflight_summary = summary
        self.lbl_preflight.set_text(summary)
        self._set_pill_state(
            self.pill_step3,
            f"3. YouTube Ingest: Ready ({res['avg_rtt_ms']}ms)" if self._preflight_ok else "3. YouTube Ingest: Offline",
            self._preflight_ok,
        )
        self._append_console(f"PREFLIGHT: {res['recommendation']} (avg RTT {res['avg_rtt_ms']} ms)\n")
        return False

    @staticmethod
    def _set_pill_state(lbl: Gtk.Label, text: str, ok: bool) -> None:
        lbl.set_text(text)
        sc = lbl.get_style_context()
        if ok:
            sc.remove_class("step-pill")
            sc.add_class("step-pill-ok")
        else:
            sc.remove_class("step-pill-ok")
            sc.add_class("step-pill")

    def _key_status_text(self) -> str:
        st = key_vault_status(self.config_dir)
        if st["any_key_ready"]:
            for k in ("default", "rtmps", "hls"):
                if st["keys"][k]["present"]:
                    return f"Key Vault (0600): READY [{k}: {st['keys'][k]['masked']}]"
        return "Key Vault (0600): NOT SET (paste key above or run 'betterconnect key set')"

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
        self._refresh_ui(self.engine.snapshot())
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
        self.lbl_source.set_text(f"SRC: {snap['screen_label'][:34]}")

        # Update 3-step readiness pills
        self._set_pill_state(
            self.pill_step1,
            "1. Source: Window Attached" if snap["screen_attached"] else "1. Source: Pick Window",
            bool(snap["screen_attached"]),
        )
        key_ok = key_vault_status(self.config_dir)["any_key_ready"]
        self._set_pill_state(
            self.pill_step2,
            "2. YouTube Key: Ready (0600)" if key_ok else "2. YouTube Key: Paste Key",
            key_ok,
        )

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


class BetterConnectApplication(Gtk.Application):
    def __init__(self, config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.config_dir = config_dir
        self.ipc_sock = ipc_sock
        self.window: Optional[BroadcastDeckWindow] = None

    def do_activate(self) -> None:
        GLib.set_prgname(APP_ID)
        GLib.set_application_name("BetterConnect")
        if self.window is None:
            self.window = BroadcastDeckWindow(
                application=self,
                config_dir=self.config_dir,
                ipc_sock=self.ipc_sock,
            )
            self.window.show_all()
        else:
            self.window.present()


def run_deck(config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
    app = BetterConnectApplication(config_dir=config_dir, ipc_sock=ipc_sock)
    app.run([])
