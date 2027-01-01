"""Live YouTube Dual-Path TLS/TCP preflight probe for BetterConnect."""

from __future__ import annotations

import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, Dict, List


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


def probe_tls_endpoint(
    key: str,
    host: str,
    port: int,
    label: str,
    timeout_sec: float = 3.5,
) -> ProbeResult:
    ctx = ssl.create_default_context()
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout_sec) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                rtt = round((time.monotonic() - t0) * 1000.0, 1)
                ver = tls.version() or "TLS"
                return ProbeResult(
                    key=key,
                    label=label,
                    host=host,
                    port=port,
                    ok=True,
                    rtt_ms=rtt,
                    tls_version=ver,
                )
    except Exception as exc:
        rtt = round((time.monotonic() - t0) * 1000.0, 1)
        return ProbeResult(
            key=key,
            label=label,
            host=host,
            port=port,
            ok=False,
            rtt_ms=rtt,
            tls_version="",
            error=type(exc).__name__,
        )


def run_youtube_preflight(timeout_sec: float = 3.5) -> Dict[str, Any]:
    """Probe all four YouTube Live ingest servers concurrently over TLS."""
    results: List[ProbeResult] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(probe_tls_endpoint, k, h, p, lbl, timeout_sec)
            for k, h, p, lbl in YOUTUBE_ENDPOINTS
        ]
        for fut in futs:
            results.append(fut.result())

    by_key = {r.key: r for r in results}
    rtmps_dual_ok = by_key["rtmps_primary"].ok and by_key["rtmps_backup"].ok
    hls_dual_ok = by_key["hls_primary"].ok and by_key["hls_backup"].ok
    ok_rtts = [r.rtt_ms for r in results if r.ok]
    avg_rtt = round(sum(ok_rtts) / len(ok_rtts), 1) if ok_rtts else 0.0

    if avg_rtt == 0.0:
        recommendation = "OFFLINE (check network connection before going live)"
        recommended_bitrate = 4500
        recommended_protocol = "rtmps"
    elif avg_rtt <= 90.0:
        recommendation = "EXCELLENT (1080p30 @ 6000 kbps CBR, Primary+Backup Active-Active)"
        recommended_bitrate = 6000
        recommended_protocol = "rtmps" if rtmps_dual_ok else "hls"
    elif avg_rtt <= 180.0:
        recommendation = "GOOD (1080p30 @ 5000 kbps CBR, HLS PUT or RTMPS Dual)"
        recommended_bitrate = 5000
        recommended_protocol = "hls" if hls_dual_ok else "rtmps"
    else:
        recommendation = "HIGH LATENCY (use HLS PUT copy=0+1 for resilient segment retry)"
        recommended_bitrate = 4500
        recommended_protocol = "hls" if hls_dual_ok else "rtmps"

    return {
        "all_ok": all(r.ok for r in results),
        "rtmps_dual_ok": rtmps_dual_ok,
        "hls_dual_ok": hls_dual_ok,
        "avg_rtt_ms": avg_rtt,
        "recommended_protocol": recommended_protocol,
        "recommended_bitrate_kbps": recommended_bitrate,
        "recommendation": recommendation,
        "endpoints": [asdict(r) for r in results],
    }
