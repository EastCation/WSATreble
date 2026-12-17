"""Thin wrapper around adb used by all backends and the host integration layer."""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path


class AdbError(Exception):
    pass


class Adb:
    def __init__(self, cfg, serial: str | None = None):
        self.cfg = cfg
        self.serial = serial

    @property
    def exe(self) -> str:
        exe = self.cfg.adb() or "adb"
        return str(exe)

    def _base(self) -> list[str]:
        cmd = [self.exe]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def run(self, args: list[str], timeout: float = 30, serial: str | None = None,
            host_wide: bool = False) -> subprocess.CompletedProcess:
        cmd = [self.exe]
        if not host_wide and (serial or self.serial):
            cmd += ["-s", serial or self.serial]
        cmd += args
        try:
            return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except FileNotFoundError as e:
            raise AdbError(f"adb not found: {self.exe}") from e
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(cmd, 124, e.stdout or "", (e.stderr or "") + "\n[timeout]")

    def start_server(self):
        return self.run(["start-server"], timeout=20, host_wide=True)

    def devices(self) -> list[dict]:
        p = self.run(["devices", "-l"], timeout=15, host_wide=True)
        out = []
        for line in p.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            serial, state = parts[0], parts[1] if len(parts) > 1 else "unknown"
            extra = {}
            for tok in parts[2:]:
                if ":" in tok:
                    k, v = tok.split(":", 1)
                    extra[k] = v
            out.append({"serial": serial, "state": state, **extra})
        return out

    def connect(self, hostport: str, timeout: float = 10) -> bool:
        p = self.run(["connect", hostport], timeout=timeout, host_wide=True)
        return "connected" in (p.stdout + p.stderr).lower() and "cannot" not in (p.stdout + p.stderr).lower()

    def disconnect(self, hostport: str | None = None):
        self.run(["disconnect"] + ([hostport] if hostport else []), timeout=10, host_wide=True)

    def forward(self, local_port: int, remote_port: int = 5600,
                serial: str | None = None) -> tuple[bool, str]:
        p = self.run(["forward", f"tcp:{int(local_port)}", f"tcp:{int(remote_port)}"],
                     timeout=10, serial=serial)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return p.returncode == 0, out

    def forward_remove(self, local_port: int, serial: str | None = None):
        try:
            self.run(["forward", "--remove", f"tcp:{int(local_port)}"], timeout=8, serial=serial)
        except Exception:
            pass

    def forward_list(self, serial: str | None = None) -> list[tuple[str, str]]:
        p = self.run(["forward", "--list"], timeout=8, host_wide=True)
        out = []
        for line in (p.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 3 and serial and parts[0] != serial:
                continue
            if len(parts) >= 3:
                out.append((parts[1], parts[2]))
        return out

    def state(self, serial: str | None = None) -> str:
        p = self.run(["get-state"], timeout=8, serial=serial)
        return p.stdout.strip() if p.returncode == 0 else "offline"

    def wait_for_device(self, timeout: float = 300, serial: str | None = None) -> bool:
        try:
            subprocess.run([self.exe, "wait-for-device"], timeout=timeout,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False

    def shell(self, cmd: str | list[str], timeout: float = 30, serial: str | None = None) -> str:
        if isinstance(cmd, list):
            cmd = " ".join(_q(x) for x in cmd)
        p = self.run(["shell", cmd], timeout=timeout, serial=serial)
        return (p.stdout or "").strip()

    def shell_stream(self, cmd: str, serial: str | None = None) -> subprocess.Popen:
        full = [self.exe] + (["-s", serial or self.serial] if (serial or self.serial) else []) + ["shell", cmd]
        return subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)

    def getprop(self, key: str, serial: str | None = None) -> str:
        return self.shell(["getprop", key], timeout=10, serial=serial)

    def boot_completed(self, serial: str | None = None) -> bool:
        return self.getprop("sys.boot_completed", serial=serial).strip() == "1"

    def install(self, apk: str | Path, serial: str | None = None, reinstall: bool = True) -> tuple[bool, str]:
        args = ["install"]
        if reinstall:
            args.append("-r")
        args.append(str(apk))
        p = self.run(args, timeout=300, serial=serial)
        out = (p.stdout + "\n" + p.stderr).strip()
        return ("Success" in out), out

    def uninstall(self, package: str, serial: str | None = None) -> tuple[bool, str]:
        p = self.run(["uninstall", package], timeout=60, serial=serial)
        return ("Success" in (p.stdout + p.stderr)), (p.stdout + p.stderr).strip()

    def push(self, local: str | Path, remote: str, serial: str | None = None) -> tuple[bool, str]:
        p = self.run(["push", str(local), remote], timeout=600, serial=serial)
        return p.returncode == 0, (p.stdout + p.stderr).strip()

    def pull(self, remote: str, local: str | Path, serial: str | None = None) -> tuple[bool, str]:
        p = self.run(["pull", remote, str(local)], timeout=600, serial=serial)
        return p.returncode == 0, (p.stdout + p.stderr).strip()

    def screencap_png(self, out_path: str | Path, serial: str | None = None) -> bool:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [self.exe] + (["-s", serial or self.serial] if (serial or self.serial) else []) + ["exec-out", "screencap", "-p"]
        try:
            with open(out_path, "wb") as f:
                p = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, timeout=30)
            return p.returncode == 0 and out_path.stat().st_size > 100
        except Exception:
            return False

    def screencap_bytes(self, serial: str | None = None, timeout: float = 25) -> bytes | None:
        cmd = [self.exe] + (["-s", serial or self.serial] if (serial or self.serial) else []) + \
              ["exec-out", "screencap", "-p"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
            if p.returncode == 0 and p.stdout[:8] == b"\x89PNG\r\n\x1a\n" and len(p.stdout) > 100:
                return p.stdout
        except Exception:
            pass
        return None

    def logcat(self, lines: int = 200, serial: str | None = None) -> str:
        p = self.run(["logcat", "-d", "-t", str(int(lines)), "-v", "threadtime"], timeout=25, serial=serial)
        return (p.stdout or "").strip()

    def packages(self, third_party_only: bool = True, serial: str | None = None) -> list[str]:
        out = self.shell("pm list packages" + (" -3" if third_party_only else ""), timeout=20, serial=serial)
        pkgs = []
        for line in out.splitlines():
            if line.startswith("package:"):
                pkgs.append(line.split(":", 1)[1].strip())
        pkgs.sort()
        return pkgs

    def package_label(self, pkg: str, serial: str | None = None) -> str:
        # dumpsys is heavier; keep to a single grep-friendly command
        out = self.shell(f"dumpsys package {pkg} | grep -m1 -A1 'applicationInfo'", timeout=15, serial=serial)
        return out

    def tap(self, x: int, y: int, serial: str | None = None):
        self.shell(f"input tap {int(x)} {int(y)}", timeout=10, serial=serial)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300, serial: str | None = None):
        self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}", timeout=15, serial=serial)

    def keyevent(self, key: str | int, serial: str | None = None):
        self.shell(f"input keyevent {key}", timeout=10, serial=serial)

    def input_text(self, text: str, serial: str | None = None):
        safe = text.replace(" ", "%s").replace("'", "\\'").replace('"', '\\"')
        self.shell(f"input text '{safe}'", timeout=10, serial=serial)


def _q(s: str) -> str:
    s = str(s)
    if re.match(r"^[A-Za-z0-9_@%+=:,./-]+$", s):
        return s
    return "'" + s.replace("'", "'\\''") + "'"
