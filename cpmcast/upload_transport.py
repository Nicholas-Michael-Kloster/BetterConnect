"""Direct Live Streaming Transport from BetterConnect to an Upload account (CMAF HLS ingest)."""

from __future__ import annotations

import getpass
import http.client
import json
import os
import queue
import re
import secrets
import ssl
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .youtube_transport import EndpointStats, _build_ingest_telemetry, _validate_stream_key


DEFAULT_UPLOAD_BASE_URL = "http://127.0.0.1:8800"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_PAIR_CODE_RE = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{2}$")


def normalize_upload_base_url(raw_url: str) -> str:
    """Validate and normalize an Upload server base URL (http or https only)."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        return DEFAULT_UPLOAD_BASE_URL
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Invalid Upload server URL: whitespace or control characters are not permitted")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid Upload server URL: must start with http:// or https://")
    return cleaned


def is_loopback_upload_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(normalize_upload_base_url(raw_url))
        return (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
    except ValueError:
        return False


def is_pair_code_candidate(raw_val: str) -> bool:
    """Return True if raw_val looks like a 6-char Upload pairing code (XXXX-XX or XXXXXX)."""
    s = str(raw_val or "").strip().upper()
    if s.startswith("UPL_LIVE_"):
        return False
    return bool(_PAIR_CODE_RE.match(s))


class TsVideoKeyframeTracker:
    """
    188-byte MPEG-TS packet parser that tracks PAT/PMT and identifies TRUE H.264/H.265
    video IDR keyframes (never mistaking AAC audio frames for video GOP boundaries).
    """

    def __init__(self) -> None:
        self.pat_packet: bytes = b""
        self.pmt_packet: bytes = b""
        self.pmt_pid: Optional[int] = None
        self.video_pid: Optional[int] = None
        self.audio_pids: set[int] = set()

    @staticmethod
    def _parse_pat_pmt_pid(pkt: bytes) -> Optional[int]:
        if len(pkt) != 188 or pkt[0] != 0x47:
            return None
        afc = (pkt[3] >> 4) & 0x03
        pos = 4
        if afc in (2, 3):
            pos += 1 + pkt[4]
        if pos >= 188:
            return None
        pusi = bool(pkt[1] & 0x40)
        if pusi:
            ptr = pkt[pos]
            pos += 1 + ptr
        if pos + 12 > 188 or pkt[pos] != 0x00:
            return None
        sec_len = ((pkt[pos + 1] & 0x0F) << 8) | pkt[pos + 2]
        end = min(188, pos + 3 + sec_len - 4)
        cur = pos + 8
        while cur + 4 <= end:
            prog_num = (pkt[cur] << 8) | pkt[cur + 1]
            pid = ((pkt[cur + 2] & 0x1F) << 8) | pkt[cur + 3]
            if prog_num != 0:
                return pid
            cur += 4
        return None

    def _parse_pmt(self, pkt: bytes) -> None:
        if len(pkt) != 188 or pkt[0] != 0x47:
            return
        afc = (pkt[3] >> 4) & 0x03
        pos = 4
        if afc in (2, 3):
            pos += 1 + pkt[4]
        if pos >= 188:
            return
        pusi = bool(pkt[1] & 0x40)
        if pusi:
            ptr = pkt[pos]
            pos += 1 + ptr
        if pos + 12 > 188 or pkt[pos] != 0x02:
            return
        sec_len = ((pkt[pos + 1] & 0x0F) << 8) | pkt[pos + 2]
        end = min(188, pos + 3 + sec_len - 4)
        prog_info_len = ((pkt[pos + 10] & 0x0F) << 8) | pkt[pos + 11]
        cur = pos + 12 + prog_info_len
        while cur + 5 <= end:
            stype = pkt[cur]
            es_pid = ((pkt[cur + 1] & 0x1F) << 8) | pkt[cur + 2]
            es_info_len = ((pkt[cur + 3] & 0x0F) << 8) | pkt[cur + 4]
            if stype in (0x1B, 0x24):  # H.264 / H.265
                self.video_pid = es_pid
            elif stype in (0x0F, 0x11, 0x03, 0x04):  # AAC / MPEG audio
                self.audio_pids.add(es_pid)
            cur += 5 + es_info_len

    @staticmethod
    def _payload_has_h264_sps(payload: bytes) -> bool:
        n = len(payload)
        i = 0
        while i + 4 < n:
            if payload[i] == 0x00 and payload[i + 1] == 0x00:
                if payload[i + 2] == 0x01 and i + 3 < n:
                    if (payload[i + 3] & 0x1F) == 7:
                        return True
                    i += 3
                    continue
                if payload[i + 2] == 0x00 and i + 4 < n and payload[i + 3] == 0x01:
                    if (payload[i + 4] & 0x1F) == 7:
                        return True
                    i += 4
                    continue
            i += 1
        return False

    def find_video_keyframe_offset(self, data: bytes) -> Optional[int]:
        """Update cached PAT/PMT/PIDs and return the 188-byte offset of the first video IDR access unit, else None."""
        if not data:
            return None
        n = len(data)
        off = 0
        kf_offset: Optional[int] = None
        while off + 188 <= n:
            if data[off] != 0x47:
                off += 1
                continue
            pkt_off = off
            pkt = data[off : off + 188]
            off += 188
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid == 0x0000:
                self.pat_packet = pkt
                pmt = self._parse_pat_pmt_pid(pkt)
                if pmt is not None:
                    self.pmt_pid = pmt
                continue
            if self.pmt_pid is not None and pid == self.pmt_pid:
                self.pmt_packet = pkt
                self._parse_pmt(pkt)
                continue
            if pid in self.audio_pids or pid == 0x1FFF:
                continue

            is_video_pkt = (self.video_pid is not None and pid == self.video_pid) or (
                self.video_pid is None and pid not in (0x0000, 0x0001, 0x0011)
            )
            if not is_video_pkt or kf_offset is not None:
                continue

            pusi = bool(pkt[1] & 0x40)
            if not pusi:
                continue

            afc = (pkt[3] >> 4) & 0x03
            pos = 4
            if afc in (2, 3):
                afl = pkt[4]
                if afl >= 1 and (pkt[5] & 0x40) and self.video_pid is not None:
                    kf_offset = pkt_off
                pos = 5 + afl
            if kf_offset is None and afc in (1, 3) and pos < 188:
                if self._payload_has_h264_sps(pkt[pos:]):
                    if self.video_pid is None:
                        self.video_pid = pid
                    kf_offset = pkt_off
        return kf_offset

    def inspect_chunk(self, data: bytes) -> bool:
        """Update cached PAT/PMT/PIDs and return True iff data begins a new video IDR access unit (PUSI + RAI/SPS)."""
        return self.find_video_keyframe_offset(data) is not None

    def ensure_psi_prefix(self, segment_bytes: bytes) -> bytes:
        """Prepend cached PAT + PMT packets if missing at the start of a standalone TS segment."""
        if not segment_bytes or not self.pat_packet or not self.pmt_packet:
            return segment_bytes
        has_pat = False
        has_pmt = False
        limit = min(len(segment_bytes), 188 * 6)
        off = 0
        while off + 188 <= limit:
            if segment_bytes[off] != 0x47:
                off += 1
                continue
            pid = ((segment_bytes[off + 1] & 0x1F) << 8) | segment_bytes[off + 2]
            if pid == 0x0000:
                has_pat = True
            elif self.pmt_pid is not None and pid == self.pmt_pid:
                has_pmt = True
            off += 188
        if has_pat and has_pmt:
            return segment_bytes
        prefix = bytearray()
        if not has_pat:
            prefix.extend(self.pat_packet)
        if not has_pmt:
            prefix.extend(self.pmt_packet)
        return bytes(prefix) + segment_bytes


def _open_conn(parsed: urllib.parse.ParseResult, timeout_sec: float) -> http.client.HTTPConnection:
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(host, port=port, timeout=timeout_sec, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, port=port, timeout=timeout_sec)


def _json_request(
    base_url: str,
    method: str,
    path: str,
    *,
    api_key: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 4.0,
) -> Tuple[int, Dict[str, Any], float]:
    norm = normalize_upload_base_url(base_url)
    parsed = urllib.parse.urlparse(norm)
    base_path = parsed.path.rstrip("/")
    full_path = f"{base_path}{path}"
    headers: Dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "BetterConnect/2.2 (Nuclide Research |||)",
    }
    if api_key:
        _validate_stream_key(api_key)
        headers["Authorization"] = f"Bearer {api_key}"
    body_bytes: Optional[bytes] = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body_bytes))

    t0 = time.monotonic()
    conn = _open_conn(parsed, timeout_sec=timeout_sec)
    try:
        conn.request(method, full_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {"raw": raw.decode("utf-8", errors="ignore")[:240]}
        if not isinstance(data, dict):
            data = {"data": data}
        return resp.status, data, rtt_ms
    finally:
        try:
            conn.close()
        except Exception:
            pass


def probe_upload_server(
    base_url: str = DEFAULT_UPLOAD_BASE_URL,
    api_key: Optional[str] = None,
    timeout_sec: float = 2.5,
) -> Dict[str, Any]:
    """Probe Upload server reachability, RTT, and optional linked creator identity."""
    try:
        norm = normalize_upload_base_url(base_url)
    except ValueError as exc:
        return {
            "ok": False,
            "base_url": str(base_url or ""),
            "rtt_ms": 0.0,
            "account_verified": False,
            "handle": "",
            "display_name": "",
            "creator_type": "",
            "live_now": 0,
            "error": str(exc),
        }

    try:
        status, health, rtt_ms = _json_request(norm, "GET", "/api/v1/health", timeout_sec=timeout_sec)
    except Exception as exc:
        return {
            "ok": False,
            "base_url": norm,
            "rtt_ms": 0.0,
            "account_verified": False,
            "handle": "",
            "display_name": "",
            "creator_type": "",
            "live_now": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }

    if status != 200 or health.get("status") != "ok":
        return {
            "ok": False,
            "base_url": norm,
            "rtt_ms": rtt_ms,
            "account_verified": False,
            "handle": "",
            "display_name": "",
            "creator_type": "",
            "live_now": 0,
            "error": f"HTTP {status}",
        }

    stats = health.get("stats") if isinstance(health.get("stats"), dict) else {}
    out: Dict[str, Any] = {
        "ok": True,
        "base_url": norm,
        "rtt_ms": rtt_ms,
        "app": str(health.get("app", "Upload")),
        "version": str(health.get("version", "")),
        "live_now": int(stats.get("live_now", 0) or 0),
        "account_verified": False,
        "handle": "",
        "display_name": "",
        "creator_type": "",
        "error": "",
    }
    if api_key:
        try:
            me_st, me_data, _ = _json_request(norm, "GET", "/api/v1/me", api_key=api_key, timeout_sec=timeout_sec)
            if me_st == 200 and isinstance(me_data.get("creator"), dict):
                c = me_data["creator"]
                out["account_verified"] = True
                out["handle"] = str(c.get("handle", ""))
                out["display_name"] = str(c.get("display_name", ""))
                out["creator_type"] = str(c.get("creator_type", ""))
            else:
                out["error"] = str(me_data.get("detail") or f"auth_http_{me_st}")
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def verify_upload_account(base_url: str, api_key: str, timeout_sec: float = 4.0) -> Dict[str, Any]:
    """Verify an Upload Bearer API key via GET /api/v1/me and return creator metadata."""
    _validate_stream_key(api_key)
    status, data, _ = _json_request(base_url, "GET", "/api/v1/me", api_key=api_key, timeout_sec=timeout_sec)
    if status == 401:
        raise ValueError("Upload rejected this API key (HTTP 401). Copy your upl_live_... key from Upload.")
    if status != 200 or not isinstance(data.get("creator"), dict):
        detail = data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Upload account verification failed: {detail}")
    return data["creator"]


def claim_upload_pair_code(base_url: str, code: str, timeout_sec: float = 4.0) -> Dict[str, Any]:
    """Exchange a one-time 6-char Upload pair code for {'creator': ..., 'api_key': ...}."""
    cleaned = str(code or "").strip().upper()
    if not cleaned:
        raise ValueError("Empty Upload pair code.")
    status, data, _ = _json_request(
        base_url,
        "POST",
        "/api/v1/live/pair-claim",
        payload={"code": cleaned},
        timeout_sec=timeout_sec,
    )
    if status == 404:
        raise ValueError("Invalid or expired Upload pair code. Generate a fresh code in Upload.")
    if status != 200 or not data.get("api_key") or not isinstance(data.get("creator"), dict):
        detail = data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Upload pair handshake failed: {detail}")
    return {"creator": data["creator"], "api_key": str(data["api_key"])}


def register_upload_account(
    base_url: str,
    *,
    handle: str,
    display_name: str,
    creator_type: str = "human",
    bio: str = "Live streaming directly from BetterConnect.",
    timeout_sec: float = 4.0,
) -> Dict[str, Any]:
    """Create a new creator channel on Upload and return {'creator': ..., 'api_key': ...}."""
    clean_handle = re.sub(r"[^a-z0-9_-]+", "_", str(handle or "").strip().lower().lstrip("@")).strip("_")[:32]
    if len(clean_handle) < 2:
        raise ValueError("Upload handle must be at least 2 characters (a-z, 0-9, -, _).")
    clean_name = str(display_name or clean_handle).strip()[:80]
    status, data, _ = _json_request(
        base_url,
        "POST",
        "/api/v1/creators",
        payload={
            "handle": clean_handle,
            "display_name": clean_name,
            "creator_type": "ai" if creator_type == "ai" else "human",
            "bio": bio[:400],
        },
        timeout_sec=timeout_sec,
    )
    if status == 409:
        raise ValueError(f"Handle @{clean_handle} is already taken on Upload.")
    if status != 201 or not data.get("api_key") or not isinstance(data.get("creator"), dict):
        detail = data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Upload registration failed: {detail}")
    return {"creator": data["creator"], "api_key": str(data["api_key"])}


def auto_provision_local_upload_account(base_url: str, timeout_sec: float = 4.0) -> Dict[str, Any]:
    """Auto-provision a local loopback Upload channel on first one-click Go Live when no key is saved yet."""
    norm = normalize_upload_base_url(base_url)
    if not is_loopback_upload_url(norm):
        raise ValueError("Auto-provisioning is restricted to local loopback Upload servers.")
    try:
        raw_user = getpass.getuser() or os.environ.get("USER", "studio")
    except Exception:
        raw_user = "studio"
    base_user = re.sub(r"[^a-z0-9_-]+", "_", raw_user.lower()).strip("_")[:20] or "studio"
    if not base_user[0].isalnum():
        base_user = "u" + base_user
    candidates = [
        base_user,
        f"{base_user}_live",
        "betterconnect_live",
        f"bc_{secrets.token_hex(3)}",
    ]
    last_err: Optional[Exception] = None
    for cand in candidates:
        display = f"{raw_user.title()} Live" if cand.startswith(base_user) else "BetterConnect Studio"
        try:
            return register_upload_account(
                norm,
                handle=cand,
                display_name=display,
                creator_type="human",
                bio="Instant live broadcast channel linked from BetterConnect.",
                timeout_sec=timeout_sec,
            )
        except ValueError as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Could not auto-provision local Upload account: {last_err}")


def fetch_upload_live_chat(
    base_url: str,
    stream_id: str,
    *,
    limit: int = 100,
    timeout_sec: float = 3.0,
) -> List[Dict[str, Any]]:
    """Fetch live chat messages for an active or archived Upload stream."""
    sid = urllib.parse.quote(str(stream_id).strip(), safe="")
    status, data, _ = _json_request(
        base_url,
        "GET",
        f"/api/v1/live/{sid}/chat?limit={max(1, min(300, int(limit)))}",
        timeout_sec=timeout_sec,
    )
    if status != 200:
        detail = data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Upload chat fetch failed: {detail}")
    msgs = data.get("messages")
    return list(msgs) if isinstance(msgs, list) else []


def post_upload_live_chat(
    base_url: str,
    api_key: str,
    stream_id: str,
    body: str,
    *,
    timeout_sec: float = 4.0,
) -> Dict[str, Any]:
    """Post a live chat message as the linked Upload creator."""
    clean = str(body or "").strip().replace("\u2014", "-")[:1000]
    if not clean:
        raise ValueError("Chat message cannot be empty.")
    sid = urllib.parse.quote(str(stream_id).strip(), safe="")
    status, data, _ = _json_request(
        base_url,
        "POST",
        f"/api/v1/live/{sid}/chat",
        api_key=api_key,
        payload={"body": clean},
        timeout_sec=timeout_sec,
    )
    if status not in (200, 201) or not isinstance(data.get("message"), dict):
        detail = data.get("detail") or f"HTTP {status}"
        raise RuntimeError(f"Upload chat post failed: {detail}")
    return data["message"]


def upload_video_clip_to_upload(
    base_url: str,
    api_key: str,
    ts_bytes: bytes,
    *,
    title: str,
    description: str = "Instant 30-second highlight clip from BetterConnect.",
    tags: Optional[List[str]] = None,
    filename: str = "betterconnect_clip.ts",
    visibility: str = "public",
    sync: bool = True,
    timeout_sec: float = 90.0,
) -> Dict[str, Any]:
    """Publish a standalone MPEG-TS highlight clip directly to Upload via multipart POST /api/v1/videos."""
    _validate_stream_key(api_key)
    if not ts_bytes or len(ts_bytes) < 188:
        raise ValueError("Clip payload is empty.")
    norm = normalize_upload_base_url(base_url)
    parsed = urllib.parse.urlparse(norm)
    base_path = parsed.path.rstrip("/")
    full_path = f"{base_path}/api/v1/videos?sync={'true' if sync else 'false'}"

    boundary = f"----BetterConnectClip{secrets.token_hex(12)}"
    fields = {
        "title": (title or "BetterConnect Highlight Clip").strip().replace("\u2014", "-")[:160],
        "description": (description or "").strip().replace("\u2014", "-")[:4000],
        "tags": ",".join(tags if tags is not None else ["clip", "betterconnect", "highlight"]),
        "visibility": "unlisted" if visibility == "unlisted" else "public",
    }

    parts: List[bytes] = []
    for k, v in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    safe_fname = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:80] or "clip.ts"
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_fname}"\r\n'
            f"Content-Type: video/MP2T\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(ts_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
        "Accept": "application/json",
        "User-Agent": "BetterConnect/2.2 (Nuclide Research |||)",
    }

    conn = _open_conn(parsed, timeout_sec=timeout_sec)
    try:
        conn.request("POST", full_path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {"detail": raw.decode("utf-8", errors="ignore")[:240]}
        if resp.status not in (200, 201, 202) or not isinstance(data.get("video"), dict):
            detail = data.get("detail") or f"HTTP {resp.status}"
            raise RuntimeError(f"Upload clip publish failed: {detail}")
        return data["video"]
    finally:
        try:
            conn.close()
        except Exception:
            pass


class _UploadSegmentWorker:
    """Persistent keep-alive HTTP/HTTPS PUT worker pushing MPEG-TS segments to Upload with auto-resume."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        stream_id: str,
        timeout_sec: float = 8.0,
    ) -> None:
        _validate_stream_key(api_key)
        self.base_url = normalize_upload_base_url(base_url)
        self.api_key = api_key
        self.stream_id = stream_id
        self.timeout_sec = timeout_sec
        self.stats = EndpointStats(name="upload")
        self._parsed = urllib.parse.urlparse(self.base_url)
        self._base_path = self._parsed.path.rstrip("/")
        self._q: "queue.Queue[Optional[Tuple[int, float, bytes]]]" = queue.Queue(maxsize=12)
        self._stop_ev = threading.Event()
        self._conn: Optional[http.client.HTTPConnection] = None
        self._thread = threading.Thread(target=self._run, name="bc-upload-live", daemon=True)
        self._thread.start()

    def _connect(self) -> http.client.HTTPConnection:
        if self._conn is not None:
            return self._conn
        self._conn = _open_conn(self._parsed, timeout_sec=self.timeout_sec)
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def enqueue(self, seq: int, duration_sec: float, payload: bytes) -> None:
        if self._stop_ev.is_set():
            return
        item = (int(seq), float(duration_sec), payload)
        try:
            self._q.put_nowait(item)
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(item)
            except queue.Full:
                pass

    def _put_once(self, seq: int, duration_sec: float, payload: bytes) -> Tuple[int, float]:
        t0 = time.monotonic()
        conn = self._connect()
        path = f"{self._base_path}/api/v1/live/{urllib.parse.quote(self.stream_id, safe='')}/segment?seq={seq}&duration={duration_sec:.3f}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "video/MP2T",
            "Content-Length": str(len(payload)),
            "Connection": "keep-alive",
            "User-Agent": "BetterConnect/2.2 (Nuclide Research |||)",
        }
        conn.request("PUT", path, body=payload, headers=headers)
        resp = conn.getresponse()
        _ = resp.read()
        rtt = (time.monotonic() - t0) * 1000.0
        return resp.status, rtt

    def _try_auto_resume(self) -> bool:
        try:
            st, _data, _ = _json_request(
                self.base_url,
                "POST",
                f"/api/v1/live/{urllib.parse.quote(self.stream_id, safe='')}/resume",
                api_key=self.api_key,
                timeout_sec=4.0,
            )
            return st == 200
        except Exception:
            return False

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
            seq, dur, payload = item
            ok = False
            tried_resume = False
            for attempt in range(3):
                if self._stop_ev.is_set() and attempt > 0:
                    break
                try:
                    status, rtt = self._put_once(seq, dur, payload)
                    self.stats.rtt_ms = rtt
                    self.stats.last_status = f"HTTP {status}"
                    if 200 <= status < 300:
                        self.stats.ok = True
                        self.stats.bytes_sent += len(payload)
                        self.stats.segments_sent += 1
                        self.stats.last_ok_ts = time.monotonic()
                        ok = True
                        break
                    if status == 409 and not tried_resume:
                        tried_resume = True
                        self._reset_conn()
                        if self._try_auto_resume():
                            self.stats.retries += 1
                            continue
                        break
                    if status in (401, 403, 404, 422):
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

    def stop(self) -> None:
        try:
            self._q.put(None, timeout=1.0)
        except queue.Full:
            self._stop_ev.set()
        self._thread.join(timeout=4.0)
        self._stop_ev.set()
        self._reset_conn()


class UploadLiveIngest:
    """
    Pure-RAM IDR-aligned live transport from BetterConnect into an Upload account.
    Lifecycle:
      1. POST /api/v1/live/start (or POST /api/v1/live/{id}/resume for seamless reconnect)
      2. PUT  /api/v1/live/{stream_id}/segment?seq=N&duration=D (exact PAT+PMT+IDR MPEG-TS chunks)
      3. POST /api/v1/live/{stream_id}/end?archive=true (seals #EXT-X-ENDLIST + VOD + Chat Replay)
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        title: str = "Live from BetterConnect",
        description: str = "Streaming live directly from BetterConnect.",
        tags: Optional[list[str]] = None,
        visibility: str = "public",
        width: int = 1920,
        height: int = 1080,
        fps: float = 30.0,
        bitrate_kbps: int = 6000,
        auto_archive: bool = True,
        target_seg_sec: float = 2.0,
        resume_stream_id: Optional[str] = None,
    ) -> None:
        _validate_stream_key(api_key)
        self.base_url = normalize_upload_base_url(base_url)
        self._api_key = api_key
        self.auto_archive = bool(auto_archive)
        self.target_seg_sec = max(1.0, float(target_seg_sec))

        initial_seq = 1
        if resume_stream_id:
            sid_q = urllib.parse.quote(str(resume_stream_id).strip(), safe="")
            status, data, _ = _json_request(
                self.base_url,
                "POST",
                f"/api/v1/live/{sid_q}/resume",
                api_key=api_key,
                timeout_sec=6.0,
            )
            if status == 401:
                raise ValueError("Upload rejected your API key (HTTP 401). Re-link your Upload account in Connect.")
            if status != 200 or not isinstance(data.get("stream"), dict):
                detail = data.get("detail") or f"HTTP {status}"
                raise RuntimeError(f"Upload live resume failed: {detail}")
            initial_seq = max(1, int(data.get("next_seq") or 1))
        else:
            status, data, _ = _json_request(
                self.base_url,
                "POST",
                "/api/v1/live/start",
                api_key=api_key,
                payload={
                    "title": (title or "Live from BetterConnect").strip()[:160],
                    "description": (description or "").strip()[:4000],
                    "tags": tags if tags is not None else ["betterconnect", "live"],
                    "visibility": "unlisted" if visibility == "unlisted" else "public",
                    "width": int(width),
                    "height": int(height),
                    "fps": float(fps),
                    "bitrate_kbps": int(bitrate_kbps),
                    "auto_archive": self.auto_archive,
                },
                timeout_sec=6.0,
            )
            if status == 401:
                raise ValueError("Upload rejected your API key (HTTP 401). Re-link your Upload account in Connect.")
            if status not in (200, 201) or not isinstance(data.get("stream"), dict):
                detail = data.get("detail") or f"HTTP {status}"
                raise RuntimeError(f"Upload live start failed: {detail}")

        stream = data["stream"]
        creator = stream.get("creator") if isinstance(stream.get("creator"), dict) else {}
        self.stream_id: str = str(stream["id"])
        self.watch_url: str = str(stream.get("watch_url") or f"{self.base_url}/live/{self.stream_id}")
        self.hls_url: str = str(stream.get("hls_url") or f"{self.base_url}/media/live/{self.stream_id}/live.m3u8")
        self.creator_handle: str = str(creator.get("handle", ""))
        self.creator_display_name: str = str(creator.get("display_name", ""))
        self.archive_video_id: str = ""
        self.archive_watch_url: str = ""

        self._lock = threading.Lock()
        self._ts_tracker = TsVideoKeyframeTracker()
        self._buf = bytearray()
        self._has_video_kf_in_buf: bool = False
        self._seg_start_ts: Optional[float] = None
        self._seq = initial_seq
        self._started_ts = time.monotonic()
        self._running = True

        self.primary = _UploadSegmentWorker(self.base_url, api_key, self.stream_id)
        self.primary.stats.ok = True
        self.primary.stats.last_status = "LIVE_RESUMED" if resume_stream_id else "LIVE_READY"

    @staticmethod
    def _has_ts_random_access(data: bytes) -> bool:
        tracker = TsVideoKeyframeTracker()
        return tracker.inspect_chunk(data)

    def push_ts_chunk(
        self,
        data: bytes,
        is_keyframe: Optional[bool] = None,
        now: Optional[float] = None,
    ) -> Optional[int]:
        """Buffer raw MPEG-TS bytes from GStreamer appsink and flush atomic 188B-exact PAT+PMT+IDR segments."""
        if not self._running or not data:
            return None
        ts = time.monotonic() if now is None else now
        kf_off = self._ts_tracker.find_video_keyframe_offset(data)
        if kf_off is None and is_keyframe is True and self._ts_tracker.video_pid is None and not self._ts_tracker.audio_pids:
            # Allow synthetic unit-test chunks without real H.264 NALs when explicitly flagged
            kf_off = 0
        video_kf = kf_off is not None

        emitted_seq: Optional[int] = None
        with self._lock:
            if not self._buf:
                if not video_kf:
                    # Strictly wait for the first video IDR access unit so segment 1 is always self-contained
                    return None
                self._seg_start_ts = ts
                self._buf.extend(data[kf_off:])
                self._has_video_kf_in_buf = True
                return None

            if self._seg_start_ts is None:
                self._seg_start_ts = ts
            elapsed = ts - self._seg_start_ts
            if video_kf and self._has_video_kf_in_buf and elapsed >= self.target_seg_sec * 0.85:
                assert kf_off is not None
                if kf_off > 0:
                    self._buf.extend(data[:kf_off])
                emitted_seq = self._emit_locked(max(0.5, elapsed))
                self._seg_start_ts = ts
                self._buf.extend(data[kf_off:])
                self._has_video_kf_in_buf = True
                return emitted_seq

            if self._has_video_kf_in_buf and elapsed >= 6.0:
                emitted_seq = self._emit_locked(max(0.5, elapsed))
                self._seg_start_ts = ts
                self._has_video_kf_in_buf = False

            self._buf.extend(data)
            if video_kf:
                self._has_video_kf_in_buf = True
        return emitted_seq

    def _emit_locked(self, duration_sec: float) -> int:
        seq = self._seq
        self._seq += 1
        raw_payload = bytes(self._buf)
        self._buf.clear()
        payload = self._ts_tracker.ensure_psi_prefix(raw_payload)
        self.primary.enqueue(seq, duration_sec, payload)
        return seq

    def telemetry(self) -> Dict[str, object]:
        base = _build_ingest_telemetry(
            protocol="UPLOAD-LIVE",
            started_ts=self._started_ts,
            primary=self.primary.stats,
            backup=None,
            rtt_precision=1,
        ).to_dict()
        base["upload_stream_id"] = self.stream_id
        base["upload_watch_url"] = self.watch_url
        base["upload_hls_url"] = self.hls_url
        base["upload_handle"] = self.creator_handle
        base["upload_archive_video_id"] = self.archive_video_id
        base["upload_archive_watch_url"] = self.archive_watch_url
        return base

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            if len(self._buf) >= 188 and self._has_video_kf_in_buf and self._seg_start_ts is not None:
                self._emit_locked(max(0.5, time.monotonic() - self._seg_start_ts))
            self._buf.clear()
        self.primary.stop()
        try:
            st, data, _ = _json_request(
                self.base_url,
                "POST",
                f"/api/v1/live/{urllib.parse.quote(self.stream_id, safe='')}/end?archive={'true' if self.auto_archive else 'false'}",
                api_key=self._api_key,
                timeout_sec=8.0,
            )
            if st == 200:
                self.archive_video_id = str(data.get("archive_video_id") or "")
                stream = data.get("stream") if isinstance(data.get("stream"), dict) else {}
                self.archive_watch_url = str(stream.get("archive_watch_url") or "")
        except Exception:
            pass
