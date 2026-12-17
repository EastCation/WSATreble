"""Write Android dynamic-partition ``super`` images (LP metadata + raw ext4 extents).

Layout mirrors what the Android Emulator arm64 images use:
  * LP geometry at 4096
  * two metadata slots at 12288 and 12288 + 65536
  * logical partition data starting at 1 MiB, each partition 4096-byte aligned
"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
from pathlib import Path

LP_GEOMETRY_MAGIC = 0x616C4467
LP_HEADER_MAGIC = 0x414C5030
LP_SECTOR = 512
LP_LOGICAL_BLOCK = 4096
LP_METADATA_MAX = 65536
LP_SLOT_COUNT = 2
LP_FIRST_LOGICAL_SECTOR = 2048  # 1 MiB
LP_METADATA_START = 4096 + 2 * 4096  # 12288
ALIGN = 1048576

ATTR_READONLY = 1


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def _name36(name: str) -> bytes:
    b = name.encode("ascii")[:36]
    return b + b"\0" * (36 - len(b))


def _sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def build_super(out_path: str | os.PathLike, partitions: list[tuple[str, str | os.PathLike]],
                group_max_size: int | None = None, progress=None) -> Path:
    """Create a super image from ``[(partition_name, raw_ext4_path), ...]``."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    infos = []
    offset = LP_FIRST_LOGICAL_SECTOR * LP_SECTOR  # bytes
    for name, path in partitions:
        size = os.path.getsize(path)
        padded = _align(size, LP_LOGICAL_BLOCK)
        infos.append({"name": name, "path": Path(path), "size": size, "padded": padded, "offset": offset})
        offset = _align(offset + padded, ALIGN)
    total_size = offset
    # ensure enough room for trailing backup geometry if ever needed
    total_size = _align(offset, ALIGN)

    # ---- tables ---------------------------------------------------------------
    groups = [("default", 0), ("emulator_dynamic_partitions", group_max_size or total_size)]
    parts_tbl = bytearray()
    for i, inf in enumerate(infos):
        # name[36], attributes u32, first_extent_index u32, num_extents u32, group_index u32
        parts_tbl += _name36(inf["name"])
        parts_tbl += struct.pack("<IIII", ATTR_READONLY, i, 1, 1)
    ext_tbl = bytearray()
    for inf in infos:
        ext_tbl += struct.pack("<QIQI", inf["padded"] // LP_SECTOR, 0, inf["offset"] // LP_SECTOR, 0)
    grp_tbl = bytearray()
    for gname, gmax in groups:
        grp_tbl += _name36(gname) + struct.pack("<IQ", 0, gmax)
    blk_tbl = struct.pack("<QIIQ", LP_FIRST_LOGICAL_SECTOR, ALIGN, 0, total_size)
    blk_tbl += _name36("super") + struct.pack("<I", 0)

    part_off = 0
    ext_off = part_off + len(parts_tbl)
    grp_off = ext_off + len(ext_tbl)
    blk_off = grp_off + len(grp_tbl)
    tables = bytes(parts_tbl + ext_tbl + grp_tbl + blk_tbl)
    if len(tables) > LP_METADATA_MAX - 128:
        raise ValueError("super metadata tables too large")
    tables_sha = _sha(tables)

    header = bytearray(128)
    struct.pack_into("<I", header, 0, LP_HEADER_MAGIC)
    struct.pack_into("<HH", header, 4, 10, 0)
    struct.pack_into("<I", header, 8, 128)
    struct.pack_into("<I", header, 44, len(tables))
    header[48:80] = tables_sha
    struct.pack_into("<III", header, 80, part_off, len(infos), 52)
    struct.pack_into("<III", header, 92, ext_off, len(infos), 24)
    struct.pack_into("<III", header, 104, grp_off, len(groups), 48)
    struct.pack_into("<III", header, 116, blk_off, 1, 64)
    header[12:44] = b"\0" * 32
    header[12:44] = _sha(bytes(header))

    geom = bytearray(52)
    struct.pack_into("<II", geom, 0, LP_GEOMETRY_MAGIC, 52)
    struct.pack_into("<III", geom, 40, LP_METADATA_MAX, LP_SLOT_COUNT, LP_LOGICAL_BLOCK)
    geom[8:40] = b"\0" * 32
    geom[8:40] = _sha(bytes(geom))

    slot = bytes(header) + tables
    slot0 = slot + b"\0" * (LP_METADATA_MAX - len(slot))
    slot1_off = LP_METADATA_START + LP_METADATA_MAX
    # region: reserved 4K, primary geometry at 4K, backup geometry at 8K,
    # metadata slot 0 at 12K, slot 1 at 12K + 64K.
    with open(tmp, "wb") as out:
        out.truncate(total_size)
        out.seek(4096)
        out.write(geom)
        out.seek(8192)
        out.write(geom)
        out.seek(LP_METADATA_START)
        out.write(slot0)
        out.seek(slot1_off)
        out.write(slot0)
        done = 0
        last_report = -1
        total_bytes = sum(i["size"] for i in infos) or 1
        for inf in infos:
            out.seek(inf["offset"])
            with open(inf["path"], "rb") as src:
                while True:
                    b = src.read(1 << 22)
                    if not b:
                        break
                    out.write(b)
                    done += len(b)
                    if progress:
                        pct = int(done * 100 / total_bytes)
                        if pct != last_report:
                            last_report = pct
                            progress(done / total_bytes)
            # zero padding at the end of the partition if needed
        out.flush()
    os.replace(tmp, out_path)
    return out_path
