"""Streaming builders for standalone TTF files and TTC 1.0 collections.

Design notes
------------
* Every table block references bytes on disk (``(path, offset, length)``);
  blocks with the same identity are emitted exactly once and referenced by
  every font that used them in the source collection.
* File data is copied with ``os.sendfile`` in bounded chunks, so building a
  128 MiB collection needs only a few MiB of resident memory.
* Table bytes are never modified: copied checksums stay valid.  For standalone
  TTFs the ``head.checkSumAdjustment`` is computed afterwards and both the
  head table checksum and its directory record are updated consistently.
"""

from __future__ import annotations

import math
import os
import struct
from dataclasses import dataclass

from . import sfnt

CHUNK = 1 << 20  # 1 MiB


@dataclass(frozen=True)
class TableSource:
    """One table's bytes, located inside a file on disk."""
    tag: str
    path: str
    offset: int
    length: int
    checksum: int

    @property
    def key(self) -> tuple:
        """Content identity: tables with equal tag/length/checksum are
        byte-identical (checksum collision across the same length is
        cryptographically negligible and already validated on input)."""
        return (self.tag, self.length, self.checksum)


@dataclass
class FontSpec:
    sources: list[TableSource]

    def __post_init__(self) -> None:
        # OpenType requires directory records sorted ascending by tag.
        self.sources = sorted(self.sources, key=lambda s: s.tag)


def _dir_params(num_tables: int) -> tuple[int, int, int]:
    entry_selector = int(math.log2(num_tables)) if num_tables else 0
    search_range = (2 ** entry_selector) * 16
    range_shift = num_tables * 16 - search_range
    return search_range, entry_selector, range_shift


def _stream_copy(src_path: str, src_offset: int, length: int,
                 out_f, out_offset: int) -> None:
    """Copy ``length`` bytes from a source file into ``out_f`` at an offset."""
    out_f.flush()
    out_fd = out_f.fileno()
    with open(src_path, "rb") as src_f:
        src_fd = src_f.fileno()
        moved = 0
        while moved < length:
            # sendfile returns 0 at EOF; cap each call so buffers stay small.
            n = os.sendfile(out_fd, src_fd, src_offset + moved,
                            min(CHUNK, length - moved))
            if n == 0:
                raise sfnt.FontError(
                    "构建输出",
                    f"源文件 {src_path} 在偏移 0x{src_offset:x} 处数据不足")
            moved += n
    if length % 4:
        out_f.seek(out_offset + length)
        out_f.write(b"\x00" * (4 - length % 4))


def _read_table_bytes(source: TableSource) -> bytes:
    with open(source.path, "rb") as f:
        f.seek(source.offset)
        data = f.read(source.length)
    if len(data) != source.length:
        raise sfnt.FontError("构建输出", f"读取表 '{source.tag}' 数据时被截断")
    return data


def build_ttc(out_path: str, fonts: list[FontSpec]) -> None:
    """Assemble a TTC 1.0 collection, preserving table sharing."""
    num_fonts = len(fonts)
    if num_fonts == 0:
        raise sfnt.FontError("构建输出", "合集至少要包含一个字体")

    header_size = 12 + 4 * num_fonts
    cursor = header_size
    for spec in fonts:
        cursor += 12 + 16 * len(spec.sources)

    # Lay out unique data blocks; remember each font's resolved table offsets.
    block_offsets: dict[tuple, int] = {}
    block_order: list[tuple] = []
    block_source: dict[tuple, TableSource] = {}
    font_table_offsets: list[list[tuple[TableSource, int]]] = []
    for spec in fonts:
        resolved: list[tuple[TableSource, int]] = []
        for source in spec.sources:
            if source.key not in block_offsets:
                block_offsets[source.key] = cursor
                block_order.append(source.key)
                block_source[source.key] = source
                cursor += (source.length + 3) & ~3
            resolved.append((source, block_offsets[source.key]))
        font_table_offsets.append(resolved)

    font_header_positions = []
    pos = header_size
    for resolved in font_table_offsets:
        font_header_positions.append(pos)
        pos += 12 + 16 * len(resolved)

    tmp_path = out_path + ".part"
    with open(tmp_path, "wb") as out_f:
        # --- collection header (font offsets patched in below) ---
        out_f.write(b"ttcf")
        out_f.write(struct.pack(">II", 0x00010000, num_fonts))
        out_f.write(b"\x00" * (4 * num_fonts))
        # --- per-font table directories ---
        for spec, resolved in zip(fonts, font_table_offsets):
            num_tables = len(resolved)
            search_range, entry_selector, range_shift = _dir_params(num_tables)
            out_f.write(struct.pack(">IHHHH", 0x00010000, num_tables,
                                    search_range, entry_selector, range_shift))
            for source, table_offset in resolved:
                out_f.write(struct.pack(">4sIII",
                                        source.tag.encode("latin-1"),
                                        source.checksum, table_offset,
                                        source.length))
        # --- unique data blocks, streamed from their source files ---
        for key in block_order:
            table_offset = block_offsets[key]
            source = block_source[key]
            out_f.seek(table_offset)
            _stream_copy(source.path, source.offset, source.length,
                         out_f, table_offset)
        # --- patch font header offsets ---
        out_f.seek(12)
        out_f.write(b"".join(struct.pack(">I", p)
                             for p in font_header_positions))
        out_f.flush()
        os.fsync(out_f.fileno())
    os.replace(tmp_path, out_path)

    # The freshly written collection must pass exactly the same validation as
    # an uploaded one.
    sfnt.parse_ttc(out_path, verify_checksums=True)


def _file_checksum_zeros(out_f, file_size: int,
                         zero_offsets: tuple[int, ...]) -> int:
    """Whole-file checksum with the given absolute byte offsets treated as 0.

    Uses ``os.pread`` on the supplied read/write descriptor so its file
    position is never disturbed.  Offsets must be 32-bit aligned.
    """
    total = 0
    pos = 0
    out_f.flush()
    fd = out_f.fileno()
    zero_set = set(zero_offsets)
    left = file_size
    while left > 0:
        want = min(CHUNK, left)
        chunk = os.pread(fd, want, pos)
        if not chunk:
            break
        left -= len(chunk)
        view = bytearray(chunk)
        for zero in zero_set:
            lo = zero - pos
            if 0 <= lo + 4 <= len(view):
                view[lo:lo + 4] = b"\x00\x00\x00\x00"
        if len(view) % 4:
            view.extend(b"\x00" * (4 - len(view) % 4))
        for off in range(0, len(view), 4):
            total = (total + struct.unpack_from(">I", view, off)[0]) \
                & 0xFFFFFFFF
        pos += len(chunk)
    return total


def _write_u32(f, offset: int, value: int) -> None:
    f.seek(offset)
    f.write(struct.pack(">I", value & 0xFFFFFFFF))


def build_ttf(out_path: str, sources: list[TableSource]) -> None:
    """Assemble a standalone TTF and fix its head checkSumAdjustment."""
    spec = FontSpec(list(sources))
    cursor = 12 + 16 * len(spec.sources)
    offsets: list[tuple[TableSource, int]] = []
    for source in spec.sources:
        offsets.append((source, cursor))
        cursor += (source.length + 3) & ~3

    tmp_path = out_path + ".part"
    with open(tmp_path, "wb") as out_f:
        num_tables = len(spec.sources)
        search_range, entry_selector, range_shift = _dir_params(num_tables)
        out_f.write(struct.pack(">IHHHH", 0x00010000, num_tables,
                                search_range, entry_selector, range_shift))
        head_source = head_offset = None
        head_dir_index = None
        for i, (source, table_offset) in enumerate(offsets):
            out_f.write(struct.pack(">4sIII", source.tag.encode("latin-1"),
                                    source.checksum, table_offset,
                                    source.length))
            if source.tag == "head":
                head_source = source
                head_offset = table_offset
                head_dir_index = i
        for source, table_offset in offsets:
            out_f.seek(table_offset)
            _stream_copy(source.path, source.offset, source.length,
                         out_f, table_offset)
        out_f.flush()
        os.fsync(out_f.fileno())
        size = out_f.tell()

    if head_source is None:
        raise sfnt.FontError("构建输出", "缺少 head 表，无法计算校验调整值")
    # Reopen read/write so the whole-file checksum can be computed with pread
    # without disturbing any writer state.
    with open(tmp_path, "r+b") as rw_f:
        head_adj_offset = head_offset + sfnt.HEAD_CHECK_ADJUSTMENT_OFFSET
        dir_checksum_offset = 12 + head_dir_index * 16 + 4

        def whole_sum() -> int:
            rw_f.flush()
            return _file_checksum_zeros(rw_f, size, zero_offsets=())

        # First pass: pretend only head.checkSumAdjustment changes.
        raw_sum = _file_checksum_zeros(
            rw_f, size, zero_offsets=(head_adj_offset,))
        adjustment = (sfnt.FILE_CHECK_SUM - raw_sum) & 0xFFFFFFFF
        head_checksum = (head_source.checksum + adjustment) & 0xFFFFFFFF
        _write_u32(rw_f, head_adj_offset, adjustment)
        _write_u32(rw_f, dir_checksum_offset, head_checksum)

        # The head *directory* checksum also changed, moving the whole-file
        # sum off target.  Correct by feeding the residual back into both
        # words; each keeps the same additive delta so head bytes and its
        # directory record stay consistent.  This converges in one step.
        residual = (sfnt.FILE_CHECK_SUM - whole_sum()) & 0xFFFFFFFF
        if residual:
            adjustment = (adjustment + residual) & 0xFFFFFFFF
            head_checksum = (head_checksum + residual) & 0xFFFFFFFF
            _write_u32(rw_f, head_adj_offset, adjustment)
            _write_u32(rw_f, dir_checksum_offset, head_checksum)
        rw_f.flush()
        os.fsync(rw_f.fileno())
    os.replace(tmp_path, out_path)
    sfnt.parse_ttf(out_path, verify_checksums=True)


def replace_font(ttc_path: str, parsed: sfnt.ParsedTTC, font_index: int,
                 replacement_path: str, replacement: sfnt.FontInfo,
                 out_path: str) -> None:
    """Build a new collection with ``font_index`` swapped for a TTF.

    Other fonts keep their exact table bytes; blocks shared between
    non-replaced fonts remain physically shared.  The replacement TTF's
    tables are inserted as new blocks even if bytes happen to match, keeping
    the operation simple and auditable.
    """
    if not 0 <= font_index < parsed.num_fonts:
        raise sfnt.FontError("替换请求",
                             f"字体位置 {font_index} 超出范围 "
                             f"[0, {parsed.num_fonts - 1}]")
    specs: list[FontSpec] = []
    for font in parsed.fonts:
        if font.index == font_index:
            sources = [
                TableSource(tag=t.tag, path=replacement_path,
                            offset=t.offset, length=t.length,
                            checksum=t.checksum)
                for t in replacement.tables
            ]
        else:
            sources = [
                TableSource(tag=t.tag, path=ttc_path, offset=t.offset,
                            length=t.length, checksum=t.checksum)
                for t in font.tables
            ]
        specs.append(FontSpec(sources))
    build_ttc(out_path, specs)
