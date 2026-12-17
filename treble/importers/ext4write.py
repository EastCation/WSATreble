"""Small in-place ext4 regular-file editor for WSATreble overlays.

Used to apply tiny equal-length policy tweaks (for example disabling the
in-guest keystore2 service) to an ext4 image without re-packing the whole
partition.  Only regular, non-inline, non-sparse files are supported.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

from .ext4 import EXTENTS_FL, Ext4, Ext4Error


def _blocks_for_file(fs: Ext4, inode) -> list[int]:
    bs = fs.block_size
    nblocks = (inode["size"] + bs - 1) // bs
    phys: list[int] = [0] * nblocks
    if inode["flags"] & EXTENTS_FL:
        runs: list = []
        fs._extent_runs(inode["i_block"], runs)
        for logical, length, p, unwritten in runs:
            if unwritten or p == 0:
                continue
            for i in range(length):
                lb = logical + i
                if 0 <= lb < nblocks:
                    phys[lb] = p + i
    else:
        blocks = fs._file_blocks(inode)
        for lb in range(min(nblocks, len(blocks))):
            phys[lb] = blocks[lb]
    return phys


def replace_file_same_size(image_path: str | os.PathLike, file_path: str,
                           transform, base_offset: int = 0) -> bool:
    """Apply ``transform(old_bytes) -> new_bytes`` to a file in-place.

    The replacement must have exactly the same length; this avoids touching
    inode allocation/size metadata and is therefore safe for tiny rc edits.
    Returns True if the file was found and patched, False if it does not exist.
    """
    fs = Ext4(image_path, base_offset)
    try:
        try:
            ino = fs.resolve(file_path)
        except FileNotFoundError:
            return False
        inode = fs._read_inode(ino)
        if (inode["mode"] & 0xF000) != 0x8000:
            return False
        old = fs._read_inode_data(inode)
        new = transform(bytes(old))
        if len(new) != len(old):
            raise Ext4Error(
                f"in-place patch of {file_path} changed size: {len(old)} -> {len(new)}")
        if new == old:
            return True
        phys = _blocks_for_file(fs, inode)
        bs = fs.block_size
        with open(image_path, "r+b") as out:
            done = 0
            while done < len(new):
                lb, within = divmod(done, bs)
                if lb >= len(phys) or phys[lb] == 0:
                    raise Ext4Error(f"hole in file {file_path} at offset {done}")
                n = min(bs - within, len(new) - done)
                out.seek(base_offset + phys[lb] * bs + within)
                out.write(new[done:done + n])
                done += n
            out.flush()
        return True
    finally:
        fs.close()


def replace_bytes(old: bytes, needle: bytes, replacement: bytes, count: int = 1) -> bytes:
    """Replace *needle* with *replacement* (must be the same length)."""
    if len(needle) != len(replacement):
        raise ValueError("replacement must preserve byte length")
    if needle not in old:
        raise Ext4Error(f"patch pattern not found: {needle!r}")
    return old.replace(needle, replacement, count)
