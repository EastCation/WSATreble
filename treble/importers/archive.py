"""Archive helpers (zip/tar/compressed images) used by the firmware importer."""
from __future__ import annotations

import gzip
import lzma
import os
import shutil
import tarfile
import zipfile
from pathlib import Path

try:
    import lz4.frame as lz4_frame  # type: ignore
except Exception:  # pragma: no cover
    lz4_frame = None


def is_zip(path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) in (b"PK\x03\x04", b"PK\x05\x06")
    except Exception:
        return False


def is_tar(path) -> bool:
    try:
        with tarfile.open(path, "r:*") as t:
            return t.next() is not None
    except Exception:
        return False


def decompress_wrapper(src: Path, dst: Path) -> Path:
    """Decompress .gz/.xz/.lz4 wrappers around an image (not .tar.*)."""
    name = src.name.lower()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if name.endswith(".gz"):
        with gzip.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
    elif name.endswith(".xz"):
        with lzma.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
    elif name.endswith(".lz4"):
        if lz4_frame is not None:
            with lz4_frame.open(src, "rb") as fi, open(dst, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
        else:
            raise RuntimeError("lz4 python module is required to unpack .lz4 images")
    elif name.endswith(".br"):
        import brotli  # type: ignore
        dec = brotli.Decompressor()
        with open(src, "rb") as fi, open(dst, "wb") as fo:
            while True:
                chunk = fi.read(1 << 20)
                if not chunk:
                    break
                out = dec.process(chunk)
                if out:
                    fo.write(out)
    else:
        raise ValueError(f"unsupported compression: {src.name}")
    return dst


def zip_names(zf: zipfile.ZipFile) -> list[str]:
    return [n for n in zf.namelist() if not n.endswith("/")]


def find_entry(names: list[str], *suffixes: str, exact: bool = False) -> str | None:
    """Find the shallowest entry ending with one of suffixes."""
    low = [n.replace("\\", "/") for n in names]
    best = None
    best_depth = 10 ** 9
    for orig, n in zip(names, low):
        for s in suffixes:
            if (exact and n == s) or (not exact and n.endswith(s)):
                depth = n.count("/")
                if depth < best_depth:
                    best, best_depth = orig, depth
    return best
