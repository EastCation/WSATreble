"""Android dynamic partitions (super.img / LP metadata) reader.

Ported from the format description used by AEmulator's SuperImage parser:
geometry at offset 4096, metadata slot 0 at 12288, header magic 0x414c5030.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

GEOMETRY_MAGIC = 0x616C4467
HEADER_MAGIC = 0x414C5030
SECTOR = 512


def is_super(path: str | os.PathLike, base_offset: int = 0) -> bool:
    try:
        if os.path.getsize(path) < base_offset + 16384:
            return False
        with open(path, "rb") as f:
            f.seek(base_offset + 4096)
            b = f.read(4)
        return len(b) == 4 and struct.unpack("<I", b)[0] == GEOMETRY_MAGIC
    except Exception:
        return False


class SuperImage:
    def __init__(self, path: str | os.PathLike, base_offset: int = 0):
        self.path = str(path)
        self.base = int(base_offset)
        self.header_off = self.base + 4096 + 2 * 4096
        with open(self.path, "rb") as f:
            f.seek(self.base + 4096)
            g = f.read(4096)
            if len(g) < 44 or struct.unpack_from("<I", g, 0)[0] != GEOMETRY_MAGIC:
                raise ValueError("not a super image (no LP geometry)")
            meta_max = struct.unpack_from("<I", g, 40)[0]
            if meta_max <= 0:
                raise ValueError("bad LP geometry")
            f.seek(self.header_off)
            h = f.read(256)
            if len(h) < 128 or struct.unpack_from("<I", h, 0)[0] != HEADER_MAGIC:
                raise ValueError("not a super image (no LP header)")
            header_size = struct.unpack_from("<I", h, 8)[0]
            tables_size = struct.unpack_from("<I", h, 44)[0]
            parts_desc = struct.unpack_from("<III", h, 80)
            extents_desc = struct.unpack_from("<III", h, 92)
            groups_desc = struct.unpack_from("<III", h, 104)
            f.seek(self.header_off + header_size)
            t = f.read(tables_size)
        # extents
        self.extents: list[tuple[int, int, int]] = []  # sectors, type, target_data
        e_off, e_cnt, e_sz = extents_desc
        for i in range(e_cnt):
            o = e_off + i * e_sz
            if o + 24 > len(t):
                break
            sectors, ttype, target = struct.unpack_from("<QIQ", t, o)
            self.extents.append((sectors, ttype, target))
        self.partitions: dict[str, list[tuple[int, int]]] = {}
        self.partition_sizes: dict[str, int] = {}
        p_off, p_cnt, p_sz = parts_desc
        for i in range(p_cnt):
            o = p_off + i * p_sz
            if o + 48 > len(t):
                break
            raw = t[o:o + 36]
            nul = raw.find(b"\0")
            name = raw[:nul if nul >= 0 else 36].decode("ascii", "replace")
            first_extent, num_extents, group_index = struct.unpack_from("<III", t, o + 40)
            attrs_present = True
            extents: list[tuple[int, int]] = []
            for e in range(first_extent, first_extent + num_extents):
                if e >= len(self.extents):
                    continue
                sectors, ttype, target = self.extents[e]
                if ttype == 0:  # linear
                    extents.append((target * SECTOR, sectors * SECTOR))
            self.partitions[name] = extents
            self.partition_sizes[name] = sum(x[1] for x in extents)
        self.groups = []
        if groups_desc[1]:
            g_off, g_cnt, g_sz = groups_desc
            for i in range(g_cnt):
                o = g_off + i * g_sz
                raw = t[o:o + 36]
                nul = raw.find(b"\0")
                self.groups.append(raw[:nul if nul >= 0 else 36].decode("ascii", "replace"))

    def names(self) -> list[str]:
        return list(self.partitions.keys())

    def extract(self, name: str, out_path: str | os.PathLike, progress=None) -> Path:
        if name not in self.partitions:
            raise KeyError(f"super image has no partition {name!r} (have: {', '.join(self.names())})")
        extents = self.partitions[name]
        total = sum(x[1] for x in extents)
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        done = 0
        with open(self.path, "rb") as src, open(out_path, "wb") as dst:
            for off, length in extents:
                src.seek(self.base + off)
                remaining = length
                while remaining > 0:
                    d = src.read(min(1 << 20, remaining))
                    if not d:
                        d = b"\0" * min(1 << 20, remaining)
                    dst.write(d)
                    remaining -= len(d)
                    done += len(d)
                    if progress and total:
                        progress(done / total)
        return out_path
