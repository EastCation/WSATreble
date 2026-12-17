"""Android sparse image support (magic 0xED26FF3A).

Converts one or more sparse files (e.g. system.img_sparsechunk.0..N) into a raw
image. Handles RAW, FILL, DONT_CARE and CRC chunks.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

SPARSE_MAGIC = 0xED26FF3A
CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_CRC32 = 0xCAC4

HEADER = struct.Struct("<IHHHHIIII")
CHUNK_HDR = struct.Struct("<HHII")


def is_sparse(path: str | os.PathLike) -> bool:
    try:
        with open(path, "rb") as f:
            b = f.read(4)
        return len(b) == 4 and struct.unpack("<I", b)[0] == SPARSE_MAGIC
    except Exception:
        return False


def read_header(f):
    raw = f.read(HEADER.size)
    if len(raw) < HEADER.size:
        raise ValueError("truncated sparse header")
    (magic, major, minor, file_hdr_sz, chunk_hdr_sz, blk_sz, total_blks,
     total_chunks, checksum) = HEADER.unpack(raw)
    if magic != SPARSE_MAGIC:
        raise ValueError("not a sparse image")
    return {
        "major": major, "minor": minor, "file_hdr_sz": file_hdr_sz,
        "chunk_hdr_sz": chunk_hdr_sz, "blk_sz": blk_sz, "total_blks": total_blks,
        "total_chunks": total_chunks, "checksum": checksum,
    }


def unsparse(paths, out_path, progress=None) -> int:
    """Convert sparse file(s) to a raw image at out_path. Returns bytes written."""
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    paths = [Path(p) for p in paths]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    total_out = 0
    buf_size = 1 << 20
    with open(out_path, "wb") as out:
        done_chunks = 0
        total_chunks_all = 0
        headers = []
        for p in paths:
            with open(p, "rb") as f:
                headers.append(read_header(f))
        total_chunks_all = sum(h["total_chunks"] for h in headers)
        for p, hdr in zip(paths, headers):
            blk = hdr["blk_sz"]
            with open(p, "rb") as f:
                f.seek(hdr["file_hdr_sz"])
                for _ in range(hdr["total_chunks"]):
                    ch = f.read(CHUNK_HDR.size)
                    if len(ch) < CHUNK_HDR.size:
                        raise ValueError(f"{p.name}: truncated sparse chunk header")
                    ctype, _res, chunk_blocks, total_sz = CHUNK_HDR.unpack(ch)
                    if hdr["chunk_hdr_sz"] > CHUNK_HDR.size:
                        f.seek(hdr["chunk_hdr_sz"] - CHUNK_HDR.size, 1)
                    out_bytes = chunk_blocks * blk
                    data_bytes = total_sz - hdr["chunk_hdr_sz"]
                    if ctype == CHUNK_RAW:
                        remaining = data_bytes
                        while remaining > 0:
                            d = f.read(min(buf_size, remaining))
                            if not d:
                                break
                            out.write(d)
                            remaining -= len(d)
                        if remaining > 0:
                            out.write(b"\0" * remaining)
                    elif ctype == CHUNK_FILL:
                        pattern = f.read(4)
                        if len(pattern) < 4:
                            raise ValueError("truncated FILL chunk")
                        skip = data_bytes - 4
                        if skip > 0:
                            f.seek(skip, 1)
                        # repeat the 4-byte pattern over the chunk
                        unit = pattern * (buf_size // 4)
                        remaining = out_bytes
                        while remaining > 0:
                            n = min(remaining, len(unit))
                            # keep 4-byte alignment of the pattern
                            out.write(unit[:n])
                            remaining -= n
                        total_out += out_bytes
                    elif ctype == CHUNK_DONT_CARE:
                        if data_bytes > 0:
                            f.seek(data_bytes, 1)
                        remaining = out_bytes
                        while remaining > 0:
                            n = min(remaining, buf_size)
                            out.write(b"\0" * n)
                            remaining -= n
                        total_out += out_bytes
                    elif ctype == CHUNK_CRC32:
                        if data_bytes > 0:
                            f.seek(data_bytes, 1)
                    else:
                        raise ValueError(f"unknown sparse chunk type 0x{ctype:x}")
                    done_chunks += 1
                    if progress and total_chunks_all:
                        progress(done_chunks / total_chunks_all * 0.9)
    return total_out
