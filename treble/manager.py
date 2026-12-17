"""Central runtime manager shared by the CLI, web server and host window."""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .adb import Adb
from .config import Config
from .engines.base import EngineError
from .engines.emulator import EmulatorArm64Engine
from .engines.qemu import QemuArm64Engine
from .engines.wsa import WsaNativeEngine
from .library import Library
from .util import new_id, now_ts, read_json, write_json


def copy_to_clipboard(text: str) -> bool:
    if text is None:
        return False
    # 1) tkinter (works when called from the GUI process)
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        r.clipboard_clear()
        r.clipboard_append(text)
        r.update()
        r.destroy()
        return True
    except Exception:
        pass
    # 2) PowerShell fallback (server process)
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$t=[Console]::In.ReadToEnd(); Set-Clipboard -Value $t"],
            input=text, capture_output=True, text=True, encoding="utf-8", timeout=8)
        return p.returncode == 0
    except Exception:
        return False


def paste_from_clipboard() -> str | None:
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        try:
            v = r.clipboard_get()
        except Exception:
            v = ""
        r.destroy()
        if v:
            return v
    except Exception:
        pass
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
            capture_output=True, timeout=8)
        if p.returncode == 0:
            return p.stdout.decode("utf-8", "replace").rstrip("\r\n")
    except Exception:
        pass
    return None


class Manager:
    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config()
        self.library = Library(self.cfg)
        self.engines = {
            "qemu-arm64": QemuArm64Engine(self.cfg, self.library),
            "emulator-arm64": EmulatorArm64Engine(self.cfg, self.library),
            "wsa-native": WsaNativeEngine(self.cfg, self.library),
        }
        self.jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()
        self._screen_cache: dict[str, tuple[float, bytes]] = {}

    # ---- engines ---------------------------------------------------------------
    def engine(self, name: str):
        if name not in self.engines:
            raise EngineError(f"unknown engine: {name}")
        return self.engines[name]

    def engine_for(self, inst: dict):
        name = inst.get("backend")
        if name not in self.engines:
            abi = (inst.get("abi") or "").lower()
            name = "wsa-native" if abi in ("x86_64", "x86", "amd64") else "qemu-arm64"
        return self.engines[name]

    def engine_status(self) -> dict:
        out = {}
        for k, e in self.engines.items():
            try:
                out[k] = e.info()
            except Exception as ex:
                out[k] = {"available": False, "error": str(ex)}
        return out

    # ---- background jobs ---------------------------------------------------------
    def create_job(self, kind: str, title: str = "") -> dict:
        jid = new_id("job")
        j = {"id": jid, "kind": kind, "title": title, "state": "queued",
             "progress": 0.0, "message": "queued", "events": [{"t": time.time(), "p": 0.0, "m": "queued"}],
             "created_at": time.time(), "result": None, "error": None}
        with self._jobs_lock:
            self.jobs[jid] = j
            # prune old finished jobs
            if len(self.jobs) > 100:
                for k in sorted(self.jobs, key=lambda k: self.jobs[k]["created_at"])[:20]:
                    if self.jobs[k]["state"] in ("done", "error"):
                        self.jobs.pop(k, None)
        return j

    def update_job(self, jid: str, frac=None, msg=None, state=None, error=None, result=None):
        with self._jobs_lock:
            j = self.jobs.get(jid)
            if not j:
                return
            if frac is not None:
                j["progress"] = float(max(0.0, min(1.0, frac)))
            if msg is not None:
                j["message"] = str(msg)
                j["events"].append({"t": time.time(), "p": j["progress"], "m": str(msg)})
                if len(j["events"]) > 400:
                    j["events"] = j["events"][-400:]
            if state is not None:
                j["state"] = state
            if error is not None:
                j["error"] = str(error)
            if result is not None:
                j["result"] = result

    def run_job(self, jid: str, fn):
        def target():
            self.update_job(jid, state="running", msg="working...")
            try:
                res = fn(lambda frac, msg: self.update_job(jid, frac=frac, msg=msg))
                self.update_job(jid, state="done", frac=1.0, msg="done", result=res)
            except Exception as e:
                self.update_job(jid, state="error", msg=f"failed: {e}", error=str(e))
        t = threading.Thread(target=target, daemon=True, name=f"treble-{jid}")
        t.start()
        return jid

    def job(self, jid: str) -> dict | None:
        with self._jobs_lock:
            return self.jobs.get(jid)

    # ---- importing ---------------------------------------------------------------
    def start_import_job(self, source: str, name: str | None = None) -> dict:
        from .importers import pipeline
        j = self.create_job("import", f"Import {Path(source).name}")

        def work(progress):
            m = pipeline.import_firmware(self.cfg, source, display_name=name, progress=progress)
            return self._rom_summary(m, full=False)
        self.run_job(j["id"], work)
        return j

    def _rom_summary(self, m: dict, full: bool = False) -> dict:
        a = m.get("analysis") or {}
        out = {
            "id": m.get("id"),
            "name": m.get("name"),
            "source": m.get("source"),
            "source_name": m.get("source_name"),
            "source_size": m.get("source_size"),
            "imported_at": m.get("imported_at"),
            "kind": m.get("kind"),
            "system_img": m.get("system_img"),
            "system_size": a.get("system_size"),
            "suggested": m.get("suggested"),
            "compat": m.get("compat"),
            "warnings": m.get("warnings"),
            "parts": [{"name": p.get("name"), "size": p.get("size"), "role": p.get("role")}
                      for p in (m.get("parts") or [])],
            "analysis": {
                "abi": a.get("abi"), "arch": a.get("arch"), "abilist": a.get("abilist"),
                "android": a.get("android"), "sdk": a.get("sdk"), "treble": a.get("treble"),
                "is_gsi": a.get("is_gsi"), "brand": a.get("brand"),
                "manufacturer": a.get("manufacturer"), "model": a.get("model"),
                "device": a.get("device"), "product": a.get("product"),
                "fingerprint": a.get("fingerprint"), "build_id": a.get("build_id"),
                "build_type": a.get("build_type"), "display_id": a.get("display_id"),
                "security_patch": a.get("security_patch"), "layout": a.get("layout"),
                "nested_product": a.get("nested_product"),
                "nested_system_ext": a.get("nested_system_ext"),
                "apex_count": a.get("apex_count"), "warnings": a.get("warnings") or [],
            },
        }
        if full:
            out["analysis"]["props"] = a.get("props") or {}
            out["notes"] = m.get("notes") or []
        return out

    def roms(self) -> list[dict]:
        return [self._rom_summary(m) for m in self.library.roms()]

    # ---- instances -----------------------------------------------------------------
    def list_instances(self) -> list[dict]:
        return [self.instance_status(i) for i in self.library.instances()]

    def instance_status(self, inst: dict) -> dict:
        eng = self.engine_for(inst)
        try:
            rt = eng.runtime(inst) or {}
            running = eng.is_running(inst)
        except Exception:
            rt, running = {}, False
        rom = self.library.rom(inst.get("rom_id", "")) if inst.get("rom_id") else None
        state = "stopped"
        if running:
            state = rt.get("state") or "starting"
        out = dict(inst)
        out["status"] = {
            "state": state,
            "running": bool(running),
            "adb_state": rt.get("adb_state"),
            "boot_completed": bool(rt.get("boot_completed")),
            "serial": rt.get("serial"),
            "pid": rt.get("pid"),
            "console_port": rt.get("console_port"),
            "adb_port": rt.get("adb_port"),
            "started_at": rt.get("started_at"),
            "system_overlay": rt.get("system_overlay"),
            "acceleration": rt.get("acceleration"),
            "window_stack": rt.get("window_stack"),
            "bridge_port": rt.get("bridge_port"),
            "bridge_ready": bool(rt.get("bridge_ready")),
        }
        out["rom"] = {
            "id": rom.get("id"), "name": rom.get("name"),
            "android": (rom.get("analysis") or {}).get("android"),
            "abi": (rom.get("analysis") or {}).get("abi"),
            "model": (rom.get("analysis") or {}).get("model"),
        } if rom else None
        return out

    def create_instance(self, name: str, rom_id: str, backend: str | None = None,
                        config: dict | None = None) -> dict:
        inst = self.library.create_instance(name, rom_id, backend=backend, config=config)
        return self.instance_status(inst)

    def start_instance(self, iid: str, progress=None) -> dict:
        inst = self.library.instance(iid)
        if not inst:
            raise KeyError(f"instance not found: {iid}")
        rom = self.library.rom(inst["rom_id"])
        if not rom:
            raise EngineError(f"ROM not found for instance: {inst['rom_id']}")
        eng = self.engine_for(inst)
        rt = eng.start(inst, rom, progress=progress)
        # persist useful runtime bits
        self.library.update_instance(iid, last_started=now_ts())
        return rt

    def stop_instance(self, iid: str) -> bool:
        inst = self.library.instance(iid)
        if not inst:
            raise KeyError(f"instance not found: {iid}")
        return self.engine_for(inst).stop(inst)

    def adb_for(self, inst: dict) -> Adb:
        eng = self.engine_for(inst)
        if hasattr(eng, "adb"):
            return eng.adb(inst)
        rt = eng.runtime(inst) or {}
        return Adb(self.cfg, rt.get("serial"))

    # ---- device operations ------------------------------------------------------------
    def screenshot_bytes(self, iid: str, max_age: float = 0.0) -> bytes | None:
        inst = self.library.instance(iid)
        if not inst:
            return None
        now = time.time()
        if max_age > 0:
            c = self._screen_cache.get(iid)
            if c and now - c[0] < max_age:
                return c[1]
        adb = self.adb_for(inst)
        data = adb.screencap_bytes()
        if data:
            self._screen_cache[iid] = (now, data)
        return data

    def input_event(self, iid: str, action: str, **kw):
        inst = self.library.instance(iid)
        if not inst:
            raise KeyError(iid)
        adb = self.adb_for(inst)
        if action == "tap":
            adb.tap(int(kw["x"]), int(kw["y"]))
        elif action == "swipe":
            adb.swipe(int(kw["x1"]), int(kw["y1"]), int(kw["x2"]), int(kw["y2"]),
                      int(kw.get("ms", 250)))
        elif action == "key":
            adb.keyevent(kw["key"])
        elif action == "text":
            adb.input_text(str(kw.get("text", "")))
        else:
            raise ValueError(f"unknown input action: {action}")

    def notifications(self, iid: str) -> list[dict]:
        inst = self.library.instance(iid)
        if not inst:
            return []
        adb = self.adb_for(inst)
        try:
            out = adb.shell("dumpsys notification --noredact", timeout=20)
        except Exception:
            return []
        return parse_notifications(out)

    def props(self, iid: str) -> dict:
        inst = self.library.instance(iid)
        if not inst:
            return {}
        adb = self.adb_for(inst)
        keys = ["ro.product.model", "ro.product.brand", "ro.product.device",
                "ro.product.cpu.abi", "ro.product.cpu.abilist", "ro.build.version.release",
                "ro.build.version.sdk", "ro.build.version.incremental", "ro.build.fingerprint",
                "ro.build.display.id", "ro.treble.enabled", "ro.build.type"]
        out = {}
        for k in keys:
            try:
                out[k] = adb.getprop(k)
            except Exception:
                out[k] = ""
        return out

    def logcat(self, iid: str, lines: int = 200) -> str:
        inst = self.library.instance(iid)
        if not inst:
            return ""
        return self.adb_for(inst).logcat(lines)

    def device_log(self, iid: str, tail: int = 300) -> str:
        inst = self.library.instance(iid)
        if not inst:
            return ""
        eng = self.engine_for(inst)
        if hasattr(eng, "log_text"):
            return eng.log_text(inst, tail)
        return ""


TITLE_RE = re.compile(r"android\.title=(?:String )?\((.*?)\)\s*$")
TEXT_RE = re.compile(r"android\.text=(?:String )?\((.*?)\)\s*$")
PKG_RE = re.compile(r"pkg=([A-Za-z0-9_.]+)")
REC_RE = re.compile(r"NotificationRecord\(")


def parse_notifications(text: str) -> list[dict]:
    out: list[dict] = []
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        if REC_RE.search(line):
            if cur and cur.get("package"):
                out.append(cur)
            cur = {"package": "", "title": "", "text": "", "id": "", "key": ""}
            m = PKG_RE.search(line)
            if m:
                cur["package"] = m.group(1)
            mid = re.search(r"\bid=(\d+)", line)
            if mid:
                cur["id"] = mid.group(1)
            continue
        if cur is None:
            continue
        m = TITLE_RE.search(line)
        if m and not cur["title"]:
            cur["title"] = m.group(1)
            continue
        m = TEXT_RE.search(line)
        if m and not cur["text"]:
            cur["text"] = m.group(1)
            continue
    if cur and cur.get("package"):
        out.append(cur)
    # de-duplicate by package+title+text
    seen = set()
    uniq = []
    for n in out:
        key = (n["package"], n["title"], n["text"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(n)
    return uniq[:40]
