#!/usr/bin/env python3
"""WSATreble command line interface."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from treble import APP_NAME, __version__
from treble.config import Config
from treble.manager import Manager
from treble.util import human_size, read_json, write_json


# ---- helpers ---------------------------------------------------------------------
def _progress_printer():
    last = [0.0]

    def prog(frac, msg):
        now = time.time()
        if now - last[0] > 0.3 or frac is None or (frac is not None and frac >= 1.0):
            last[0] = now
            if frac is None:
                print(f"  {msg}", flush=True)
            else:
                bar_n = 24
                n = int(frac * bar_n)
                print(f"\r  [{'█' * n}{'░' * (bar_n - n)}] {frac * 100:5.1f}% {msg[:70]:<70}", end="", flush=True)
                if frac >= 1.0:
                    print(flush=True)
    return prog


def _find_rom(mgr: Manager, query: str):
    roms = mgr.library.roms()
    for m in roms:
        if m["id"] == query:
            return m
    cands = [m for m in roms if m["id"].startswith(query) or query.lower() in (m.get("name") or "").lower()]
    if len(cands) == 1:
        return cands[0]
    if not cands:
        raise SystemExit(f"ROM not found: {query}")
    raise SystemExit("ambiguous ROM, matches: " + ", ".join(m["id"] for m in cands))


def _find_inst(mgr: Manager, query: str):
    insts = mgr.library.instances()
    for i in insts:
        if i["id"] == query:
            return i
    cands = [i for i in insts if i["id"].startswith(query) or query.lower() in (i.get("name") or "").lower()]
    if len(cands) == 1:
        return cands[0]
    if not cands:
        raise SystemExit(f"instance not found: {query}")
    raise SystemExit("ambiguous instance, matches: " + ", ".join(i["id"] for i in cands))


def _print_engines(engines: dict):
    for name, info in engines.items():
        avail = info.get("available")
        print(f"[{name}] {'available' if avail else 'NOT AVAILABLE'}")
        if name == "qemu-arm64":
            print(f"  assets     : {info.get('assets_dir')}")
            print(f"  qemu       : {info.get('qemu_version')}")
            print(f"  machine    : {info.get('machine')}  acceleration: {info.get('acceleration')}")
            print(f"  userdata   : {info.get('userdata')}")
            print(f"  host layer : {info.get('window_stack')}")
            print(f"  tee        : {info.get('tee')}")
            if info.get("missing"):
                print(f"  missing    : {', '.join(info['missing'])}")
        elif name == "emulator-arm64":
            print(f"  emulator   : {info.get('emulator_dir')}")
            print(f"  version    : {info.get('emulator_version')}")
            print(f"  image dir  : {info.get('image_dir')}")
            print(f"  machine    : {info.get('machine')}  acceleration: {info.get('acceleration')}")
            print(f"  host layer : {info.get('window_stack')}")
        elif name == "wsa-native":
            print(f"  install dir: {info.get('install_dir')}")
            print(f"  service    : {info.get('service_status')}")
            print(f"  adb        : {info.get('adb_hostport')}")
            slots = info.get("slots") or []
            if slots:
                print("  slots      : " + ", ".join(f"{s['slot']}{'' if s['complete'] else ' (incomplete)'}" for s in slots))
        if info.get("error"):
            print(f"  error      : {info['error']}")


# ---- commands --------------------------------------------------------------------
def cmd_setup(args):
    from treble import setup
    cfg = Config()
    print(f"{APP_NAME} {__version__}  home={cfg.home}")
    (cfg.home / "tools").mkdir(exist_ok=True)
    prog = _progress_printer()
    if args.download or args.all:
        print("Installing ARM64 emulator (Android Emulator 30.4.5, TCG-capable)...")
        emu = setup.install_emulator(cfg, progress=prog)
        print(f"  emulator installed -> {emu}")
        api = args.api or "android-32"
        print(f"Installing arm64 system image ({api})...")
        img = setup.install_arm64_image(cfg, api, progress=prog)
        print(f"  image installed -> {img}")
    else:
        # patch existing emulator if present
        d = cfg.arm64_emulator_dir()
        if d:
            setup.patch_emulator_arm64(d)
    mgr = Manager(cfg)
    print("\nEngine status:")
    _print_engines(mgr.engine_status())
    if not mgr.engine_status().get("emulator-arm64", {}).get("available"):
        print("\nRun `python treble.py setup --download` to fetch the ARM64 emulator and system image.")


def cmd_status(args):
    mgr = Manager()
    st = mgr.cfg
    print(f"{APP_NAME} {__version__}  home={st.home}  data={st.data_dir}")
    _print_engines(mgr.engine_status())
    print(f"\nROMs: {len(mgr.roms())}   instances: {len(mgr.list_instances())}")


def cmd_doctor(args):
    cfg = Config()
    mgr = Manager(cfg)
    print("adb      :", cfg.adb() or "NOT FOUND")
    print("7-Zip    :", cfg.seven_zip() or "NOT FOUND")
    print("sdk root :", cfg.sdk_root)
    print("WSL mke2fs:", end=" ")
    import subprocess
    try:
        p = subprocess.run(["wsl.exe", "-d", "RHEL10", "--", "bash", "-lc", "which mke2fs || ls /usr/sbin/mke2fs"],
                           capture_output=True, text=True, timeout=15)
        print((p.stdout or p.stderr).strip() or "not found")
    except Exception as e:
        print("error:", e)
    _print_engines(mgr.engine_status())


def cmd_import(args):
    from treble.importers import pipeline
    cfg = Config()
    src = Path(args.source).expanduser()
    if not src.exists():
        raise SystemExit(f"file not found: {src}")
    print(f"Importing {src.name} ({human_size(src.stat().st_size)})...")
    m = pipeline.import_firmware(cfg, str(src), display_name=args.name, progress=_progress_printer())
    a = m.get("analysis", {})
    print(f"\nImported ROM: {m['id']}")
    print(f"  name      : {m['name']}")
    print(f"  Android   : {a.get('android')} (SDK {a.get('sdk')})   ABI: {a.get('abi')}   ABI list: {','.join(a.get('abilist') or [])}")
    print(f"  device    : {a.get('brand')} {a.get('model')} ({a.get('device')})")
    print(f"  treble/GSI: {a.get('treble')} / {a.get('is_gsi')}   layout: {a.get('layout')}")
    print(f"  system img: {m.get('system_img')}  ({human_size(a.get('system_size'))})")
    s = m.get("suggested") or {}
    print(f"  engine    : {s.get('engine')} — {s.get('reason')}")
    for w in m.get("warnings") or []:
        print(f"  warning   : {w}")


def cmd_roms(args):
    mgr = Manager()
    roms = mgr.roms()
    if not roms:
        print("no ROMs imported yet. Use: python treble.py import <firmware>")
        return
    for r in roms:
        a = r["analysis"]
        print(f"{r['id']}")
        print(f"  {r['name']} — Android {a.get('android') or '?'} / {a.get('abi') or '?'} / "
              f"{human_size(r.get('system_size'))} / engine={((r.get('suggested') or {}).get('engine'))}")
        print(f"  device: {a.get('brand')} {a.get('model')} ({a.get('device')})  gsi={a.get('is_gsi')} treble={a.get('treble')}")
        if args.verbose:
            print(f"  system_img: {r.get('system_img')}")
            print(f"  compat: " + json.dumps(r.get("compat"), ensure_ascii=False))


def cmd_create(args):
    mgr = Manager()
    rom = _find_rom(mgr, args.rom)
    cfg = {}
    if args.no_window:
        cfg["no_window"] = True
    if args.memory:
        cfg["memory_mb"] = int(args.memory)
    if args.cores:
        cfg["cores"] = int(args.cores)
    if args.gpu:
        cfg["gpu"] = args.gpu
    if args.system_image:
        cfg["system_image"] = args.system_image
    if args.show_kernel:
        cfg["show_kernel"] = True
    if args.qemu_arg:
        cfg["qemu_args"] = args.qemu_arg
    inst = mgr.create_instance(args.name or "", rom["id"], backend=args.backend, config=cfg)
    print(f"Created instance {inst['id']}  backend={inst['backend']}  name={inst['name']}")


def cmd_devices(args):
    mgr = Manager()
    insts = mgr.list_instances()
    if not insts:
        print("no instances. Create one with: python treble.py create <rom>")
        return
    for i in insts:
        st = i["status"]
        state = st["state"]
        extra = ""
        if st.get("serial"):
            extra = f" serial={st['serial']} adb={st.get('adb_state')} boot={st.get('boot_completed')}"
        print(f"{i['id']}  [{state:8}]  {i.get('name')}  backend={i.get('backend')} abi={i.get('abi')}{extra}")
        print(f"    ROM: {(i.get('rom') or {}).get('name')}  ({i.get('rom_id')})")


def cmd_start(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    if args.no_window or args.window is False:
        mgr.library.update_instance(inst["id"], config={"no_window": True})
        inst = mgr.library.instance(inst["id"])
    if args.window:
        mgr.library.update_instance(inst["id"], config={"no_window": False})
        inst = mgr.library.instance(inst["id"])
    print(f"Starting {inst['id']} ({inst['name']}) on {inst.get('backend')}...")
    mgr.start_instance(inst["id"], progress=_progress_printer())
    info = mgr.instance_status(mgr.library.instance(inst["id"]))
    st = info["status"]
    print(f"Started: pid={st.get('pid')} serial={st.get('serial')} state={st.get('state')}")
    if args.host:
        args.wait = True
    if args.wait:
        print("Waiting for Android boot (TCG software emulation is slow, first boot can take minutes)...")
        deadline = time.time() + args.timeout
        last = None
        while time.time() < deadline:
            info = mgr.instance_status(mgr.library.instance(inst["id"]))
            st = info["status"]
            cur = (st.get("state"), st.get("adb_state"), st.get("boot_completed"))
            if cur != last:
                last = cur
                print(f"  {time.strftime('%H:%M:%S')} state={cur[0]} adb={cur[1]} boot_completed={cur[2]}", flush=True)
            if st.get("boot_completed"):
                print("Android boot completed.")
                if args.host:
                    from treble.host import launch_native_host
                    try:
                        hi = launch_native_host(mgr, inst["id"])
                        print(f"Native host started: pid={hi['pid']} bridge_port={hi['port']} exe={hi['host_exe']}")
                    except SystemExit as e:
                        print(f"Host launch failed: {e}")
                break
            if not st.get("running"):
                print("Instance stopped.")
                break
            time.sleep(3)
        else:
            print("Timed out waiting for boot; instance keeps running in background.")


def cmd_stop(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    mgr.stop_instance(inst["id"])
    print(f"Stopped {inst['id']}")


def cmd_delete(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    if mgr.engine_for(inst).is_running(inst):
        mgr.stop_instance(inst["id"])
    mgr.library.delete_instance(inst["id"])
    print(f"Deleted instance {inst['id']}")


def cmd_window(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    if hasattr(mgr.engine_for(inst), "ensure_bridge") and not getattr(args, "legacy", False):
        from treble.host import launch_native_host
        info = launch_native_host(mgr, inst["id"], log_path=getattr(args, "log", None))
        print(f"Native WSATreble host started: pid={info['pid']} port={info['port']} "
              f"bridge_pid={info['bridge_pid']} exe={info['host_exe']}")
    else:
        from treble.host import HostWindow
        HostWindow(mgr, inst["id"]).run()


def cmd_ports(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    # force a status probe so forwards are refreshed from the guest
    try:
        mgr.instance_status(inst)
    except Exception:
        pass
    eng = mgr.engine_for(inst)
    fw = eng.port_forwards(inst) if hasattr(eng, "port_forwards") else {}
    if not fw:
        print("no auto-forwarded guest ports")
        return
    for ps, info in sorted(fw.items(), key=lambda kv: int(kv[0])):
        print(f"127.0.0.1:{info.get('port', ps)} -> {info.get('guest','10.0.2.15')}:{info.get('guest_port', ps)}")


def cmd_serve(args):
    from treble.server import serve
    serve(Config(), host=args.host, port=args.port)


def _inst_adb(mgr, query):
    inst = _find_inst(mgr, query)
    return inst, mgr.adb_for(inst)


def cmd_install(args):
    mgr = Manager()
    inst, adb = _inst_adb(mgr, args.instance)
    apk = Path(args.apk).expanduser()
    if not apk.is_file():
        raise SystemExit(f"APK not found: {apk}")
    ok, out = adb.install(apk)
    print(out)
    raise SystemExit(0 if ok else 1)


def cmd_uninstall(args):
    mgr = Manager()
    inst, adb = _inst_adb(mgr, args.instance)
    ok, out = adb.uninstall(args.package)
    print(out)
    raise SystemExit(0 if ok else 1)


def cmd_push(args):
    mgr = Manager()
    inst, adb = _inst_adb(mgr, args.instance)
    local = Path(args.local).expanduser()
    if not local.is_file():
        raise SystemExit(f"file not found: {local}")
    remote = args.remote or f"/sdcard/Download/{local.name}"
    ok, out = adb.push(local, remote)
    print(out or remote)
    raise SystemExit(0 if ok else 1)


def cmd_shell(args):
    mgr = Manager()
    inst, adb = _inst_adb(mgr, args.instance)
    print(adb.shell(" ".join(args.cmd), timeout=120))


def cmd_logcat(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    txt = mgr.logcat(inst["id"], lines=args.lines)
    if args.follow:
        import subprocess as sp
        adb = mgr.adb_for(inst)
        p = sp.Popen([adb.exe, "-s", adb.serial, "logcat", "-v", "threadtime"])
        try:
            p.wait()
        except KeyboardInterrupt:
            p.kill()
    else:
        print(txt)


def cmd_screenshot(args):
    mgr = Manager()
    inst, adb = _inst_adb(mgr, args.instance)
    out = Path(args.output).expanduser()
    data = adb.screencap_bytes()
    if not data:
        raise SystemExit("no screenshot (device not running or adb offline)")
    out.write_bytes(data)
    print(f"saved {out} ({len(data)} bytes)")


def cmd_props(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    for k, v in mgr.props(inst["id"]).items():
        print(f"{k}={v}")


def cmd_notifications(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    for n in mgr.notifications(inst["id"]):
        print(f"{n.get('package')}: {n.get('title')} | {n.get('text')}")


def cmd_events(args):
    mgr = Manager()
    inst = _find_inst(mgr, args.instance)
    txt = mgr.device_log(inst["id"], tail=args.tail)
    print(txt)


def build_parser():
    ap = argparse.ArgumentParser(prog="treble", description=f"{APP_NAME} — WSA-style Android firmware runtime for Windows")
    ap.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("setup", help="check/install ARM64 emulator + system image")
    p.add_argument("--download", action="store_true", help="download emulator 30.4.5 + arm64 system image if missing")
    p.add_argument("--all", action="store_true", help="same as --download")
    p.add_argument("--api", default="android-32", choices=["android-32", "android-31"])
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("status", help="engine and library status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("doctor", help="check host tools")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("import", help="import a firmware image/zip/tar")
    p.add_argument("source")
    p.add_argument("--name")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("roms", help="list imported ROMs")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_roms)

    p = sub.add_parser("create", help="create a device instance from a ROM")
    p.add_argument("rom")
    p.add_argument("--name")
    p.add_argument("--backend", choices=["qemu-arm64", "emulator-arm64", "wsa-native"])
    p.add_argument("--memory", type=int)
    p.add_argument("--cores", type=int)
    p.add_argument("--gpu")
    p.add_argument("--system-image", help="system image tag or directory (arm64)")
    p.add_argument("--no-window", action="store_true")
    p.add_argument("--show-kernel", action="store_true")
    p.add_argument("--qemu-arg", action="append")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("devices", aliases=["list"], help="list device instances")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("start", help="start an instance")
    p.add_argument("instance")
    p.add_argument("--wait", action="store_true", help="wait for Android boot_completed")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--host", action="store_true", help="after boot, open native per-app Windows windows (implies --wait)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--no-window", dest="no_window", action="store_true", default=None)
    g.add_argument("--window", dest="window", action="store_true", default=None)
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("stop", help="stop an instance")
    p.add_argument("instance")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("delete", help="delete an instance")
    p.add_argument("instance")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("window", help="open the WSATreble native per-app window host (display/input/clipboard)")
    p.add_argument("instance")
    p.add_argument("--legacy", action="store_true", help="use the legacy Tk ADB remote-control window")
    p.add_argument("--log", help="write native host diagnostics to this file")
    p.set_defaults(func=cmd_window)

    p = sub.add_parser("ports", help="list automatically mirrored guest TCP ports")
    p.add_argument("instance")
    p.set_defaults(func=cmd_ports)

    p = sub.add_parser("serve", help="run the local web UI")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=None)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("install", help="install an APK")
    p.add_argument("instance")
    p.add_argument("apk")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("uninstall", help="uninstall a package")
    p.add_argument("instance")
    p.add_argument("package")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("push", help="push a file to the device")
    p.add_argument("instance")
    p.add_argument("local")
    p.add_argument("remote", nargs="?")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("shell", help="run a shell command in Android")
    p.add_argument("instance")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("logcat", help="dump/follow Android logcat")
    p.add_argument("instance")
    p.add_argument("--lines", type=int, default=200)
    p.add_argument("--follow", action="store_true")
    p.set_defaults(func=cmd_logcat)

    p = sub.add_parser("screenshot", help="save a PNG screenshot")
    p.add_argument("instance")
    p.add_argument("output")
    p.set_defaults(func=cmd_screenshot)

    p = sub.add_parser("props", help="show Android properties")
    p.add_argument("instance")
    p.set_defaults(func=cmd_props)

    p = sub.add_parser("notifications", help="list active Android notifications")
    p.add_argument("instance")
    p.set_defaults(func=cmd_notifications)

    p = sub.add_parser("log", help="show emulator/kernel boot log for an instance")
    p.add_argument("instance")
    p.add_argument("--tail", type=int, default=120)
    p.set_defaults(func=cmd_events)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 0
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
