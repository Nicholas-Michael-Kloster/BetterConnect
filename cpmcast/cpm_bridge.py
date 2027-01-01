"""Python bridge invoking our compiled ISO C99 Z80 CP/M 2.2 kernel and Drive A: .COM binaries."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict

from .config import DEFAULT_IPC_SOCK


REPO_ROOT = Path(__file__).resolve().parent.parent
KERNEL_BIN = REPO_ROOT / "bin" / "cpm-kernel"
DISK_A_DIR = REPO_ROOT / "disk_a"


def _error_result(
    rc: int,
    exit_code: int,
    output: str,
    error: str,
) -> Dict[str, Any]:
    return {
        "rc": rc,
        "exit_code": exit_code,
        "steps": 0,
        "cycles": 0,
        "status_bits": 0,
        "ext_status_bits": 0,
        "pip_state": 0x07,
        "fps": 0,
        "kbps": 0,
        "dropped": 0,
        "transport_mode": 0,
        "ipc_connected": False,
        "output": output,
        "error": error,
        "state": {},
    }


def exec_cpm_command(
    cmdline: str,
    ipc_sock: str = DEFAULT_IPC_SOCK,
    disk_a: Path = DISK_A_DIR,
    kernel_bin: Path = KERNEL_BIN,
    timeout_sec: float = 12.0,
) -> Dict[str, Any]:
    """Run a single CP/M command through the genuine C99 Z80 CPU + .COM binary."""
    if not str(cmdline).strip():
        return _error_result(1, 1, "Empty CP/M command\n", "empty_command")
    if not kernel_bin.exists():
        return _error_result(
            127,
            -1,
            f"CP/M kernel binary missing: {kernel_bin} (run 'make all')\n",
            "missing_binary",
        )
    effective_timeout = max(0.2, float(timeout_sec))
    cmd = [
        str(kernel_bin),
        "--disk-a",
        str(disk_a),
        "--ipc",
        ipc_sock,
        "-c",
        cmdline,
        "--json",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=effective_timeout)
    except subprocess.TimeoutExpired:
        return _error_result(
            124,
            -1,
            f"CP/M command timed out after {effective_timeout:.1f}s\n",
            "timeout",
        )
    except OSError as exc:
        return _error_result(
            126,
            -1,
            f"CP/M kernel OS error: {exc}\n",
            "os_error",
        )

    lines = proc.stdout.strip().splitlines()
    line = lines[-1] if lines else "{}"
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        stderr_tail = proc.stderr.strip()
        msg = f"CP/M kernel returned invalid JSON ({exc})"
        if stderr_tail:
            msg = f"{msg}: {stderr_tail}"
        return _error_result(
            proc.returncode if proc.returncode != 0 else 1,
            proc.returncode,
            msg + "\n",
            "invalid_json",
        )
    if not isinstance(data, dict):
        return _error_result(1, proc.returncode, "CP/M kernel returned non-object JSON\n", "invalid_json")
    data["exit_code"] = proc.returncode
    data.setdefault("state", {})
    return data
