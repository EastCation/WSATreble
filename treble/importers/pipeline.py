"""Firmware import pipeline: detect any supported Android package and turn it
into a normalized ROM (a raw ext4 system image plus auxiliary partitions)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tarfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from .. import analyze
from ..util import human_size, now_ts, write_json
from . import archive, bootimg, payload, sparse, transfer
from .ext4 import is_ext4_file
from .ext4build import build_ext4_from_dir
from .lp import SuperImage, is_super

KNOWN_PARTS = [
    "system_ext", "vendor_boot", "vendor_dlkm", "odm_dlkm", "init_boot",
    "system", "vendor", "product", "odm", "boot", "recovery", "vbmeta", "dtbo",
    "super", "userdata", "metadata", "mi_ext", "cust", "preload", "modem",
    "persist", "misc", "cache", "dtb", "logo",
]
KNOWN_PARTS.sort(key=len, reverse=True)

PART_RE = re.compile(
    r"^(?P<base>" + "|".join(KNOWN_PARTS) + r")(?:_(?P<slot>a|b|slot))?$"
)


class FirmwareError(Exception):
    pass


class _Progress:
    def __init__(self, cb):
        self.cb = cb
        self.last = -1.0

    def __call__(self, frac: float, msg: str):
        if not self.cb:
            return
        try:
            if frac is None:
                self.cb(None, msg)
            else:
                self.cb(max(0.0, min(1.0, float(frac))), msg)
        except Exception:
            pass


class _Ctx:
    def __init__(self, cfg, rom_id, rom_dir):
        self.cfg = cfg
        self.rom_id = rom_id
        self.rom_dir = rom_dir
        self.parts_dir = rom_dir / "parts"
        self.work = rom_dir / "work"
        self.parts_dir.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        self.parts: dict[str, dict] = {}   # canonical name -> {path, owned, role?}
        self.warnings: list[str] = []
        self.notes: list[str] = []
        self.kind: str | None = None
        self._tmp_counter = 0

    def tmp(self, name: str) -> Path:
        self._tmp_counter += 1
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        return self.work / f"{self._tmp_counter:03d}_{safe}"


def normalize_part_name(name: str) -> str:
    """Turn 'system_a.img.lz4', 'AP_system', 'system.img_sparsechunk' etc. into a canonical name."""
    n = PurePosixPath(str(name).replace("\\", "/")).name.lower()
    n = re.sub(r"\.(img|raw|bin)(\.(lz4|gz|xz|br|sparse))?$", "", n)
    n = re.sub(r"\.(lz4|gz|xz|br|sparse|ext4|erofs)$", "", n)
    n = re.sub(r"^(ap|bl|cp|bluetooth|modem)_?", r"\1_", n)
    m = PART_RE.match(n)
    if m:
        return m.group("base") + (f"_{m.group('slot')}" if m.group("slot") in ("a", "b") else "")
    # prefixes used by Odin/factory packages: AP_system -> system
    for pre in ("ap_", "bl_", "cp_", "csc_", "home_csc_"):
        if n.startswith(pre):
            rest = n[len(pre):]
            m = PART_RE.match(rest)
            if m:
                return m.group("base")
    return n


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return s[:40] or "rom"


def _is_wrapper(name: str) -> bool:
    return name.lower().endswith((".gz", ".xz", ".lz4", ".br"))


def _strip_wrapper(name: str) -> str:
    for ext in (".lz4", ".xz", ".gz", ".br"):
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return name


# --- low-level container detection ------------------------------------------------

def sniff_kind(path: str | os.PathLike) -> str:
    p = Path(path)
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except Exception:
        return "unreadable"
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if len(head) >= 4 and int.from_bytes(head[:4], "little") == sparse.SPARSE_MAGIC:
        return "sparse"
    if head[:8] == b"ANDROID!" or head[:8] == b"VNDRBOOT":
        return "boot"
    if head[:4] == b"CrAU":
        return "payload"
    # tar: ustar magic at 257
    if len(head) >= 263 and head[257:262] == b"ustar":
        return "tar"
    # super.img geometry at 4096
    if len(head) >= 4100 and int.from_bytes(head[4096:4100], "little") == 0x616C4467:
        return "super"
    if len(head) >= 1024 + 64:
        if int.from_bytes(head[1024 + 56:1024 + 58], "little") == 0xEF53:
            return "ext4"
        # EROFS superblock magic at offset 1024
        if int.from_bytes(head[1024:1028], "little") == 0xE0F5E1E2:
            return "erofs"
        # F2FS magic at offset 1024
        if int.from_bytes(head[1024:1028], "little") == 0xF2F52010:
            return "f2fs"
    if p.suffix.lower() in (".tar", ".tgz", ".md5") or p.name.lower().endswith((".tar.md5", ".tar.gz")):
        return "tar"
    if _is_wrapper(p.name):
        return "compressed"
    return "unknown"


# --- ingestion -----------------------------------------------------------------------

def _register(ctx: _Ctx, name: str, path: Path, owned: bool, overwrite: bool = False):
    name = normalize_part_name(name)
    if name in ctx.parts and not overwrite:
        return
    ctx.parts[name] = {"path": Path(path), "owned": owned}


def _ingest_partition_image(ctx: _Ctx, path: Path, part: str, prog: _Progress):
    part = normalize_part_name(part)
    if sparse.is_sparse(path):
        out = ctx.parts_dir / f"{part}.img"
        prog(None, f"expanding sparse image for {part}...")
        sparse.unsparse(path, out)
        path = out
    kind = sniff_kind(path)
    if kind == "ext4":
        if path.parent.resolve() != ctx.parts_dir.resolve():
            dst = ctx.parts_dir / f"{part}.img"
            if dst.exists():
                dst.unlink()
            # extracted into work dir, so move is cheap
            shutil.move(str(path), str(dst))
            path = dst
        _register(ctx, part, path, owned=True, overwrite=(part == "system"))
    elif kind == "erofs":
        if path.parent.resolve() != ctx.parts_dir.resolve():
            dst = ctx.parts_dir / f"{part}.img"
            if dst.exists():
                dst.unlink()
            shutil.move(str(path), str(dst))
            path = dst
        _register(ctx, part, path, owned=True, overwrite=(part == "system"))
        ctx.notes.append(f"{part}: EROFS filesystem (kept raw for EROFS-aware kernel)")
    elif kind == "f2fs":
        ctx.warnings.append(f"{part}: F2FS partition detected (not supported by the Linux extractor)")
        _register(ctx, part, path, owned=True)
    elif kind == "boot":
        info = bootimg.parse(path)
        dst = ctx.parts_dir / f"{part}.img"
        if path.resolve() != dst.resolve():
            shutil.move(str(path), str(dst))
        _register(ctx, part, dst, owned=True)
        if info:
            ctx.notes.append(f"{part}: boot image v{info.get('header_version')} kernel={info.get('kernel_size')} ramdisk={info.get('ramdisk_size')}")
    elif kind == "sparse":
        _ingest_partition_image(ctx, path, part, prog)
    else:
        ctx.warnings.append(f"{part}: unrecognized image content ({kind}), kept as {part}")


def _ingest_super(ctx: _Ctx, path: Path, prog: _Progress, depth: int = 0):
    try:
        sup = SuperImage(path)
    except Exception as e:
        raise FirmwareError(f"super.img parse failed: {e}")
    names = sup.names()
    if not names:
        raise FirmwareError("super.img contains no partitions")
    prog(0.25, f"super.img: partitions: {', '.join(names)}")
    ctx.notes.append("super.img partitions: " + ", ".join(names))
    lower = {n.lower() for n in names}
    for n in names:
        nl = n.lower()
        base = normalize_part_name(n)
        if nl.endswith("_b") and nl[:-2] + "_a" in lower:
            continue  # A/B super: slot B duplicates slot A
        out = ctx.work / f"super.{nl}.raw"
        try:
            sup.extract(n, out, progress=None)
        except Exception as e:
            ctx.warnings.append(f"super partition {n}: extract failed: {e}")
            continue
        _ingest_partition_image(ctx, out, base, prog)
    ctx.kind = ctx.kind or "super.img"


def _ingest_payload(ctx: _Ctx, path: Path, prog: _Progress, depth: int = 0):
    try:
        parts, _base = payload.manifest(path)
    except Exception as e:
        raise FirmwareError(f"payload.bin parse failed: {e}")
    if not parts:
        raise FirmwareError("payload.bin has no partitions (or unsupported header)")
    names = [p["name"] for p in parts]
    prog(0.25, f"payload.bin: partitions: {', '.join(names)}")
    ctx.notes.append("payload.bin partitions: " + ", ".join(names))
    lower = {n.lower() for n in names}
    for n in names:
        nl = n.lower()
        if nl.endswith("_b") and nl[:-2] + "_a" in lower:
            continue
        base = normalize_part_name(n)
        if base == "super":
            # rare: super inside payload
            out = ctx.work / f"payload.{nl}.raw"
            payload.extract_partition(path, n, out)
            if sparse.is_sparse(out):
                raw = ctx.work / f"payload.{nl}.img"
                sparse.unsparse(out, raw)
                out = raw
            _ingest_super(ctx, out, prog, depth + 1)
            continue
        out = ctx.work / f"payload.{nl}.raw"
        prog(0.3, f"extracting {n} from payload.bin...")
        try:
            payload.extract_partition(path, n, out)
        except FirmwareError:
            raise
        except Exception as e:
            ctx.warnings.append(f"payload partition {n}: {e}")
            continue
        _ingest_partition_image(ctx, out, base, prog)
    ctx.kind = ctx.kind or "ota-payload"


def _pick_entry(names: list[str], basenames: tuple[str, ...], prefer_shallow: bool = True) -> str | None:
    found = []
    for n in names:
        nn = n.replace("\\", "/")
        if PurePosixPath(nn).name.lower() in basenames:
            found.append((nn.count("/"), n))
    if not found:
        return None
    found.sort()
    return found[0][1]


def _extract_zip_entry(zf: zipfile.ZipFile, entry: str, ctx: _Ctx) -> Path:
    out = ctx.tmp(PurePosixPath(entry).name)
    with zf.open(entry) as src, open(out, "wb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    return out


def _ingest_zip(ctx: _Ctx, path: Path, prog: _Progress, depth: int = 0):
    try:
        zf = zipfile.ZipFile(path)
    except Exception as e:
        raise FirmwareError(f"cannot open zip: {e}")
    with zf:
        names = [n for n in zf.namelist() if not n.endswith("/") and not n.endswith("\\")]
        basenames = [PurePosixPath(n.replace("\\", "/")).name.lower() for n in names]
        bset = set(basenames)

        # 1) A/B OTA payload.bin
        if "payload.bin" in bset:
            entry = _pick_entry(names, ("payload.bin",))
            prog(0.1, "OTA package: extracting payload.bin...")
            tmp = _extract_zip_entry(zf, entry, ctx)
            _ingest_payload(ctx, tmp, prog, depth + 1)
            # also pull boot.img if present and small
            ctx.kind = "ota-payload"
            return

        # 2) recovery block OTA: system.transfer.list + system.new.dat(.br)
        tl_entry = _pick_entry(names, ("system.transfer.list",))
        if tl_entry:
            dat_entry = _pick_entry(names, ("system.new.dat.br",)) or _pick_entry(names, ("system.new.dat",))
            if not dat_entry:
                raise FirmwareError("recovery OTA has system.transfer.list but no system.new.dat(.br)")
            prog(0.1, "recovery OTA: extracting transfer list and block data...")
            tl_tmp = _extract_zip_entry(zf, tl_entry, ctx)
            dat_tmp = _extract_zip_entry(zf, dat_entry, ctx)
            out = ctx.parts_dir / "system.img"
            prog(0.2, f"building system.img from {PurePosixPath(dat_entry).name} ...")
            transfer.build_from_files(tl_tmp, dat_tmp, out, progress=None)
            _register(ctx, "system", out, owned=True)
            ctx.kind = "recovery-ota-block"
            ctx.notes.append(f"reconstruction: {PurePosixPath(dat_entry).name} + {PurePosixPath(tl_entry).name}")
            # boot image if present
            b = _pick_entry(names, ("boot.img",))
            if b:
                boot_path = _extract_zip_entry(zf, b, ctx)
                _ingest_partition_image(ctx, boot_path, "boot", prog)
            return

        # 3) images inside zip: super.img / system.img (+ compressed variants) or sparsechunks
        def img_entries(base: str):
            wanted = set()
            for ext in (".img", ".img.br", ".img.xz", ".img.gz", ".img.lz4", ".img.sparse", ".sparse.img"):
                wanted.add(base + ext)
            return _pick_entry(names, tuple(wanted))

        sup_entry = img_entries("super")
        sys_entry = img_entries("system")
        chunk_entries = [n for n in names if re.search(r"(^|/)system\.img_sparsechunk\.\d+$", n.replace("\\", "/").lower())]
        sup_chunks = [n for n in names if re.search(r"(^|/)super\.img_sparsechunk\.\d+$", n.replace("\\", "/").lower())]

        if sys_entry or sup_entry or chunk_entries or sup_chunks:
            has_flash_info = any(x in bset for x in ("android-info.txt", "flash-all.sh", "flash-all.bat", "flashfile.xml", "rawprogram0.xml"))
            if chunk_entries:
                prog(0.1, "extracting system sparse chunks...")
                chunk_entries.sort(key=lambda n: int(re.search(r"\.(\d+)$", n.replace("\\", "/")).group(1)))
                tmp_chunks = [_extract_zip_entry(zf, n, ctx) for n in chunk_entries]
                out = ctx.parts_dir / "system.img"
                sparse.unsparse(tmp_chunks, out)
                _register(ctx, "system", out, owned=True)
                ctx.kind = ctx.kind or "fastboot-sparse-chunks"
            if sup_chunks:
                prog(0.1, "extracting super sparse chunks...")
                sup_chunks.sort(key=lambda n: int(re.search(r"\.(\d+)$", n.replace("\\", "/")).group(1)))
                tmp_chunks = [_extract_zip_entry(zf, n, ctx) for n in sup_chunks]
                out = ctx.work / "super.img"
                sparse.unsparse(tmp_chunks, out)
                _ingest_super(ctx, out, prog, depth + 1)
            if sup_entry and not sys_entry:
                prog(0.1, f"extracting {PurePosixPath(sup_entry).name}...")
                tmp = _extract_zip_entry(zf, sup_entry, ctx)
                _ingest_image_file(ctx, tmp, "super", prog, depth + 1)
            elif sys_entry and not chunk_entries:
                prog(0.1, f"extracting {PurePosixPath(sys_entry).name}...")
                tmp = _extract_zip_entry(zf, sys_entry, ctx)
                _ingest_image_file(ctx, tmp, "system", prog, depth + 1)
            # auxiliary images
            for aux in ("boot", "vendor_boot", "init_boot", "vbmeta", "dtbo", "product", "system_ext", "vendor", "odm"):
                if aux in ("product", "system_ext", "vendor", "odm") and (sup_entry or sup_chunks):
                    continue  # likely inside super
                e = img_entries(aux)
                if e:
                    try:
                        tmp = _extract_zip_entry(zf, e, ctx)
                        _ingest_image_file(ctx, tmp, aux, prog, depth + 1, aux_only=True)
                    except Exception as ex:
                        ctx.warnings.append(f"auxiliary image {e}: {ex}")
            ctx.kind = ctx.kind or ("fastboot-zip" if has_flash_info else "image-zip")
            return

        # 4) recovery zip with a system/ directory tree
        tree_prefix = None
        for n in names:
            nn = n.replace("\\", "/")
            if nn.startswith("system/") or nn.startswith("./system/"):
                tree_prefix = "./system/" if nn.startswith("./system/") else "system/"
                break
        has_recovery_markers = any(
            x.endswith("updater-script") or x.endswith("update-binary") or PurePosixPath(x).name.lower() == "boot.img"
            for x in names
        )
        if tree_prefix and has_recovery_markers:
            prog(0.1, "recovery zip (file-based): extracting system/ tree...")
            tree_dir = ctx.work / "system_tree"
            if tree_dir.exists():
                shutil.rmtree(tree_dir)
            tree_dir.mkdir(parents=True)
            for n in names:
                nn = n.replace("\\", "/")
                if nn.startswith(tree_prefix):
                    rel = nn[len(tree_prefix):]
                    if not rel or rel.startswith("/") or ".." in PurePosixPath(rel).parts:
                        continue
                    target = tree_dir / rel
                    if nn.endswith("/"):
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(n) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, 1 << 20)
                    # carry unix mode from zip external_attr
                    try:
                        mode = (zf.getinfo(n).external_attr >> 16) & 0o7777
                        if mode:
                            os.chmod(target, mode)
                    except Exception:
                        pass
            out = ctx.parts_dir / "system.img"
            prog(0.4, "packing system/ tree into an ext4 image (via mke2fs)...")
            build_ext4_from_dir(tree_dir, out, label="system", wsl_distro=ctx.cfg.get("wsl_distro"))
            _register(ctx, "system", out, owned=True)
            b = _pick_entry(names, ("boot.img",))
            if b:
                try:
                    _ingest_partition_image(ctx, _extract_zip_entry(zf, b, ctx), "boot", prog)
                except Exception as e:
                    ctx.warnings.append(f"boot.img: {e}")
            ctx.kind = ctx.kind or "recovery-zip-file"
            return

        # 5) nested zip / single image inside zip
        nested = [n for n in names if n.lower().endswith(".zip")]
        if nested and depth < 2:
            nested.sort(key=lambda n: (0 if "image" in n.lower() else 1, n.count("/")))
            tmp = _extract_zip_entry(zf, nested[0], ctx)
            _ingest_archive(ctx, tmp, prog, depth + 1)
            return
        img_like = [n for n in names if re.search(r"\.(img|raw|bin)(\.(br|xz|gz|lz4))?$", n.lower())]
        if img_like:
            # prefer system/super
            def score(n):
                b = PurePosixPath(n.replace("\\", "/")).name.lower()
                return (0 if b.startswith("system") else 1 if b.startswith("super") else 2, n.count("/"))
            img_like.sort(key=score)
            pick = img_like[0]
            ctx.notes.append(f"zip: picked image entry {pick}")
            tmp = _extract_zip_entry(zf, pick, ctx)
            part = normalize_part_name(pick)
            _ingest_image_file(ctx, tmp, part if part != "bin" else "system", prog, depth + 1)
            # aux
            for n in img_like[1:6]:
                b = PurePosixPath(n).name.lower()
                if b.startswith(("vendor", "boot", "vbmeta", "dtbo", "product", "system_ext")):
                    try:
                        _ingest_image_file(ctx, _extract_zip_entry(zf, n, ctx), normalize_part_name(n), prog, depth + 1, aux_only=True)
                    except Exception:
                        pass
            ctx.kind = ctx.kind or "zip-image"
            return
        raise FirmwareError(
            "unrecognized zip: no payload.bin, OTA transfer list, system/super image or recovery system tree found"
        )


IMG_MEMBER_RE = re.compile(r"\.(img|raw)(\.(lz4|gz|xz|br|sparse))?$", re.IGNORECASE)


def _ingest_tar(ctx: _Ctx, path: Path, prog: _Progress, depth: int = 0):
    try:
        tf = tarfile.open(path, "r:*")
    except Exception as e:
        raise FirmwareError(f"cannot open tar archive: {e}")
    with tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        if not members:
            raise FirmwareError("tar archive is empty")
        # nested archives first (Google factory image tgz contains image-*.zip)
        nested = [m for m in members if m.name.lower().endswith((".zip", ".tar", ".tgz", ".tar.gz", ".tar.md5"))]
        imgs = [m for m in members if IMG_MEMBER_RE.search(m.name)]
        if nested and not any("system" in m.name.lower() or "super" in m.name.lower() for m in imgs):
            nested.sort(key=lambda m: (0 if "image" in m.name.lower() else 1, m.name.count("/")))
            tmp = ctx.tmp(PurePosixPath(nested[0].name).name.replace("\\", "/"))
            with tf.extractfile(nested[0]) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            _ingest_archive(ctx, tmp, prog, depth + 1)
            return
        # order: super first, then system, then aux
        def priority(m):
            b = PurePosixPath(m.name.replace("\\", "/")).name.lower()
            if b.startswith("super"):
                return 0
            if b.startswith("system.img") or b.startswith("system."):
                return 1
            if b.startswith("system_ext") or b.startswith("system_ext.img"):
                return 2
            if b.startswith("product"):
                return 3
            if b.startswith("vendor"):
                return 4
            return 5
        imgs.sort(key=priority)
        for m in imgs:
            b = PurePosixPath(m.name.replace("\\", "/")).name.lower()
            if not b.endswith((".img", ".img.lz4", ".img.gz", ".img.xz", ".img.br", ".img.sparse", ".raw", ".raw.lz4")):
                continue
            part = normalize_part_name(m.name)
            if part in ctx.parts and part not in ("system",):
                continue
            if part == "system" and "system" in ctx.parts:
                continue
            prog(0.2, f"tar: extracting {PurePosixPath(m.name).name}...")
            tmp = ctx.tmp(PurePosixPath(m.name).name)
            with tf.extractfile(m) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            try:
                _ingest_image_file(ctx, tmp, part, prog, depth + 1)
            except Exception as e:
                ctx.warnings.append(f"tar member {m.name}: {e}")
        ctx.kind = ctx.kind or "odin-or-factory-tar"
        return


def _ingest_image_file(ctx: _Ctx, path: Path, part: str, prog: _Progress, depth: int = 0, aux_only: bool = False):
    """A file that should be a partition image (possibly compressed/sparse/super/payload)."""
    part = normalize_part_name(part) or "system"
    if _is_wrapper(path.name):
        inner = ctx.tmp(_strip_wrapper(path.name))
        prog(None, f"decompressing {path.name}...")
        try:
            archive.decompress_wrapper(path, inner)
        except Exception as e:
            raise FirmwareError(f"cannot decompress {path.name}: {e}")
        path = inner
    kind = sniff_kind(path)
    if kind == "compressed":
        inner = ctx.tmp(_strip_wrapper(path.name))
        archive.decompress_wrapper(path, inner)
        return _ingest_image_file(ctx, inner, part, prog, depth + 1, aux_only=aux_only)
    if kind == "super" or part == "super":
        _ingest_super(ctx, path, prog, depth + 1)
        return
    if kind == "payload":
        _ingest_payload(ctx, path, prog, depth + 1)
        return
    if kind == "zip":
        _ingest_zip(ctx, path, prog, depth + 1)
        return
    if kind == "tar":
        _ingest_tar(ctx, path, prog, depth + 1)
        return
    if kind == "sparse":
        out = ctx.parts_dir / f"{part}.img" if not aux_only else ctx.parts_dir / f"{part}.img"
        prog(None, f"expanding sparse {part}.img...")
        sparse.unsparse(path, out)
        # after unsparse it could be a super or ext4
        inner_kind = sniff_kind(out)
        if inner_kind == "super" or part == "super":
            _ingest_super(ctx, out, prog, depth + 1)
            if part in ctx.parts and ctx.parts[part]["path"] == out:
                try:
                    out.unlink()
                except Exception:
                    pass
            return
        _register(ctx, part, out, owned=True, overwrite=(part == "system"))
        return
    if kind in ("ext4", "erofs", "f2fs", "boot"):
        if kind == "ext4":
            # own the normalized copy inside parts/ (move is cheap when in work dir; copy from external source)
            dst = ctx.parts_dir / f"{part}.img"
            if path.resolve() != dst.resolve():
                if dst.exists():
                    dst.unlink()
                if str(path.resolve()).startswith(str(ctx.rom_dir.resolve())):
                    shutil.move(str(path), str(dst))
                else:
                    shutil.copy2(str(path), str(dst))
                path = dst
            _register(ctx, part, path, owned=True, overwrite=(part == "system"))
        else:
            _ingest_partition_image(ctx, path, part, prog)
        return
    raise FirmwareError(f"unrecognized image content ({kind}) for {part}: {path.name}")


def _ingest_archive(ctx: _Ctx, path: Path, prog: _Progress, depth: int = 0):
    kind = sniff_kind(path)
    if kind == "zip":
        _ingest_zip(ctx, path, prog, depth + 1)
    elif kind == "tar":
        _ingest_tar(ctx, path, prog, depth + 1)
    elif kind == "compressed":
        inner = ctx.tmp(_strip_wrapper(path.name))
        prog(None, f"decompressing {path.name}...")
        archive.decompress_wrapper(path, inner)
        _ingest_archive(ctx, inner, prog, depth + 1)
    elif kind == "sparse":
        out = ctx.work / "unsparsed.raw"
        prog(None, f"expanding sparse {path.name}...")
        sparse.unsparse(path, out)
        _ingest_archive(ctx, out, prog, depth + 1)
    elif kind == "super":
        _ingest_super(ctx, path, prog, depth + 1)
    elif kind == "payload":
        _ingest_payload(ctx, path, prog, depth + 1)
    elif kind == "ext4":
        part = normalize_part_name(path.name)
        if part in ("", "bin", "raw") or part not in KNOWN_PARTS:
            part = "system"
        _ingest_image_file(ctx, path, part, prog, depth + 1)
    elif kind == "boot":
        _ingest_partition_image(ctx, path, normalize_part_name(path.name) or "boot", prog)
    elif kind in ("erofs", "f2fs"):
        _ingest_image_file(ctx, path, normalize_part_name(path.name), prog, depth + 1)
    else:
        raise FirmwareError(
            f"unrecognized firmware file: {path.name} (first bytes: {_head_hex(path)})"
        )


def _head_hex(path: Path, n: int = 16) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(n).hex()
    except Exception:
        return "?"


def import_firmware(cfg, source: str | os.PathLike, display_name: str | None = None, progress=None) -> dict:
    """Import any supported firmware package into the ROM library. Returns manifest."""
    src = Path(source).expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise FirmwareError(f"file not found: {src}")
    st = src.stat()
    sig = hashlib.sha1(f"{src}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8")).hexdigest()[:8]
    rom_id = f"{_slug(src.stem)}-{sig}"
    rom_dir = cfg.roms_dir / rom_id
    man_path = rom_dir / "manifest.json"
    if man_path.exists():
        try:
            import json
            m = json.loads(man_path.read_text(encoding="utf-8"))
            if m.get("system_img") and Path(m["system_img"]).exists():
                return m
        except Exception:
            pass
        shutil.rmtree(rom_dir, ignore_errors=True)
    rom_dir.mkdir(parents=True, exist_ok=True)
    prog = _Progress(progress)
    ctx = _Ctx(cfg, rom_id, rom_dir)
    try:
        prog(0.02, f"detecting {src.name}...")
        # sibling sparse chunks: system.img_sparsechunk.0..N
        m = re.search(r"^(.*?)(?:_sparsechunk|\.sparsechunk)\.(\d+)$", src.stem, re.IGNORECASE)
        if m and sniff_kind(src) == "sparse":
            prefix = m.group(1)
            siblings = sorted(
                [p for p in src.parent.iterdir() if re.match(re.escape(prefix) + r"(?:_sparsechunk|\.sparsechunk)\.\d+$", p.stem, re.IGNORECASE)],
                key=lambda p: int(re.search(r"\.(\d+)$", p.stem).group(1)),
            )
            prog(0.1, f"expanding {len(siblings)} sparse chunks into system.img...")
            out = ctx.parts_dir / "system.img"
            sparse.unsparse(siblings, out)
            _register(ctx, "system", out, owned=True)
            ctx.kind = "sparse-chunks"
            ctx.notes.append("source: " + ", ".join(p.name for p in siblings))
        else:
            _ingest_archive(ctx, src, prog, 0)
        # finalize
        sys_entry = ctx.parts.get("system")
        if not sys_entry:
            cands = [k for k in ctx.parts if k.startswith("system") and not k.startswith("system_ext")]
            if cands:
                cands.sort(key=lambda k: (0 if k == "system_a" else 1, k))
                sys_entry = ctx.parts[cands[0]]
                ctx.parts["system"] = sys_entry
        if not sys_entry:
            raise FirmwareError(
                "no system partition found in package (found: "
                + (", ".join(f"{k}" for k in ctx.parts) or "nothing")
                + "). Import a GSI, a fastboot/OTA package with system/super, or a recovery ROM."
            )
        system_path = Path(sys_entry["path"])
        if not is_ext4_file(system_path):
            k = sniff_kind(system_path)
            if k == "sparse":
                out = ctx.parts_dir / "system.img"
                prog(0.8, "expanding sparse system image...")
                sparse.unsparse(system_path, out)
                system_path = out
                ctx.parts["system"] = {"path": out, "owned": True}
            elif k == "erofs":
                ctx.notes.append("system: EROFS filesystem (built directly into super; kernel EROFS support required)")
            else:
                raise FirmwareError(f"system partition is not an ext4 filesystem (detected: {k})")

        prog(0.85, "analysing system image (properties, ABI, layout)...")
        analysis = analyze.analyze_system(system_path)
        suggested = analyze.suggest_engine(analysis)
        compat = analyze.compat_report(analysis)

        part_list = []
        for name, info in sorted(ctx.parts.items()):
            p = Path(info["path"])
            try:
                rel = str(p.relative_to(rom_dir)).replace("\\", "/") if str(p.resolve()).startswith(str(rom_dir.resolve())) else None
                size = p.stat().st_size
            except Exception:
                rel, size = None, None
            part_list.append({"name": name, "path": str(p), "rel": rel, "owned": bool(info["owned"]),
                              "size": size, "role": "system" if name == "system" else "auxiliary"})
        warnings = list(dict.fromkeys(ctx.warnings + analysis.get("warnings", [])))
        manifest = {
            "id": rom_id,
            "name": display_name or src.name,
            "source": str(src),
            "source_name": src.name,
            "source_size": st.st_size,
            "imported_at": now_ts(),
            "kind": ctx.kind or "image",
            "system_img": str(system_path),
            "system_rel": next((x["rel"] for x in part_list if x["name"] == "system"), None),
            "parts": part_list,
            "analysis": analysis,
            "suggested": suggested,
            "compat": compat,
            "warnings": warnings,
            "notes": ctx.notes,
        }
        write_json(man_path, manifest)
        prog(0.98, "cleaning up temporary files...")
        shutil.rmtree(ctx.work, ignore_errors=True)
        prog(1.0, f"imported as {rom_id}: {analysis.get('brand') or ''} {analysis.get('model') or ''} Android {analysis.get('android') or '?'} ({analysis.get('abi') or '?'})")
        return manifest
    except Exception:
        shutil.rmtree(rom_dir, ignore_errors=True)
        raise
