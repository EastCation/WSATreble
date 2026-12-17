from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def _default_home() -> Path:
    env = os.environ.get("TREBLE_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return APP_DIR


class Config:
    """Global configuration; persisted in <home>/config.json."""

    def __init__(self, home: str | os.PathLike | None = None):
        self.home = Path(home).expanduser().resolve() if home else _default_home()
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / "config.json"
        self.data: dict = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    # --- simple persisted keys -------------------------------------------------
    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value):
        self.data[key] = value
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")

    # --- directories -----------------------------------------------------------
    @property
    def data_dir(self) -> Path:
        p = Path(self.get("data_dir") or (self.home / "data"))
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def roms_dir(self) -> Path:
        p = self.data_dir / "roms"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def instances_dir(self) -> Path:
        p = self.data_dir / "instances"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def logs_dir(self) -> Path:
        p = self.data_dir / "logs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # --- tools -----------------------------------------------------------------
    def seven_zip(self) -> str | None:
        cands = [
            self.get("seven_zip"),
            shutil.which("7z"),
            shutil.which("7zz"),
            r"E:\Aria2c\7z.exe",
            r"C:\Program Files\7-Zip\7z.exe",
            r"C:\Program Files (x86)\7-Zip\7z.exe",
        ]
        for c in cands:
            if c and Path(c).exists():
                return str(c)
        return None

    def adb(self) -> str | None:
        cands = [
            self.get("adb"),
            shutil.which("adb"),
            str(self.sdk_root / "platform-tools" / "adb.exe"),
            r"F:\platform-tools\adb.exe",
        ]
        for c in cands:
            if c and Path(c).exists():
                return str(c)
        return None

    @property
    def sdk_root(self) -> Path:
        cands = [
            self.get("sdk_root"),
            os.environ.get("ANDROID_SDK_ROOT"),
            os.environ.get("ANDROID_HOME"),
            str(self.home / "tools" / "android-sdk"),
            r"F:\Temp\opencode\android-sdk",
        ]
        for c in cands:
            if c and Path(c).exists():
                return Path(c)
        return self.home / "tools" / "android-sdk"

    def emulator_exe(self) -> Path | None:
        exe = self.sdk_root / "emulator" / "emulator.exe"
        return exe if exe.exists() else None

    def arm64_emulator_dir(self) -> Path | None:
        """Emulator build able to run arm64 guests on an x86_64 host (30.4.5)."""
        cands = [
            self.get("arm64_emulator_dir"),
            str(self.home / "tools" / "emulator-arm64"),
            str(APP_DIR / "tools" / "emulator-arm64"),
            str(self.sdk_root / "emulator"),
        ]
        for c in cands:
            if c and (Path(c) / "emulator.exe").exists():
                return Path(c)
        return None

    def system_image_dir(self, tag: str) -> Path | None:
        """tag example: android-32;default;arm64-v8a"""
        p = self.sdk_root / "system-images" / Path(*tag.split(";"))
        return p if p.exists() else None

    def arm64_image_dir(self) -> Path | None:
        tag = self.get("arm64_system_image") or "android-32;default;arm64-v8a"
        p = Path(tag)
        if p.is_absolute() and (p / "system.img").exists():
            return p
        return self.system_image_dir(tag)
