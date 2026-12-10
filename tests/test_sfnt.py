"""Tests for sfnt parsing, validation, building and font replacement."""

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import builder, fontfactory, sfnt

FIX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "fixtures")


def _table_bytes(path: str, entry: sfnt.TableEntry) -> bytes:
    with open(path, "rb") as f:
        f.seek(entry.offset)
        return f.read(entry.length)


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.ttc = os.path.join(FIX, "sample-collection.ttc")
        self.ttf = os.path.join(FIX, "revised-font.ttf")

    def test_good_ttc_parses(self):
        parsed = sfnt.parse_ttc(self.ttc)
        self.assertEqual(parsed.num_fonts, 3)
        families = [f.family for f in parsed.fonts]
        self.assertEqual(families,
                         ["制版宋体 Demo", "制版黑体 Demo", "制版楷体 Demo"])
        for font in parsed.fonts:
            self.assertIn(font.sfnt_version, sfnt.SFNT_VERSIONS)
            self.assertGreater(len(font.tables), 0)

    def test_good_ttf_passes_full_validation(self):
        font = sfnt.parse_ttf(self.ttf)
        self.assertEqual(font.family, "制版宋体 修订版")
        # Required TrueType tables are present.
        for tag in ("cmap", "glyf", "head", "hhea", "hmtx", "loca",
                    "maxp", "name", "post"):
            self.assertIsNotNone(font.table(tag), tag)

    def test_all_corrupt_samples_rejected_with_location(self):
        cases = {
            "corrupted-bad-magic.ttc": "ttc",
            "corrupted-bad-offset.ttc": "ttc",
            "corrupted-bad-checksum.ttc": "ttc",
            "corrupted-truncated.ttc": "ttc",
            "corrupted-otto.ttc": "ttc",
            "corrupted-ttf-checksum.ttf": "ttf",
        }
        for name, kind in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(sfnt.FontError) as ctx:
                    if kind == "ttc":
                        sfnt.parse_ttc(os.path.join(FIX, name))
                    else:
                        sfnt.parse_ttf(os.path.join(FIX, name))
                self.assertTrue(ctx.exception.location)
                self.assertTrue(ctx.exception.message)

    def test_ttf_rejected_when_actually_collection(self):
        with self.assertRaises(sfnt.FontError):
            sfnt.parse_ttf(self.ttc)


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ttc = os.path.join(FIX, "sample-collection.ttc")
        self.ttf = os.path.join(FIX, "revised-font.ttf")
        self.out = os.path.join(self.tmp, "out.ttc")
        self.parsed = sfnt.parse_ttc(self.ttc)
        self.repl = sfnt.parse_ttf(self.ttf)

    def _replace(self, index):
        builder.replace_font(self.ttc, self.parsed, index,
                             self.ttf, self.repl, self.out)
        return sfnt.parse_ttc(self.out)

    def test_order_preserved_and_replaced_position_changes(self):
        new = self._replace(1)
        self.assertEqual([f.index for f in new.fonts], [0, 1, 2])
        self.assertEqual(new.fonts[1].family, "制版宋体 修订版")
        self.assertEqual(new.fonts[0].family, "制版宋体 Demo")
        self.assertEqual(new.fonts[2].family, "制版楷体 Demo")

    def test_unreplaced_fonts_byte_identical(self):
        new = self._replace(0)
        for fi in (1, 2):
            for entry in new.fonts[fi].tables:
                original = self.parsed.fonts[fi].table(entry.tag)
                self.assertEqual(
                    _table_bytes(self.out, entry),
                    _table_bytes(self.ttc, original),
                    f"font {fi} table {entry.tag} mutated")

    def test_replaced_font_uses_replacement_tables(self):
        new = self._replace(0)
        for entry in new.fonts[0].tables:
            source = self.repl.table(entry.tag)
            self.assertEqual(_table_bytes(self.out, entry),
                             _table_bytes(self.ttf, source))

    def test_shared_tables_stored_once(self):
        new = self._replace(0)
        # Content-identical tables across fonts resolve to one physical block.
        offsets = {}
        for font in new.fonts:
            for entry in font.tables:
                offsets.setdefault((entry.tag, entry.length, entry.checksum),
                                   set()).add(entry.offset)
        duplicated = [k for k, offs in offsets.items() if len(offs) > 1]
        self.assertEqual(duplicated, [])

    def test_chain_multiple_replacements(self):
        # Replace position 0, then replace position 2 on the resulting file.
        first = os.path.join(self.tmp, "gen2.ttc")
        builder.replace_font(self.ttc, self.parsed, 0,
                             self.ttf, self.repl, first)
        parsed2 = sfnt.parse_ttc(first)
        second = os.path.join(self.tmp, "gen3.ttc")
        builder.replace_font(first, parsed2, 2,
                             self.ttf, self.repl, second)
        final = sfnt.parse_ttc(second)
        self.assertEqual(final.fonts[0].family, "制版宋体 修订版")
        self.assertEqual(final.fonts[1].family, "制版黑体 Demo")
        self.assertEqual(final.fonts[2].family, "制版宋体 修订版")
        # Middle font remains byte-identical across the whole chain.
        for entry in final.fonts[1].tables:
            original = self.parsed.fonts[1].table(entry.tag)
            self.assertEqual(_table_bytes(second, entry),
                             _table_bytes(self.ttc, original))

    def test_invalid_index_rejected(self):
        with self.assertRaises(sfnt.FontError):
            builder.replace_font(self.ttc, self.parsed, 99,
                                 self.ttf, self.repl, self.out)

    def test_output_passes_full_validation(self):
        new = self._replace(0)
        # Re-parse with checksum verification (already done in builder, but
        # assert explicitly).
        sfnt.parse_ttc(self.out, verify_checksums=True)
        self.assertEqual(new.num_fonts, 3)


class StandaloneTtfBuilderTests(unittest.TestCase):
    def test_roundtrip_checksum_adjustment(self):
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, "solo.ttf")
        tables = fontfactory.build_font_tables("单机字体", advance=640)
        fontfactory.write_ttf(out, tables)
        # Must satisfy the whole-file magic checksum.
        sfnt.parse_ttf(out, verify_checksums=True)


if __name__ == "__main__":
    unittest.main()
