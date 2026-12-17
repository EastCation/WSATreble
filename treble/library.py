"""ROM (firmware) and device-instance storage for WSATreble."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .util import new_id, now_ts, read_json, write_json


class Library:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cfg.roms_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.instances_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, path: str | os.PathLike) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        for base in (self.cfg.home, self.cfg.data_dir):
            cand = base / p
            if cand.exists():
                return cand
        return self.cfg.home / p

    # ---- ROMs -----------------------------------------------------------------
    def roms(self) -> list[dict]:
        out = []
        if not self.cfg.roms_dir.exists():
            return out
        for d in sorted(self.cfg.roms_dir.iterdir()):
            mp = d / "manifest.json"
            if mp.is_file():
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                    if m.get("system_img") and self._resolve(m["system_img"]).exists():
                        out.append(m)
                except Exception:
                    continue
        out.sort(key=lambda m: m.get("imported_at") or 0, reverse=True)
        return out

    def rom(self, rom_id: str) -> dict | None:
        mp = self.cfg.roms_dir / rom_id / "manifest.json"
        if not mp.is_file():
            return None
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not m.get("system_img") or not self._resolve(m["system_img"]).exists():
            return None
        return m

    def delete_rom(self, rom_id: str) -> bool:
        d = self.cfg.roms_dir / rom_id
        if not d.is_dir():
            return False
        shutil.rmtree(d, ignore_errors=True)
        return True

    # ---- instances ------------------------------------------------------------
    def instances(self) -> list[dict]:
        out = []
        if not self.cfg.instances_dir.exists():
            return out
        for d in sorted(self.cfg.instances_dir.iterdir()):
            ip = d / "instance.json"
            if ip.is_file():
                try:
                    out.append(json.loads(ip.read_text(encoding="utf-8")))
                except Exception:
                    continue
        out.sort(key=lambda i: i.get("created_at") or 0)
        return out

    def instance(self, inst_id: str) -> dict | None:
        ip = self.cfg.instances_dir / inst_id / "instance.json"
        if not ip.is_file():
            return None
        try:
            return json.loads(ip.read_text(encoding="utf-8"))
        except Exception:
            return None

    def instance_dir(self, inst_id: str) -> Path:
        return self.cfg.instances_dir / inst_id

    def create_instance(self, name: str, rom_id: str, backend: str | None = None,
                        config: dict | None = None) -> dict:
        rom = self.rom(rom_id)
        if not rom:
            raise ValueError(f"ROM not found: {rom_id}")
        a = rom.get("analysis", {})
        abi = (a.get("abi") or "unknown").lower()
        if backend is None:
            backend = "wsa-native" if abi in ("x86_64", "x86", "x86-64", "amd64") else "qemu-arm64"
        inst_id = new_id("dev")
        ts = now_ts()
        inst = {
            "id": inst_id,
            "name": name or f"{a.get('model') or rom.get('name') or 'Android'}",
            "rom_id": rom_id,
            "backend": backend,
            "abi": abi,
            "android": a.get("android"),
            "config": {
                "memory_mb": 3072,
                "cores": min(4, max(2, (os_cpu_count() or 4) // 2)),
                "gpu": "swiftshader_indirect",
                "width": 1080,
                "height": 2400,
                "dpi": 440,
                "no_window": False,
                "no_audio": True,
                **(config or {}),
            },
            "created_at": ts,
            "updated_at": ts,
        }
        d = self.cfg.instances_dir / inst_id
        d.mkdir(parents=True, exist_ok=True)
        write_json(d / "instance.json", inst)
        return inst

    def update_instance(self, inst_id: str, **fields) -> dict:
        inst = self.instance(inst_id)
        if not inst:
            raise KeyError(inst_id)
        cfg_upd = fields.pop("config", None)
        if cfg_upd:
            inst.setdefault("config", {}).update(cfg_upd)
        inst.update(fields)
        inst["updated_at"] = now_ts()
        write_json(self.cfg.instances_dir / inst_id / "instance.json", inst)
        return inst

    def delete_instance(self, inst_id: str) -> bool:
        d = self.cfg.instances_dir / inst_id
        if not d.is_dir():
            return False
        shutil.rmtree(d, ignore_errors=True)
        return True


def os_cpu_count() -> int:
    import os
    try:
        return os.cpu_count() or 4
    except Exception:
        return 4
