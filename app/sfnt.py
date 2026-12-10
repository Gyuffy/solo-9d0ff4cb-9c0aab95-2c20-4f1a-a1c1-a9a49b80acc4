"""Streaming sfnt / TTC parser and validator.

Only TrueType-outline collections (``ttcf`` version 1.0, sfnt version
``0x00010000`` / ``true``) are accepted.  Everything is read from file
objects with bounded buffers so multi-hundred-MiB collections never have to
be resident in memory.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

# sfnt / collection magic numbers
TTAG_TTCF = 0x74746366          # b"ttcf"
SFNT_VERSIONS = (0x00010000, 0x74727565)  # 0x00010000, b"true"
# CFF-based outlines must be rejected: their sfnt version is b"OTTO"
SFNT_OTTO = 0x4F54544F

# Arbitrary sanity caps so a corrupt count field cannot trigger huge allocations.
MAX_FONTS = 4096
MAX_TABLES = 1024
CHUNK_SIZE = 1 << 20           # 1 MiB streaming buffer
# Checksums read in smaller units so a vectorised struct.unpack never holds a
# huge tuple of integers at once (keeps peak RSS flat on multi-hundred-MiB
# tables) while staying far faster than a per-word Python loop.
CHECK_CHUNK = 1 << 16         # 64 KiB

# Whole-file checksum target for a standalone sfnt with a correct
# ``head.checkSumAdjustment`` (OpenType spec, "Calculating checksums").
FILE_CHECK_SUM = 0xB1B0AFBA
HEAD_CHECK_ADJUSTMENT_OFFSET = 8


class FontError(ValueError):
    """A validation failure carrying a precise, user-facing location."""

    def __init__(self, location: str, message: str):
        super().__init__(f"{location}: {message}")
        self.location = location
        self.message = message


@dataclass
class TableEntry:
    tag: str
    checksum: int
    offset: int
    length: int

    @property
    def end(self) -> int:
        return self.offset + self.length

    @property
    def source_key(self) -> tuple:
        """Identity of the underlying bytes; equal keys share one copy."""
        return (self.offset, self.length)


@dataclass
class FontInfo:
    index: int
    header_offset: int
    sfnt_version: int
    tables: list[TableEntry] = field(default_factory=list)
    family: str = ""
    subfamily: str = ""
    full_name: str = ""
    postscript_name: str = ""

    def table(self, tag: str) -> TableEntry | None:
        for entry in self.tables:
            if entry.tag == tag:
                return entry
        return None


@dataclass
class ParsedTTC:
    path: str
    file_size: int
    num_fonts: int
    fonts: list[FontInfo]
    # (offset, length) -> list of (font_index, tag); shared tables appear once.
    table_groups: dict[tuple, list[tuple]] = field(default_factory=dict)

    def table_groups_summary(self) -> list[dict]:
        groups = []
        for key, users in sorted(self.table_groups.items(),
                                 key=lambda item: (-len(item[1]), item[0][0])):
            groups.append({
                "offset": key[0],
                "length": key[1],
                "shared_by": len(users),
                "users": [{"font_index": fi, "tag": tag} for fi, tag in users],
            })
        return groups


def _read_exact(f, size: int, location: str) -> bytes:
    data = f.read(size)
    if data is None or len(data) != size:
        raise FontError(location, f"文件被截断，需要 {size} 字节但只读到 "
                                  f"{0 if data is None else len(data)} 字节")
    return data


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def _tag(raw: bytes) -> str:
    return raw.decode("latin-1")


def _parse_table_directory(f, font: FontInfo, file_size: int) -> None:
    loc = f"字体 #{font.index} 表头目录(偏移 0x{font.header_offset:x})"
    header = _read_exact(f, 12, loc)
    (sfnt_version, num_tables, search_range,
     entry_selector, range_shift) = struct.unpack(">IHHHH", header)
    font.sfnt_version = sfnt_version
    if sfnt_version == SFNT_OTTO:
        raise FontError(loc, "该字体使用 CFF/PostScript 轮廓（OTTO），"
                             "本工具只接受 TrueType 轮廓字体")
    if sfnt_version not in SFNT_VERSIONS:
        raise FontError(
            loc, f"sfnt 版本号 0x{sfnt_version:08X} 无效，"
                 f"应为 0x00010000 或 'true'")
    if num_tables == 0:
        raise FontError(loc, "表数量为 0")
    if num_tables > MAX_TABLES:
        raise FontError(loc, f"表数量 {num_tables} 超出上限 {MAX_TABLES}")

    dir_loc = loc + " 表记录"
    raw = _read_exact(f, 16 * num_tables, dir_loc)
    seen_tags: set[str] = set()
    for i in range(num_tables):
        rec = raw[i * 16:(i + 1) * 16]
        tag_raw, checksum, offset, length = struct.unpack(">4sIII", rec)
        tag = _tag(tag_raw)
        rec_loc = f"{loc} 第 {i} 条记录(标签 '{tag}')"
        if tag in seen_tags:
            raise FontError(rec_loc, f"标签 '{tag}' 在目录中重复出现")
        seen_tags.add(tag)
        if length == 0:
            raise FontError(rec_loc, "表长度为 0")
        if offset < font.header_offset:
            raise FontError(rec_loc,
                            f"表偏移 0x{offset:x} 位于本字体表头 0x"
                            f"{font.header_offset:x} 之前，越界")
        if offset + length > file_size:
            raise FontError(
                rec_loc,
                f"表范围 [0x{offset:x}, 0x{offset + length:x}) 超出文件边界 "
                f"0x{file_size:x}（表越界）")
        font.tables.append(TableEntry(tag, checksum, offset, length))

    # Table ranges inside one font must not overlap one another.
    ordered = sorted(font.tables, key=lambda t: t.offset)
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.offset < prev.end:
            raise FontError(
                loc, f"表 '{cur.tag}' (0x{cur.offset:x}) 与表 '{prev.tag}' "
                     f"(结束于 0x{prev.end:x}) 的数据区间重叠")


def _decode_name(platform_id: int, raw: bytes) -> str:
    try:
        if platform_id == 3:          # Windows, UTF-16BE
            return raw.decode("utf-16-be").strip("\x00")
        if platform_id == 0:          # Unicode
            return raw.decode("utf-16-be").strip("\x00")
        if platform_id == 1:          # Macintosh, MacRoman
            return raw.decode("mac_roman").strip("\x00")
    except (UnicodeDecodeError, LookupError):
        return ""
    return ""


def parse_name_table(f, font: FontInfo) -> None:
    """Extract family / subfamily / full / PostScript names (best effort)."""
    name_entry = font.table("name")
    if name_entry is None:
        return
    loc = f"字体 #{font.index} 'name' 表(偏移 0x{name_entry.offset:x})"
    f.seek(name_entry.offset)
    data = f.read(min(name_entry.length, 64 * 1024))
    if len(data) < 6:
        raise FontError(loc, "表长度不足，无法容纳 name 表头")
    fmt, count, string_offset = struct.unpack_from(">HHH", data, 0)
    if fmt not in (0, 1):
        return  # unknown name format; names are non-essential
    if 6 + 12 * count > len(data):
        raise FontError(loc, f"name 记录数 {count} 超出表数据范围（表越界）")
    if string_offset > len(data):
        raise FontError(loc, "name 字符串存储区偏移超出表数据范围（表越界）")
    wanted = {1: "family", 2: "subfamily", 4: "full_name", 6: "postscript_name"}
    # Prefer Windows platform records, then platform 0, then Macintosh.
    priority = {3: 0, 0: 1, 1: 2}
    found: dict[int, tuple] = {}   # name_id -> (priority, value)
    for i in range(count):
        rec = data[6 + 12 * i: 6 + 12 * (i + 1)]
        platform, enc, lang, name_id, length, offset = struct.unpack(
            ">HHHHHH", rec)
        if name_id not in wanted:
            continue
        start = string_offset + offset
        end = start + length
        if end > len(data):
            raise FontError(loc, f"第 {i} 条 name 记录的字符串超出表数据范围"
                                 "（表越界）")
        value = _decode_name(platform, data[start:end])
        if not value:
            continue
        rank = priority.get(platform, 9)
        if name_id not in found or rank < found[name_id][0]:
            found[name_id] = (rank, value)
    for name_id, attr in wanted.items():
        if name_id in found:
            setattr(font, attr, found[name_id][1])


def table_checksum(f, entry: TableEntry, location: str) -> int:
    """Compute the OpenType 4-byte padded checksum of one table."""
    f.seek(entry.offset)
    total = 0
    remaining = entry.length
    while remaining > 0:
        chunk = f.read(min(CHECK_CHUNK, remaining))
        if not chunk:
            raise FontError(location, "读取表数据时到达文件结尾（文件被截断）")
        remaining -= len(chunk)
        if len(chunk) % 4:
            chunk = chunk + b"\x00" * (4 - len(chunk) % 4)
        # Vectorised 32-bit word sum; far faster than a per-word Python loop.
        words = struct.unpack(">%dI" % (len(chunk) // 4), chunk)
        total = (total + sum(words)) & 0xFFFFFFFF
    return total


def verify_table_checksums(f, font: FontInfo,
                           verified: dict | None = None) -> None:
    for entry in font.tables:
        loc = (f"字体 #{font.index} 表 '{entry.tag}'"
               f"(偏移 0x{entry.offset:x})")
        if verified is not None and entry.source_key in verified:
            actual = verified[entry.source_key]
        else:
            actual = table_checksum(f, entry, loc)
            if verified is not None:
                verified[entry.source_key] = actual
        if actual != entry.checksum:
            raise FontError(
                loc,
                f"校验和不匹配：目录登记 0x{entry.checksum:08X}，"
                f"按数据计算为 0x{actual:08X}（校验失败）")


def verify_head_checksum_adjustment(f, entry: TableEntry | None,
                                    location: str) -> None:
    """Whole-file checksum rule; only meaningful for standalone TTF."""
    if entry is None or entry.length < 12:
        return
    f.seek(entry.offset + HEAD_CHECK_ADJUSTMENT_OFFSET)
    raw = f.read(4)
    if len(raw) != 4:
        raise FontError(location, "head 表被截断")
    adjustment = struct.unpack(">I", raw)[0]
    if adjustment == 0:
        return  # 0 means "not computed", which is explicitly allowed
    # The whole-file checksum (with checkSumAdjustment present) must equal the
    # magic constant defined by the OpenType spec.
    f.seek(0, 2)
    file_size = f.tell()
    f.seek(0)
    total = 0
    left = file_size
    while left > 0:
        chunk = f.read(min(CHECK_CHUNK, left))
        if not chunk:
            break
        left -= len(chunk)
        if len(chunk) % 4:
            chunk = chunk + b"\x00" * (4 - len(chunk) % 4)
        total = (total + sum(
            struct.unpack(">%dI" % (len(chunk) // 4), chunk))) & 0xFFFFFFFF
    if total != FILE_CHECK_SUM:
        raise FontError(
            location,
            f"整文件校验和为 0x{total:08X}，不等于期望值 0x{FILE_CHECK_SUM:08X}，"
            "head.checkSumAdjustment 不正确（校验失败）")


def parse_ttc(path: str, verify_checksums: bool = True) -> ParsedTTC:
    """Parse and fully validate a TTC 1.0 collection."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        f.seek(0)
        loc = "TTC 文件头"
        if file_size < 12:
            raise FontError(loc, f"文件只有 {file_size} 字节，不是有效的 TTC 合集")
        tag = _read_exact(f, 4, loc)
        if tag != b"ttcf":
            raise FontError(
                loc, f"文件头标识为 {tag!r}，应为 b'ttcf'（TrueType Collection）")
        version = _u32(_read_exact(f, 4, loc), 0)
        if version != 0x00010000:
            raise FontError(
                loc, f"TTC 版本为 0x{version:08X}，本工具只接受 TTC 1.0"
                     " (0x00010000)")
        num_fonts = struct.unpack(
            ">I", _read_exact(f, 4, loc + " numFonts"))[0]
        if num_fonts == 0:
            raise FontError(loc, "numFonts 为 0")
        if num_fonts > MAX_FONTS:
            raise FontError(loc, f"numFonts={num_fonts} 超出上限 {MAX_FONTS}")
        offsets_loc = loc + " OffsetTable"
        raw = _read_exact(f, 4 * num_fonts, offsets_loc)
        header_offsets = [struct.unpack_from(">I", raw, 4 * i)[0]
                          for i in range(num_fonts)]

        fonts: list[FontInfo] = []
        groups: dict[tuple, list[tuple]] = {}
        # Cache computed checksums by physical block so a table shared by
        # several fonts is read and verified exactly once.
        verified_blocks: dict[tuple, int] = {}
        for index, header_offset in enumerate(header_offsets):
            floc = f"字体 #{index} 文件头(偏移 0x{header_offset:x})"
            if header_offset + 12 > file_size:
                raise FontError(floc, "字体表头偏移超出文件边界（表越界）")
            f.seek(header_offset)
            font = FontInfo(index=index, header_offset=header_offset,
                            sfnt_version=0)
            _parse_table_directory(f, font, file_size)
            parse_name_table(f, font)
            if verify_checksums:
                verify_table_checksums(f, font, verified_blocks)
            for entry in font.tables:
                groups.setdefault(entry.source_key, []).append(
                    (index, entry.tag))
            fonts.append(font)
    return ParsedTTC(path=path, file_size=file_size, num_fonts=num_fonts,
                     fonts=fonts, table_groups=groups)


def parse_ttf(path: str, verify_checksums: bool = True) -> FontInfo:
    """Parse and fully validate a standalone TrueType TTF."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        file_size = f.tell()
        f.seek(0)
        loc = "TTF 文件头"
        if file_size < 12 + 16:
            raise FontError(loc, f"文件只有 {file_size} 字节，不是有效的 TTF 字体")
        tag = _read_exact(f, 4, loc)
        if tag == b"ttcf":
            raise FontError(loc, "该文件是 TTC 合集，修订字体必须是单独的 TTF 文件")
        # The 4-byte peek consumed the start of the 12-byte sfnt header;
        # rewind so _parse_table_directory reads it from offset 0.
        f.seek(0)
        font = FontInfo(index=0, header_offset=0, sfnt_version=0)
        _parse_table_directory(f, font, file_size)
        parse_name_table(f, font)
        if verify_checksums:
            verify_table_checksums(f, font)
            verify_head_checksum_adjustment(f, font.table("head"),
                                            "TTF 'head' 表")
        required = ("cmap", "glyf", "head", "hhea", "hmtx", "loca",
                    "maxp", "name", "post")
        missing = [tag for tag in required if font.table(tag) is None]
        if missing:
            raise FontError(
                loc, "修订 TTF 缺少 TrueType 字体必需的表: "
                     + ", ".join(f"'{t}'" for t in missing))
    return font
