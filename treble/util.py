from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path


def new_id(prefix: str = "") -> str:
    return prefix + secrets.token_hex(4)


def human_size(n: float | int | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default if default is not None else {}


def write_json(path: Path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def run(cmd, timeout: int | None = None, cwd=None, env=None, capture=True):
    """Run a command (list or string). Returns CompletedProcess with text output."""
    if isinstance(cmd, str):
        shell = True
    else:
        shell = False
    try:
        p = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if capture else None,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            shell=shell,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        return p
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return subprocess.CompletedProcess(cmd, 124, out + f"\n[timeout after {timeout}s]")


def now_ts() -> float:
    return time.time()


def free_space_gb(path: Path) -> float:
    try:
        return shutil_disk_usage(path)
    except Exception:
        return 0.0


def shutil_disk_usage(path: Path) -> float:
    import shutil
    return shutil.disk_usage(str(path)).free / (1024 ** 3)


def die(msg: str, code: int = 1):
    print(msg, file=sys.stderr)
    raise SystemExit(code)
