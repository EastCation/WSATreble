"""Android boot/recovery/vendor_boot image header parser (v0 - v4)."""
from __future__ import annotations

import os
import struct


def is_boot_image(path: str | os.PathLike) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(8) == b"ANDROID!"
    except Exception:
        return False


def is_vendor_boot(path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(8) == b"VNDRBOOT"
    except Exception:
        return False


def parse(path: str | os.PathLike) -> dict | None:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(4096)
    except Exception:
        return None
    if head[:8] == b"VNDRBOOT":
        hdr_ver = struct.unpack_from("<I", head, 8)[0]
        page = struct.unpack_from("<I", head, 12)[0] or 2048
        return {
            "kind": "vendor_boot", "header_version": hdr_ver, "page_size": page,
            "name": "", "cmdline": head[28:28 + 2048].split(b"\0", 1)[0].decode("utf-8", "replace"),
        }
    if head[:8] != b"ANDROID!":
        return None
    kernel_size, ramdisk_size, os_version, header_version = struct.unpack_from("<IIII", head, 8)
    page_size = struct.unpack_from("<I", head, 36)[0] or 2048
    name = head[16:32].split(b"\0", 1)[0].decode("utf-8", "replace")
    cmdline = head[64:64 + 512].split(b"\0", 1)[0].decode("utf-8", "replace")
    os_ver = None
    if os_version:
        os_ver = f"{(os_version >> 14) & 0x7f}.{(os_version >> 7) & 0x7f}.{os_version & 0x7f}"
    return {
        "kind": "boot", "header_version": header_version, "page_size": page_size,
        "kernel_size": kernel_size, "ramdisk_size": ramdisk_size, "os_version": os_ver,
        "name": name, "cmdline": cmdline, "size": size,
    }
