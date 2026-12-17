"""Build a raw partition image from an OTA system.new.dat(.br) + system.transfer.list.

This is the block-based full OTA format used by Android 5-9 recovery/OTA zips.
Only full ("new") payloads are supported; incremental commands (move, bsdiff,
imgdiff, stash) raise an error with a clear message.
"""
from __future__ import annotations

import io
import os
import struct
from pathlib import Path

try:
    import brotli  # type: ignore
except Exception:  # pragma: no cover
    brotli = None

BLOCK = 4096


class _BrotliReader(io.RawIOBase):
    def __init__(self, f):
        self.f = f
        self.dec = brotli.Decompressor()
        self.buf = bytearray()
        self.eof = False

    def readable(self):
        return True

    def read(self, n=-1):
        if n is None or n < 0:
            out = bytearray(self.buf)
            self.buf.clear()
            while not self.eof:
                chunk = self.f.read(1 << 20)
                if not chunk:
                    self.eof = True
                    break
                out += self.dec.process(chunk)
            return bytes(out)
        while len(self.buf) < n and not self.eof:
            chunk = self.f.read(1 << 20)
            if not chunk:
                try:
                    tail = self.dec.process(b"")
                    if tail:
                        self.buf += tail
                except Exception:
                    pass
                self.eof = True
                break
            self.buf += self.dec.process(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


class _PlainReader:
    def __init__(self, f):
        self.f = f

    def read(self, n):
        return self.f.read(n)


def open_new_dat(stream, compressed: bool):
    """stream: binary file object; compressed: True for .br (brotli)."""
    if not compressed:
        return _PlainReader(stream)
    if brotli is None:
        raise RuntimeError("brotli module is required for .new.dat.br files")
    return _BrotliReader(stream)


def _read_exact(reader, n: int) -> bytes:
    parts = []
    got = 0
    while got < n:
        d = reader.read(n - got)
        if not d:
            break
        parts.append(d)
        got += len(d)
    return b"".join(parts)


def build_image(transfer_list: str, data_reader, out_path: str | os.PathLike, progress=None) -> int:
    lines = [ln.strip() for ln in transfer_list.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError("transfer.list too short")
    version = int(lines[0])
    total_blocks = int(lines[1])
    cmd_start = 4 if version >= 2 else 2
    size = total_blocks * BLOCK
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as out:
        out.truncate(size)
        buf_size = BLOCK * 256
        cmds = lines[cmd_start:]
        total_new_blocks = 0
        for ln in cmds:
            parts = ln.split()
            if not parts:
                continue
            op = parts[0]
            if op == "new":
                vals = [int(x) for x in parts[1].split(",")]
                for i in range(1, len(vals) - 1, 2):
                    a, b = vals[i], vals[i + 1]
                    blk = a
                    while blk < b:
                        n = min(256, b - blk)
                        chunk = _read_exact(data_reader, n * BLOCK)
                        if len(chunk) < n * BLOCK:
                            chunk += b"\0" * (n * BLOCK - len(chunk))
                        out.seek(blk * BLOCK)
                        out.write(chunk)
                        blk += n
                        total_new_blocks += n
            elif op in ("zero", "erase"):
                vals = [int(x) for x in parts[1].split(",")] if len(parts) > 1 else []
                for i in range(1, len(vals) - 1, 2):
                    a, b = vals[i], vals[i + 1]
                    remaining = (b - a) * BLOCK
                    out.seek(a * BLOCK)
                    while remaining > 0:
                        n = min(remaining, buf_size)
                        out.write(b"\0" * n)
                        remaining -= n
            elif op in ("move", "bsdiff", "imgdiff", "stash", "free"):
                raise ValueError(
                    "this is an incremental OTA (transfer.list contains %r); a full firmware package is required" % op
                )
            else:
                # unknown commands are ignored, like AOSP's updater does for forward-compat
                continue
    return size


def build_from_files(list_path: str | os.PathLike, dat_path: str | os.PathLike, out_path, progress=None) -> int:
    list_path = Path(list_path)
    dat_path = Path(dat_path)
    compressed = dat_path.name.endswith(".br")
    text = list_path.read_text(encoding="utf-8", errors="replace")
    with open(dat_path, "rb") as f:
        reader = open_new_dat(f, compressed)
        return build_image(text, reader, out_path, progress=progress)
