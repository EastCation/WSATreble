"""WSATreble host display stack.

For the ARM64 QEMU engine the formal host layer is the native Win32/Direct3D 11
window host (``tools/arm64/treble-host-v2.exe``).  It connects to the guest
``treble-window-bridge`` over ADB-forwarded TCP, creates one native Windows
window per Android task/Activity, presents live frames through per-window DXGI
swapchains, and injects mouse/touch/keyboard/clipboard input through Android's
InputManager binder.

The older Tkinter window below remains as a lightweight ADB fallback/remote
control for non-QEMU backends.
"""
from __future__ import annotations

import argparse
import io
import queue
import sys
import threading
import time
from pathlib import Path

from .manager import Manager, copy_to_clipboard, paste_from_clipboard

BG = "#0d0f16"
PANEL = "#151925"
PANEL2 = "#1c2232"
FG = "#e7e9f2"
MUTED = "#8b93a7"
ACCENT = "#7c5cff"
ACCENT2 = "#31d0aa"
DANGER = "#ff5c7a"

KEYS = {
    "back": 4, "home": 3, "recents": 187, "power": 26,
    "vol_up": 24, "vol_down": 25, "enter": 66,
}


class HostWindow:
    def __init__(self, mgr: Manager, inst_id: str):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.ttk = ttk
        self.mgr = mgr
        self.inst_id = inst_id
        self.inst = mgr.library.instance(inst_id)
        if not self.inst:
            raise SystemExit(f"instance not found: {inst_id}")
        self.cfg = dict(self.inst.get("config") or {})
        self.dev_w = int(self.cfg.get("width") or 1080)
        self.dev_h = int(self.cfg.get("height") or 2400)

        self.root = tk.Tk()
        self.root.title(f"WSATreble Host — {self.inst.get('name') or inst_id}")
        self.root.configure(bg=BG)
        self.root.geometry("1040x860")
        self.root.minsize(860, 640)

        self._img_queue: queue.Queue = queue.Queue()
        self._notif_queue: queue.Queue = queue.Queue()
        self._fetching = False
        self._notif_busy = False
        self._photo = None
        self._pil = None
        self._rect = (0, 0, 1, 1)  # x0, y0, w, h of displayed screen
        self._drag_start = None
        self._last_screen = 0.0
        self._status_cache = ""
        self._build_ui()
        self._bind()
        self.root.after(200, self._tick_screen)
        self.root.after(250, self._tick_status)
        self.root.after(1200, self._tick_notifs)

    # ---- UI construction --------------------------------------------------------
    def _btn(self, parent, text, cmd, bg=PANEL2, fg=FG, width=None, **kw):
        b = self.tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg,
                           activebackground=ACCENT, activeforeground="#ffffff",
                           relief="flat", bd=0, padx=10, pady=6, cursor="hand2",
                           font=("Segoe UI", 9), **kw)
        if width:
            b.configure(width=width)
        return b

    def _build_ui(self):
        tk, ttk = self.tk, self.ttk
        # header
        head = tk.Frame(self.root, bg=PANEL, height=54)
        head.pack(side="top", fill="x")
        head.pack_propagate(False)
        tk.Label(head, text="WSATreble", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 14, "bold")).pack(side="left", padx=14)
        self.lbl_title = tk.Label(head, text=self.inst.get("name") or "", bg=PANEL, fg=FG,
                                  font=("Segoe UI", 11))
        self.lbl_title.pack(side="left")
        self.lbl_status = tk.Label(head, text="stopped", bg=PANEL, fg=MUTED,
                                   font=("Consolas", 9))
        self.lbl_status.pack(side="right", padx=14)

        # toolbar
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(side="top", fill="x", padx=10, pady=(8, 4))
        for label, key in [("◀ Back", "back"), ("● Home", "home"), ("■ Recents", "recents"),
                           ("⏻ Power", "power"), ("Vol +", "vol_up"), ("Vol −", "vol_down")]:
            self._btn(bar, label, lambda k=key: self._key(k)).pack(side="left", padx=3)
        self._btn(bar, "⟳ Screen", self._force_screen, bg=ACCENT, fg="#ffffff").pack(side="left", padx=(14, 3))
        self._btn(bar, "Install APK…", self._install_apk).pack(side="left", padx=3)
        self._btn(bar, "Push file…", self._push_file).pack(side="left", padx=3)
        self._btn(bar, "Screenshot…", self._save_screenshot).pack(side="left", padx=3)

        body = tk.Frame(self.root, bg=BG)
        body.pack(side="top", fill="both", expand=True, padx=10, pady=6)

        # screen canvas
        left = tk.Frame(body, bg="#05060a", highlightthickness=1, highlightbackground=PANEL2)
        left.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(left, bg="#05060a", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._redraw())
        self.canvas.create_text(10, 10, anchor="nw", text="Waiting for framebuffer…",
                                fill=MUTED, font=("Consolas", 10), tags="placeholder")

        # right side
        right = tk.Frame(body, bg=BG, width=310)
        right.pack(side="left", fill="y", padx=(8, 0))
        right.pack_propagate(False)

        # text input / clipboard
        box = tk.LabelFrame(right, text=" Text / Clipboard ", bg=PANEL, fg=MUTED,
                            font=("Segoe UI", 9), bd=0, labelanchor="nw", padx=8, pady=8)
        box.pack(fill="x", pady=(0, 8))
        self.entry = tk.Entry(box, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
                              font=("Segoe UI", 10))
        self.entry.pack(fill="x")
        self.entry.bind("<Return>", lambda e: self._send_text())
        row = tk.Frame(box, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        self._btn(row, "Send text", self._send_text, bg=ACCENT, fg="#ffffff").pack(side="left")
        self._btn(row, "Paste PC → Android", self._paste_to_android).pack(side="left", padx=6)
        self._btn(box, "Copy notifications → PC", self._copy_notifs).pack(fill="x", pady=(6, 0))

        # notifications
        nbox = tk.LabelFrame(right, text=" Notifications ", bg=PANEL, fg=MUTED,
                             font=("Segoe UI", 9), bd=0, labelanchor="nw", padx=8, pady=8)
        nbox.pack(fill="both", expand=True, pady=(0, 8))
        self.notif_list = tk.Listbox(nbox, bg=PANEL2, fg=FG, selectbackground=ACCENT,
                                     relief="flat", font=("Segoe UI", 9), activestyle="none",
                                     highlightthickness=0)
        self.notif_list.pack(fill="both", expand=True)
        self.notif_list.bind("<Double-Button-1>", lambda e: self._copy_selected_notif())
        tk.Label(nbox, text="Double-click a notification to copy it to Windows clipboard",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 8), wraplength=280,
                 justify="left").pack(fill="x", pady=(4, 0))
        self._notifs: list[dict] = []

        # log of host actions
        lbox = tk.LabelFrame(right, text=" Host ", bg=PANEL, fg=MUTED,
                             font=("Segoe UI", 9), bd=0, labelanchor="nw", padx=8, pady=8)
        lbox.pack(fill="x")
        self.host_log = tk.Text(lbox, height=6, bg=PANEL2, fg=MUTED, relief="flat",
                                font=("Consolas", 8), insertbackground=FG, wrap="word")
        self.host_log.pack(fill="x")
        self.host_log.configure(state="disabled")

    def _bind(self):
        c = self.canvas
        c.bind("<Button-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Button-3>", lambda e: self._key("back"))
        c.bind("<MouseWheel>", self._on_wheel)
        self.root.bind("<Escape>", lambda e: self._key("back"))

    # ---- helpers ------------------------------------------------------------------
    def _say(self, msg: str):
        def add():
            self.host_log.configure(state="normal")
            self.host_log.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
            self.host_log.see("end")
            self.host_log.configure(state="disabled")
        self.root.after(0, add)

    def _runtime(self) -> dict:
        try:
            return self.mgr.engine_for(self.inst).runtime(self.inst) or {}
        except Exception:
            return {}

    def _device_ready(self) -> bool:
        rt = self._runtime()
        return bool(rt.get("state") in ("running", "booting") or rt.get("adb_state") == "device")

    def _adb(self):
        return self.mgr.adb_for(self.inst)

    def _run_bg(self, fn, ok_msg=None):
        def work():
            try:
                r = fn()
                if ok_msg:
                    self._say(ok_msg if r is None else f"{ok_msg} {r}")
            except Exception as e:
                self._say(f"error: {e}")
        threading.Thread(target=work, daemon=True).start()

    # ---- screen ---------------------------------------------------------------------
    def _force_screen(self):
        self._last_screen = 0.0

    def _tick_screen(self):
        try:
            now = time.time()
            if not self._fetching and self._device_ready() and now - self._last_screen > 0.55:
                self._fetching = True
                self._last_screen = now
                inst = self.inst

                def grab():
                    try:
                        data = self._adb().screencap_bytes(timeout=20)
                    except Exception:
                        data = None
                    self._img_queue.put(data)
                threading.Thread(target=grab, daemon=True).start()
            try:
                data = self._img_queue.get_nowait()
                self._fetching = False
                if data:
                    from PIL import Image
                    im = Image.open(io.BytesIO(data)).convert("RGB")
                    self._pil = im
                    self.dev_w, self.dev_h = im.size
                    self._redraw()
            except queue.Empty:
                pass
        finally:
            self.root.after(350, self._tick_screen)

    def _redraw(self):
        if self._pil is None:
            return
        from PIL import Image, ImageTk
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        iw, ih = self._pil.size
        scale = min(cw / iw, ch / ih)
        w, h = max(1, int(iw * scale)), max(1, int(ih * scale))
        x0, y0 = (cw - w) // 2, (ch - h) // 2
        self._rect = (x0, y0, w, h)
        try:
            resample = Image.Resampling.LANCZOS
        except Exception:
            resample = Image.LANCZOS
        disp = self._pil.resize((w, h), resample)
        self._photo = ImageTk.PhotoImage(disp)
        self.canvas.delete("all")
        self.canvas.create_image(x0, y0, anchor="nw", image=self._photo)

    def _to_device(self, x, y):
        x0, y0, w, h = self._rect
        dx = (x - x0) / max(1, w) * self.dev_w
        dy = (y - y0) / max(1, h) * self.dev_h
        return int(max(0, min(self.dev_w - 1, dx))), int(max(0, min(self.dev_h - 1, dy)))

    def _on_press(self, e):
        self._drag_start = (e.x, e.y, time.time())

    def _on_drag(self, e):
        pass

    def _on_release(self, e):
        if not self._drag_start or not self._device_ready():
            return
        sx, sy, t0 = self._drag_start
        self._drag_start = None
        x1, y1 = self._to_device(sx, sy)
        x2, y2 = self._to_device(e.x, e.y)
        dist = ((e.x - sx) ** 2 + (e.y - sy) ** 2) ** 0.5
        if dist < 8:
            self._run_bg(lambda: self._adb().tap(x1, y1))
        else:
            ms = int(max(120, min(1500, (time.time() - t0) * 1000)))
            self._run_bg(lambda: self._adb().swipe(x1, y1, x2, y2, ms))

    def _on_wheel(self, e):
        if not self._device_ready():
            return
        w, h = self.dev_w, self.dev_h
        if e.delta < 0:
            y1, y2 = int(h * 0.72), int(h * 0.32)
        else:
            y1, y2 = int(h * 0.32), int(h * 0.72)

        def swipe():
            self._adb().swipe(w // 2, y1, w // 2, y2, 260)
        self._run_bg(swipe)

    # ---- input ------------------------------------------------------------------------
    def _key(self, name: str):
        if not self._device_ready():
            self._say("device not ready")
            return
        code = KEYS[name]
        self._run_bg(lambda: self._adb().keyevent(code))

    def _send_text(self):
        text = self.entry.get()
        if not text:
            return
        if not self._device_ready():
            self._say("device not ready")
            return
        self._run_bg(lambda: self._adb().input_text(text))
        self.entry.delete(0, "end")

    def _paste_to_android(self):
        text = paste_from_clipboard()
        if not text:
            self._say("Windows clipboard is empty")
            return
        text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        self.entry.delete(0, "end")
        self.entry.insert(0, text)
        if not self._device_ready():
            self._say("pasted to input box (device not ready)")
            return
        self._run_bg(lambda: self._adb().input_text(text), ok_msg="sent clipboard text to Android")

    # ---- notifications ------------------------------------------------------------------
    def _tick_notifs(self):
        try:
            if self._device_ready() and not self._notif_busy:
                self._notif_busy = True
                inst = self.inst

                def work():
                    try:
                        n = self.mgr.notifications(self.inst_id)
                    except Exception:
                        n = []
                    self._notif_queue.put(n)
                threading.Thread(target=work, daemon=True).start()
            try:
                items = self._notif_queue.get_nowait()
                self._notif_busy = False
                self._notifs = items or []
                self.notif_list.delete(0, "end")
                for n in self._notifs:
                    title = n.get("title") or ""
                    text = n.get("text") or ""
                    label = f"{n.get('package', '')}"
                    if title or text:
                        label += f" — {title}: {text}"
                    self.notif_list.insert("end", label[:160])
                if not self._notifs:
                    self.notif_list.insert("end", "(no active notifications)")
            except queue.Empty:
                pass
        finally:
            self.root.after(4000, self._tick_notifs)

    def _copy_notifs(self):
        if not self._notifs:
            self._say("no notifications")
            return
        lines = [f"{n.get('package')}: {n.get('title')} {n.get('text')}".strip() for n in self._notifs]
        copy_to_clipboard("\n".join(lines))
        self._say(f"copied {len(lines)} notification(s) to Windows clipboard")

    def _copy_selected_notif(self):
        sel = self.notif_list.curselection()
        if not sel or not self._notifs:
            return
        i = sel[0]
        if i < len(self._notifs):
            n = self._notifs[i]
            copy_to_clipboard(f"{n.get('title')} {n.get('text')}".strip())
            self._say("notification copied to Windows clipboard")

    # ---- files / apk -----------------------------------------------------------------------
    def _install_apk(self):
        from tkinter import filedialog
        if not self._device_ready():
            self._say("device not ready")
            return
        path = filedialog.askopenfilename(title="Select APK", filetypes=[("Android package", "*.apk"), ("All files", "*.*")])
        if not path:
            return
        self._say(f"installing {Path(path).name}…")

        def work():
            ok, out = self._adb().install(path)
            self._say(("installed " if ok else "install failed: ") + Path(path).name)
            if not ok:
                self._say(out[-300:])
        threading.Thread(target=work, daemon=True).start()

    def _push_file(self):
        from tkinter import filedialog
        if not self._device_ready():
            self._say("device not ready")
            return
        path = filedialog.askopenfilename(title="Select file to push")
        if not path:
            return
        remote = "/sdcard/Download/" + Path(path).name
        self._say(f"pushing {Path(path).name} → {remote}…")

        def work():
            ok, out = self._adb().push(path, remote)
            self._say(f"pushed to {remote}" if ok else f"push failed: {out[-200:]}")
        threading.Thread(target=work, daemon=True).start()

    def _save_screenshot(self):
        from tkinter import filedialog
        from PIL import Image
        if self._pil is None:
            self._say("no screenshot yet")
            return
        path = filedialog.asksaveasfilename(defaultextension=".png", initialfile="screenshot.png",
                                            filetypes=[("PNG", "*.png")])
        if not path:
            return
        self._pil.save(path)
        self._say(f"saved screenshot → {path}")

    # ---- status ------------------------------------------------------------------------------
    def _tick_status(self):
        try:
            rt = self._runtime()
            st = rt.get("state") or "stopped"
            serial = rt.get("serial") or ""
            text = f"{st}  {serial}  pid={rt.get('pid') or '-'}"
            if text != self._status_cache:
                self._status_cache = text
                self.lbl_status.configure(
                    text=text, fg=ACCENT2 if st == "running" else (ACCENT if st == "booting" else MUTED))
                self.inst = self.mgr.library.instance(self.inst_id) or self.inst
                self.lbl_title.configure(text=self.inst.get("name") or "")
        finally:
            self.root.after(1000, self._tick_status)

    def run(self):
        self.root.mainloop()


def launch_native_host(mgr: Manager, inst_id: str, log_path: str | None = None) -> dict:
    """Spawn the native Win32/D3D11 host for an ARM64 QEMU instance."""
    import os
    import subprocess
    inst = mgr.library.instance(inst_id)
    if not inst:
        raise SystemExit(f"instance not found: {inst_id}")
    eng = mgr.engine_for(inst)
    if not hasattr(eng, "ensure_bridge"):
        raise SystemExit("this engine does not use the native window bridge")
    try:
        info = eng.ensure_bridge(inst)
    except Exception as e:
        raise SystemExit(f"cannot start guest window bridge: {e}")
    exe = eng.host_exe()
    if not exe:
        raise SystemExit("native host executable missing (need tools/arm64/treble-host*.exe)")
    rt = eng.runtime(inst) or {}
    inst_cfg = inst.get("config") or {}
    dpi = int(rt.get("dpi") or inst_cfg.get("dpi") or 320)
    args = [str(exe), "--port", str(info["port"]), "--title", inst_id,
            "--width", str(rt.get("width") or 1280), "--height", str(rt.get("height") or 720),
            "--dpi", str(dpi)]
    vnc_port = int(rt.get("vnc_port") or 0)
    if vnc_port > 0:
        args += ["--vnc-port", str(vnc_port)]
    env = os.environ.copy()
    if log_path:
        env["TREBLE_HOST_LOG"] = log_path
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    p = subprocess.Popen(args, cwd=str(eng.assets_dir()), env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    try:
        rt["host_pid"] = p.pid
        eng._save_runtime(inst_id, rt)
    except Exception:
        pass
    return {"pid": p.pid, "port": info["port"], "bridge_pid": info.get("pid"),
            "host_exe": str(exe), "serial": info.get("serial")}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="treble-host")
    ap.add_argument("instance_id")
    args = ap.parse_args(argv)
    mgr = Manager()
    inst = mgr.library.instance(args.instance_id)
    if inst and hasattr(mgr.engine_for(inst), "ensure_bridge"):
        info = launch_native_host(mgr, args.instance_id)
        print(f"native WSATreble host started pid={info['pid']} port={info['port']}")
    else:
        HostWindow(mgr, args.instance_id).run()


if __name__ == "__main__":
    main()
