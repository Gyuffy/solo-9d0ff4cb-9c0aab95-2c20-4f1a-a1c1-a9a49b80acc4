"""Minimal, dependency-free TrueType font factory for test fixtures.

The generated fonts contain two glyphs (.notdef and one mapped glyph) and all
tables required by the OpenType spec, so they are accepted by ``sfnt.parse_ttf``
and readable by system tools such as ``fc-scan`` / ``file``.
"""

from __future__ import annotations

import os
import struct

from . import builder, sfnt

# 16 bytes per glyph: bounding box (4 x int16) + endPtsOfContours (-1) header.
EMPTY_GLYPH = struct.pack(">hhhhh", 0, 0, 0, 0, -1) + b"\x00" * 6


def _u16(values) -> bytes:
    return struct.pack(">%dH" % len(values), *values)


def _i16(values) -> bytes:
    return struct.pack(">%dh" % len(values), *values)


def _head_table() -> bytes:
    # 54-byte 'head' table.  checkSumAdjustment starts at 0 and is fixed up
    # by builder.build_ttf; magicNumber must be 0x5F0F3CF5.
    return struct.pack(
        # version, fontRevision, checkSumAdjustment, magicNumber
        ">IIII", 0x00010000, 0x00005000, 0, 0x5F0F3CF5) + struct.pack(
        # flags, unitsPerEm
        ">HH", 0x000B, 1000) + struct.pack(
        # created (LONGDATETIME), modified (LONGDATETIME)
        ">QQ", 0, 0) + struct.pack(
        # xMin, yMin, xMax, yMax (FWORD x4)
        ">hhhh", 0, 0, 1000, 1000) + struct.pack(
        # macStyle, lowestRecPPEM, fontDirectionHint, indexToLocFormat,
        # glyphDataFormat
        ">HHhhh", 0, 8, 2, 0, 0)


def _hhea_table() -> bytes:
    return struct.pack(">I", 0x00010000) + _i16(
        [800, 200, 0, 1000, 0, 0, 0, 0, 100, 0]) + _i16(
        [0, 1, 0]) + struct.pack(">hH", 1, 2)


def _maxp_table() -> bytes:
    return struct.pack(">IH", 0x00010000, 2) + b"\x00" * 26


def _hmtx_table(advance: int) -> bytes:
    return struct.pack(">hh", advance, 0) + struct.pack(">hh", 500, 0)


def _loca_table() -> bytes:
    # short format (indexToLocFormat=0): glyph offsets / 2.
    return struct.pack(">HHH", 0, len(EMPTY_GLYPH) // 2,
                       2 * len(EMPTY_GLYPH) // 2)


def _glyf_table() -> bytes:
    return EMPTY_GLYPH + EMPTY_GLYPH


def _cmap_table() -> bytes:
    # One platform-3 / encoding-1 subtable, format 4 mapping U+0041 -> glyph 1.
    subtable = struct.pack(">HHH", 4, 32, 0)          # format, length, language
    subtable += _u16([2, 4, 2, 0, 1, 0])              # seg count etc.
    subtable += _u16([0x0041, 0xFFFF])                # endCode
    subtable += _u16([0])                             # reservedPad
    subtable += _u16([0x0041, 0xFFFF])                # startCode
    subtable += _u16([1, 1])                          # idDelta (0x41+1=0x42
    subtable += _u16([0, 0])                          # idRangeOffset
    header = struct.pack(">HH", 0, 1) + struct.pack(">HHI", 3, 1, 12)
    return header + subtable


def _name_record(name_id: int, value: str) -> tuple:
    raw = value.encode("utf-16-be")
    return (3, 1, 0x0409, name_id, len(raw)), raw


def _name_table(family: str) -> bytes:
    strings = {
        0: "Public Domain",
        1: family,
        2: "Regular",
        4: family + " Regular",
        6: family.replace(" ", "").replace("-", ""),
    }
    records = []
    blob = bytearray()
    storage: list[tuple[int, bytes]] = []
    for name_id, value in strings.items():
        rec, raw = _name_record(name_id, value)
        storage.append((rec[3], raw))
    count = len(storage)
    string_offset = 6 + 12 * count
    table = bytearray()
    table += _u16([0, count, string_offset])
    for name_id, raw in storage:
        offset = len(blob)
        table += struct.pack(">HHHHHH", 3, 1, 0x0409, name_id, len(raw),
                             offset)
        blob += raw
    return bytes(table) + bytes(blob)


def _post_table() -> bytes:
    # Format 3: no glyph names.
    return struct.pack(">IhhIIIII", 0x00030000, 0, 0, 0, 0, 0, 0, 0)


def _os2_table() -> bytes:
    # Version 4 table, 96 bytes (Windows requires OS/2 for installable fonts).
    head = struct.pack(">Hh", 4, 500)
    head += struct.pack(">HHHH", 500, 1000, 0, 8)       # widths/classes
    head += struct.pack(">hhhhhhhhhh", *([0] * 10))     # panose-like fields
    head += struct.pack(">IIII", 0, 0, 0, 0)            # unicode ranges
    head += b"    "                                     # achVendID
    head += struct.pack(">HHH", 0x0040, 2, 0)           # fsSelection...
    head += struct.pack(">HHH", 0x0020, 0x0041, 0xFFFF) # usFirst/LastChar
    head += struct.pack(">hhh", 800, 200, 0)            # typo metrics
    head += struct.pack(">HH", 1000, 0)                 # win metrics
    head += struct.pack(">hhI", 0, 0, 0)                # code page ranges
    head += struct.pack(">hHh", 900, 100, 0)            # sTypo* / usBreak
    head += struct.pack(">HH", 1, 0)                    # usDefault/break char
    return head


def build_font_tables(family: str, advance: int = 600,
                      extra: dict[str, bytes] | None = None
                      ) -> dict[str, bytes]:
    tables = {
        "cmap": _cmap_table(),
        "glyf": _glyf_table(),
        "head": _head_table(),
        "hhea": _hhea_table(),
        "hmtx": _hmtx_table(advance),
        "loca": _loca_table(),
        "maxp": _maxp_table(),
        "name": _name_table(family),
        "OS/2": _os2_table(),
        "post": _post_table(),
    }
    if extra:
        tables.update(extra)
    return tables


def _checksum(data: bytes) -> int:
    padded = data + b"\x00" * ((-len(data)) % 4)
    total = 0
    for off in range(0, len(padded), 4):
        total = (total + struct.unpack_from(">I", padded, off)[0]) \
            & 0xFFFFFFFF
    return total


def write_ttf(out_path: str, tables: dict[str, bytes]) -> None:
    """Write a standalone, checksum-correct TTF using the streaming builder."""
    tmp_blob = out_path + ".blob"
    sources = []
    with open(tmp_blob, "wb") as blob:
        for tag in sorted(tables):
            data = tables[tag]
            offset = blob.tell()
            blob.write(data)
            blob.write(b"\x00" * ((-len(data)) % 4))
            sources.append(builder.TableSource(
                tag=tag, path=tmp_blob, offset=offset, length=len(data),
                checksum=_checksum(data)))
    builder.build_ttf(out_path, sources)
    os.unlink(tmp_blob)


def write_ttc(out_path: str, fonts: list[dict[str, bytes]]) -> None:
    """Write a TTC; fonts yielding identical table bytes share one block."""
    tmp_blob = out_path + ".blob"
    specs = []
    with open(tmp_blob, "wb") as blob:
        for tables in fonts:
            sources = []
            for tag in sorted(tables):
                data = tables[tag]
                offset = blob.tell()
                blob.write(data)
                blob.write(b"\x00" * ((-len(data)) % 4))
                sources.append(builder.TableSource(
                    tag=tag, path=tmp_blob, offset=offset,
                    length=len(data), checksum=_checksum(data)))
            specs.append(builder.FontSpec(sources))
    builder.build_ttc(out_path, specs)
    os.unlink(tmp_blob)


def make_shared_fixture(families: list[str], out_ttc: str,
                        shared_payload: bytes | None = None) -> None:
    """Create a TTC whose fonts share every standard table.

    A custom payload table (``'BLOB'``) may be appended to every font; because
    its bytes are identical, the builder stores that block only once even when
    it is hundreds of MiB long.
    """
    shared_tables = build_font_tables(families[0])
    fonts = []
    per_font_tables = []
    for family in families:
        tables = dict(shared_tables)
        tables["name"] = _name_table(family)   # names differ per font
        if shared_payload is not None:
            tables["BLOB"] = shared_payload
        per_font_tables.append(tables)
    # Re-bind non-name tables so the same object/bytes are reused everywhere.
    base = per_font_tables[0]
    for tables in per_font_tables[1:]:
        for tag in shared_tables:
            if tag != "name":
                tables[tag] = base[tag]
        if shared_payload is not None:
            tables["BLOB"] = base["BLOB"]
    write_ttc(out_ttc, per_font_tables)


def write_sparse_blob(path: str, size: int, fill: bytes = b"ZT") -> None:
    """Create a large file without materialising it in memory."""
    with open(path, "wb") as f:
        chunk = (fill * (1 << 19))[: 1 << 20]  # 1 MiB repeating pattern
        full, tail = divmod(size, 1 << 20)
        for _ in range(full):
            f.write(chunk)
        if tail:
            f.write(chunk[:tail])
        f.flush()
        os.fsync(f.fileno())


def make_large_shared_ttc(out_path: str, families: list[str],
                          blob_size: int) -> None:
    """A TTC with one huge BLOB block shared by every font (streamed on disk)."""
    blob_path = out_path + ".bigblob"
    write_sparse_blob(blob_path, blob_size)
    small_blobs: list[str] = []
    try:
        shared_tables = build_font_tables(families[0])
        specs = []
        for family in families:
            tables = dict(shared_tables)
            tables["name"] = _name_table(family)
            sources = []
            # Small standard tables go into a normal temp blob; BLOB is mapped
            # directly onto the large on-disk file.
            small_blob = out_path + f".small.{len(small_blobs)}"
            small_blobs.append(small_blob)
            with open(small_blob, "wb") as sb:
                for tag in sorted(tables):
                    data = tables[tag]
                    offset = sb.tell()
                    sb.write(data)
                    sb.write(b"\x00" * ((-len(data)) % 4))
                    sources.append(builder.TableSource(
                        tag=tag, path=small_blob, offset=offset,
                        length=len(data), checksum=_checksum(data)))
            sources.append(builder.TableSource(
                tag="BLOB", path=blob_path, offset=0, length=blob_size,
                checksum=_checksum_large(blob_path, blob_size)))
            specs.append(builder.FontSpec(sources))
        builder.build_ttc(out_path, specs)
    finally:
        for path in [blob_path] + small_blobs:
            try:
                os.unlink(path)
            except OSError:
                pass


def _checksum_large(path: str, length: int) -> int:
    total = 0
    with open(path, "rb") as f:
        left = length
        while left:
            chunk = f.read(min(1 << 20, left))
            if not chunk:
                break
            left -= len(chunk)
            if len(chunk) % 4:
                chunk += b"\x00" * (4 - len(chunk) % 4)
            for off in range(0, len(chunk), 4):
                total = (total + struct.unpack_from(">I", chunk, off)[0]) \
                    & 0xFFFFFFFF
    return total
