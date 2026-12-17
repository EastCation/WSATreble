"""Android A/B OTA payload.bin reader (CrAU), full operations only.

Ported from AEmulator's PayloadReader (Kotlin) to Python. Parses the update
engine manifest directly (tiny protobuf wire decoder) and extracts REPLACE /
REPLACE_BZ / REPLACE_XZ / ZERO / DISCARD operations.
"""
from __future__ import annotations

import bz2
import lzma
import os
import struct
from pathlib import Path

MAGIC = b"CrAU"
BLOCK = 4096


def is_payload(path: str | os.PathLike) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == MAGIC
    except Exception:
        return False


def _read_varint(data: bytes, pos: int, end: int):
    res = 0
    shift = 0
    while pos < end and shift < 64:
        b = data[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return res, pos


def _skip_field(data: bytes, pos: int, end: int, wire: int) -> int:
    if wire == 0:
        while pos < end:
            b = data[pos]
            pos += 1
            if not (b & 0x80):
                break
    elif wire == 1:
        pos += 8
    elif wire == 2:
        ln, pos = _read_varint(data, pos, end)
        pos += ln
    elif wire == 5:
        pos += 4
    return min(pos, end)


def _parse_extent(data, start, end):
    pos = start
    start_block = 0
    num_blocks = 0
    while pos < end:
        tag, pos = _read_varint(data, pos, end)
        if pos == start and tag == 0:
            break
        field = tag >> 3
        wire = tag & 7
        if field == 1 and wire == 0:
            start_block, pos = _read_varint(data, pos, end)
        elif field == 2 and wire == 0:
            num_blocks, pos = _read_varint(data, pos, end)
        else:
            pos = _skip_field(data, pos, end, wire)
    return start_block, num_blocks


def _parse_op(data, start, end):
    pos = start
    otype = 0
    data_off = 0
    data_len = 0
    dst = []
    while pos < end:
        tag, pos = _read_varint(data, pos, end)
        field = tag >> 3
        wire = tag & 7
        if field in (1, 2, 3) and wire == 0:
            v, pos = _read_varint(data, pos, end)
            if field == 1:
                otype = v
            elif field == 2:
                data_off = v
            else:
                data_len = v
        elif field == 6 and wire == 2:
            ln, pos = _read_varint(data, pos, end)
            ext_end = min(pos + ln, end)
            dst.append(_parse_extent(data, pos, ext_end))
            pos = ext_end
        else:
            pos = _skip_field(data, pos, end, wire)
    return {"type": otype, "data_offset": data_off, "data_length": data_len, "dst_extents": dst}


def _parse_partition(data, start, end):
    pos = start
    name = ""
    size = 0
    ops = []
    while pos < end:
        tag, pos = _read_varint(data, pos, end)
        field = tag >> 3
        wire = tag & 7
        if field == 1 and wire == 2:
            ln, pos = _read_varint(data, pos, end)
            name = data[pos:pos + ln].decode("utf-8", "replace")
            pos += ln
        elif field == 7 and wire == 2:
            ln, pos = _read_varint(data, pos, end)
            info_end = min(pos + ln, end)
            while pos < info_end:
                t2, pos = _read_varint(data, pos, info_end)
                if (t2 >> 3) == 1 and (t2 & 7) == 0:
                    size, pos = _read_varint(data, pos, info_end)
                else:
                    pos = _skip_field(data, pos, info_end, t2 & 7)
            pos = info_end
        elif field == 8 and wire == 2:
            ln, pos = _read_varint(data, pos, end)
            op_end = min(pos + ln, end)
            ops.append(_parse_op(data, pos, op_end))
            pos = op_end
        else:
            pos = _skip_field(data, pos, end, wire)
    if not name:
        return None
    return {"name": name, "size": size, "ops": ops}


def _parse_manifest(data: bytes):
    parts = []
    pos = 0
    end = len(data)
    while pos < end:
        start = pos
        tag, pos = _read_varint(data, pos, end)
        if pos == start:
            break
        field = tag >> 3
        wire = tag & 7
        if field == 13 and wire == 2:  # partitions
            ln, pos = _read_varint(data, pos, end)
            part_end = min(pos + ln, end)
            part = _parse_partition(data, pos, part_end)
            if part:
                parts.append(part)
            pos = part_end
        else:
            pos = _skip_field(data, pos, end, wire)
    return parts


def manifest(path: str | os.PathLike):
    """Return (partitions, data_offset_base) or (None, None)."""
    with open(path, "rb") as f:
        head = f.read(24)
        if len(head) < 24 or head[:4] != MAGIC:
            return None, None
        version, manifest_size = struct.unpack(">QQ", head[4:20])
        if version >= 2:
            sig_size = struct.unpack(">I", head[20:24])[0]
            manifest_offset = 24
        else:
            sig_size = 0
            manifest_offset = 20
        if manifest_size <= 0 or manifest_size > 128 * 1024 * 1024:
            return None, None
        f.seek(manifest_offset)
        mb = f.read(manifest_size)
    return _parse_manifest(mb), manifest_offset + manifest_size + sig_size


def partition_names(path) -> list[str]:
    parts, _ = manifest(path)
    return [p["name"] for p in parts] if parts else []


def extract_partition(path, name: str, out_path, progress=None) -> bool:
    parts, data_base = manifest(path)
    if not parts:
        return False
    target = None
    for p in parts:
        if p["name"].lower() == name.lower() or p["name"].lower() == (name + "_a").lower():
            target = p
            break
    if target is None:
        return False
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    total = len(target["ops"]) or 1
    with open(path, "rb") as src, open(out_path, "wb") as out:
        for idx, op in enumerate(target["ops"]):
            otype = op["type"]
            dlen = op["data_length"]
            chunk = b""
            if dlen > 0:
                src.seek(data_base + op["data_offset"])
                chunk = src.read(dlen)
            if otype == 0:  # REPLACE
                dec = chunk
            elif otype == 1:  # REPLACE_BZ
                dec = bz2.decompress(chunk)
            elif otype == 8:  # REPLACE_XZ
                dec = lzma.decompress(chunk)
            elif otype in (6, 7):  # ZERO, DISCARD
                dec = None
            else:
                raise ValueError(
                    f"payload.bin is an incremental update (operation type {otype} in {target['name']}); "
                    "a full OTA package is required"
                )
            if dec is not None:
                cpos = 0
                for start_block, num_blocks in op["dst_extents"]:
                    n = num_blocks * BLOCK
                    avail = min(n, len(dec) - cpos)
                    if avail > 0:
                        out.seek(start_block * BLOCK)
                        out.write(dec[cpos:cpos + avail])
                        cpos += avail
            if progress and (idx % 10 == 0 or idx == total - 1):
                progress((idx + 1) / total)
        if target["size"] > 0:
            out.truncate(max(target["size"], out.tell()))
    return True
