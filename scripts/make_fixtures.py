#!/usr/bin/env python3
"""Generate the demo / test font fixtures.

Run from the repository root:

    python3 -m scripts.make_fixtures --out fixtures

Produces:
  sample-collection.ttc        three fonts sharing all standard tables
  revised-font.ttf             a standalone corrected TTF (different metrics)
  corrupted-bad-magic.ttc      TTC header magic overwritten
  corrupted-bad-offset.ttc     table directory points past end of file
  corrupted-bad-checksum.ttc   one table checksum deliberately wrong
  corrupted-ttf-checksum.ttf   TTF with broken head.checkSumAdjustment
  corrupted-truncated.ttc      file cut off in the middle of a table
  corrupted-otto.ttc           CFF-outline (OTTO) collection, must be rejected
  large-collection.ttc         128 MiB collection with one shared BLOB block
"""

from __future__ import annotations

import argparse
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import builder, fontfactory, sfnt  # noqa: E402

FAMILIES = ["制版宋体 Demo", "制版黑体 Demo", "制版楷体 Demo"]
REVISED_FAMILY = "制版宋体 修订版"


def make_base_collection(out_dir: str) -> str:
    path = os.path.join(out_dir, "sample-collection.ttc")
    fonts = [
        fontfactory.build_font_tables(family, advance=600 + i * 50)
        for i, family in enumerate(FAMILIES)
    ]
    # Force the non-name tables to be byte-identical so they are shared.
    common = fonts[0]
    for tables in fonts[1:]:
        for tag, data in common.items():
            if tag != "name":
                tables[tag] = data
    fontfactory.write_ttc(path, fonts)
    return path


def make_revised_ttf(out_dir: str) -> str:
    path = os.path.join(out_dir, "revised-font.ttf")
    tables = fontfactory.build_font_tables(REVISED_FAMILY, advance=720)
    fontfactory.write_ttf(path, tables)
    return path


def _corrupt_bad_magic(src: str, dst: str) -> None:
    with open(src, "rb") as f:
        data = f.read()
    data = b"XXXX" + data[4:]
    with open(dst, "wb") as f:
        f.write(data)


def _corrupt_bad_offset(src: str, dst: str) -> None:
    """Point the first font's first table offset past the end of the file."""
    with open(src, "rb") as f:
        data = bytearray(f.read())
    font_offset = struct.unpack_from(">I", data, 12)[0]
    dir_first_record = font_offset + 12
    # record layout: tag(4) checksum(4) offset(4) length(4)
    struct.pack_into(">I", data, dir_first_record + 8, len(data) + 4096)
    with open(dst, "wb") as f:
        f.write(data)


def _corrupt_bad_checksum(src: str, dst: str) -> None:
    with open(src, "rb") as f:
        data = bytearray(f.read())
    font_offset = struct.unpack_from(">I", data, 12)[0]
    dir_first_record = font_offset + 12
    checksum = struct.unpack_from(">I", data, dir_first_record + 4)[0]
    struct.pack_into(">I", data, dir_first_record + 4,
                     (checksum ^ 0xDEADBEEF) & 0xFFFFFFFF)
    with open(dst, "wb") as f:
        f.write(data)


def _corrupt_ttf_checksum(src: str, dst: str) -> None:
    """Break head.checkSumAdjustment while keeping head's own checksum valid.

    The adjustment is decremented and the head directory checksum is adjusted
    by the same delta, so every per-table checksum still verifies and only the
    whole-file checkSumAdjustment rule fails.
    """
    with open(src, "rb") as f:
        data = bytearray(f.read())
    num_tables = struct.unpack_from(">H", data, 4)[0]
    head_dir = head_offset = None
    for i in range(num_tables):
        rec = 12 + 16 * i
        if bytes(data[rec:rec + 4]) == b"head":
            head_dir = rec
            head_offset = struct.unpack_from(">I", data, rec + 8)[0]
            break
    assert head_dir is not None and head_offset is not None
    adj_pos = head_offset + 8
    adj = struct.unpack_from(">I", data, adj_pos)[0]
    delta = 0x00000001
    new_adj = (adj - delta) & 0xFFFFFFFF
    struct.pack_into(">I", data, adj_pos, new_adj)
    head_cs = struct.unpack_from(">I", data, head_dir + 4)[0]
    struct.pack_into(">I", data, head_dir + 4,
                     (head_cs - delta) & 0xFFFFFFFF)
    with open(dst, "wb") as f:
        f.write(data)


def _corrupt_truncated(src: str, dst: str) -> None:
    with open(src, "rb") as f:
        data = f.read()
    with open(dst, "wb") as f:
        f.write(data[:len(data) // 2])


def _corrupt_otto(src: str, dst: str) -> None:
    """Rewrite every font's sfnt version to OTTO (CFF outlines)."""
    with open(src, "rb") as f:
        data = bytearray(f.read())
    num_fonts = struct.unpack_from(">I", data, 8)[0]
    for i in range(num_fonts):
        font_offset = struct.unpack_from(">I", data, 12 + 4 * i)[0]
        data[font_offset:font_offset + 4] = b"OTTO"
    with open(dst, "wb") as f:
        f.write(data)


def make_corrupted(out_dir: str, ttc_path: str, ttf_path: str) -> None:
    _corrupt_bad_magic(ttc_path,
                       os.path.join(out_dir, "corrupted-bad-magic.ttc"))
    _corrupt_bad_offset(ttc_path,
                        os.path.join(out_dir, "corrupted-bad-offset.ttc"))
    _corrupt_bad_checksum(ttc_path,
                          os.path.join(out_dir, "corrupted-bad-checksum.ttc"))
    _corrupt_ttf_checksum(ttf_path,
                          os.path.join(out_dir, "corrupted-ttf-checksum.ttf"))
    _corrupt_truncated(ttc_path,
                       os.path.join(out_dir, "corrupted-truncated.ttc"))
    _corrupt_otto(ttc_path, os.path.join(out_dir, "corrupted-otto.ttc"))


def make_large(out_dir: str, size_mib: int) -> str:
    path = os.path.join(out_dir, "large-collection.ttc")
    fontfactory.make_large_shared_ttc(
        path, FAMILIES, blob_size=size_mib * 1024 * 1024)
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description="生成字体测试样例")
    ap.add_argument("--out", default="fixtures", help="输出目录")
    ap.add_argument("--large-mib", type=int, default=128,
                    help="大合集目标体积（MiB），0 表示不生成")
    args = ap.parse_args()
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)

    ttc = make_base_collection(out_dir)
    ttf = make_revised_ttf(out_dir)
    make_corrupted(out_dir, ttc, ttf)
    # Self-check: the two good fixtures must parse cleanly.
    sfnt.parse_ttc(ttc)
    sfnt.parse_ttf(ttf)
    if args.large_mib:
        large = make_large(out_dir, args.large_mib)
        sfnt.parse_ttc(large)
    for name in sorted(os.listdir(out_dir)):
        size = os.path.getsize(os.path.join(out_dir, name))
        print(f"{name:32s} {size:12,d} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
