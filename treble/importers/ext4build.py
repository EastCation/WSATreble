"""Build ext4 images from directory trees using e2fsprogs (native or via WSL)."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path


def _wsl_path(p: Path) -> str:
    s = str(Path(p).resolve())
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
    if not m:
        return s.replace("\\", "/")
    drive, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def build_ext4_from_dir(tree_dir: Path, out_img: Path, label: str = "system",
                        size_mb: int | None = None, wsl_distro: str | None = None) -> Path:
    tree_dir = Path(tree_dir).resolve()
    out_img = Path(out_img).resolve()
    if not tree_dir.is_dir():
        raise ValueError(f"not a directory: {tree_dir}")
    if size_mb is None:
        total = 0
        for root, _dirs, files in os.walk(tree_dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        size_mb = int(total * 1.25 / (1024 * 1024)) + 96
    blocks = max(size_mb, 64) * 256  # 4K blocks

    mke2fs = shutil.which("mke2fs") or ("/usr/sbin/mke2fs" if os.path.exists("/usr/sbin/mke2fs") else None)
    if mke2fs and os.name != "nt":
        cmd = [mke2fs, "-q", "-t", "ext4", "-b", "4096", "-L", label, "-d", str(tree_dir), str(out_img), str(blocks)]
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace")
        if p.returncode != 0:
            raise RuntimeError(f"mke2fs failed: {p.stdout.strip()}")
        return out_img

    wsl = shutil.which("wsl.exe") or shutil.which("wsl")
    if not wsl:
        raise RuntimeError(
            "building an ext4 image from a file tree needs mke2fs (e2fsprogs). "
            "Install e2fsprogs in WSL (or Linux) and make sure `wsl.exe` is on PATH."
        )
    out_img.parent.mkdir(parents=True, exist_ok=True)
    cmdline = (
        f"mke2fs -q -t ext4 -b 4096 -L {shlex.quote(label)} -d {shlex.quote(_wsl_path(tree_dir))} "
        f"{shlex.quote(_wsl_path(out_img))} {blocks}"
    )
    cmd = [wsl]
    if wsl_distro:
        cmd += ["-d", wsl_distro]
    cmd += ["--", "bash", "-lc", cmdline]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0 or not out_img.exists():
        raise RuntimeError(
            "failed to build ext4 image via WSL mke2fs: "
            + (p.stdout or "").strip()[-500:]
        )
    return out_img
