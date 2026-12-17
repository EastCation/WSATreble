"""ARM64 execution engine: Android Emulator 30.4.5 bundled QEMU (TCG) + goldfish ranchu.

Why emulator 30.4.5: it is the last Android Emulator build that lets an x86_64
host start an arm64-v8a AVD.  We pair it with the arm64 API 32 system image
(kernel-ranchu, ramdisk, vendor, system) and can swap the system image for an
imported GSI (see ``overlay.py``).

The frontend of emulator 30 still injects a few PCI-only devices into the
arm64 ranchu machine (which has no PCI bus).  Disabling the corresponding
features through ``ANDROID_EMULATOR_FEATURES`` keeps the generated QEMU command
line to virtio-mmio devices only; this is what makes the arm64 guest boot.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from ..adb import Adb
from ..util import now_ts, read_json, write_json
from .base import Engine, EngineError

# Features whose QEMU devices need a PCI bus; ranchu/arm64 only has virtio-mmio.
DISABLE_FEATURES = [
    "VirtioWifi",
    "VirtioInput",
    "VirtconsoleLogcat",
    "ModemSimulator",
    "VirtioVsockPipe",
    "Vulkan",
    "GLDirectMem",
    "HostComposition",
]

DEFAULT_IMAGE_TAG = "android-32;default;arm64-v8a"


def _port_free(port: int) -> bool:
    for p in (port, port + 1):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            return False
        finally:
            s.close()
    return True


def _pick_ports() -> tuple[int, int]:
    for console in range(5554, 5680, 2):
        if _port_free(console):
            return console, console + 1
    raise EngineError("no free emulator console port")


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            p = psutil.Process(pid)
            return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False
    # Portable fallback (bundled/embeddable Python has no psutil).
    try:
        pid = int(pid)
    except Exception:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_tree(pid: int):
    try:
        import psutil
        p = psutil.Process(pid)
        for c in p.children(recursive=True):
            try:
                c.kill()
            except Exception:
                pass
        p.kill()
        return
    except Exception:
        pass
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        pass


class EmulatorArm64Engine(Engine):
    name = "emulator-arm64"

    def __init__(self, cfg, library):
        super().__init__(cfg, library)
        self._lock = threading.Lock()
        self._watch_threads: dict[str, threading.Thread] = {}

    # ---- paths / config --------------------------------------------------------
    def emulator_dir(self) -> Path:
        d = self.cfg.arm64_emulator_dir()
        if not d:
            raise EngineError(
                "ARM64 emulator not installed. Run `python treble.py setup` or place the "
                "Android Emulator 30.4.5 bundle in tools/emulator-arm64/."
            )
        return d

    def image_dir(self, inst: dict) -> Path:
        c = (inst.get("config") or {})
        tag = c.get("system_image") or self.cfg.get("arm64_system_image") or DEFAULT_IMAGE_TAG
        p = Path(tag)
        if p.is_absolute():
            d = p
        else:
            d = self.cfg.sdk_root / "system-images" / Path(*tag.split(";"))
        if not (d / "kernel-ranchu").exists():
            raise EngineError(
                f"ARM64 system image not found at {d}. Install system-images;{DEFAULT_IMAGE_TAG} "
                f"under {self.cfg.sdk_root} or configure arm64_system_image."
            )
        return d

    def emulator_exe(self) -> Path:
        return self.emulator_dir() / "emulator.exe"

    def info(self) -> dict:
        em = self.cfg.arm64_emulator_dir()
        img = self.cfg.arm64_image_dir()
        version = None
        if em:
            try:
                p = subprocess.run([str(em / "emulator.exe"), "-version"], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=15)
                for line in (p.stdout + p.stderr).splitlines():
                    if "Android emulator version" in line:
                        version = line.strip()
                        break
            except Exception:
                pass
        return {
            "available": bool(em and img),
            "emulator_dir": str(em) if em else None,
            "emulator_version": version,
            "image_dir": str(img) if img else None,
            "image_tag": self.cfg.get("arm64_system_image") or DEFAULT_IMAGE_TAG,
            "machine": "ranchu (arm64) / goldfish / virtio-mmio",
            "acceleration": "TCG (software emulation)",
            "disabled_features": DISABLE_FEATURES,
            "window_stack": "QEMU framebuffer + WSATreble host layer (window/input/clipboard/notifications)",
        }

    # ---- AVD management ---------------------------------------------------------
    def avd_name(self, inst: dict) -> str:
        return "treble_" + inst["id"].replace("-", "_")

    def avd_home(self, inst: dict) -> Path:
        return self.library.instance_dir(inst["id"]) / "avd"

    def avd_dir(self, inst: dict) -> Path:
        return self.avd_home(inst) / f"{self.avd_name(inst)}.avd"

    def prepare(self, inst: dict, rom: dict | None = None, progress=None) -> dict:
        """Create/update the per-instance AVD directory and (optional) system overlay."""
        from .overlay import prepare_system_overlay  # local import to avoid cycles

        img_dir = self.image_dir(inst)
        cfg = dict(inst.get("config") or {})
        avd_home = self.avd_home(inst)
        avd_dir = self.avd_dir(inst)
        avd_home.mkdir(parents=True, exist_ok=True)
        avd_dir.mkdir(parents=True, exist_ok=True)
        name = self.avd_name(inst)

        width = int(cfg.get("width") or 1080)
        height = int(cfg.get("height") or 2400)
        dpi = int(cfg.get("dpi") or 440)
        memory = int(cfg.get("memory_mb") or 3072)
        cores = int(cfg.get("cores") or 4)
        # sysdir relative to SDK root (emulator resolves image.sysdir.1 against SDK root)
        try:
            rel = img_dir.resolve().relative_to(self.cfg.sdk_root.resolve())
            sysdir = str(rel).replace("/", "\\") + "\\"
        except Exception:
            sysdir = str(img_dir).replace("/", "\\") + "\\"

        config_ini = "\n".join([
            f"AvdId={name}",
            "PlayStore.enabled=false",
            "abi.type=arm64-v8a",
            f"avd.ini.displayname={inst.get('name') or name}",
            "avd.ini.encoding=UTF-8",
            f"disk.dataPartition.size={cfg.get('data_size') or '6G'}",
            "fastboot.forceColdBoot=yes",
            "fastboot.forceFastBoot=no",
            "hw.accelerometer=yes",
            "hw.audioInput=no",
            "hw.audioOutput=no",
            "hw.battery=yes",
            "hw.camera.back=none",
            "hw.camera.front=none",
            "hw.cpu.arch=arm64",
            f"hw.cpu.ncore={cores}",
            "hw.dPad=no",
            "hw.gps=yes",
            "hw.gpu.enabled=yes",
            f"hw.gpu.mode={cfg.get('gpu') or 'swiftshader_indirect'}",
            "hw.keyboard=yes",
            "hw.lcd.density=%d" % dpi,
            "hw.lcd.height=%d" % height,
            "hw.lcd.width=%d" % width,
            "hw.mainKeys=no",
            "hw.ramSize=%d" % memory,
            "hw.sdCard=no",
            "hw.sensors.orientation=yes",
            "hw.sensors.proximity=yes",
            "hw.trackBall=no",
            f"image.sysdir.1={sysdir}",
            "runtime.network.latency=none",
            "runtime.network.speed=full",
            "showDeviceFrame=no",
            "skin.dynamic=yes",
            f"skin.name={width}x{height}",
            "tag.display=Default Android System Image",
            "tag.id=default",
            "vm.heapSize=256",
            "",
        ])
        (avd_dir / "config.ini").write_text(config_ini, encoding="utf-8")
        (avd_home / f"{name}.ini").write_text("\n".join([
            "avd.ini.encoding=UTF-8",
            f"path={avd_dir}",
            f"path.rel=avd\\{name}.avd",
            "target=android-32",
            "",
        ]), encoding="utf-8")

        # Emulator 30 expects the encryption key image to be pre-seeded in the AVD dir.
        for fname in ("encryptionkey.img",):
            src = img_dir / fname
            dst = avd_dir / fname
            if src.exists() and not dst.exists():
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copyfile(src, dst)

        overlay = None
        if rom and rom.get("system_img"):
            overlay = prepare_system_overlay(self, inst, rom, img_dir, progress=progress)
        return {"avd_home": str(avd_home), "avd_name": name, "overlay": overlay}

    # ---- process lifecycle -------------------------------------------------------
    def _env(self, inst: dict) -> dict:
        cfg = dict(inst.get("config") or {})
        disable = list(DISABLE_FEATURES)
        disable += [f.strip() for f in (cfg.get("disable_features") or []) if f.strip()]
        if cfg.get("features"):
            feat = ",".join(cfg["features"])
        else:
            feat = ",".join("-" + f for f in disable)
        env = os.environ.copy()
        env["ANDROID_SDK_ROOT"] = str(self.cfg.sdk_root)
        env["ANDROID_HOME"] = str(self.cfg.sdk_root)
        env["ANDROID_AVD_HOME"] = str(self.avd_home(inst))
        env["ANDROID_EMULATOR_FEATURES"] = feat
        env["ANDROID_EMULATOR_LAUNCHER_DIR"] = str(self.emulator_dir())
        return env

    def runtime_path(self, inst: dict) -> Path:
        return self.library.instance_dir(inst["id"]) / "runtime.json"

    def runtime(self, inst: dict) -> dict:
        iid = inst.get("id", "")
        rt = self._procs.get(iid)
        if rt:
            return rt
        p = self.library.instance_dir(iid) / "runtime.json"
        if p.is_file():
            try:
                rt = json.loads(p.read_text(encoding="utf-8"))
                if _pid_alive(rt.get("pid")):
                    self._procs[iid] = rt
                    return rt
            except Exception:
                pass
        return {}

    def start(self, inst: dict, rom: dict | None = None, progress=None) -> dict:
        def say(msg):
            if progress:
                try:
                    progress(None, msg)
                except Exception:
                    pass

        iid = inst["id"]
        cur = self.runtime(inst)
        if cur and _pid_alive(cur.get("pid")):
            return cur
        if not rom and inst.get("rom_id"):
            rom = self.library.rom(inst["rom_id"])
        cfg = dict(inst.get("config") or {})
        prep = self.prepare(inst, None if cfg.get("skip_overlay") else rom, progress=progress)
        em_dir = self.emulator_dir()
        em_exe = self.emulator_exe()
        console, adb_port = _pick_ports()
        overlay = prep.get("overlay") or {}
        log_path = self.cfg.logs_dir / f"{iid}.log"
        cmd = [
            str(em_exe),
            "-avd", prep["avd_name"],
            "-ports", f"{console},{adb_port}",
            "-memory", str(int(cfg.get("memory_mb") or 3072)),
            "-cores", str(int(cfg.get("cores") or 4)),
            "-gpu", str(cfg.get("gpu") or "swiftshader_indirect"),
            "-no-boot-anim",
        ]
        if cfg.get("no_audio", True):
            cmd.append("-no-audio")
        if cfg.get("no_window", False):
            cmd.append("-no-window")
        if not cfg.get("snapshot", False):
            cmd.append("-no-snapshot")
        if cfg.get("wipe_data"):
            cmd.append("-wipe-data")
        if cfg.get("show_kernel", True):
            cmd.append("-show-kernel")
        if cfg.get("gpu") and str(cfg.get("gpu")).startswith("swiftshader"):
            # swiftshader_indirect needs Vulkan for the host GPU process; disable Vulkan
            # feature inside guest GL if requested
            pass
        # system override: stock GPT disk or overlay GPT disk
        system_img = overlay.get("system_disk") or cfg.get("system_disk")
        if system_img and Path(system_img).exists():
            cmd += ["-system", str(system_img)]
        if cfg.get("extra_args"):
            cmd += [str(a) for a in cfg["extra_args"]]
        if cfg.get("qemu_args"):
            cmd += ["-qemu"] + [str(a) for a in cfg["qemu_args"]]

        say(f"starting {em_exe.name} (arm64, TCG) on console port {console}")
        logf = open(log_path, "ab")
        logf.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n".encode())
        logf.write(("CMD: " + " ".join(cmd) + "\n").encode("utf-8", "replace"))
        logf.flush()
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(cmd, cwd=str(em_dir), env=self._env(inst),
                                    stdout=logf, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=creationflags)
        except Exception as e:
            logf.close()
            raise EngineError(f"cannot start emulator: {e}")

        serial = f"emulator-{console}"
        rt = {
            "backend": self.name,
            "pid": proc.pid,
            "console_port": console,
            "adb_port": adb_port,
            "serial": serial,
            "avd_name": prep["avd_name"],
            "avd_home": prep["avd_home"],
            "log": str(log_path),
            "state": "starting",
            "adb_state": "offline",
            "boot_completed": False,
            "started_at": time.time(),
            "system_overlay": overlay or None,
            "window_stack": "QEMU framebuffer + WSATreble host layer",
            "acceleration": "tcg",
        }
        with self._lock:
            self._procs[iid] = rt
            self._save_runtime(iid, rt)
        logf.close()
        t = threading.Thread(target=self._watch, args=(iid, proc.pid, serial, log_path),
                             daemon=True, name=f"treble-watch-{iid}")
        self._watch_threads[iid] = t
        t.start()
        say(f"emulator started pid={proc.pid}, serial={serial}")
        return rt

    def _save_runtime(self, iid: str, rt: dict):
        try:
            write_json(self.library.instance_dir(iid) / "runtime.json", rt)
        except Exception:
            pass

    def _watch(self, iid: str, pid: int, serial: str, log_path: Path):
        adb = Adb(self.cfg, serial)
        last_state = None
        while _pid_alive(pid):
            rt = self._procs.get(iid)
            if not rt or rt.get("pid") != pid:
                return
            try:
                if not rt.get("adb_connected"):
                    adb.start_server()
                    adb.connect(f"127.0.0.1:{rt['adb_port']}", timeout=3)
                    rt["adb_connected"] = True
                devs = {d["serial"]: d["state"] for d in adb.devices()}
                st = devs.get(serial, "offline")
                rt["adb_state"] = st
                if st == "device":
                    bc = adb.boot_completed(serial=serial)
                    rt["boot_completed"] = bc
                    rt["state"] = "running" if bc else "booting"
                elif st == "offline":
                    rt["state"] = "booting"
                if rt["state"] != last_state:
                    last_state = rt["state"]
                    self._save_runtime(iid, rt)
            except Exception:
                pass
            time.sleep(4)
        rt = self._procs.get(iid)
        if rt and rt.get("pid") == pid:
            rt["state"] = "stopped"
            rt["stopped_at"] = time.time()
            self._save_runtime(iid, rt)

    def stop(self, inst: dict, timeout: float = 12) -> bool:
        iid = inst["id"]
        rt = self.runtime(inst)
        pid = rt.get("pid")
        serial = rt.get("serial")
        if serial:
            try:
                adb = Adb(self.cfg, serial)
                adb.run(["emu", "kill"], timeout=8, serial=serial)
            except Exception:
                pass
        deadline = time.time() + timeout
        while pid and _pid_alive(pid) and time.time() < deadline:
            time.sleep(0.5)
        if pid and _pid_alive(pid):
            _kill_tree(pid)
        rt["state"] = "stopped"
        self._procs.pop(iid, None)
        self._save_runtime(iid, rt)
        return True

    def is_running(self, inst: dict) -> bool:
        rt = self.runtime(inst)
        return bool(rt and _pid_alive(rt.get("pid")))

    def state(self, inst: dict) -> str:
        rt = self.runtime(inst)
        if not rt or not _pid_alive(rt.get("pid")):
            return "stopped"
        return rt.get("state") or "starting"

    def adb(self, inst: dict) -> Adb:
        rt = self.runtime(inst)
        serial = rt.get("serial") if rt else None
        return Adb(self.cfg, serial)

    def log_text(self, inst: dict, tail: int = 300) -> str:
        rt = self.runtime(inst)
        p = Path(rt.get("log") or (self.cfg.logs_dir / f"{inst['id']}.log"))
        if not p.is_file():
            return ""
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-tail:])
        except Exception:
            return ""
