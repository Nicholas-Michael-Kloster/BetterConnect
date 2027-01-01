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


def exec_cpm_command(
    cmdline: str,
    ipc_sock: str = DEFAULT_IPC_SOCK,
    disk_a: Path = DISK_A_DIR,
    kernel_bin: Path = KERNEL_BIN,
    timeout_sec: float = 12.0,
) -> Dict[str, Any]:
    """Run a single CP/M command through the genuine C99 Z80 CPU + .COM binary."""
    if not kernel_bin.exists():
        raise FileNotFoundError(f"CP/M kernel binary missing: {kernel_bin} (run 'make all')")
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
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
    line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "{}"
    data = json.loads(line)
    data["exit_code"] = proc.returncode
    return data
