"""BetterConnect v2.2 Native Desktop App (com.nuclide.betterconnect) powered by GTK3 + WebKit2GTK 4.1."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2  # noqa: E402

from .config import CONFIG_DIR, DEFAULT_IPC_SOCK
from .cpm_bridge import REPO_ROOT, exec_cpm_command
from .media_engine import BroadcastMediaEngine
from .studio_server import BetterConnectStudioServer


APP_ID = "com.nuclide.betterconnect"
ICON_PATH = REPO_ROOT / "assets" / "com.nuclide.betterconnect.svg"


class BetterConnectWindow(Gtk.ApplicationWindow):
    def __init__(
        self,
        application: Optional[Gtk.Application] = None,
        config_dir: Path = CONFIG_DIR,
        ipc_sock: str = DEFAULT_IPC_SOCK,
    ) -> None:
        super().__init__(
            application=application,
            title="BetterConnect · Nuclide Research |||",
        )
        self.set_default_size(1400, 860)
        self.set_wmclass(APP_ID, "BetterConnect")
        if ICON_PATH.exists():
            try:
                self.set_icon_from_file(str(ICON_PATH))
            except Exception:
                pass

        self._shutdown_lock = threading.Lock()
        self._closed = False
        self.ipc_sock = ipc_sock
        self.engine = BroadcastMediaEngine(
            config_dir=config_dir,
            ipc_socket_path=ipc_sock,
            headless=False,
            enable_mjpeg_preview=True,
        )
        self.server = BetterConnectStudioServer(
            engine=self.engine,
            config_dir=config_dir,
            ipc_sock=ipc_sock,
        )

        self.engine.start()
        self.server.start(auto_probe=True)

        settings = WebKit2.Settings()
        settings.set_enable_javascript(True)
        settings.set_enable_developer_extras(False)
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ON_DEMAND)

        self.webview = WebKit2.WebView.new_with_settings(settings)
        # Pure Obsidian #000000 background before first paint (zero white flash!)
        bg = Gdk.RGBA()
        bg.parse("#000000")
        self.webview.set_background_color(bg)
        self.webview.load_uri(self.server.url)
        self.add(self.webview)

        self.connect("key-press-event", self._on_key_press)
        self.connect("delete-event", self._on_delete_event)
        self.connect("destroy", self._on_destroy)

    def _on_key_press(self, _w, ev: Gdk.EventKey) -> bool:
        if ev.keyval == Gdk.KEY_F12:
            threading.Thread(
                target=lambda: exec_cpm_command("SHIELD TOGGLE", ipc_sock=self.ipc_sock),
                daemon=True,
            ).start()
            return True
        return False

    def shutdown_resources(self) -> None:
        with self._shutdown_lock:
            if self._closed:
                return
            self._closed = True
        try:
            if self.webview is not None:
                self.webview.stop_loading()
        except Exception:
            pass
        try:
            self.server.stop()
        except Exception:
            pass
        try:
            self.engine.stop()
        except Exception:
            pass

    def _on_delete_event(self, *_args) -> bool:
        self.shutdown_resources()
        return False

    def _on_destroy(self, *_args) -> None:
        self.shutdown_resources()
        app = self.get_application()
        if app is not None and getattr(app, "window", None) is self:
            app.window = None


class BetterConnectApplication(Gtk.Application):
    def __init__(self, config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.config_dir = config_dir
        self.ipc_sock = ipc_sock
        self.window: Optional[BetterConnectWindow] = None

    def do_activate(self) -> None:
        GLib.set_prgname(APP_ID)
        GLib.set_application_name("BetterConnect")
        if self.window is None:
            self.window = BetterConnectWindow(
                application=self,
                config_dir=self.config_dir,
                ipc_sock=self.ipc_sock,
            )
            self.window.show_all()
        else:
            self.window.present()

    def do_shutdown(self) -> None:
        if self.window is not None:
            self.window.shutdown_resources()
            self.window = None
        Gtk.Application.do_shutdown(self)


def run_deck(config_dir: Path = CONFIG_DIR, ipc_sock: str = DEFAULT_IPC_SOCK) -> None:
    app = BetterConnectApplication(config_dir=config_dir, ipc_sock=ipc_sock)
    app.run([])
