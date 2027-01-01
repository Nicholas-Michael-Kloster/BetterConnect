"""Native Wayland org.freedesktop.portal.ScreenCast picker with PersistMode=2 restore token."""

from __future__ import annotations

import os
import secrets
import threading
from dataclasses import dataclass
from typing import Optional, Tuple

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .config import CONFIG_DIR, load_portal_restore_token, save_portal_restore_token


PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_IFACE = "org.freedesktop.portal.ScreenCast"
REQ_IFACE = "org.freedesktop.portal.Request"


@dataclass
class ScreenCastGrant:
    pipewire_fd: int
    node_id: int
    width: int
    height: int
    source_type: int
    session_handle: str
    restore_token: str


class WaylandScreenCastPortal:
    """Requests Wayland Window/Monitor PipeWire ScreenCast grants via xdg-desktop-portal."""

    def __init__(self, config_dir=CONFIG_DIR) -> None:
        self.config_dir = config_dir
        self._bus: Optional[Gio.DBusConnection] = None
        self._grant: Optional[ScreenCastGrant] = None

    def _get_bus(self) -> Gio.DBusConnection:
        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._bus

    def _sender_token(self) -> str:
        name = self._get_bus().get_unique_name()
        return name.lstrip(":").replace(".", "_")

    def _portal_request(
        self,
        method: str,
        params: GLib.Variant,
        timeout_sec: float = 90.0,
    ) -> Tuple[int, dict]:
        bus = self._get_bus()
        tok = f"cpmcast_{secrets.token_hex(6)}"
        expected_path = f"/org/freedesktop/portal/desktop/request/{self._sender_token()}/{tok}"

        # Inject handle_token into last dict element of params
        unpacked = list(params.unpack())
        if unpacked and isinstance(unpacked[-1], dict):
            unpacked[-1]["handle_token"] = tok

        done = threading.Event()
        result_box = {"code": -1, "results": {}}

        def on_signal(_conn, _sender, _obj_path, _iface, _sig, parameters):
            code, res_dict = parameters.unpack()
            result_box["code"] = int(code)
            result_box["results"] = res_dict
            done.set()

        sub_id = bus.signal_subscribe(
            PORTAL_BUS,
            REQ_IFACE,
            "Response",
            expected_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_signal,
        )

        # Build typed GVariant matching exact portal method signature
        if method == "CreateSession":
            v_opts = {k: self._to_variant(v) for k, v in unpacked[0].items()}
            call_params = GLib.Variant("(a{sv})", (v_opts,))
        elif method == "SelectSources":
            v_opts = {k: self._to_variant(v) for k, v in unpacked[1].items()}
            call_params = GLib.Variant("(oa{sv})", (unpacked[0], v_opts))
        elif method == "Start":
            v_opts = {k: self._to_variant(v) for k, v in unpacked[2].items()}
            call_params = GLib.Variant("(osa{sv})", (unpacked[0], unpacked[1], v_opts))
        else:
            bus.signal_unsubscribe(sub_id)
            raise ValueError(f"Unsupported portal method: {method}")

        try:
            res = bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                PORTAL_IFACE,
                method,
                call_params,
                None,
                Gio.DBusCallFlags.NONE,
                15000,
                None,
            )
            actual_path = res.unpack()[0]
            if actual_path != expected_path:
                bus.signal_unsubscribe(sub_id)
                sub_id = bus.signal_subscribe(
                    PORTAL_BUS,
                    REQ_IFACE,
                    "Response",
                    actual_path,
                    None,
                    Gio.DBusSignalFlags.NO_MATCH_RULE,
                    on_signal,
                )

            # Pump GLib main context if called on main loop thread, or wait on event
            ctx = GLib.MainContext.default()
            deadline = GLib.get_monotonic_time() + int(timeout_sec * 1_000_000)
            while not done.is_set() and GLib.get_monotonic_time() < deadline:
                if ctx.is_owner():
                    ctx.iteration(False)
                done.wait(0.02)
        finally:
            bus.signal_unsubscribe(sub_id)

        return result_box["code"], result_box["results"]

    @staticmethod
    def _to_variant(val) -> GLib.Variant:
        if isinstance(val, GLib.Variant):
            return val
        if isinstance(val, bool):
            return GLib.Variant("b", val)
        if isinstance(val, int):
            return GLib.Variant("u", val)
        if isinstance(val, str):
            return GLib.Variant("s", val)
        raise TypeError(f"Unsupported portal option type: {type(val)}")

    def _close_session_handle(self, session_handle: str) -> None:
        if not session_handle:
            return
        try:
            if self._bus is not None:
                self._bus.call_sync(
                    PORTAL_BUS,
                    session_handle,
                    "org.freedesktop.portal.Session",
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
        except Exception:
            pass

    def close_grant(self, grant: Optional[ScreenCastGrant]) -> None:
        if grant is None:
            return
        try:
            os.close(grant.pipewire_fd)
        except OSError:
            pass
        self._close_session_handle(grant.session_handle)
        if self._grant is grant:
            self._grant = None

    def pick_source(
        self,
        allow_monitor: bool = True,
        allow_window: bool = True,
        use_restore: bool = True,
        close_previous: bool = True,
    ) -> ScreenCastGrant:
        """Open native GNOME Wayland picker for Window and/or Monitor ScreenCast.

        Preserves any active grant if the new portal request is cancelled or fails.
        """
        prev_grant = self._grant
        session_tok = f"cpmcast_sess_{secrets.token_hex(6)}"
        code, res = self._portal_request(
            "CreateSession",
            GLib.Variant("(a{sv})", ({"session_handle_token": GLib.Variant("s", session_tok)},)),
        )
        if code != 0 or "session_handle" not in res:
            raise RuntimeError(f"Wayland ScreenCast CreateSession failed (code={code})")
        session_handle = str(res["session_handle"])

        try:
            types = (1 if allow_monitor else 0) | (2 if allow_window else 0)
            if types == 0:
                types = 2
            sel_opts = {
                "types": GLib.Variant("u", types),
                "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", 2),   # Embedded cursor
                "persist_mode": GLib.Variant("u", 2),  # Persistent restore token
            }
            if use_restore:
                prev_tok = load_portal_restore_token(self.config_dir)
                if prev_tok:
                    sel_opts["restore_token"] = GLib.Variant("s", prev_tok)

            code, _ = self._portal_request(
                "SelectSources",
                GLib.Variant("(oa{sv})", (session_handle, sel_opts)),
            )
            if code != 0:
                raise RuntimeError(f"Wayland ScreenCast SelectSources cancelled/failed (code={code})")

            code, start_res = self._portal_request(
                "Start",
                GLib.Variant("(osa{sv})", (session_handle, "", {})),
                timeout_sec=120.0,
            )
            if code != 0:
                raise RuntimeError(f"Wayland ScreenCast Start cancelled/failed (code={code})")

            streams = start_res.get("streams") or []
            if not streams:
                raise RuntimeError("Wayland ScreenCast returned zero streams")
            node_id, sprops = streams[0]
            size = sprops.get("size") or (1920, 1080)
            source_type = int(sprops.get("source_type", 2))
            new_tok = str(start_res.get("restore_token", ""))
            if new_tok:
                save_portal_restore_token(new_tok, self.config_dir)

            bus = self._get_bus()
            fd_list = Gio.UnixFDList.new()
            res_var, out_fds = bus.call_with_unix_fd_list_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                PORTAL_IFACE,
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (session_handle, {})),
                None,
                Gio.DBusCallFlags.NONE,
                10000,
                fd_list,
                None,
            )
            fd_idx = int(res_var.unpack()[0])
            fds = list(out_fds.steal_fds()) if out_fds is not None else []
            if fd_idx < 0 or fd_idx >= len(fds):
                for extra_fd in fds:
                    try:
                        os.close(extra_fd)
                    except OSError:
                        pass
                raise RuntimeError(
                    f"Wayland ScreenCast OpenPipeWireRemote invalid fd index {fd_idx} (count={len(fds)})"
                )
            pw_fd = fds[fd_idx]
            for i, extra_fd in enumerate(fds):
                if i != fd_idx:
                    try:
                        os.close(extra_fd)
                    except OSError:
                        pass
        except Exception:
            self._close_session_handle(session_handle)
            raise

        new_grant = ScreenCastGrant(
            pipewire_fd=pw_fd,
            node_id=int(node_id),
            width=int(size[0]),
            height=int(size[1]),
            source_type=source_type,
            session_handle=session_handle,
            restore_token=new_tok,
        )
        self._grant = new_grant
        if close_previous and prev_grant is not None:
            self.close_grant(prev_grant)
        return new_grant

    @property
    def current_grant(self) -> Optional[ScreenCastGrant]:
        return self._grant

    def close(self) -> None:
        self.close_grant(self._grant)
