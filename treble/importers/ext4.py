"""Minimal pure-Python read-only ext2/3/4 reader.

Only what WSATreble needs: walk directories, resolve symlinks, read (the start
of) regular files. Supports extent trees and the classic direct/indirect block
maps. No journal, no xattr, no inline-data directories.

Format reference: Linux Documentation/filesystems/ext4/.
"""
from __future__ import annotations

import struct
from pathlib import Path

EXT4_MAGIC = 0xEF53
S_IFMT = 0xF000
S_IFDIR = 0x4000
S_IFREG = 0x8000
S_IFLNK = 0xA000

INCOMPAT_EXTENTS = 0x40
INCOMPAT_64BIT = 0x80
INCOMPAT_INLINE_DATA = 0x8000
EXTENTS_FL = 0x80000
INLINE_DATA_FL = 0x10000000
EXTENT_MAGIC = 0xF30A


class Ext4Error(Exception):
    pass


def is_ext4_file(path: str | Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(1024 + 56)
            return struct.unpack("<H", f.read(2))[0] == EXT4_MAGIC
    except Exception:
        return False


class Ext4:
    def __init__(self, path: str | Path, base_offset: int = 0):
        self.path = str(path)
        self.base = int(base_offset)
        self.f = open(self.path, "rb")
        self.f.seek(self.base + 1024)
        sb = self.f.read(1024)
        if len(sb) < 128:
            raise Ext4Error("image too small")
        (self.inodes_count, self.blocks_count, _, _, _,
         self.first_data_block) = struct.unpack_from("<IIIIII", sb, 0)
        (log_bs,) = struct.unpack_from("<I", sb, 24)
        self.block_size = 1024 << log_bs
        self.blocks_per_group = struct.unpack_from("<I", sb, 32)[0]
        self.inodes_per_group = struct.unpack_from("<I", sb, 40)[0]
        self.magic = struct.unpack_from("<H", sb, 56)[0]
        if self.magic != EXT4_MAGIC:
            raise Ext4Error("not an ext2/3/4 filesystem")
        self.rev_level = struct.unpack_from("<I", sb, 76)[0]
        self.first_ino = struct.unpack_from("<I", sb, 84)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0] if self.rev_level >= 1 else 128
        if self.inode_size < 128:
            self.inode_size = 128
        self.feature_incompat = struct.unpack_from("<I", sb, 96)[0]
        self.desc_size = 32
        if self.feature_incompat & INCOMPAT_64BIT:
            ds = struct.unpack_from("<H", sb, 254)[0]
            self.desc_size = ds if ds >= 64 else 64
        self._inode_table_cache: dict[int, int] = {}
        self._block = None
        self._dir_cache: dict[int, list[tuple[str, int, int]]] = {}

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # --- low level -------------------------------------------------------------
    def _read_at(self, offset: int, size: int) -> bytes:
        self.f.seek(self.base + offset)
        return self.f.read(size)

    def _fs_block(self, blk: int) -> bytes:
        return self._read_at(blk * self.block_size, self.block_size)

    def _group_inode_table(self, group: int) -> int:
        if group in self._inode_table_cache:
            return self._inode_table_cache[group]
        gdt_off = (self.first_data_block + 1) * self.block_size + group * self.desc_size
        d = self._read_at(gdt_off, self.desc_size)
        lo = struct.unpack_from("<I", d, 8)[0]
        hi = struct.unpack_from("<I", d, 40)[0] if self.desc_size >= 64 else 0
        tbl = ((hi << 32) | lo) if (self.feature_incompat & INCOMPAT_64BIT) else lo
        self._inode_table_cache[group] = tbl
        return tbl

    def _read_inode(self, ino: int):
        if ino < 1 or ino > self.inodes_count:
            raise Ext4Error(f"bad inode {ino}")
        group, idx = divmod(ino - 1, self.inodes_per_group)
        off = self._group_inode_table(group) * self.block_size + idx * self.inode_size
        raw = self._read_at(off, max(self.inode_size, 256) if self.inode_size >= 128 else 128)
        if len(raw) < 128:
            raise Ext4Error("short inode read")
        (mode,) = struct.unpack_from("<H", raw, 0)
        (size_lo,) = struct.unpack_from("<I", raw, 4)
        (flags,) = struct.unpack_from("<I", raw, 32)
        i_block = raw[40:100]
        size_hi = struct.unpack_from("<I", raw, 108)[0] if len(raw) >= 112 else 0
        size = size_lo
        if (mode & S_IFMT) == S_IFREG and len(raw) >= 112:
            size |= size_hi << 32
        return {"ino": ino, "mode": mode, "size": size, "flags": flags, "i_block": i_block}

    def _extent_runs(self, node: bytes, out: list, depth_limit: int = 8):
        if len(node) < 12:
            return
        magic, entries, _max, depth, _gen = struct.unpack_from("<HHHHI", node, 0)
        if magic != EXTENT_MAGIC:
            raise Ext4Error("bad extent magic")
        for i in range(entries):
            off = 12 + i * 12
            if off + 12 > len(node):
                break
            if depth == 0:
                ee_block, ee_len, hi, lo = struct.unpack_from("<IHHI", node, off)
                unwritten = ee_len > 32768
                ln = ee_len - 32768 if unwritten else ee_len
                out.append((ee_block, ln, (hi << 32) | lo, unwritten))
            elif depth_limit > 0:
                _ei_block, leaf_lo, leaf_hi, _ = struct.unpack_from("<IIHH", node, off)
                child = self._fs_block((leaf_hi << 32) | leaf_lo)
                self._extent_runs(child, out, depth_limit - 1)

    def _indirect_blocks(self, blk: int, level: int, out: list):
        if blk == 0 or level < 0:
            return
        data = self._fs_block(blk)
        ptrs = struct.unpack_from(f"<{self.block_size // 4}I", data, 0)
        for p in ptrs:
            if p == 0:
                continue
            if level == 0:
                out.append(p)
            else:
                self._indirect_blocks(p, level - 1, out)

    def _file_blocks(self, inode) -> list[int]:
        """Return logical block list, 0 = hole, for non-extent files."""
        ptrs = struct.unpack_from("<15I", inode["i_block"], 0)
        blocks: list[int] = list(ptrs[:12])
        blocks += [0] * 100000 if False else []
        per = self.block_size // 4
        # single indirect covers `per` blocks, double `per^2`, triple `per^3`.
        # Guard against absurd sizes; we only read small files but keep it correct.
        for lvl, p in ((0, ptrs[12]), (1, ptrs[13]), (2, ptrs[14])):
            tmp: list[int] = []
            if p:
                self._indirect_blocks(p, lvl, tmp)
            blocks.extend(tmp)
        return blocks

    def _read_inode_data(self, inode, max_bytes: int | None = None) -> bytes:
        size = inode["size"]
        mode = inode["mode"] & S_IFMT
        flags = inode["flags"]
        bs = self.block_size
        want = size if max_bytes is None else min(size, max_bytes)
        if want <= 0:
            return b""

        # Fast symlink / inline data: payload sits in i_block (and xattr area for
        # inline_data, which we do not handle beyond i_block).
        if (mode == S_IFLNK and size <= 60 and not (flags & EXTENTS_FL)) or (
            flags & INLINE_DATA_FL and not (flags & EXTENTS_FL)
        ):
            if mode == S_IFLNK and size <= 60 and not (flags & INLINE_DATA_FL):
                return inode["i_block"][:want]
            if flags & INLINE_DATA_FL:
                return inode["i_block"][:want]

        out = bytearray(want)
        if flags & EXTENTS_FL:
            runs: list = []
            self._extent_runs(inode["i_block"], runs)
            for logical, length, phys, unwritten in runs:
                if unwritten or phys == 0:
                    continue
                start = logical * bs
                if start >= want:
                    continue
                n = min(length * bs, want - start)
                data = self._read_at(phys * bs, n)
                out[start:start + len(data)] = data
            return bytes(out)

        blocks = self._file_blocks(inode)
        nblocks = (want + bs - 1) // bs
        for lb in range(min(nblocks, len(blocks))):
            p = blocks[lb]
            if p == 0:
                continue
            start = lb * bs
            n = min(bs, want - start)
            out[start:start + n] = self._read_at(p * bs, n)
        return bytes(out)

    # --- path walking ------------------------------------------------------------
    def readdir(self, ino: int) -> list[tuple[str, int, int]]:
        if ino in self._dir_cache:
            return self._dir_cache[ino]
        inode = self._read_inode(ino)
        if (inode["mode"] & S_IFMT) != S_IFDIR:
            raise Ext4Error(f"inode {ino} is not a directory")
        data = self._read_inode_data(inode)
        entries: list[tuple[str, int, int]] = []
        pos = 0
        n = len(data)
        while pos + 8 <= n:
            child_ino, rec_len, name_len, ftype = struct.unpack_from("<IHBB", data, pos)
            if rec_len < 8 or pos + rec_len > n + 0:
                # tolerate trailing garbage
                break
            if child_ino != 0 and name_len > 0 and pos + 8 + name_len <= n:
                name = data[pos + 8:pos + 8 + name_len].decode("utf-8", "replace")
                entries.append((name, child_ino, ftype))
            pos += rec_len
        self._dir_cache[ino] = entries
        return entries

    def _lookup_child(self, dir_ino: int, name: str) -> int | None:
        for n, ino, _ft in self.readdir(dir_ino):
            if n == name:
                return ino
        return None

    def resolve(self, path: str, follow_final: bool = True) -> int:
        """Resolve an absolute path (or relative to root) to an inode number."""
        if not path.startswith("/"):
            path = "/" + path
        parts = [p for p in path.split("/") if p not in ("", ".")]
        cur = 2
        parent = 2
        stack: list[int] = []  # ancestor dirs for '..'
        symlinks = 0
        i = 0
        while i < len(parts):
            comp = parts[i]
            inode = self._read_inode(cur)
            if (inode["mode"] & S_IFMT) != S_IFDIR:
                raise Ext4Error(f"/{comp}: parent is not a directory")
            if comp == "..":
                cur = stack.pop() if stack else 2
                i += 1
                continue
            child = self._lookup_child(cur, comp)
            if child is None:
                raise FileNotFoundError(path)
            cinode = self._read_inode(child)
            is_last = i == len(parts) - 1
            if (cinode["mode"] & S_IFMT) == S_IFLNK and (follow_final or not is_last):
                symlinks += 1
                if symlinks > 40:
                    raise Ext4Error("too many symlinks")
                target = self._read_inode_data(cinode).decode("utf-8", "replace")
                if target.startswith("/"):
                    new_parts = [p for p in target.split("/") if p not in ("", ".")]
                    base_dir = 2
                    new_stack: list[int] = []
                else:
                    new_parts = [p for p in target.split("/") if p not in ("", ".")]
                    base_dir = cur
                    new_stack = list(stack)
                parts = new_parts + parts[i + 1:]
                cur = base_dir
                stack = new_stack
                i = 0
                continue
            parent = cur
            if not is_last:
                stack.append(cur)
            cur = child
            i += 1
        return cur

    def exists(self, path: str) -> bool:
        try:
            self.resolve(path)
            return True
        except (FileNotFoundError, Ext4Error):
            return False

    def readlink(self, path: str) -> str:
        ino = self.resolve(path, follow_final=False)
        inode = self._read_inode(ino)
        if (inode["mode"] & S_IFMT) != S_IFLNK:
            raise Ext4Error(f"{path} is not a symlink")
        return self._read_inode_data(inode).decode("utf-8", "replace")

    def stat(self, path: str, follow: bool = True) -> dict:
        ino = self.resolve(path, follow_final=follow)
        inode = self._read_inode(ino)
        return {"ino": ino, "size": inode["size"], "mode": inode["mode"],
                "type": "dir" if (inode["mode"] & S_IFMT) == S_IFDIR else
                        "file" if (inode["mode"] & S_IFMT) == S_IFREG else
                        "symlink" if (inode["mode"] & S_IFMT) == S_IFLNK else "other"}

    def read_file(self, path: str, max_bytes: int | None = None) -> bytes:
        ino = self.resolve(path)
        return self._read_inode_data(self._read_inode(ino), max_bytes=max_bytes)

    def listdir(self, path: str) -> list[tuple[str, int, int]]:
        ino = self.resolve(path)
        return self.readdir(ino)

    @property
    def label(self) -> str:
        # s_volume_name at offset 120 (16 bytes)
        return self._read_at(1024 + 120, 16).split(b"\0", 1)[0].decode("utf-8", "replace")

    @property
    def uuid(self) -> str:
        b = self._read_at(1024 + 104, 16)
        h = b.hex()
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
