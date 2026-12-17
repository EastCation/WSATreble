"""Bootstrap helpers: fetch the ARM64 emulator/image pieces and patch the emulator."""
from __future__ import annotations

import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

EMULATOR_ZIP_URL = "https://dl.google.com/android/repository/emulator-windows_x64-7140946.zip"
ARM64_IMAGE_URLS = {
    "android-32": "https://dl.google.com/android/repository/sys-img/android/arm64-v8a-32_r02.zip",
    "android-31": "https://dl.google.com/android/repository/sys-img/android/arm64-v8a-31_r03.zip",
}


def download(url: str, dst: Path, progress=None):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "WSATreble-setup"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
            done += len(b)
            if progress:
                progress(done / total if total else 0.0, f"downloading {dst.name} ({done >> 20} MiB)")
    tmp.replace(dst)
    return dst


def patch_emulator_arm64(emu_dir: str | Path) -> bool:
    """Patch emulator 30's bundled aarch64 QEMU so the injected `-soundhw hda`
    becomes harmless `-name hda` (arm64 ranchu has no PCI bus for an HDA card)."""
    emu_dir = Path(emu_dir)
    q = emu_dir / "qemu" / "windows-x86_64" / "qemu-system-aarch64-headless.exe"
    if not q.is_file():
        return False
    data = bytearray(q.read_bytes())
    i = data.find(b"-soundhw\x00")
    if i < 0:
        return True  # already patched
    data[i:i + 9] = b"-name\x00\x00\x00\x00"
    q.write_bytes(data)
    return True


def _extract(zip_path: Path, out_dir: Path, seven_zip: str | None, progress=None):
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            total = len(names) or 1
            for i, n in enumerate(names):
                z.extract(n, out_dir)
                if progress and i % 20 == 0:
                    progress(i / total, f"extracting {zip_path.name}")
            return
    except Exception:
        pass
    if not seven_zip:
        raise RuntimeError("cannot extract zip and 7-Zip is not available")
    import subprocess
    subprocess.run([seven_zip, "x", "-y", f"-o{out_dir}", str(zip_path)], check=True,
                   stdout=subprocess.DEVNULL)


def install_emulator(cfg, progress=None):
    home_emu = cfg.home / "tools" / "emulator-arm64"
    if (home_emu / "emulator.exe").exists():
        patch_emulator_arm64(home_emu)
        return home_emu
    dl = cfg.home / "tools" / "downloads"
    zpath = dl / "emulator-windows_x64-7140946.zip"
    if not zpath.exists():
        download(EMULATOR_ZIP_URL, zpath, progress)
    tmp = dl / "emulator_extract"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    _extract(zpath, tmp, cfg.seven_zip(), progress)
    src = tmp / "emulator" if (tmp / "emulator" / "emulator.exe").exists() else tmp
    if home_emu.exists():
        shutil.rmtree(home_emu, ignore_errors=True)
    home_emu.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(home_emu))
    shutil.rmtree(tmp, ignore_errors=True)
    patch_emulator_arm64(home_emu)
    cfg.set("arm64_emulator_dir", str(home_emu))
    return home_emu


def install_arm64_image(cfg, api: str = "android-32", progress=None):
    url = ARM64_IMAGE_URLS.get(api)
    if not url:
        raise ValueError(f"no built-in download URL for {api}")
    sdk = cfg.sdk_root
    sdk.mkdir(parents=True, exist_ok=True)
    dest = sdk / "system-images" / api / "default" / "arm64-v8a"
    if (dest / "kernel-ranchu").exists() and (dest / "system.img").exists():
        return dest
    # emulator requires platform dir and platform-tools to accept the SDK root
    (sdk / "platforms" / api).mkdir(parents=True, exist_ok=True)
    dl = cfg.home / "tools" / "downloads"
    zpath = dl / Path(url).name
    if not zpath.exists():
        download(url, zpath, progress)
    tmp = dl / ("img_extract_" + api)
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    _extract(zpath, tmp, cfg.seven_zip(), progress)
    src = tmp / "arm64-v8a"
    if not src.exists():
        # find directory containing kernel-ranchu
        for p in tmp.rglob("kernel-ranchu"):
            src = p.parent
            break
    if not (src / "kernel-ranchu").exists():
        raise RuntimeError("extracted image has no kernel-ranchu")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(src), str(dest))
    shutil.rmtree(tmp, ignore_errors=True)
    cfg.set("arm64_system_image", f"{api};default;arm64-v8a")
    return dest
