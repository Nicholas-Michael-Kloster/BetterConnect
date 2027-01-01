"""Live YouTube Dual-Path TLS/TCP preflight probe for BetterConnect."""

from __future__ import annotations

import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


YOUTUBE_ENDPOINTS = (
    ("rtmps_primary", "a.rtmps.youtube.com", 443, "RTMPS Primary"),
    ("rtmps_backup", "b.rtmps.youtube.com", 443, "RTMPS Backup"),
    ("hls_primary", "a.upload.youtube.com", 443, "HLS Primary (copy=0)"),
    ("hls_backup", "b.upload.youtube.com", 443, "HLS Backup (copy=1)"),
)


@dataclass
class ProbeResult:
    key: str
    label: str
    host: str
    port: int
    ok: bool
    rtt_ms: float
    tls_version: str
    error: str = ""
    tls_cipher: str = ""
    tcp_rtt_ms: float = 0.0
    tls_rtt_ms: float = 0.0


PreflightResult = ProbeResult


def probe_tls_endpoint(
    key: str,
    host: str,
    port: int,
    label: str,
    timeout_sec: float = 3.5,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> ProbeResult:
    ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
    t0 = time.monotonic()
    tcp_rtt_ms = 0.0
    try:
        with socket.create_connection((host, port), timeout=timeout_sec) as raw:
            t_tcp = time.monotonic()
            tcp_rtt_ms = round((t_tcp - t0) * 1000.0, 2)
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                t_tls = time.monotonic()
                tls_rtt_ms = round((t_tls - t_tcp) * 1000.0, 2)
                rtt = round((t_tls - t0) * 1000.0, 2)
                ver = tls.version() or "TLS"
                cipher_info = tls.cipher()
                cipher = str(cipher_info[0]) if cipher_info else ""
                return ProbeResult(
                    key=key,
                    label=label,
                    host=host,
                    port=port,
                    ok=True,
                    rtt_ms=rtt,
                    tls_version=ver,
                    tls_cipher=cipher,
                    tcp_rtt_ms=tcp_rtt_ms,
                    tls_rtt_ms=tls_rtt_ms,
                )
    except Exception as exc:
        t_err = time.monotonic()
        rtt = round((t_err - t0) * 1000.0, 2)
        tls_rtt_ms = round(max(0.0, (t_err - t0) * 1000.0 - tcp_rtt_ms), 2) if tcp_rtt_ms > 0.0 else 0.0
        return ProbeResult(
            key=key,
            label=label,
            host=host,
            port=port,
            ok=False,
            rtt_ms=rtt,
            tls_version="",
            error=type(exc).__name__,
            tls_cipher="",
            tcp_rtt_ms=tcp_rtt_ms,
            tls_rtt_ms=tls_rtt_ms,
        )


def run_youtube_preflight(
    timeout_sec: float = 3.5,
    endpoints: Optional[Sequence[Tuple[str, str, int, str]]] = None,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Dict[str, Any]:
    """Probe YouTube Live ingest servers concurrently over TLS (supports custom endpoints)."""
    target_endpoints = list(YOUTUBE_ENDPOINTS if endpoints is None else endpoints)
    results: List[ProbeResult] = []
    if target_endpoints:
        workers = max(1, min(8, len(target_endpoints)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(probe_tls_endpoint, k, h, p, lbl, timeout_sec, ssl_context)
                for k, h, p, lbl in target_endpoints
            ]
            for fut in futs:
                results.append(fut.result())

    by_key = {r.key: r for r in results}
    rtmps_p = by_key.get("rtmps_primary")
    rtmps_b = by_key.get("rtmps_backup")
    hls_p = by_key.get("hls_primary")
    hls_b = by_key.get("hls_backup")
    rtmps_dual_ok = bool(rtmps_p and rtmps_p.ok and rtmps_b and rtmps_b.ok)
    hls_dual_ok = bool(hls_p and hls_p.ok and hls_b and hls_b.ok)

    ok_rtts = [r.rtt_ms for r in results if r.ok]
    avg_rtt = round(sum(ok_rtts) / len(ok_rtts), 2) if ok_rtts else 0.0

    if not ok_rtts:
        recommendation = "OFFLINE (check network connection before going live)"
        recommended_bitrate = 4500
        recommended_protocol = "rtmps"
    elif avg_rtt <= 90.0:
        recommendation = "EXCELLENT · 1080p30 · 6000k Dual"
        recommended_bitrate = 6000
        recommended_protocol = "rtmps" if rtmps_dual_ok else "hls"
    elif avg_rtt <= 180.0:
        recommendation = "GOOD · 1080p30 · 5000k Dual"
        recommended_bitrate = 5000
        recommended_protocol = "hls" if hls_dual_ok else "rtmps"
    else:
        recommendation = "HIGH RTT · Use HLS PUT Dual"
        recommended_bitrate = 4500
        recommended_protocol = "hls" if hls_dual_ok else "rtmps"

    return {
        "all_ok": bool(results) and all(r.ok for r in results),
        "rtmps_dual_ok": rtmps_dual_ok,
        "hls_dual_ok": hls_dual_ok,
        "avg_rtt_ms": avg_rtt,
        "recommended_protocol": recommended_protocol,
        "recommended_bitrate_kbps": recommended_bitrate,
        "recommendation": recommendation,
        "endpoints": [asdict(r) for r in results],
    }
