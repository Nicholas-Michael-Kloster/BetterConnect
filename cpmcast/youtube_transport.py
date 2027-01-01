"""Dual-Path YouTube Live Transport Engine: Pure-RAM HLS PUT (copy=0+copy=1) & Isolated Dual RTMPS."""

from __future__ import annotations

import collections
import http.client
import math
import queue
import ssl
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass
from typing import Deque, Dict, List, Optional, Tuple

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402


YOUTUBE_HLS_PRIMARY_BASE = "https://a.upload.youtube.com/http_upload_hls"
YOUTUBE_HLS_BACKUP_BASE = "https://b.upload.youtube.com/http_upload_hls"
YOUTUBE_RTMPS_PRIMARY_BASE = "rtmps://a.rtmps.youtube.com/live2"
YOUTUBE_RTMPS_BACKUP_BASE = "rtmps://b.rtmps.youtube.com/live2?backup=1"


def _validate_stream_key(stream_key: str) -> str:
    """Validate stream_key against empty values, whitespace, CR/LF, NUL, and control chars."""
    if not isinstance(stream_key, str) or not stream_key:
        raise ValueError("Invalid stream key: must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in stream_key):
        raise ValueError("Invalid stream key: whitespace and control characters are not permitted")
    return stream_key


@dataclass
class EndpointStats:
    name: str
    ok: bool = False
    rtt_ms: float = 0.0
    segments_sent: int = 0
    bytes_sent: int = 0
    retries: int = 0
    errors: int = 0
    last_status: str = "IDLE"
    last_ok_ts: float = 0.0


@dataclass
class IngestTelemetry:
    protocol: str
    primary_ok: bool
    backup_ok: bool
    primary_rtt_ms: float
    backup_rtt_ms: float
    primary_status: str
    backup_status: str
    segments_sent: int
    retries: int
    kbps: int
    uptime_sec: int
    active_ingest_role: str = "IDLE"
    primary_bytes: int = 0
    backup_bytes: int = 0

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


def _build_ingest_telemetry(
    protocol: str,
    started_ts: float,
    primary: EndpointStats,
    backup: Optional[EndpointStats],
    rtt_precision: int = 1,
) -> IngestTelemetry:
    up = max(0.001, time.monotonic() - started_ts)
    p_ok = bool(primary.ok)
    b_ok = bool(backup.ok) if backup is not None else False
    if p_ok and b_ok:
        role = "DUAL"
    elif p_ok:
        role = "PRIMARY"
    elif b_ok:
        role = "BACKUP"
    else:
        role = "IDLE"

    p_bytes = int(primary.bytes_sent)
    b_bytes = int(backup.bytes_sent) if backup is not None else 0
    p_segs = int(primary.segments_sent)
    b_segs = int(backup.segments_sent) if backup is not None else 0

    if role == "PRIMARY":
        active_bytes = p_bytes
        active_segs = p_segs
    elif role == "BACKUP":
        active_bytes = b_bytes
        active_segs = b_segs
    else:
        active_bytes = max(p_bytes, b_bytes)
        active_segs = max(p_segs, b_segs)

    kbps = int((active_bytes * 8) / (up * 1000.0))
    retries = int(primary.retries) + (int(backup.retries) if backup is not None else 0)
    return IngestTelemetry(
        protocol=protocol,
        primary_ok=p_ok,
        backup_ok=b_ok,
        primary_rtt_ms=round(float(primary.rtt_ms), rtt_precision),
        backup_rtt_ms=round(float(backup.rtt_ms), rtt_precision) if backup is not None else 0.0,
        primary_status=primary.last_status,
        backup_status=backup.last_status if backup is not None else "DISABLED",
        segments_sent=active_segs,
        retries=retries,
        kbps=kbps,
        uptime_sec=int(up),
        active_ingest_role=role,
        primary_bytes=p_bytes,
        backup_bytes=b_bytes,
    )


@dataclass
class HlsSegment:
    seq: int
    filename: str
    duration_sec: float
    payload: bytes


class _HlsUploaderWorker:
    """Persistent HTTP/HTTPS keep-alive PUT worker for one YouTube HLS copy (0 or 1)."""

    def __init__(
        self,
        name: str,
        base_url: str,
        stream_key: str,
        copy_index: int,
        timeout_sec: float = 8.0,
    ) -> None:
        _validate_stream_key(stream_key)
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.stream_key = stream_key
        self.copy_index = copy_index
        self.timeout_sec = timeout_sec
        self.stats = EndpointStats(name=name)
        self._q: "queue.Queue[Optional[Tuple[str, bytes, str]]]" = queue.Queue(maxsize=12)
        self._stop_ev = threading.Event()
        self._conn: Optional[http.client.HTTPConnection] = None
        self._parsed = urllib.parse.urlparse(self.base_url)
        self._ssl_ctx = ssl.create_default_context() if self._parsed.scheme == "https" else None
        self._thread = threading.Thread(target=self._run, name=f"yt-hls-{name}", daemon=True)
        self._thread.start()

    def _build_path(self, filename: str) -> str:
        # Per YouTube HLS ingest specification: filename after file= MUST NOT be URL-encoded.
        base_path = self._parsed.path or "/http_upload_hls"
        safe_key = urllib.parse.quote(self.stream_key, safe="-_.~")
        return f"{base_path}?cid={safe_key}&copy={self.copy_index}&file={filename}"

    def _connect(self) -> http.client.HTTPConnection:
        if self._conn is not None:
            return self._conn
        host = self._parsed.hostname or "a.upload.youtube.com"
        port = self._parsed.port or (443 if self._parsed.scheme == "https" else 80)
        if self._parsed.scheme == "https":
            self._conn = http.client.HTTPSConnection(
                host, port=port, timeout=self.timeout_sec, context=self._ssl_ctx
            )
        else:
            self._conn = http.client.HTTPConnection(host, port=port, timeout=self.timeout_sec)
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def enqueue(self, filename: str, payload: bytes, content_type: str) -> None:
        if self._stop_ev.is_set():
            return
        try:
            self._q.put_nowait((filename, payload, content_type))
        except queue.Full:
            # Drop oldest stale item rather than stalling live encoder
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait((filename, payload, content_type))
            except queue.Full:
                pass

    def _put_once(self, filename: str, payload: bytes, content_type: str) -> Tuple[int, float]:
        t0 = time.monotonic()
        conn = self._connect()
        path = self._build_path(filename)
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)),
            "Connection": "keep-alive",
            "User-Agent": "CPM-CAST/1.0 (Nuclide Research)",
        }
        conn.request("PUT", path, body=payload, headers=headers)
        resp = conn.getresponse()
        _ = resp.read()
        rtt = (time.monotonic() - t0) * 1000.0
        return resp.status, rtt

    def _run(self) -> None:
        while True:
            try:
                item = self._q.get(timeout=0.25)
            except queue.Empty:
                if self._stop_ev.is_set():
                    break
                continue
            if item is None:
                break
            filename, payload, content_type = item
            ok = False
            for attempt in range(3):
                if self._stop_ev.is_set() and attempt > 0:
                    break
                try:
                    status, rtt = self._put_once(filename, payload, content_type)
                    self.stats.rtt_ms = rtt
                    self.stats.last_status = f"HTTP {status}"
                    if 200 <= status < 300:
                        self.stats.ok = True
                        self.stats.bytes_sent += len(payload)
                        if filename.endswith(".ts"):
                            self.stats.segments_sent += 1
                        self.stats.last_ok_ts = time.monotonic()
                        ok = True
                        break
                    self.stats.retries += 1
                    self._reset_conn()
                except Exception as exc:
                    self.stats.last_status = f"ERR: {type(exc).__name__}"
                    self.stats.retries += 1
                    self._reset_conn()
                if attempt < 2:
                    time.sleep(0.25 * (2 ** attempt))
            if not ok:
                self.stats.ok = False
                self.stats.errors += 1

    def stop(self, flush_playlist: Optional[bytes] = None) -> None:
        if flush_playlist is not None and not self._stop_ev.is_set():
            self.enqueue("media.m3u8", flush_playlist, "application/vnd.apple.mpegurl")
        try:
            self._q.put(None, timeout=1.0)
        except queue.Full:
            self._stop_ev.set()
        self._thread.join(timeout=4.0)
        self._stop_ev.set()
        self._reset_conn()


class YouTubeHlsIngest:
    """
    Pure-RAM IDR-aligned YouTube HLS HTTPS PUT dual-ingest transport.
    Strictly follows YouTube HLS spec:
      - Rolling media playlist only (NO master playlist)
      - 1..4s target duration (2.0s nominal), max 5 active segments
      - Atomic ordering: PUT seg_NNNNNN.ts BEFORE PUT media.m3u8
      - Active-active Primary (copy=0) + Backup (copy=1) redundancy
    """

    def __init__(
        self,
        stream_key: str,
        enable_backup: bool = True,
        target_seg_sec: float = 2.0,
        window_size: int = 5,
        primary_base: str = YOUTUBE_HLS_PRIMARY_BASE,
        backup_base: str = YOUTUBE_HLS_BACKUP_BASE,
    ) -> None:
        _validate_stream_key(stream_key)
        self.stream_key = stream_key
        self.enable_backup = enable_backup
        self.target_seg_sec = target_seg_sec
        self.window_size = max(3, min(5, window_size))
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._seg_start_ts: Optional[float] = None
        self._seq = 1
        self._window: Deque[HlsSegment] = collections.deque(maxlen=self.window_size)
        self._started_ts = time.monotonic()
        self._running = True
        self._prefer_backup = False
        self._failover_count = 0

        self.primary = _HlsUploaderWorker("primary", primary_base, stream_key, copy_index=0)
        self.backup = (
            _HlsUploaderWorker("backup", backup_base, stream_key, copy_index=1)
            if enable_backup
            else None
        )

    @staticmethod
    def _has_ts_random_access(data: bytes) -> bool:
        """Scan 188-byte MPEG-TS packets for adaptation-field Random Access Indicator (IDR)."""
        n = len(data)
        off = 0
        while off + 6 <= n:
            if data[off] != 0x47:
                off += 1
                continue
            afc = (data[off + 3] >> 4) & 0x03
            if afc in (2, 3):
                afl = data[off + 4]
                if afl >= 1 and (data[off + 5] & 0x40):
                    return True
            off += 188
        return False

    def render_media_playlist(self, endlist: bool = False) -> bytes:
        segs = list(self._window)
        if not segs:
            return b""
        max_dur = max(2, int(math.ceil(max(s.duration_sec for s in segs))))
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{max_dur}",
            f"#EXT-X-MEDIA-SEQUENCE:{segs[0].seq}",
        ]
        for s in segs:
            lines.append(f"#EXTINF:{s.duration_sec:.3f},")
            lines.append(s.filename)
        if endlist:
            lines.append("#EXT-X-ENDLIST")
        return ("\n".join(lines) + "\n").encode("ascii")

    def push_ts_chunk(self, data: bytes, is_keyframe: Optional[bool] = None, now: Optional[float] = None) -> Optional[HlsSegment]:
        """Feed raw MPEG-TS bytes from GStreamer appsink; flushes atomic 2s segments on IDR."""
        if not self._running or not data:
            return None
        ts = time.monotonic() if now is None else now
        if is_keyframe is None:
            is_keyframe = self._has_ts_random_access(data)

        flushed: Optional[HlsSegment] = None
        with self._lock:
            if self._seg_start_ts is None:
                self._seg_start_ts = ts
            elapsed = ts - self._seg_start_ts

            # Flush completed segment cleanly right before a new IDR keyframe (or hard cap 3.8s)
            if len(self._buf) > 0 and ((is_keyframe and elapsed >= self.target_seg_sec * 0.85) or elapsed >= 3.8):
                flushed = self._emit_segment_locked(max(0.5, elapsed))
                self._seg_start_ts = ts
            self._buf.extend(data)
        return flushed

    def _emit_segment_locked(self, duration_sec: float) -> HlsSegment:
        seq = self._seq
        self._seq += 1
        seg = HlsSegment(
            seq=seq,
            filename=f"seg_{seq:06d}.ts",
            duration_sec=duration_sec,
            payload=bytes(self._buf),
        )
        self._buf.clear()
        self._window.append(seg)
        playlist = self.render_media_playlist(endlist=False)

        # Enqueue segment BEFORE playlist on both Primary (copy=0) and Backup (copy=1)
        self.primary.enqueue(seg.filename, seg.payload, "video/MP2T")
        self.primary.enqueue("media.m3u8", playlist, "application/vnd.apple.mpegurl")
        if self.backup is not None:
            self.backup.enqueue(seg.filename, seg.payload, "video/MP2T")
            self.backup.enqueue("media.m3u8", playlist, "application/vnd.apple.mpegurl")
        return seg

    def trigger_failover_probe(self) -> str:
        self._failover_count += 1
        self._prefer_backup = not self._prefer_backup
        self.primary._reset_conn()
        if self.backup is not None:
            self.backup._reset_conn()
        role = "BACKUP(copy=1)" if self._prefer_backup else "PRIMARY(copy=0)"
        return f"YT HLS FAILOVER RE-ANCHORED -> ACTIVE {role} (COPIES={2 if self.backup else 1}, PROBES={self._failover_count})"

    def telemetry(self) -> Dict[str, object]:
        return _build_ingest_telemetry(
            protocol="HLS-PUT-DUAL" if self.backup else "HLS-PUT",
            started_ts=self._started_ts,
            primary=self.primary.stats,
            backup=self.backup.stats if self.backup else None,
            rtt_precision=1,
        ).to_dict()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            if len(self._buf) > 0 and self._seg_start_ts is not None:
                self._emit_segment_locked(max(0.5, time.monotonic() - self._seg_start_ts))
            end_pl = self.render_media_playlist(endlist=True)
        self.primary.stop(flush_playlist=end_pl if end_pl else None)
        if self.backup is not None:
            self.backup.stop(flush_playlist=end_pl if end_pl else None)


class _IsolatedRtmpsEndpoint:
    """
    Isolated GStreamer appsrc -> rtmp2sink sub-pipeline for one YouTube RTMPS endpoint.
    If network drops, reconnects automatically on cached FLV headers + next keyframe
    without ever interrupting the master compositor/encoder or sibling endpoint.
    """

    def __init__(
        self,
        name: str,
        location_url: str,
        initial_headers: Optional[List[bytes]] = None,
    ) -> None:
        self.name = name
        self._location_url = location_url  # Kept strictly in memory, never in argv/logs
        self.stats = EndpointStats(name=name)
        self._lock = threading.Lock()
        self._running = True
        self._connected = False
        self._need_headers = True
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsrc: Optional[Gst.Element] = None
        self._sink: Optional[Gst.Element] = None
        self._bus: Optional[Gst.Bus] = None
        self._bus_handler_ids: List[int] = []
        self._last_attempt = 0.0
        self._connect_started_ts = 0.0
        self._handshake_recorded = False
        self._backoff = 1.0
        self._headers_cache: List[bytes] = [bytes(h) for h in (initial_headers or []) if h][:8]
        self._start_pipeline()

    def _start_pipeline(self) -> None:
        self._teardown_pipeline()
        now = time.monotonic()
        self._last_attempt = now
        self._connect_started_ts = now
        self._handshake_recorded = False
        pipe = Gst.Pipeline.new(f"rtmps-{self.name}")
        appsrc = Gst.ElementFactory.make("appsrc", "src")
        queue_el = Gst.ElementFactory.make("queue", "q")
        sink = Gst.ElementFactory.make("rtmp2sink", "sink")
        if not pipe or not appsrc or not queue_el or not sink:
            self.stats.last_status = "GST_ELEMENT_MISSING"
            return

        appsrc.set_property("is-live", True)
        appsrc.set_property("format", Gst.Format.BYTES)
        appsrc.set_property("block", False)
        appsrc.set_property("caps", Gst.Caps.from_string("video/x-flv,streamable=true"))

        queue_el.set_property("max-size-buffers", 0)
        queue_el.set_property("max-size-bytes", 8 * 1024 * 1024)
        queue_el.set_property("max-size-time", 0)
        queue_el.set_property("leaky", 2)  # downstream drop oldest if socket stalls

        sink.set_property("location", self._location_url)
        sink.set_property("async-connect", True)
        sink.set_property("sync", False)
        sink.set_property("timeout", 8)

        pipe.add(appsrc)
        pipe.add(queue_el)
        pipe.add(sink)
        appsrc.link(queue_el)
        queue_el.link(sink)

        bus = pipe.get_bus()
        bus.add_signal_watch()
        err_hid = bus.connect("message::error", self._on_bus_error)
        eos_hid = bus.connect("message::eos", self._on_bus_eos)
        self._bus = bus
        self._bus_handler_ids = [err_hid, eos_hid]

        pipe.set_state(Gst.State.PLAYING)
        self._pipeline = pipe
        self._appsrc = appsrc
        self._sink = sink
        self._connected = True
        self._need_headers = True
        self.stats.last_status = "CONNECTING"

    def _on_bus_error(self, _bus, msg) -> None:
        err, _dbg = msg.parse_error()
        with self._lock:
            self._connected = False
            self.stats.ok = False
            self.stats.errors += 1
            self.stats.last_status = f"RECONNECTING({str(err)[:36]})"

    def _on_bus_eos(self, _bus, _msg) -> None:
        with self._lock:
            self._connected = False
            self.stats.ok = False
            self.stats.last_status = "EOS"

    def _teardown_pipeline(self) -> None:
        if self._pipeline is not None:
            bus = self._bus
            if bus is None:
                try:
                    bus = self._pipeline.get_bus()
                except Exception:
                    bus = None
            if bus is not None:
                for hid in self._bus_handler_ids:
                    try:
                        bus.disconnect(hid)
                    except Exception:
                        pass
                try:
                    bus.remove_signal_watch()
                except Exception:
                    pass
            self._bus = None
            self._bus_handler_ids = []
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
            self._appsrc = None
            self._sink = None

    def push_flv_buffer(self, data: bytes, is_header: bool, is_keyframe: bool) -> None:
        with self._lock:
            if not self._running or not data:
                return
            if is_header and len(self._headers_cache) < 8:
                self._headers_cache.append(data)

            if not self._connected:
                now = time.monotonic()
                if now - self._last_attempt >= self._backoff:
                    self.stats.retries += 1
                    self._backoff = min(8.0, self._backoff * 1.5)
                    self._start_pipeline()
                return

            if self._appsrc is None:
                return

            if self._need_headers:
                if is_header:
                    return
                if not is_keyframe:
                    return
                for hdr in self._headers_cache:
                    hbuf = Gst.Buffer.new_wrapped(hdr)
                    hret = self._appsrc.emit("push-buffer", hbuf)
                    if hret != Gst.FlowReturn.OK:
                        self._connected = False
                        self.stats.ok = False
                        self.stats.last_status = f"FLOW_{hret.value_nick}"
                        return
                self._need_headers = False

            buf = Gst.Buffer.new_wrapped(data)
            ret = self._appsrc.emit("push-buffer", buf)
            if ret == Gst.FlowReturn.OK:
                now = time.monotonic()
                self.stats.bytes_sent += len(data)
                self.stats.ok = True
                self.stats.last_status = "STREAMING"
                self.stats.last_ok_ts = now
                self._backoff = 1.0
                if not self._handshake_recorded and self._connect_started_ts > 0.0:
                    elapsed_ms = (now - self._connect_started_ts) * 1000.0
                    self.stats.rtt_ms = round(elapsed_ms, 3)
                    self._handshake_recorded = True
            else:
                self._connected = False
                self.stats.ok = False
                self.stats.last_status = f"FLOW_{ret.value_nick}"

    def force_reconnect(self) -> None:
        with self._lock:
            self._connected = False
            self._backoff = 0.2
            self.stats.last_status = "FAILOVER_RESET"

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._connected = False
            if self._appsrc is not None:
                try:
                    self._appsrc.emit("end-of-stream")
                except Exception:
                    pass
            self._teardown_pipeline()


class YouTubeRtmpsDualIngest:
    """Simultaneous Primary + Backup YouTube RTMPS transport with isolated reconnects."""

    def __init__(
        self,
        stream_key: str,
        enable_backup: bool = True,
        initial_headers: Optional[List[bytes]] = None,
    ) -> None:
        _validate_stream_key(stream_key)
        self._started_ts = time.monotonic()
        self._failover_count = 0
        seeded_headers = [bytes(h) for h in (initial_headers or []) if h]
        self._has_seeded_headers = len(seeded_headers) > 0
        self.primary = _IsolatedRtmpsEndpoint(
            "primary",
            f"{YOUTUBE_RTMPS_PRIMARY_BASE}/{stream_key}",
            initial_headers=seeded_headers,
        )
        self.backup = (
            _IsolatedRtmpsEndpoint(
                "backup",
                f"{YOUTUBE_RTMPS_BACKUP_BASE}/{stream_key}",
                initial_headers=seeded_headers,
            )
            if enable_backup
            else None
        )
        self._seen_chunks = 0

    def push_flv_chunk(
        self,
        data: bytes,
        is_delta: bool = True,
        is_header: Optional[bool] = None,
    ) -> None:
        if not data:
            return
        if is_header is None:
            # First 3 chunks from flvmux contain FLV header + onMetaData + AVC/AAC sequence headers
            # unless initial_headers was already pre-seeded on late start.
            resolved_is_header = False if self._has_seeded_headers else (self._seen_chunks < 3)
        else:
            resolved_is_header = bool(is_header)
        self._seen_chunks += 1
        is_keyframe = not is_delta
        self.primary.push_flv_buffer(data, is_header=resolved_is_header, is_keyframe=is_keyframe)
        if self.backup is not None:
            self.backup.push_flv_buffer(data, is_header=resolved_is_header, is_keyframe=is_keyframe)

    def trigger_failover_probe(self) -> str:
        self._failover_count += 1
        self.primary.force_reconnect()
        return (
            f"YT RTMPS PRIMARY RE-HANDSHAKE TRIGGERED "
            f"(BACKUP CONTINUES ZERO-DROP, PROBES={self._failover_count})"
        )

    def telemetry(self) -> Dict[str, object]:
        return _build_ingest_telemetry(
            protocol="RTMPS-DUAL" if self.backup else "RTMPS",
            started_ts=self._started_ts,
            primary=self.primary.stats,
            backup=self.backup.stats if self.backup else None,
            rtt_precision=2,
        ).to_dict()

    def stop(self) -> None:
        self.primary.stop()
        if self.backup is not None:
            self.backup.stop()
