"""ARM64 execution engine: upstream QEMU (TCG) ``virt`` machine.

This is the primary ARM64 backend.  It boots the stock Android emulator
API32 kernel/ramdisk/vendor with a patched system GPT disk (``baseline_system.img``)
or a per-ROM overlay disk, attaches per-instance ``userdata.vhdx`` as a
grow-on-demand Dynamic VHDX, and exposes a virtio-gpu scanout (QMP
``screendump``) plus virtio-net ADB via ``hostfwd``.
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
from ..config import APP_DIR
from ..util import write_json
from .base import Engine, EngineError
from .emulator import _kill_tree, _pid_alive

BOOT_APPEND = " ".join([
    "stack_depot_disable=on", "kasan.stacktrace=off", "kvm-arm.mode=protected",
    "cgroup_disable=pressure", "cgroup.memory=nokmem", "8250.nr_uarts=1", "no_timer_check",
    "console=ttyAMA0,38400", "keep_bootcon", "earlyprintk=ttyAMA0",
    "earlycon=pl011,0x09000000",
    "cma=296M@0-4G", "ndns=3", "loop.max_part=7",
    "printk.devkmsg=on", "enforcing=0", "selinux=0",
    "androidboot.hardware=ranchu",
    "androidboot.boot_devices=a003600.virtio_mmio",
    "androidboot.qemu=1", "androidboot.qemu.gltransport=pipe",
    "androidboot.qemu.gltransport.name=pipe",
    "androidboot.opengles.version=196608",
    "androidboot.qemu.cpuvulkan.version=4202496",
    "androidboot.debug.sf.nobootanimation=1",
    "androidboot.debug.hwui.renderer=skiagl",
    "androidboot.dalvik.vm.heapsize=512m",
    "androidboot.qemu.skin=1280x720",
    "androidboot.qemu.lcd_density=320",
    "androidboot.qemu.vsync=60", "androidboot.logcat=*:V",
    "androidboot.hardwareegl=angle",
    "androidboot.selinux=permissive",
    "androidboot.vbmeta.digest=a94aaa56b6aea0740ba94c0ccfacc2bea7190bfa156b42a3c78c3b1876d8924a",
    "androidboot.vbmeta.hash_alg=sha256", "androidboot.vbmeta.size=6208",
    "androidboot.veritymode=disabled", "androidboot.serialno=EMULATOR37X3X10X0",
])


def _port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _pick_port(start: int, end: int, avoid: set[int] | None = None) -> int:
    avoid = avoid or set()
    for p in range(start, end):
        if p in avoid:
            continue
        if _port_free(p):
            return p
    raise EngineError(f"no free TCP port in {start}-{end}")


class QemuArm64Engine(Engine):
    name = "qemu-arm64"

    def __init__(self, cfg, library):
        super().__init__(cfg, library)
        self._lock = threading.Lock()
        self._watch_threads: dict[str, threading.Thread] = {}

    # ---- assets -----------------------------------------------------------------
    def assets_dir(self) -> Path:
        cands = [
            self.cfg.get("qemu_arm64_dir"),
            str(self.cfg.home / "tools" / "arm64"),
            str(APP_DIR / "tools" / "arm64"),
        ]
        for c in cands:
            if c and (Path(c) / "qemu" / "qemu-system-aarch64.exe").exists():
                return Path(c)
        return APP_DIR / "tools" / "arm64"

    def asset(self, name: str) -> Path:
        return self.assets_dir() / name

    def host_exe(self) -> Path | None:
        a = self.assets_dir()
        cfg = self.cfg.get("host_exe")
        cands = []
        if cfg:
            cands.append(Path(cfg))
        cands += [a / "treble-host-v11.exe", a / "treble-host-v10.exe", a / "treble-host-v9.exe", a / "treble-host-v8.exe", a / "treble-host-v7.exe", a / "treble-host-v6.exe", a / "treble-host-v5.exe",
                  a / "treble-host-v3.exe", a / "treble-host-v2.exe",
                  a / "treble-host.exe"]
        for c in cands:
            try:
                if c and c.is_file() and c.stat().st_size > 100_000:
                    return c
            except Exception:
                pass
        return None

    def ensure_bridge(self, inst: dict, force: bool = False) -> dict:
        """Install/start the guest window bridge and create an adb forward.

        The bridge runs as shell via app_process, enumerates Android tasks with
        ActivityTaskManager, streams the current display as PNG frames and
        accepts input/task commands.  It is completely optional: if it cannot
        start, ADB/screenshot/shell APIs keep working.
        """
        iid = inst["id"]
        rt = self.runtime(inst)
        if not rt or not _pid_alive(rt.get("pid")):
            raise EngineError("instance is not running")
        serial = rt.get("serial")
        if not serial:
            raise EngineError("instance has no adb serial")
        adb = Adb(self.cfg, serial)
        if adb.state(serial) != "device":
            self._probe(iid, rt)
            if rt.get("adb_state") != "device":
                raise EngineError("adb is not online yet")
        if not force and str(adb.getprop("sys.boot_completed", serial=serial)).strip() != "1":
            raise EngineError("Android has not finished booting yet")

        a = self.assets_dir()
        jar = a / "treble-window-bridge.jar"
        script = a / "treble-window-bridge"
        if not jar.is_file() or not script.is_file():
            raise EngineError(f"window bridge assets missing in {a}")

        # Reuse the stored host-side port when possible so an already-open host
        # window can reconnect after a bridge restart.
        port = int(rt.get("bridge_port") or 0)
        if not port:
            # Pick a randomized host port so stale host processes from an
            # earlier run (which only know their old --port) cannot steal the
            # single guest bridge connection.
            import random
            start = random.randint(5610, 5690)
            try:
                port = _pick_port(start, 5700)
            except EngineError:
                port = _pick_port(5610, 5700)
        ok, fout = adb.forward(port, 5600, serial=serial)
        if not ok and not rt.get("bridge_port"):
            port = _pick_port(5611, 5720)
            ok, fout = adb.forward(port, 5600, serial=serial)
        if not ok:
            raise EngineError(f"adb forward failed: {fout}")

        def bridge_pid() -> str:
            try:
                return adb.shell("pgrep -f '[c]om.treble.WindowBridge' | head -1",
                                 timeout=8, serial=serial).strip()
            except Exception:
                return ""

        pid = bridge_pid()
        if force or not pid:
            if pid and force:
                try:
                    adb.shell("for p in $(pgrep -f '[c]om.treble.WindowBridge'); do kill -9 $p; done; sleep 1",
                              timeout=10, serial=serial)
                except Exception:
                    pass
                for _ in range(8):
                    if not bridge_pid():
                        break
                    try:
                        adb.shell("for p in $(pgrep -f '[c]om.treble.WindowBridge'); do kill -9 $p; done",
                                  timeout=8, serial=serial)
                    except Exception:
                        pass
                    time.sleep(0.5)
            adb.push(jar, "/data/local/tmp/treble-window-bridge.jar", serial=serial)
            adb.push(script, "/data/local/tmp/treble-window-bridge", serial=serial)
            adb.shell("chmod 755 /data/local/tmp/treble-window-bridge", timeout=8, serial=serial)
            adb.shell("nohup sh /data/local/tmp/treble-window-bridge --port 5600 "
                      ">/data/local/tmp/treble-bridge.log 2>&1 </dev/null &",
                      timeout=12, serial=serial)
            time.sleep(1.2)
            pid = bridge_pid()
        if not pid:
            log = ""
            try:
                log = adb.shell("cat /data/local/tmp/treble-bridge.log 2>/dev/null | tail -5",
                                timeout=8, serial=serial)
            except Exception:
                pass
            raise EngineError("guest window bridge failed to start" + (": " + log if log else ""))

        # Confirm that the host-side forwarded port accepts connections.
        reachable = False
        for _ in range(8):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1.2):
                    reachable = True
                    break
            except Exception:
                time.sleep(0.3)
        if not reachable:
            raise EngineError(f"window bridge port 127.0.0.1:{port} is not reachable")

        # Under TCG every guest-rendered pixel is expensive.  Window background
        # blur forces SurfaceFlinger off HWC device composition onto GPU client
        # composition (SwiftShader), which drops launcher animation to <1 fps.
        try:
            if rt.get("_perf_tuned"):
                adb.shell("setprop debug.sf.latch_unsignaled 1", timeout=8, serial=serial)
            else:
                adb.shell("settings put global disable_window_blurs 1; "
                          "setprop debug.sf.latch_unsignaled 1", timeout=20, serial=serial)
                rt["_perf_tuned"] = True
        except Exception:
            pass

        rt["bridge_port"] = port
        rt["bridge_pid"] = pid
        rt["bridge_ready"] = True
        rt["window_stack"] = "native Win32/D3D11 per-app windows via treble-window-bridge + treble-host"
        self._save_runtime(iid, rt)
        return {"port": port, "serial": serial, "pid": pid,
                "host_exe": str(self.host_exe() or "")}

    def info(self) -> dict:
        a = self.assets_dir()
        need = ["qemu/qemu-system-aarch64.exe", "kernel.img", "ramdisk.cpio",
                "baseline_system.img", "vendor.img", "metadata.img", "cache.img",
                "userdata_blank.vhdx"]
        missing = [n for n in need if not (a / n).exists()]
        version = None
        q = a / "qemu" / "qemu-system-aarch64.exe"
        if q.exists():
            try:
                p = subprocess.run([str(q), "--version"], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=15)
                version = (p.stdout or "").splitlines()[0] if p.stdout else None
            except Exception:
                pass
        return {
            "available": not missing,
            "assets_dir": str(a),
            "missing": missing,
            "qemu_version": version,
            "machine": "virt (gic-version=2) + cortex-a55 + virtio-gpu + virtio-net",
            "acceleration": "TCG (upstream QEMU, software emulation)",
            "userdata": "per-instance grow-on-demand Dynamic VHD/VHDX",
            "window_stack": "virtio-gpu scanout (QMP) + WSATreble host window",
            "tee": "disabled (optional): KeyMint/TEE/Remote Provisioning off; "
                   "banking/DRM/Play Integrity/keystore apps cannot run",
        }

    # ---- paths ------------------------------------------------------------------
    def runtime_path(self, inst: dict) -> Path:
        return self.library.instance_dir(inst["id"]) / "runtime.json"

    def userdata_path(self, inst: dict) -> Path:
        d = self.library.instance_dir(inst["id"])
        vhd = d / "userdata.vhd"
        if vhd.exists():
            return vhd
        legacy = d / "userdata.vhdx"
        if legacy.exists():
            return legacy
        return vhd

    def log_path(self, inst: dict) -> Path:
        return self.library.instance_dir(inst["id"]) / "serial.log"

    def prepare(self, inst: dict, rom: dict | None = None, progress=None) -> dict:
        a = self.assets_dir()
        for n in ("qemu/qemu-system-aarch64.exe", "kernel.img", "ramdisk.cpio",
                  "vendor.img", "metadata.img", "cache.img"):
            if not (a / n).exists():
                raise EngineError(f"ARM64 QEMU asset missing: {a / n}")
        blank_ud = a / "userdata_blank.vhd"
        if not blank_ud.exists():
            blank_ud = a / "userdata_blank.vhdx"
        if not blank_ud.exists():
            raise EngineError(f"ARM64 QEMU asset missing: {a / 'userdata_blank.vhd'}")
        d = self.library.instance_dir(inst["id"])
        d.mkdir(parents=True, exist_ok=True)
        ud = self.userdata_path(inst)
        created_ud = False
        if not ud.exists() or (inst.get("config") or {}).get("wipe_data"):
            for stale in (d / "userdata.vhd", d / "userdata.vhdx"):
                if stale.exists():
                    stale.unlink()
            ud = d / "userdata.vhd"
            shutil.copyfile(blank_ud, ud)
            created_ud = True
        cfg = inst.get("config") or {}
        if cfg.get("system_disk"):
            sys_disk = Path(cfg["system_disk"])
            if not sys_disk.is_absolute():
                sys_disk = APP_DIR / sys_disk
            if not sys_disk.exists():
                raise EngineError(f"system disk not found: {sys_disk}")
            overlay = {"mode": "config", "system_disk": str(sys_disk)}
        elif cfg.get("use_rom_system") and rom and rom.get("system_img"):
            from .overlay import prepare_system_overlay
            img_dir = self.cfg.arm64_image_dir()
            if not img_dir:
                raise EngineError("stock ARM64 system image is required to build a ROM overlay")
            overlay = prepare_system_overlay(self, inst, rom, img_dir, progress=progress)
        else:
            sys_disk = a / "baseline_system.img"
            if not sys_disk.exists():
                raise EngineError(f"baseline system disk missing: {sys_disk}")
            overlay = {"mode": "baseline", "system_disk": str(sys_disk),
                       "tee_disabled": True}
        return {"userdata": str(ud), "userdata_created": created_ud,
                "overlay": overlay, "assets": str(a)}

    # ---- runtime ----------------------------------------------------------------
    def _probe(self, iid: str, rt: dict):
        """Refresh ADB/boot state lazily so short-lived CLI processes see live status."""
        now = time.time()
        if now - float(rt.get("_probe_ts") or 0) < 2.5:
            return
        rt["_probe_ts"] = now
        serial = rt.get("serial")
        if not serial or not _pid_alive(rt.get("pid")):
            return
        try:
            host_adb = Adb(self.cfg)
            devs = {d["serial"]: d["state"] for d in host_adb.devices()}
            st = devs.get(serial, "offline")
            if st != "device" and now - float(rt.get("_connect_ts") or 0) > 8:
                rt["_connect_ts"] = now
                try:
                    host_adb.connect(serial, timeout=6)
                except Exception:
                    pass
                devs = {d["serial"]: d["state"] for d in host_adb.devices()}
                st = devs.get(serial, "offline")
            rt["adb_state"] = st
            if st == "device":
                rt["adb_connected"] = True
                try:
                    bc = Adb(self.cfg, serial).getprop("sys.boot_completed", serial=serial).strip() == "1"
                except Exception:
                    bc = False
                rt["boot_completed"] = bc
                rt["state"] = "running" if bc else "booting"
                if bc and now - float(rt.get("_port_sync_ts") or 0) > 4:
                    rt["_port_sync_ts"] = now
                    try:
                        self._sync_ports(rt, Adb(self.cfg, serial), serial)
                    except Exception:
                        pass
            elif st == "offline":
                rt["adb_connected"] = False
                rt["state"] = "booting"
            else:
                rt["state"] = "starting"
        except Exception:
            pass
        self._save_runtime(iid, rt)

    def runtime(self, inst: dict) -> dict:
        iid = inst.get("id", "")
        rt = self._procs.get(iid)
        if rt:
            self._probe(iid, rt)
            return rt
        p = self.runtime_path(inst)
        if p.is_file():
            try:
                rt = json.loads(p.read_text(encoding="utf-8"))
                if _pid_alive(rt.get("pid")):
                    self._procs[iid] = rt
                    self._probe(iid, rt)
                    return rt
            except Exception:
                pass
        return {}

    def _save_runtime(self, iid: str, rt: dict):
        try:
            write_json(self.library.instance_dir(iid) / "runtime.json", rt)
        except Exception:
            pass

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
        prep = self.prepare(inst, rom, progress=progress)
        a = self.assets_dir()
        q = a / "qemu" / "qemu-system-aarch64.exe"
        adb_port = int(cfg.get("adb_port") or _pick_port(5555, 5700))
        qmp_port = int(cfg.get("qmp_port") or _pick_port(4400, 4500, {adb_port}))
        vnc_port = int(cfg.get("vnc_port") or _pick_port(5901, 5999, {adb_port, qmp_port, 5555, 5600}))
        width = int(cfg.get("width") or 1280)
        height = int(cfg.get("height") or 720)
        dpi = int(cfg.get("dpi") or 320)
        memory = int(cfg.get("memory_mb") or 2048)
        cores = int(cfg.get("cores") or 4)
        serial_log = self.log_path(inst)
        serial_log.parent.mkdir(parents=True, exist_ok=True)

        # GICv2 tops out at 8 CPUs; GICv3 is required to hand the guest all
        # host threads (e.g. 16 vCPUs on an 8c/16t Ryzen).
        gic = "gic-version=3" if cores > 8 else "gic-version=2"
        cpu_model = str(cfg.get("cpu") or "cortex-a55")
        tb_mb = int(cfg.get("tb_size_mb") or 2048)
        egl_driver = str(cfg.get("egl_driver") or os.environ.get("TREBLE_GUEST_EGL") or "angle")
        host_gl = cfg.get("host_gl")
        if host_gl is None:
            host_gl = (egl_driver == "mesa")
        append = (BOOT_APPEND
                  .replace("androidboot.qemu.skin=1280x720", f"androidboot.qemu.skin={width}x{height}")
                  .replace("androidboot.qemu.lcd_density=320", f"androidboot.qemu.lcd_density={dpi}")
                  .replace("androidboot.hardwareegl=angle", f"androidboot.hardwareegl={egl_driver}"))
        args = [
            str(q), "-M", f"virt,{gic}", "-cpu", cpu_model,
            "-accel", f"tcg,thread=multi,tb-size={tb_mb}",
            "-m", str(memory), "-smp", str(cores),
            "-kernel", str(a / "kernel.img"),
            "-initrd", str(a / "ramdisk.cpio"),
            "-append", append,
            "-display", ("egl-headless,gl=on" if host_gl else "none"),
            "-monitor", "none",
            "-qmp", f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
            "-vnc", f"127.0.0.1:{vnc_port - 5900}",
        ]
        ser_port = os.environ.get("TREBLE_SERIAL_PORT", "").strip()
        if ser_port:
            args += ["-chardev",
                     f"socket,id=ser0,host=127.0.0.1,port={int(ser_port)},server=on,wait=off,"
                     f"logfile={serial_log.as_posix()}",
                     "-serial", "chardev:ser0"]
        else:
            args += ["-serial", f"file:{serial_log}"]

        def blk(dev_id, path, fmt="raw", ro=False):
            s = f"if=none,id={dev_id},file={path},format={fmt}"
            if ro:
                s += ",readonly=on"
            else:
                s += ",cache=writethrough"
            return ["-drive", s, "-device", f"virtio-blk-device,drive={dev_id}"]

        # reverse logical order: QEMU assigns virtio-mmio slots highest-first,
        # Linux enumerates ascending -> vda=system, vdb=cache, vdc=userdata,
        # vdd=metadata, vde=vendor.
        args += blk("vendor", a / "vendor.img", ro=True)
        args += blk("metadata", a / "metadata.img")
        ud_path = prep["userdata"]
        ud_fmt = "vpc" if ud_path.lower().endswith(".vhd") else "vhdx"
        args += blk("userdata", ud_path, ud_fmt)
        args += blk("cache", a / "cache.img")
        sys_disk = prep["overlay"].get("system_disk") or (a / "baseline_system.img")
        args += blk("system", sys_disk, ro=True)
        if cfg.get("gpu", True) is not False:
            gpu_dev = "virtio-gpu-gl-device" if host_gl else "virtio-gpu-device"
            args += ["-device", f"{gpu_dev},xres={width},yres={height}"]
        if cfg.get("network", True) is not False:
            args += ["-netdev",
                     f"user,id=net0,hostfwd=tcp:127.0.0.1:{adb_port}-10.0.2.15:5555",
                     "-device", "virtio-net-device,netdev=net0"]
        tap = str(self.cfg.get("tap_adapter") or cfg.get("tap_adapter") or "").strip()
        if tap:
            args += ["-netdev", f"tap,id=net1,ifname={tap}",
                     "-device", "virtio-net-device,netdev=net1"]
        _dump = os.environ.get("TREBLE_NET_DUMP", "").strip()
        if _dump and cfg.get("network", True) is not False:
            args += ["-object", f"filter-dump,id=netdump0,netdev=net0,file={Path(_dump).as_posix()}"]
        if cfg.get("extra_args"):
            args += [str(x) for x in cfg["extra_args"]]

        logf = open(serial_log, "wb")
        logf.write(("ARGS: " + " ".join(args) + "\n").encode("utf-8", "replace"))
        logf.flush()
        logf.close()
        env = os.environ.copy()
        try:
            err_log = self.library.instance_dir(iid) / "qemu-stderr.log"
            try:
                errf = open(err_log, "wb")
            except Exception:
                errf = subprocess.DEVNULL
            proc = subprocess.Popen(args, cwd=str(a), env=env,
                                    stdout=subprocess.DEVNULL, stderr=errf,
                                    stdin=subprocess.DEVNULL,
                                    creationflags=subprocess.DETACHED_PROCESS |
                                    subprocess.CREATE_NEW_PROCESS_GROUP)
            if errf is not subprocess.DEVNULL:
                try: errf.close()
                except Exception: pass
        except Exception as e:
            raise EngineError(f"cannot start upstream QEMU: {e}")

        # Give the 16 TCG vCPU threads scheduling priority over host background
        # work so they really run at full speed on every logical CPU.
        if os.name == "nt":
            try:
                import ctypes
                k32 = ctypes.windll.kernel32
                h = k32.OpenProcess(0x0200, False, int(proc.pid))  # SET_INFORMATION
                if h:
                    k32.SetPriorityClass(h, 0x00000080)  # HIGH_PRIORITY_CLASS
                    k32.CloseHandle(h)
            except Exception:
                pass

        serial = f"127.0.0.1:{adb_port}"
        rt = {
            "backend": self.name,
            "pid": proc.pid,
            "adb_port": adb_port,
            "qmp_port": qmp_port,
            "vnc_port": vnc_port,
            "serial": serial,
            "log": str(serial_log),
            "userdata": prep["userdata"],
            "state": "starting",
            "adb_state": "offline",
            "boot_completed": False,
            "started_at": time.time(),
            "system_overlay": prep["overlay"],
            "window_stack": "virtio-gpu scanout + WSATreble host window",
            "acceleration": "tcg",
            "egl_driver": egl_driver,
            "host_gl": bool(host_gl),
            "width": width,
            "height": height,
            "dpi": dpi,
        }
        with self._lock:
            self._procs[iid] = rt
            self._save_runtime(iid, rt)
        t = threading.Thread(target=self._watch,
                             args=(iid, proc.pid, serial, adb_port),
                             daemon=True, name=f"treble-qemu-watch-{iid}")
        self._watch_threads[iid] = t
        t.start()
        say(f"upstream QEMU started pid={proc.pid}, adb serial={serial}, qmp={qmp_port}")
        return rt

    def _watch(self, iid: str, pid: int, serial: str, adb_port: int):
        adb = Adb(self.cfg, serial)
        last_state = None
        try:
            adb.start_server()
        except Exception:
            pass
        last_connect = 0.0
        while _pid_alive(pid):
            rt = self._procs.get(iid)
            if not rt or rt.get("pid") != pid:
                return
            try:
                now = time.time()
                if not rt.get("adb_connected") or now - last_connect > 15:
                    last_connect = now
                    try:
                        adb.connect(f"127.0.0.1:{adb_port}", timeout=8)
                    except Exception:
                        pass
                devs = {d["serial"]: d["state"] for d in adb.devices()}
                st = devs.get(serial, "offline")
                rt["adb_state"] = st
                if st == "device":
                    rt["adb_connected"] = True
                    bc = False
                    try:
                        bc = adb.getprop("sys.boot_completed", serial=serial).strip() == "1"
                    except Exception:
                        pass
                    rt["boot_completed"] = bc
                    rt["state"] = "running" if bc else "booting"
                    if bc and not rt.get("_perf_tuned"):
                        try:
                            adb.shell("settings put global disable_window_blurs 1; "
                                      "setprop debug.sf.latch_unsignaled 1",
                                      timeout=20, serial=serial)
                            rt["_perf_tuned"] = True
                        except Exception:
                            pass
                        # Apply the remaining UX settings in the background:
                        # each `settings` call starts an ART process, which is
                        # expensive under TCG and must not block the boot probe.
                        try:
                            adb.shell(
                                "nohup sh -c 'settings put system screen_off_timeout 2147483647; "
                                "settings put global stay_on_while_plugged_in 7; "
                                "settings put global window_animation_scale 0; "
                                "settings put global transition_animation_scale 0; "
                                "settings put global animator_duration_scale 0' "
                                ">/dev/null 2>&1 </dev/null &",
                                timeout=8, serial=serial)
                        except Exception:
                            pass
                    if bc and not rt.get("bridge_ready"):
                        try:
                            inst_obj = self.library.instance(iid) or {"id": iid}
                            self.ensure_bridge(inst_obj)
                        except Exception:
                            pass
                    if bc and now - float(rt.get("_port_sync_ts") or 0) > 4:
                        rt["_port_sync_ts"] = now
                        try:
                            self._sync_ports(rt, adb, serial)
                        except Exception:
                            pass
                elif st == "offline":
                    rt["adb_connected"] = False
                    rt["state"] = "booting"
                else:
                    rt["state"] = "starting"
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

    def _qmp_hmp(self, port: int, lines: list[str], timeout: float = 5.0) -> list:
        """Run HMP command(s) over QMP human-monitor-command; return results."""
        results = []
        try:
            s = socket.create_connection(("127.0.0.1", int(port)), timeout=timeout)
            f = s.makefile("rwb", buffering=0)

            def recv():
                while True:
                    line = f.readline()
                    if not line:
                        return None
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if "event" in o:
                        continue
                    return o

            recv()
            f.write(b'{"execute":"qmp_capabilities"}\n')
            recv()
            for line in lines:
                f.write((json.dumps({"execute": "human-monitor-command",
                                     "arguments": {"command-line": line}}) + "\n").encode())
                o = recv() or {}
                if "return" in o:
                    results.append(str(o.get("return", "")))
                else:
                    results.append(None)
            s.close()
        except Exception:
            return [None] * len(lines)
        return results

    def _sync_ports(self, rt: dict, adb: Adb, serial: str):
        """Mirror guest TCP listeners to 127.0.0.1 on the host via QMP hostfwd."""
        out = adb.shell("cat /proc/net/tcp /proc/net/tcp6 2>/dev/null",
                        timeout=10, serial=serial)
        if not out or "local_address" not in out:
            return
        ports: set[int] = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[0] == "sl":
                continue
            if parts[3].upper() != "0A":  # TCP_LISTEN
                continue
            try:
                addr, phex = parts[1].rsplit(":", 1)
                port = int(phex, 16)
            except Exception:
                continue
            if not addr or port <= 0:
                continue
            if len(addr) == 8 and addr.upper().endswith("7F"):
                continue  # IPv4 loopback-only listener
            if addr == "00000000000000000000000001000000":
                continue  # IPv6 ::1
            if len(addr) == 32 and addr.upper().startswith("0000000000000000FFFF0000"):
                # IPv4-mapped IPv6: last 8 hex chars are the IPv4 address (LE)
                if addr.upper().endswith("7F"):
                    continue
            ports.add(port)
        reserved = {5037, 5554, 5555, 5600}
        for k in ("adb_port", "qmp_port", "bridge_port"):
            try:
                reserved.add(int(rt.get(k) or 0))
            except Exception:
                pass
        ports = {p for p in ports if p > 0 and p not in reserved}
        cur = dict(rt.get("port_forwards") or {})
        cmds: list[str] = []
        removed: list[str] = []
        adds: list[str] = []
        for ps in list(cur.keys()):
            try:
                p = int(ps)
            except Exception:
                continue
            if p not in ports:
                cmds.append(f"hostfwd_remove net0 tcp:127.0.0.1:{p}")
                removed.append(ps)
        for p in sorted(ports):
            if str(p) in cur:
                continue
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind(("127.0.0.1", p))
                probe.close()
            except OSError:
                try:
                    probe.close()
                except Exception:
                    pass
                continue
            cmds.append(f"hostfwd_add net0 tcp:127.0.0.1:{p}-10.0.2.15:{p}")
            adds.append(str(p))
        if not cmds:
            return
        res = self._qmp_hmp(int(rt.get("qmp_port") or 0), cmds)
        for ps in removed:
            cur.pop(ps, None)
        n_rem = len(removed)
        for i, ps in enumerate(adds):
            r = res[n_rem + i] if n_rem + i < len(res) else None
            if r is not None and r.strip() == "":
                cur[ps] = {"host": "127.0.0.1", "port": int(ps),
                           "guest": "10.0.2.15", "guest_port": int(ps)}
        rt["port_forwards"] = cur
        try:
            iid = next((k for k, v in self._procs.items() if v is rt), "")
            if iid:
                self._save_runtime(iid, rt)
        except Exception:
            pass

    def port_forwards(self, inst: dict) -> dict:
        rt = self.runtime(inst)
        return dict(rt.get("port_forwards") or {})

    def _qmp_quit(self, port: int, timeout: float = 4.0) -> bool:
        try:
            s = socket.create_connection(("127.0.0.1", int(port)), timeout=timeout)
            f = s.makefile("rwb", buffering=0)

            def recv():
                while True:
                    line = f.readline()
                    if not line:
                        return None
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if "event" in o:
                        continue
                    return o

            greeting = recv()
            f.write(b'{"execute":"qmp_capabilities"}\n')
            recv()
            f.write(b'{"execute":"quit"}\n')
            recv()
            s.close()
            return True
        except Exception:
            return False

    def stop(self, inst: dict, timeout: float = 25) -> bool:
        iid = inst["id"]
        rt = self.runtime(inst)
        pid = rt.get("pid")
        serial = rt.get("serial")
        # Prefer a clean guest power-off so ext4 journals and the VHDX are
        # flushed by Android itself; fall back to QMP quit and then kill.
        if pid and _pid_alive(pid) and serial:
            try:
                adb = Adb(self.cfg, serial)
                if adb.state(serial) == "device":
                    adb.shell("sync; reboot -p", timeout=6, serial=serial)
                    deadline = time.time() + 10
                    while _pid_alive(pid) and time.time() < deadline:
                        time.sleep(0.4)
            except Exception:
                pass
        if serial:
            try:
                if rt.get("bridge_port"):
                    Adb(self.cfg, serial).forward_remove(int(rt["bridge_port"]), serial=serial)
            except Exception:
                pass
            try:
                Adb(self.cfg, serial).disconnect(serial)
            except Exception:
                pass
        if pid and _pid_alive(pid) and rt.get("qmp_port"):
            self._qmp_quit(rt["qmp_port"])
        deadline = time.time() + timeout
        while pid and _pid_alive(pid) and time.time() < deadline:
            time.sleep(0.4)
        if pid and _pid_alive(pid):
            _kill_tree(pid)
        rt["state"] = "stopped"
        rt["port_forwards"] = {}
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
        return Adb(self.cfg, rt.get("serial") if rt else None)

    def log_text(self, inst: dict, tail: int = 300) -> str:
        p = self.log_path(inst)
        if not p.is_file():
            return ""
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-tail:])
        except Exception:
            return ""



