"""Native Windows Subsystem for Android backend (x86 / x86_64 firmware path).

This backend keeps Microsoft's WSA host (WsaService + WsaClient), which already
implements the WSA window/graphics/input/clipboard/notification integration, and
drives the installed subsystem through its launcher and ADB.

Imported x86/x86_64 images are inspected and mapped onto native WSA execution.
Booting an *arbitrary* x86_64 GSI in Microsoft's WSA requires a WSA-compatible
slot (the WSA-Reborn toolchain: split system_ext/product, VNDK v33 apex, WSA
fstab/vbmeta, bridge APK).  When such slots are present in the WSA install folder
(`system.vhdx.<slot>` + `system_ext.vhdx.<slot>` + `product.vhdx.<slot>`) this
engine lists them and can activate one (with backup of the live images).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from ..adb import Adb
from .base import Engine, EngineError

DEFAULT_PFN = "MicrosoftCorporationII.WindowsSubsystemForAndroid_8wekyb3d8bbwe"
DEFAULT_ADB_HOSTPORT = "127.0.0.1:58526"


def _ps(cmd: str, timeout: float = 30) -> str:
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return (p.stdout or "").strip()
    except Exception:
        return ""


class WsaNativeEngine(Engine):
    name = "wsa-native"

    # ---- discovery ------------------------------------------------------------
    def install_dir(self) -> Path | None:
        cands = [self.cfg.get("wsa_install_dir"), os.environ.get("WSA_INSTALL_DIR")]
        for c in cands:
            if c and (Path(c) / "AppxManifest.xml").exists():
                return Path(c)
        for p in (r"D:\WSA", r"C:\WSA", r"Program Files\WindowsApps\MicrosoftCorporationII.WindowsSubsystemForAndroid_2407.40000.4.0_x64__8wekyb3d8bbwe"):
            if (Path(p) / "AppxManifest.xml").exists():
                return Path(p)
        out = _ps("(Get-AppxPackage -Name MicrosoftCorporationII.WindowsSubsystemForAndroid | Select-Object -First 1).InstallLocation")
        if out and (Path(out) / "AppxManifest.xml").exists():
            return Path(out)
        return None

    def package_family(self) -> str:
        d = self.install_dir()
        if d:
            try:
                txt = (d / "AppxManifest.xml").read_text(encoding="utf-8", errors="replace")
                m = re.search(r'<Identity[^>]*\bName="([^"]+)"', txt)
                pub = re.search(r'<Identity[^>]*\bPublisher="([^"]+)"', txt)
                if m:
                    name = m.group(1)
                    pf = _ps(f"(Get-AppxPackage -Name {name} | Select-Object -First 1).PackageFamilyName")
                    if pf:
                        return pf
                    return f"{name}_8wekyb3d8bbwe"
            except Exception:
                pass
        return DEFAULT_PFN

    def info(self) -> dict:
        d = self.install_dir()
        svc = _ps("(Get-Service WsaService -ErrorAction SilentlyContinue).Status")
        info = {
            "available": bool(d),
            "install_dir": str(d) if d else None,
            "service_status": svc or "Unknown",
            "package_family": self.package_family(),
            "adb_hostport": self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT,
            "slots": self.list_slots() if d else [],
            "limits": (
                "x86/x86_64 firmware runs through the installed Microsoft WSA (native "
                "Hyper-V execution) and keeps WSA's own window/graphics/input stack. "
                "Arbitrary x86_64 GSIs need a WSA-compatible slot (WSA-Reborn conversion); "
                "stock WSA images and existing WSA-Reborn slots are listed automatically."
            ),
        }
        return info

    # ---- slots (WSA-Reborn compatible) ----------------------------------------
    def list_slots(self) -> list[dict]:
        d = self.install_dir()
        if not d:
            return []
        parts = ("system", "system_ext", "product")
        found: dict[str, dict] = {}
        for part in parts:
            for f in d.glob(f"{part}.vhdx.*"):
                suffix = f.name[len(part) + len(".vhdx."):]
                if not suffix or suffix.startswith("treble-backup"):
                    continue
                if suffix in ("ms13-stock",) or re.match(r"^[A-Za-z0-9_.-]+$", suffix):
                    found.setdefault(suffix, {})[part] = f.name
        slots = []
        for suffix, files in sorted(found.items()):
            size = 0
            for fn in files.values():
                try:
                    size += (d / fn).stat().st_size
                except OSError:
                    pass
            slots.append({"slot": suffix, "files": files, "complete": len(files) == 3, "size": size})
        return slots

    def active_slot(self) -> str:
        return self.cfg.get("wsa_active_slot") or "live"

    def switch_slot(self, slot: str) -> dict:
        """Activate a WSA-Reborn slot by copying its three vhdx files over the live ones.

        WSA must be stopped.  The replaced live images are saved with the suffix
        ``treble-backup`` (only once, until explicitly replaced).
        """
        d = self.install_dir()
        if not d:
            raise EngineError("WSA install folder not found")
        if slot in ("live", ""):
            return {"ok": True, "active_slot": "live"}
        slots = {s["slot"]: s for s in self.list_slots()}
        if slot not in slots:
            raise EngineError(f"WSA slot not found: {slot}")
        if not slots[slot]["complete"]:
            raise EngineError(f"WSA slot '{slot}' is incomplete (needs system, system_ext, product vhdx)")
        if self.is_running({}):
            raise EngineError("stop WSA before switching slots")
        if self.cfg.get("wsa_install_readonly"):
            raise EngineError("WSA install folder is read-only (Store install); use a folder-registered WSA (WSABuilds / WSA-Reborn)")
        backup_dir = d / "treble-backup"
        backup_dir.mkdir(exist_ok=True)
        for part in ("system", "system_ext", "product"):
            live = d / f"{part}.vhdx"
            slot_file = d / f"{part}.vhdx.{slot}"
            if live.exists() and not (backup_dir / f"{part}.vhdx").exists():
                try:
                    shutil.copy2(live, backup_dir / f"{part}.vhdx")
                except Exception as e:
                    raise EngineError(f"cannot back up {live.name}: {e}")
            tmp = d / f"{part}.vhdx.treble-tmp"
            shutil.copy2(slot_file, tmp)
            os.replace(tmp, live)
        self.cfg.set("wsa_active_slot", slot)
        return {"ok": True, "active_slot": slot}

    # ---- adb -------------------------------------------------------------------
    def _find_hostport(self) -> str:
        hostport = self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT
        adb = Adb(self.cfg, hostport)
        adb.connect(hostport)
        if adb.state(serial=hostport) == "device":
            return hostport
        # fall back: discover listening port of WsaService / WsaClient
        out = _ps(
            "$pids = @(Get-Process WsaService,WsaClient -ErrorAction SilentlyContinue | ForEach-Object Id);"
            "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $pids -contains $_.OwningProcess } |"
            " Select-Object -ExpandProperty LocalPort"
        )
        for port in out.split():
            if port.isdigit():
                hp = f"127.0.0.1:{port}"
                adb.connect(hp)
                if adb.state(serial=hp) == "device":
                    return hp
        return hostport

    def adb(self, inst: dict | None = None) -> Adb:
        serial = None
        if inst:
            serial = (self._procs.get(inst.get("id", "")) or {}).get("serial")
        return Adb(self.cfg, serial or self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT)

    # ---- engine interface -----------------------------------------------------
    def prepare(self, inst: dict, rom: dict):
        d = self.install_dir()
        if not d:
            raise EngineError(
                "Native WSA was not found on this machine. Install Microsoft WSA "
                "(or a WSABuilds folder registration) to run x86/x86_64 firmware, "
                "or override the instance backend to an emulator backend."
            )
        a = rom.get("analysis", {})
        notes = []
        s = (a.get("padding") or "")
        slot = rom.get("wsa_slot")
        if slot:
            notes.append(f"ROM is associated with WSA slot '{slot}'")
        else:
            notes.append(
                "Native WSA path: the installed WSA (and its currently active slot) is "
                "started. To boot this imported x86/x86_64 image itself, convert it to a "
                "WSA-Reborn compatible slot, then associate it with this instance."
            )
        return {"notes": notes}

    def start(self, inst: dict, rom: dict, progress=None) -> dict:
        def say(msg):
            if progress:
                try:
                    progress(None, msg)
                except Exception:
                    pass
        d = self.install_dir()
        if not d:
            raise EngineError("Native WSA is not installed")
        # optional slot activation
        slot = inst.get("wsa_slot") or rom.get("wsa_slot")
        if slot and slot != self.active_slot():
            say(f"activating WSA slot '{slot}'...")
            self.switch_slot(slot)
        say("starting native WSA (WsaService / WsaClient)...")
        pfn = self.package_family()
        _ps(f'Start-Process "shell:AppsFolder\\{pfn}!App"', timeout=20)
        # wait for adb
        deadline = time.time() + 150
        hostport = self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT
        adb = Adb(self.cfg, hostport)
        ready = False
        while time.time() < deadline:
            try:
                adb.start_server()
                adb.connect(hostport, timeout=5)
                if adb.state(serial=hostport) == "device":
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(2)
        if not ready:
            hostport = self._find_hostport()
            adb = Adb(self.cfg, hostport)
            ready = adb.state(serial=hostport) == "device"
        info = {
            "backend": self.name,
            "serial": hostport,
            "hostport": hostport,
            "mode": "native-wsa",
            "window_stack": "WSA host (WsaClient window/graphics/input)",
            "slot": self.active_slot(),
            "started_at": time.time(),
            "adb_ready": ready,
        }
        self._procs[inst["id"]] = info
        say("WSA started" if ready else "WSA launch requested; adb not ready yet (enable Developer mode in WSA settings)")
        return info

    def stop(self, inst: dict) -> bool:
        # ask Android to shut down first (works when adb is connected), then try the service
        info = self._procs.get(inst.get("id", "")) or {}
        hp = info.get("serial") or self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT
        try:
            Adb(self.cfg, hp).shell("reboot -p", timeout=5)
        except Exception:
            pass
        _ps("Stop-Process -Name WsaClient -Force -ErrorAction SilentlyContinue; "
            "try { Stop-Service WsaService -Force -ErrorAction Stop } catch { }")
        self._procs.pop(inst.get("id", ""), None)
        return True

    def is_running(self, inst: dict) -> bool:
        hp = (self._procs.get(inst.get("id", "")) or {}).get("serial") or self.cfg.get("wsa_adb") or DEFAULT_ADB_HOSTPORT
        try:
            adb = Adb(self.cfg, hp)
            if adb.state(serial=hp) == "device":
                return True
        except Exception:
            pass
        out = _ps("(Get-Process WsaClient -ErrorAction SilentlyContinue | Measure-Object).Count")
        return out.isdigit() and int(out) > 0
