"""Turn an imported system image (raw ext4 GSI / super / GPT disk) into an emulator
``system.img`` disk (GPT with vbmeta + super) suitable for ``emulator -system``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import time
import uuid
import zlib
from pathlib import Path

from ..importers import lp, sparse
from ..importers.ext4write import replace_bytes, replace_file_same_size
from ..importers.superbuild import ALIGN, LP_SECTOR, build_super

DATA_TYPE_GUID = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4")


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def read_gpt(path: str | os.PathLike) -> dict | None:
    """Parse a primary GPT; return ``{'disk_guid', 'partitions': [...]}`` or None."""
    try:
        with open(path, "rb") as f:
            mbr = f.read(512)
            if len(mbr) < 512 or mbr[510:512] != b"\x55\xaa":
                return None
            hdr = f.read(92)
            sig, rev, hsz, crc, res, cur, bak, first, last, guid, pe_lba, npe, pe_sz, pe_crc = \
                struct.unpack("<8sIIIIQQQQ16sQIII", hdr)
            if sig != b"EFI PART":
                return None
            f.seek(pe_lba * 512)
            ents = f.read(npe * pe_sz)
        parts = []
        for i in range(npe):
            e = ents[i * pe_sz:(i + 1) * pe_sz]
            if len(e) < 128 or e[:16] == b"\0" * 16:
                continue
            tguid = uuid.UUID(bytes_le=e[:16])
            pguid = uuid.UUID(bytes_le=e[16:32])
            fl, ll, attr = struct.unpack("<QQQ", e[32:56])
            name = e[56:128].decode("utf-16le", "replace").rstrip("\0")
            parts.append({
                "index": i, "name": name, "type_guid": tguid, "guid": pguid,
                "first_lba": fl, "last_lba": ll, "attr": attr,
                "offset": fl * 512, "size": (ll - fl + 1) * 512,
            })
        return {
            "disk_guid": uuid.UUID(bytes_le=guid), "first_usable": first, "last_usable": last,
            "total_sectors": bak + 1, "partitions": parts,
        }
    except Exception:
        return None


def _crc32(b: bytes) -> int:
    return zlib.crc32(b) & 0xFFFFFFFF


def write_gpt_disk(out_path: str | os.PathLike, partitions: list[dict],
                   total_size: int | None = None) -> Path:
    """Write a GPT disk.  Each partition: ``{'name', 'offset', 'size', 'guid'?}``.

    Offsets must be MiB aligned; partition sizes are rounded up to whole sectors.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    last_end = 0
    for p in partitions:
        p["offset"] = _align(p["offset"], ALIGN)
        p["sectors"] = _align(p["size"], LP_SECTOR) // LP_SECTOR
        last_end = max(last_end, p["offset"] // LP_SECTOR + p["sectors"])
    total_sectors = max(last_end + 2048, 4096 + 34)
    if total_size:
        total_sectors = max(total_sectors, _align(total_size, LP_SECTOR) // LP_SECTOR)
    total_sectors = _align(total_sectors, LP_SECTOR)
    disk_size = total_sectors * LP_SECTOR
    first_usable, last_usable = 34, total_sectors - 34
    disk_guid = uuid.uuid4()
    pe_lba, npe, pe_sz = 2, 128, 128
    ents = bytearray(npe * pe_sz)
    for i, p in enumerate(partitions):
        tguid = p.get("type_guid") or DATA_TYPE_GUID
        pguid = p.get("guid") or uuid.uuid4()
        fl = p["offset"] // LP_SECTOR
        ll = fl + p["sectors"] - 1
        e = bytearray(pe_sz)
        e[0:16] = tguid.bytes_le
        e[16:32] = pguid.bytes_le
        struct.pack_into("<QQQ", e, 32, fl, ll, int(p.get("attr", 0)))
        nm = p["name"].encode("utf-16le")[:72]
        e[56:56 + len(nm)] = nm
        ents[i * pe_sz:(i + 1) * pe_sz] = e
        p["first_lba"], p["last_lba"] = fl, ll
    ents_crc = _crc32(bytes(ents))

    def header(current: int, backup: int, pe_lba_: int) -> bytes:
        h = bytearray(92)
        struct.pack_into("<8sIIIIQQQQ16sQIII", h, 0, b"EFI PART", 0x10000, 92, 0, 0,
                         current, backup, first_usable, last_usable, disk_guid.bytes_le,
                         pe_lba_, npe, pe_sz, ents_crc)
        struct.pack_into("<I", h, 16, _crc32(bytes(h)))
        return bytes(h)

    mbr = bytearray(512)
    # protective MBR entry
    struct.pack_into("<B3sB3sII", mbr, 446, 0x00, b"\x00\x02\x00", 0xEE, b"\xff\xff\xff",
                     1, min(total_sectors - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"

    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.truncate(disk_size)
        f.seek(0)
        f.write(mbr)
        f.write(header(1, total_sectors - 1, pe_lba))
        f.seek(pe_lba * LP_SECTOR)
        f.write(ents)
        # backup entries + header
        f.seek((total_sectors - 33) * LP_SECTOR)
        f.write(ents)
        f.seek((total_sectors - 1) * LP_SECTOR)
        f.write(header(total_sectors - 1, 1, total_sectors - 33))
        f.flush()
    os.replace(tmp, out_path)
    return out_path


def _stock_vbmeta(img_dir: Path) -> bytes:
    sysimg = img_dir / "system.img"
    gpt = read_gpt(sysimg)
    if gpt:
        for p in gpt["partitions"]:
            if p["name"] == "vbmeta":
                with open(sysimg, "rb") as f:
                    f.seek(p["offset"])
                    data = f.read(p["size"])
                if data[:4] == b"AVB0":
                    return data
    # fallback: extract via 7z already unpacked? no vbmeta available
    raise RuntimeError("cannot find vbmeta partition in stock emulator system.img")


def _file_sig(path: Path) -> dict:
    st = path.stat()
    return {"path": str(path), "size": st.st_size, "mtime": int(st.st_mtime)}


def _sha_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _looks_ext4(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(0x438)
            return f.read(2) == b"\x53\xef"
    except Exception:
        return False


def _looks_gpt(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            mbr = f.read(512)
            if mbr[510:512] != b"\x55\xaa":
                return False
            f.seek(512)
            return f.read(8) == b"EFI PART"
    except Exception:
        return False


def _looks_sparse(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return struct.unpack("<I", f.read(4))[0] == 0xED26FF3A
    except Exception:
        return False


def _looks_erofs(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(1024)
            return f.read(4) == b"\xe2\xe1\xf5\xe0"
    except Exception:
        return False


def _baseline_vendor(engine, rom_dir: Path) -> Path | None:
    """Extract the patched emulator-compatible vendor from baseline_system.img."""
    base = engine.assets_dir() / "baseline_system.img"
    if not base.exists():
        return None
    try:
        gpt = read_gpt(base)
        if not gpt:
            return None
        sup_p = next((p for p in gpt["partitions"] if p["name"] == "super"), None)
        if not sup_p or not lp.is_super(base, sup_p["offset"]):
            return None
        sup = lp.SuperImage(base, sup_p["offset"])
        if "vendor" not in sup.partitions:
            return None
        dst = rom_dir / "tmp_baseline_vendor.raw"
        if dst.exists():
            dst.unlink()
        sup.extract("vendor", dst)
        _ensure_vendor_netcfg_path(dst)
        return dst
    except Exception:
        return None


OVERLAY_LAYOUT = 12
SUPER_DISK_OFFSET = 4096 * LP_SECTOR


def _ensure_vendor_netcfg_path(vendor_raw: Path) -> bool:
    """Point init.ranchu.rc at the vendor copy of treble-netcfg.

    The updated helper lives in the vendor partition (``/vendor/bin``), so the
    two boot hooks in the raw ramdisk-less vendor ``init.ranchu.rc`` must use
    the vendor path.  Both strings have identical length, keeping the ext4
    inode size unchanged.  Older baseline vendors that already use the vendor
    path are left untouched.
    """
    old = b"/system/bin/treble-netcfg"
    new = b"/vendor/bin/treble-netcfg"
    if len(old) != len(new):
        return False
    try:
        return replace_file_same_size(
            vendor_raw, "/etc/init/hw/init.ranchu.rc",
            lambda b: b.replace(old, new), 0)
    except Exception:
        return False


def _ensure_adb_insecure(prop: bytes) -> bytes:
    """Force shell/root ADB bring-up properties (all edits length-preserving)."""
    out = prop
    for old, new in ((b"ro.secure=1", b"ro.secure=0"),
                     (b"ro.adb.secure=1", b"ro.adb.secure=0"),
                     (b"ro.debuggable=0", b"ro.debuggable=1")):
        if old in out:
            out = out.replace(old, new)
    return out


def _disable_service_class(rc: bytes) -> bytes:
    """Neutralise a service's ``class`` line while keeping byte length."""
    out = rc
    for cls in (b"early_hal", b"late_start", b"main", b"core", b"hal"):
        needle = b"class " + cls
        if needle in out:
            # replace with ``disabled`` padded to the exact same width
            repl = b"disabled" + b" " * (len(needle) - len(b"disabled"))
            if len(needle) >= len(b"disabled"):
                return replace_bytes(out, needle, repl)
    return out


def _enable_tee_service(rc: bytes) -> bytes:
    """Undo ``_disable_service_class`` for full-OTA/device ROMs.

    Restores the HAL service class and un-comments HIDL interface declarations.
    All substitutions are byte-length preserving (``disabled `` -> ``class hal``,
    ``#nterface`` -> ``interface``) so the ext4 inode size stays unchanged.
    """
    out = rc
    if b"disabled " in out:
        out = replace_bytes(out, b"disabled ", b"class hal")
    if b"#nterface" in out:
        out = replace_bytes(out, b"#nterface", b"interface")
    return out


def _strip_data_encryption(fstab: bytes) -> bytes:
    """Remove FBE / metadata-encryption requirements from the /data line."""
    lines = fstab.splitlines(keepends=True)
    out_lines = []
    changed = False
    for line in lines:
        raw = line.rstrip(b"\r\n")
        eol = line[len(raw):]
        body = raw.lstrip()
        if body.startswith(b"/dev/block/") and b"/data" in body.split():
            # split on whitespace, keep columns, strip encryption tokens from flags
            cols = re.split(rb"(\s+)", raw)
            for i, col in enumerate(cols):
                if col.startswith((b"fileencryption=", b"keydirectory=")):
                    cols[i] = b""  # drop token
                elif b"," in col and b"=" in col or col.startswith(b"wait,"):
                    parts = [p for p in col.split(b",")
                             if not p.startswith((b"fileencryption=", b"keydirectory="))]
                    if len(parts) != len(col.split(b",")):
                        # preserve exact line length with trailing spaces
                        merged = b",".join(p for p in parts if p)
                        cols[i] = merged
            rebuilt = b"".join(cols)
            rebuilt = rebuilt[:len(raw)]
            rebuilt = rebuilt + b" " * (len(raw) - len(rebuilt))
            out_lines.append(rebuilt + eol)
            changed = True
        else:
            out_lines.append(line)
    return b"".join(out_lines)


def _fstab_enable_erofs(fstab: bytes, erofs_parts) -> bytes:
    """Change first-stage fstab filesystem type to erofs for EROFS logical partitions."""
    if not erofs_parts:
        return fstab
    wanted = {str(x).encode("ascii") for x in erofs_parts}
    out_lines = []
    for line in fstab.splitlines(keepends=True):
        raw = line.rstrip(b"\r\n")
        eol = line[len(raw):]
        stripped = raw.lstrip()
        tok = stripped.split(None, 1)[0] if stripped else b""
        if tok in wanted and b"first_stage_mount" in raw:
            idx = raw.find(b"ext4")
            if idx >= 0:
                j = idx + 4
                if j < len(raw) and raw[j:j + 1] == b" ":
                    # erofs is one byte longer; consume one following space
                    raw = raw[:idx] + b"erofs" + raw[j + 1:]
                    raw = raw.replace(b"ro,barrier=1", b"ro          ")
        out_lines.append(raw + eol)
    return b"".join(out_lines)


def _apply_tee_disable(disk: Path, erofs_parts=(), keep_tee_stack: bool = False) -> list[str]:
    """Treat TEE/KeyMint/Keystore as an optional capability.

    For GSI builds (``keep_tee_stack=False``) removes the mandatory boot
    dependencies on the emulated TEE stack:
      * keystore2 service (which starts the crashing software KeyMint)
      * wait_for_keymaster (blocks mounting /data waiting for keystore2)
      * vendor software keymaster / gatekeeper HAL services
      * /data file/metadata encryption flags that require keymaster keys

    Full-OTA/device ROMs (``keep_tee_stack=True``) keep the software
    keystore2/keymaster/gatekeeper services enabled because their system_server
    blocks/crashes without keystore2 (e.g. LockSettingsService profile unlock
    assertion).  TEE-backed security features still remain unavailable; only
    emulator fstab/boringssl fixes are applied.
    """
    applied: list[str] = []
    try:
        sup = lp.SuperImage(disk, SUPER_DISK_OFFSET)
    except Exception:
        return applied
    part_bases: dict[str, int] = {}
    for name, extents in sup.partitions.items():
        if extents:
            part_bases[name] = SUPER_DISK_OFFSET + extents[0][0]

    if "system" in part_bases and not keep_tee_stack:
        base = part_bases["system"]
        for p in ("/system/etc/init/keystore2.rc", "/etc/init/keystore2.rc"):
            try:
                if replace_file_same_size(disk, p, _disable_service_class, base):
                    applied.append(f"system:{p}")
                    break
            except Exception:
                continue

    if "vendor" in part_bases:
        base = part_bases["vendor"]
        for p in ("/etc/init/hw/init.ranchu.rc",):
            try:
                if replace_file_same_size(
                        disk, p,
                        lambda b: replace_bytes(b, b"exec_start wait_for_keymaster",
                                                b"#xec_start wait_for_keymaster"),
                        base):
                    applied.append(f"vendor:{p}")
                    break
            except Exception:
                continue
        for p in ("/etc/init/boringssl_self_test.rc",):
            # The stock emulator vendor is arm64-only and lacks the 32-bit
            # self-test binary; skip it when the device system exposes a
            # 32-bit ABI (otherwise early-init fails and reboots).
            try:
                if replace_file_same_size(
                        disk, p,
                        lambda b: replace_bytes(
                            b, b"exec_start boringssl_self_test32_vendor",
                            b"#xec_start boringssl_self_test32_vendor"),
                        base):
                    applied.append(f"vendor:{p}")
            except Exception:
                continue
        for p in ("/etc/init/android.hardware.keymaster@4.1-service.rc",
                  "/etc/init/android.hardware.gatekeeper@1.0-service.software.rc"):
            try:
                fn = _enable_tee_service if keep_tee_stack else _disable_service_class
                if replace_file_same_size(disk, p, fn, base):
                    applied.append(f"vendor:{p}")
            except Exception:
                continue
        for p in ("/etc/fstab.ranchu", "/etc/fstab.qemu"):
            try:
                def _patch_fstab(b):
                    b = _strip_data_encryption(b)
                    return _fstab_enable_erofs(b, erofs_parts)
                if replace_file_same_size(disk, p, _patch_fstab, base):
                    applied.append(f"vendor:{p}")
                    if erofs_parts:
                        applied.append("vendor:fstab-erofs:" + ",".join(sorted(erofs_parts)))
            except Exception:
                continue
    return applied


def _stock_sibling_parts(img_dir: Path, rom_dir: Path, progress=None) -> list[tuple[str, Path]]:
    """Extract system_ext/product/vendor logical partitions from the stock emulator image.

    A GSI only replaces the ``system`` logical partition; Android's first-stage init
    still expects the other logical partitions declared by the stock fstab.
    """
    stock_disk = img_dir / "system.img"
    out: list[tuple[str, Path]] = []
    try:
        gpt = read_gpt(stock_disk)
        if not gpt:
            return out
        super_p = next((p for p in gpt["partitions"] if p["name"] == "super"), None)
        if not super_p or not lp.is_super(stock_disk, super_p["offset"]):
            return out
        stock_super = lp.SuperImage(stock_disk, super_p["offset"])
        for name in ("system_ext", "product", "vendor"):
            if name not in stock_super.partitions:
                continue
            dst = rom_dir / f"tmp_stock_{name}.raw"
            stock_super.extract(name, dst)
            out.append((name, dst))
    except Exception:
        for _n, p in out:
            try:
                p.unlink()
            except Exception:
                pass
        return []
    return out


def prepare_system_overlay(engine, inst: dict, rom: dict, img_dir: Path, progress=None) -> dict:
    """Build (or reuse) a bootable ``system.img`` GPT disk for *rom* and return a descriptor."""
    def _rp(p) -> Path:
        pp = Path(p)
        return pp if pp.is_absolute() else engine.cfg.home / pp

    src = _rp(rom["system_img"])
    if not src.exists():
        raise FileNotFoundError(f"ROM system image missing: {src}")
    rom_dir = engine.cfg.roms_dir / rom["id"]
    rom_dir.mkdir(parents=True, exist_ok=True)

    def say(frac, msg):
        if progress:
            try:
                progress(frac, msg)
            except Exception:
                pass

    # already a complete emulator-style GPT disk (vbmeta + super)?
    if _looks_gpt(src):
        gpt = read_gpt(src)
        names = [p["name"] for p in (gpt or {}).get("partitions", [])]
        if "super" in names:
            return {"mode": "gpt-direct", "system_disk": str(src), "source": str(src)}

    src_sig = _file_sig(src)
    vb = _stock_vbmeta(img_dir)
    vb_sig = hashlib.sha1(vb).hexdigest()
    tee_disabled = not bool(engine.cfg.get("arm64_tee_enabled", False))
    cache_meta = rom_dir / "overlay.json"
    disk = rom_dir / "overlay_system_disk.img"
    super_img = rom_dir / "overlay_super.img"
    if cache_meta.is_file() and disk.is_file():
        try:
            m = json.loads(cache_meta.read_text(encoding="utf-8"))
            if m.get("layout") == OVERLAY_LAYOUT and m.get("source") == src_sig and \
                    m.get("vbmeta") == vb_sig and m.get("disk_size") == disk.stat().st_size and \
                    m.get("tee_disabled") == tee_disabled:
                say(1.0, "reusing cached system overlay")
                return {"mode": "overlay-cached", "system_disk": str(disk),
                        "partitions": m.get("partitions"),
                        "tee_disabled": tee_disabled,
                        "patches": m.get("patches", [])}
        except Exception:
            pass

    # Normalise the source into a super image.
    raw_for_super = src
    tmp_unsparse = rom_dir / "source_unsparse.img"
    if _looks_sparse(src):
        say(0.01, "unsparsing system image...")
        sparse.unsparse(src, tmp_unsparse)
        raw_for_super = tmp_unsparse
    tmp_stock: list[tuple[str, Path]] = []
    partitions: list[str] = []
    if lp.is_super(raw_for_super):
        say(0.05, "wrapping super image into emulator GPT disk...")
        if super_img.exists() or super_img.is_symlink():
            super_img.unlink()
        try:
            os.link(raw_for_super, super_img)
        except OSError:
            shutil.copyfile(raw_for_super, super_img)
        super_size = super_img.stat().st_size
        try:
            partitions = list(lp.SuperImage(super_img).names())
        except Exception:
            partitions = []
    elif _looks_ext4(raw_for_super) or _looks_erofs(raw_for_super):
        say(0.02, "building super image around imported system partition...")
        parts: list[tuple[str, str | os.PathLike]] = [("system", raw_for_super)]
        erofs_parts = ["system"] if _looks_erofs(Path(raw_for_super)) else []
        used = {"system"}
        part_map = {p.get("name"): p.get("path") for p in (rom.get("parts") or [])}
        # Full OTA/device ROMs may ship their own product/system_ext partitions.
        for sib in ("system_ext", "product"):
            p = part_map.get(sib)
            pth = _rp(p) if p else None
            if pth and pth.is_file() and (_looks_ext4(pth) or _looks_erofs(pth)):
                parts.append((sib, pth))
                used.add(sib)
                if _looks_erofs(pth):
                    erofs_parts.append(sib)
        tmp_stock: list[tuple[str, Path]] = []
        # Vendor must remain the patched emulator/virtio vendor for QEMU virt.
        bv = _baseline_vendor(engine, rom_dir)
        if bv:
            tmp_stock.append(("vendor", bv))
            parts.append(("vendor", bv))
            used.add("vendor")
        if len(parts) < 4:
            for n, p in _stock_sibling_parts(img_dir, rom_dir, progress):
                if n not in used:
                    parts.append((n, p))
                    tmp_stock.append((n, p))
                    used.add(n)
        partitions = [n for n, _ in parts]
        try:
            build_super(super_img, parts,
                        progress=lambda fr: say(0.02 + 0.74 * fr,
                                                f"building super image ({', '.join(partitions)})..."))
        finally:
            for _n, p in tmp_stock:
                try:
                    p.unlink()
                except Exception:
                    pass
            if raw_for_super == tmp_unsparse:
                try:
                    tmp_unsparse.unlink()
                except Exception:
                    pass
        super_size = super_img.stat().st_size
    else:
        # last resort: pass the file directly as <disk>
        return {"mode": "raw-direct", "system_disk": str(src), "source": str(src)}

    erofs_parts = locals().get("erofs_parts", [])
    disk_size = _align(4096 * LP_SECTOR + super_size + 2048 * LP_SECTOR, ALIGN)
    say(0.80, "writing GPT disk (vbmeta + super)...")
    write_gpt_disk(disk, [
        {"name": "vbmeta", "offset": 2048 * LP_SECTOR, "size": len(vb), "attr": 0},
        {"name": "super", "offset": 4096 * LP_SECTOR, "size": super_size, "attr": 0},
    ], total_size=disk_size)
    with open(disk, "r+b") as f:
        f.seek(2048 * LP_SECTOR)
        f.write(vb)
        # copy super data into the disk at LBA 4096
        f.seek(4096 * LP_SECTOR)
        with open(super_img, "rb") as s:
            done = 0
            while True:
                b = s.read(1 << 22)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if done % (64 << 20) < (1 << 22):
                    say(0.80 + 0.18 * min(1.0, done / max(1, super_size)),
                        "copying super into GPT disk...")
        f.flush()
    patches: list[str] = []
    is_gsi = bool((rom.get("analysis") or {}).get("is_gsi", True))
    if tee_disabled:
        say(0.985, "disabling optional TEE / KeyMint / Remote Provisioning..."
            if is_gsi else "applying full-OTA compatibility patches...")
        patches = _apply_tee_disable(disk, tuple(erofs_parts),
                                     keep_tee_stack=not is_gsi)
        if not is_gsi:
            patches.append("manual:software-keystore-keymaster-gatekeeper-enabled")
            patches.append("manual:netcfg-vendor-path")
    # the GPT disk is self-contained; drop the duplicate super to save disk space
    try:
        super_img.unlink()
    except Exception:
        pass
    cache_meta.write_text(json.dumps({
        "layout": OVERLAY_LAYOUT, "source": src_sig, "vbmeta": vb_sig,
        "disk_size": disk_size, "super_size": super_size, "partitions": partitions,
        "tee_disabled": tee_disabled, "patches": patches,
        "created_at": time.time(),
    }, indent=2), encoding="utf-8")
    say(1.0, "system overlay ready")
    return {"mode": "overlay", "system_disk": str(disk), "size": disk_size,
            "partitions": partitions, "tee_disabled": tee_disabled,
            "patches": patches}






