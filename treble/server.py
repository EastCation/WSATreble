"""Flask REST + SSE server and static web UI for WSATreble."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from flask import (Flask, Response, jsonify, request, send_file, send_from_directory,
                   stream_with_context)
from werkzeug.exceptions import HTTPException

from . import APP_NAME, __version__
from .config import APP_DIR, Config
from .manager import Manager, copy_to_clipboard, paste_from_clipboard

WEB_DIR = APP_DIR / "web"


def create_app(cfg: Config | None = None, mgr: Manager | None = None) -> Flask:
    cfg = cfg or Config()
    mgr = mgr or Manager(cfg)
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024 * 1024
    app.config["TREBLE_MGR"] = mgr
    uploads = cfg.data_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    def _err(msg: str, code: int = 400):
        return jsonify({"ok": False, "error": str(msg)}), code

    @app.errorhandler(Exception)
    def _handle_exc(e):
        if isinstance(e, HTTPException):
            if request.path.startswith("/api/"):
                return _err(e.description, e.code or 500)
            return e
        if request.path.startswith("/api/"):
            return _err(f"{type(e).__name__}: {e}", 500)
        raise e

    # ---- static UI -----------------------------------------------------------------
    @app.get("/")
    def index():
        return send_from_directory(WEB_DIR, "index.html")

    @app.get("/static/<path:filename>")
    def static_files(filename):
        return send_from_directory(WEB_DIR, filename)

    @app.get("/favicon.ico")
    def favicon():
        p = WEB_DIR / "favicon.svg"
        if p.exists():
            return send_file(p, mimetype="image/svg+xml")
        return Response(status=204)

    # ---- status / engines / clipboard ---------------------------------------------------
    @app.get("/api/status")
    def api_status():
        roms = mgr.roms()
        insts = mgr.list_instances()
        return jsonify({
            "ok": True, "app": APP_NAME, "version": __version__,
            "home": str(cfg.home), "data_dir": str(cfg.data_dir),
            "sdk_root": str(cfg.sdk_root),
            "roms": len(roms), "instances": len(insts),
            "running": sum(1 for i in insts if i["status"]["running"]),
            "engines": mgr.engine_status(),
        })

    @app.get("/api/engines")
    def api_engines():
        return jsonify({"ok": True, "engines": mgr.engine_status()})

    @app.get("/api/clipboard")
    def api_clipboard_get():
        return jsonify({"ok": True, "text": paste_from_clipboard() or ""})

    @app.post("/api/clipboard")
    def api_clipboard_set():
        j = request.get_json(force=True, silent=True) or {}
        txt = j.get("text", "")
        return jsonify({"ok": copy_to_clipboard(txt)})

    # ---- jobs -----------------------------------------------------------------------------
    @app.get("/api/jobs/<jid>")
    def api_job(jid):
        j = mgr.job(jid)
        if not j:
            return _err("job not found", 404)
        return jsonify({"ok": True, "job": {k: v for k, v in j.items() if k != "events"}})

    @app.get("/api/jobs/<jid>/events")
    def api_job_events(jid):
        if not mgr.job(jid):
            return _err("job not found", 404)

        def gen():
            sent = 0
            idle = 0.0
            while True:
                j = mgr.job(jid)
                if not j:
                    yield "event: end\ndata: {}\n\n"
                    break
                ev = j.get("events") or []
                while sent < len(ev):
                    payload = {"p": ev[sent]["p"], "m": ev[sent]["m"], "state": j["state"],
                               "error": j.get("error")}
                    yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                    sent += 1
                if j["state"] in ("done", "error"):
                    payload = {"p": j["progress"], "m": j["message"], "state": j["state"],
                               "error": j.get("error"), "result": j.get("result")}
                    yield "event: end\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                    break
                time.sleep(0.25)
                idle += 0.25
                if idle > 10:
                    idle = 0
                    yield ": keepalive\n\n"
        return Response(stream_with_context(gen()), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- ROM library --------------------------------------------------------------------
    @app.get("/api/roms")
    def api_roms():
        return jsonify({"ok": True, "roms": mgr.roms()})

    @app.get("/api/roms/<rid>")
    def api_rom(rid):
        m = mgr.library.rom(rid)
        if not m:
            return _err("ROM not found", 404)
        return jsonify({"ok": True, "rom": mgr._rom_summary(m, full=True)})

    @app.post("/api/roms/<rid>/delete")
    @app.delete("/api/roms/<rid>")
    def api_rom_delete(rid):
        # refuse if instances reference the rom
        for inst in mgr.library.instances():
            if inst.get("rom_id") == rid:
                return _err("ROM is in use by an instance; delete the instance first")
        ok = mgr.library.delete_rom(rid)
        return jsonify({"ok": ok}) if ok else _err("ROM not found", 404)

    @app.post("/api/roms/<rid>/wsa_slot")
    def api_rom_wsa_slot(rid):
        j = request.get_json(force=True, silent=True) or {}
        m = mgr.library.rom(rid)
        if not m:
            return _err("ROM not found", 404)
        from .util import write_json
        m["wsa_slot"] = j.get("slot") or None
        write_json(cfg.roms_dir / rid / "manifest.json", m)
        return jsonify({"ok": True, "wsa_slot": m.get("wsa_slot")})

    @app.post("/api/import")
    def api_import():
        j = request.get_json(force=True, silent=True) or {}
        path = (j.get("path") or "").strip().strip('"')
        if not path:
            return _err("path is required")
        p = Path(path).expanduser()
        if not p.exists():
            return _err(f"file not found: {p}")
        job = mgr.start_import_job(str(p), j.get("name") or None)
        return jsonify({"ok": True, "job_id": job["id"]})

    @app.post("/api/import/upload")
    def api_import_upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return _err("file is required")
        safe = Path(f.filename).name
        dst = uploads / f"import_{int(time.time())}_{safe}"
        f.save(dst)
        job = mgr.start_import_job(str(dst), request.form.get("name") or safe)
        return jsonify({"ok": True, "job_id": job["id"], "path": str(dst)})

    # ---- instances ------------------------------------------------------------------------
    @app.get("/api/instances")
    def api_instances():
        return jsonify({"ok": True, "instances": mgr.list_instances()})

    @app.post("/api/instances")
    def api_instance_create():
        j = request.get_json(force=True, silent=True) or {}
        rom_id = j.get("rom_id")
        if not rom_id:
            return _err("rom_id is required")
        if not mgr.library.rom(rom_id):
            return _err("ROM not found", 404)
        inst = mgr.create_instance(j.get("name") or "", rom_id, backend=j.get("backend") or None,
                                   config=j.get("config") or None)
        return jsonify({"ok": True, "instance": inst})

    @app.get("/api/instances/<iid>")
    def api_instance(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        st = mgr.instance_status(inst)
        return jsonify({"ok": True, "instance": st})

    @app.patch("/api/instances/<iid>")
    def api_instance_patch(iid):
        j = request.get_json(force=True, silent=True) or {}
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        fields = {}
        if "name" in j:
            fields["name"] = j["name"]
        if "backend" in j and j["backend"] in mgr.engines:
            fields["backend"] = j["backend"]
        if "wsa_slot" in j:
            fields["wsa_slot"] = j["wsa_slot"] or None
        if "config" in j and isinstance(j["config"], dict):
            fields["config"] = j["config"]
        inst = mgr.library.update_instance(iid, **fields)
        return jsonify({"ok": True, "instance": mgr.instance_status(inst)})

    @app.post("/api/instances/<iid>/delete")
    @app.delete("/api/instances/<iid>")
    def api_instance_delete(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        try:
            if mgr.engine_for(inst).is_running(inst):
                mgr.stop_instance(iid)
        except Exception:
            pass
        ok = mgr.library.delete_instance(iid)
        return jsonify({"ok": ok})

    @app.post("/api/instances/<iid>/start")
    def api_instance_start(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        jid = mgr.create_job("start", f"Start {inst.get('name') or iid}")

        def work(progress):
            rt = mgr.start_instance(iid, progress=progress)
            return mgr.instance_status(mgr.library.instance(iid))
        mgr.run_job(jid, work)
        return jsonify({"ok": True, "job_id": jid})

    @app.post("/api/instances/<iid>/stop")
    def api_instance_stop(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        ok = mgr.stop_instance(iid)
        return jsonify({"ok": ok})

    @app.post("/api/instances/<iid>/window")
    def api_instance_window(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        if not inst.get("rom_id"):
            return _err("instance has no ROM")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(APP_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        env["TREBLE_HOME"] = str(cfg.home)
        cmd = [sys.executable, str(APP_DIR / "treble.py"), "window", iid]
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        p = subprocess.Popen(cmd, cwd=str(APP_DIR), env=env, creationflags=flags,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        return jsonify({"ok": True, "pid": p.pid})

    # ---- device operations ------------------------------------------------------------------
    @app.get("/api/instances/<iid>/screenshot")
    def api_screenshot(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        max_age = float(request.args.get("max_age", "0.6"))
        data = mgr.screenshot_bytes(iid, max_age=max_age)
        if not data:
            return _err("no framebuffer available (device not running or adb offline)", 503)
        resp = Response(data, mimetype="image/png")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/instances/<iid>/input")
    def api_input(iid):
        j = request.get_json(force=True, silent=True) or {}
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        action = j.get("action")
        kw = {k: v for k, v in j.items() if k != "action"}
        mgr.input_event(iid, action, **kw)
        return jsonify({"ok": True})

    @app.get("/api/instances/<iid>/log")
    def api_log(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        tail = int(request.args.get("tail", "300"))
        txt = mgr.device_log(iid, tail)
        return Response(txt, mimetype="text/plain; charset=utf-8")

    @app.get("/api/instances/<iid>/log/stream")
    def api_log_stream(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        tail = int(request.args.get("tail", "120"))
        eng = mgr.engine_for(inst)
        rt = eng.runtime(inst) or {}
        log_path = Path(rt.get("log") or (cfg.logs_dir / f"{iid}.log"))

        def gen():
            pos = 0
            try:
                if log_path.is_file():
                    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    for ln in lines[-tail:]:
                        yield "data: " + json.dumps({"line": ln}, ensure_ascii=False) + "\n\n"
                    pos = log_path.stat().st_size
            except Exception:
                pass
            idle = 0.0
            end = time.time() + 900
            while time.time() < end:
                try:
                    if log_path.is_file():
                        size = log_path.stat().st_size
                        if size < pos:
                            pos = 0
                        if size > pos:
                            with open(log_path, "rb") as f:
                                f.seek(pos)
                                chunk = f.read(size - pos)
                                pos = size
                            for ln in chunk.decode("utf-8", "replace").splitlines():
                                yield "data: " + json.dumps({"line": ln}, ensure_ascii=False) + "\n\n"
                            idle = 0.0
                except Exception:
                    pass
                time.sleep(0.4)
                idle += 0.4
                if idle > 8:
                    idle = 0
                    yield ": keepalive\n\n"
            yield "event: end\ndata: {}\n\n"
        return Response(stream_with_context(gen()), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/instances/<iid>/logcat")
    def api_logcat(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        lines = int(request.args.get("lines", "200"))
        return Response(mgr.logcat(iid, lines), mimetype="text/plain; charset=utf-8")

    @app.get("/api/instances/<iid>/props")
    def api_props(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        return jsonify({"ok": True, "props": mgr.props(iid)})

    @app.get("/api/instances/<iid>/notifications")
    def api_notifications(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        return jsonify({"ok": True, "notifications": mgr.notifications(iid)})

    @app.get("/api/instances/<iid>/packages")
    def api_packages(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        all_pkgs = request.args.get("all") in ("1", "true", "yes")
        adb = mgr.adb_for(inst)
        pkgs = adb.packages(third_party_only=not all_pkgs)
        return jsonify({"ok": True, "packages": pkgs})

    @app.post("/api/instances/<iid>/install")
    def api_install(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        adb = mgr.adb_for(inst)
        f = request.files.get("file")
        if f and f.filename:
            if not f.filename.lower().endswith(".apk"):
                return _err("only .apk files can be installed")
            dst = uploads / f"apk_{int(time.time())}_{Path(f.filename).name}"
            f.save(dst)
            local = dst
        else:
            j = request.get_json(force=True, silent=True) or {}
            local = Path((j.get("path") or "").strip().strip('"')).expanduser()
            if not local.is_file():
                return _err(f"APK not found: {local}")
        ok, out = adb.install(local)
        return jsonify({"ok": ok, "output": out[-2000:]})

    @app.post("/api/instances/<iid>/uninstall")
    def api_uninstall(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        j = request.get_json(force=True, silent=True) or {}
        pkg = j.get("package")
        if not pkg:
            return _err("package is required")
        ok, out = mgr.adb_for(inst).uninstall(pkg)
        return jsonify({"ok": ok, "output": out[-1000:]})

    @app.post("/api/instances/<iid>/push")
    def api_push(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        adb = mgr.adb_for(inst)
        f = request.files.get("file")
        if f and f.filename:
            safe = Path(f.filename).name
            dst = uploads / f"push_{int(time.time())}_{safe}"
            f.save(dst)
            remote = request.form.get("remote") or f"/sdcard/Download/{safe}"
            local = dst
        else:
            j = request.get_json(force=True, silent=True) or {}
            local = Path((j.get("path") or "").strip().strip('"')).expanduser()
            if not local.is_file():
                return _err(f"file not found: {local}")
            remote = j.get("remote") or f"/sdcard/Download/{local.name}"
        ok, out = adb.push(local, remote)
        return jsonify({"ok": ok, "remote": remote, "output": out[-1000:]})

    @app.post("/api/instances/<iid>/clipboard")
    def api_device_clipboard(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        j = request.get_json(force=True, silent=True) or {}
        text = j.get("text")
        if not text:
            text = paste_from_clipboard() or ""
        if not text:
            return _err("clipboard text is empty")
        mgr.input_event(iid, "text", text=text.replace("\r\n", " ").replace("\n", " "))
        return jsonify({"ok": True, "sent": len(text)})

    @app.post("/api/instances/<iid>/shell")
    def api_shell(iid):
        inst = mgr.library.instance(iid)
        if not inst:
            return _err("instance not found", 404)
        j = request.get_json(force=True, silent=True) or {}
        cmd = j.get("cmd")
        if not cmd:
            return _err("cmd is required")
        out = mgr.adb_for(inst).shell(cmd, timeout=60)
        return jsonify({"ok": True, "output": out})

    return app


def serve(cfg: Config | None = None, host: str = "127.0.0.1", port: int | None = None, debug: bool = False):
    cfg = cfg or Config()
    port = int(port or cfg.get("server_port") or 8710)
    app = create_app(cfg)
    print(f"WSATreble {__version__} web UI: http://{host}:{port}/")
    print(f"data dir: {cfg.data_dir}")
    app.run(host=host, port=port, threaded=True, debug=debug, use_reloader=False)


if __name__ == "__main__":
    serve()
