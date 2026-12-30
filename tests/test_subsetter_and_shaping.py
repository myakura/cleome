"""
Tests for WOFF2 export, UVS Format 14 autopatching & retention, HarfBuzz OpenType shaping,
Variable Font (`ital`/`slnt`/`wght`/`wdth`) CSS generation, TTFont immutability, and worker caching.
"""

import copy
import io
import os
import tempfile
import unittest
from pathlib import Path

import uharfbuzz as hb
from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
from fontTools.ttLib.tables._f_v_a_r import Axis
from helpers import create_synthetic_ttfont

from cleome import (
    SliceConfig,
    build_slice_plan,
    export_woff2_slices,
    extract_font_metadata,
    slice_font,
    slice_fonts,
)
from cleome._font.subset import (
    _create_worker_context,
    _export_woff2_slices_batch,
    _load_cached_font_state,
    serialize_font_to_bytes,
)


class TestSubsetterAndShaping(unittest.TestCase):
    def test_uvs_format14_missing_base_cmap_autopatch_and_e2e_woff2(self) -> None:
        """
        Verify that a character present in cmap Format 14 (UVS) but missing from
        base Format 4/12 (like U+553E '唾' in SourceHanSansJP-VF.otf v2.005) is
        automatically patched into the generated WOFF2 slice both when slicing a
        TTFont in memory (without mutating the caller's TTFont) and when slicing a Path.
        """
        tt = create_synthetic_ttfont(
            [ord("A"), ord("あ"), ord("日")],
            uvs_only_cp=(0x553E, 0xE0100),
        )
        self.assertNotIn(0x553E, tt.getBestCmap())

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Pass in-memory TTFont: caller's TTFont must NOT be mutated, yet WOFF2 has U+553E
            mem_out = Path(tmp) / "mem_out"
            mem_res = slice_font(tt, out_dir=mem_out, workers=2)
            self.assertNotIn(
                0x553E,
                tt.getBestCmap(),
                "Caller's in-memory TTFont must not be mutated",
            )
            kanji_woff2 = next(
                bf.path
                for bf in mem_res.built_files
                if "kanji-freq" in bf.spec.slice_id
            )
            with TTFont(kanji_woff2) as slice_tt:
                self.assertIn(
                    0x553E,
                    slice_tt.getBestCmap(),
                    "WOFF2 slice from in-memory TTFont must contain U+553E",
                )

            # 2. Pass Path on disk: worker process patches Format 14 -> base cmap in WOFF2
            disk_font = Path(tmp) / "uvs_font.ttf"
            tt.save(disk_font, reorderTables=False)
            disk_out = Path(tmp) / "disk_out"
            disk_res = slice_font(disk_font, out_dir=disk_out, workers=2)
            disk_kanji_woff2 = next(
                bf.path
                for bf in disk_res.built_files
                if "kanji-freq" in bf.spec.slice_id
            )
            with TTFont(disk_kanji_woff2) as slice_tt:
                self.assertIn(
                    0x553E,
                    slice_tt.getBestCmap(),
                    "WOFF2 slice from disk Path must contain U+553E",
                )

    def test_uvs_selector_deterministic_priority_ivs_over_vs(self) -> None:
        """
        Verify that when multiple UVS selectors exist in Format 14 for an unmapped base character,
        IVS selectors (U+E0100..U+E01EF) take precedence over VS1..VS16 (U+FE00..U+FE0F), and
        U+E0100 takes precedence over U+E0102 regardless of dict insertion order.
        """
        tt = create_synthetic_ttfont([ord("A")])
        glyph_order = tt.getGlyphOrder() + ["glyph_vs1", "glyph_iv2", "glyph_iv0"]
        tt.setGlyphOrder(glyph_order)
        for g in ("glyph_vs1", "glyph_iv2", "glyph_iv0"):
            tt["glyf"][g] = tt["glyf"]["uni0041"]
            tt["hmtx"][g] = (1000, 100)

        sub14 = CmapSubtable.newSubtable(14)
        sub14.platformID = 0
        sub14.platEncID = 5
        sub14.language = 0
        sub14.cmap = {}
        sub14.uvsDict = {
            0xFE00: [(0x553E, "glyph_vs1")],
            0xE0102: [(0x553E, "glyph_iv2")],
            0xE0100: [(0x553E, "glyph_iv0")],
        }
        tt["cmap"].tables.append(sub14)

        meta = extract_font_metadata(tt, uvs_base_repair=True)
        self.assertIn(0x553E, meta.codepoints)
        self.assertEqual(meta.patched_uvs_codepoints, (0x553E,))
        from cleome._font.uvs import _patch_uvs_missing_base_cmap

        self.assertEqual(_patch_uvs_missing_base_cmap(tt), [0x553E])
        self.assertEqual(tt.getBestCmap()[0x553E], "glyph_iv0")

    def test_issue11_extract_font_metadata_does_not_mutate_caller_cmap(self) -> None:
        """
        Issue 11 reproduction: `extract_font_metadata(font)` reports `patched_uvs_codepoints`
        and includes repaired codepoints in `meta.codepoints` without mutating the caller's `cmap`.
        """
        from fontTools.fontBuilder import FontBuilder
        from fontTools.pens.ttGlyphPen import TTGlyphPen

        glyphs = [".notdef", "A", "uni8FBB_uvs"]
        fb = FontBuilder(1000, isTTF=True)
        fb.setupGlyphOrder(glyphs)
        fb.setupCharacterMap({0x41: "A"})
        fb.setupGlyf({g: TTGlyphPen(None).glyph() for g in glyphs})
        fb.setupHorizontalMetrics({g: (1000, 0) for g in glyphs})
        fb.setupHorizontalHeader(ascent=880, descent=-120)
        fb.setupNameTable({"familyName": "Test Sans JP", "styleName": "Regular"})
        fb.setupOS2()
        fb.setupPost()
        font = fb.font

        # U+8FBB is mapped only through an IVS sequence
        uvs = CmapSubtable.newSubtable(14)
        uvs.platformID, uvs.platEncID, uvs.language, uvs.cmap = 0, 5, 0, {}
        uvs.uvsDict = {0xE0100: [(0x8FBB, "uni8FBB_uvs")]}
        font["cmap"].tables.append(uvs)

        self.assertNotIn(0x8FBB, font.getBestCmap())
        meta = extract_font_metadata(font)
        self.assertEqual(meta.patched_uvs_codepoints, (0x8FBB,))
        self.assertIn(0x8FBB, meta.codepoints)
        self.assertNotIn(0x8FBB, font.getBestCmap())

    def test_public_ttfont_functions_preserve_serialized_bytes(self) -> None:
        """
        Verify that all public functions accepting a `TTFont` (`extract_font_metadata`,
        `export_woff2_slices`, `slice_font`, `slice_fonts`) preserve the exact serialized
        byte stream of the caller's `font` before and after invocation.
        """
        font = create_synthetic_ttfont(
            [ord("A"), ord("あ"), ord("日")],
            family_name="Byte Preserved Sans",
            uvs_only_cp=(0x8FBB, 0xE0100),
        )
        baseline_bytes = serialize_font_to_bytes(font)

        meta = extract_font_metadata(font)
        self.assertEqual(meta.patched_uvs_codepoints, (0x8FBB,))
        self.assertEqual(serialize_font_to_bytes(font), baseline_bytes)

        plan = build_slice_plan(meta.codepoints, family_name=meta.family_name)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            export_woff2_slices(font, meta, plan, tmp_path / "export_slices", workers=1)
            self.assertEqual(serialize_font_to_bytes(font), baseline_bytes)

            slice_font(font, out_dir=tmp_path / "slice_one", workers=1)
            self.assertEqual(serialize_font_to_bytes(font), baseline_bytes)

            slice_fonts([font], out_dir=tmp_path / "slice_many", workers=1)
            self.assertEqual(serialize_font_to_bytes(font), baseline_bytes)

    def test_end_to_end_variable_and_static_export_with_woff2_verification(
        self,
    ) -> None:
        """
        Test WOFF2 slice generation, exact cmap verification of every built slice,
        license nameID (13, 14) preservation, head.modified determinism, and static font-stretch.
        """
        sample_chars = "A0€あむモヶ「」→▶①Ωα日人一𠮟𠮷鷗" + "".join(
            chr(cp) for cp in range(0x4E10, 0x4E30)
        )
        sample_cps = sorted({ord(c) for c in sample_chars})

        vf_tt = create_synthetic_ttfont(
            sample_cps,
            family_name="Test Sans JP",
            is_variable=True,
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "vf_web"
            res = slice_font(vf_tt, out_dir=out_dir, workers=2)
            self.assertTrue(res.css_path.exists())
            self.assertEqual(res.css_path.name, "test-sans-jp.css")
            self.assertIn("font-weight: 250 900;", res.css_text)
            self.assertIn("font-stretch: 70% 100%;", res.css_text)

            for bf in res.built_files:
                self.assertTrue(bf.path.exists() and bf.size_bytes > 0)
                with TTFont(bf.path) as woff2_tt:
                    self.assertEqual(
                        set(woff2_tt.getBestCmap().keys()),
                        set(bf.spec.binary_codepoints),
                    )
                    self.assertEqual(woff2_tt["head"].modified, 3700000000)
                    name_ids = {r.nameID for r in woff2_tt["name"].names}
                    self.assertIn(
                        13, name_ids, "License description (nameID 13) must be retained"
                    )
                    self.assertIn(
                        14, name_ids, "License info URL (nameID 14) must be retained"
                    )

            # Test multi-file static fonts (Condensed Regular 400 + Condensed Bold 700, width_class=3 -> 75%)
            reg_path = Path(tmp) / "TestSansJP-Cond-Regular.ttf"
            bold_path = Path(tmp) / "TestSansJP-Cond-Bold.ttf"
            create_synthetic_ttfont(
                sample_cps,
                family_name="Test Sans JP Cond",
                weight=400,
                width_class=3,
                is_variable=False,
            ).save(reg_path, reorderTables=False)
            create_synthetic_ttfont(
                sample_cps,
                family_name="Test Sans JP Cond",
                weight=700,
                width_class=3,
                is_variable=False,
            ).save(bold_path, reorderTables=False)

            static_out = Path(tmp) / "static_web"
            s_res = slice_fonts([reg_path, bold_path], out_dir=static_out, workers=2)
            self.assertTrue(s_res.css_path.exists())
            self.assertIn("font-weight: 400;", s_res.css_text)
            self.assertIn("font-weight: 700;", s_res.css_text)
            self.assertIn("font-stretch: 75%;", s_res.css_text)
            self.assertEqual(len(s_res.built_files), len(s_res.slice_specs) * 2)

    def test_multi_font_collision_and_family_mismatch_errors(self) -> None:
        """
        Verify that passing multiple fonts with different family names (without --family)
        or duplicate (weight, stretch, style) @font-face descriptors raises ValueError.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日")]
        f1 = create_synthetic_ttfont(
            sample_cps, family_name="Family A", weight=400, width_class=5
        )
        f2 = create_synthetic_ttfont(
            sample_cps, family_name="Family B", weight=700, width_class=5
        )
        f3_dup = create_synthetic_ttfont(
            sample_cps, family_name="Family A", weight=400, width_class=5
        )

        with tempfile.TemporaryDirectory() as tmp:
            # Mismatched family names without family_name override -> ValueError (and must not create out_dir)
            mismatch_dir = Path(tmp) / "mismatch"
            with self.assertRaisesRegex(
                ValueError, "different detected font-family names"
            ):
                slice_fonts((f1, f2), out_dir=mismatch_dir, workers=1)
            self.assertFalse(mismatch_dir.exists())

            # Duplicate (weight=400, stretch=None, style='normal') descriptors -> ValueError
            dup_dir = Path(tmp) / "dup"
            with self.assertRaisesRegex(ValueError, "Duplicate @font-face descriptors"):
                slice_fonts((f1, f3_dup), out_dir=dup_dir, workers=1)
            self.assertFalse(dup_dir.exists())

            # Non-positive workers -> ValueError
            with self.assertRaisesRegex(ValueError, "workers must be >= 1"):
                slice_font(f1, out_dir=Path(tmp) / "bad_workers", workers=0)

    def test_layout_features_passed_to_workers(self) -> None:
        """
        Verify that `SliceConfig.layout_features` is propagated to worker processes and controls
        which GSUB features remain in generated `.woff2` slices (e.g. `kana-core`).
        """
        sample_cps = [ord("A"), ord("あ"), ord("ー"), ord("日"), 0x4E00]
        tt = create_synthetic_ttfont(sample_cps, family_name="Feature Font")
        fea_code = """
        languagesystem DFLT dflt;
        languagesystem kana dflt;
        feature vert {
            sub uni30FC by uni3042;
        } vert;
        feature liga {
            sub uni3042 uni30FC by uni3042;
        } liga;
        """
        addOpenTypeFeaturesFromString(tt, fea_code)

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Retain only 'vert' across 2 parallel workers
            out_vert = Path(tmp) / "vert_only"
            res_vert = slice_font(
                tt,
                out_dir=out_vert,
                config=SliceConfig(layout_features=("vert",)),
                workers=2,
            )
            kana_vert = next(
                bf.path
                for bf in res_vert.built_files
                if bf.spec.slice_id == "kana-core"
            )
            with TTFont(kana_vert) as woff2_tt:
                gsub_tags = [
                    f.FeatureTag
                    for f in woff2_tt["GSUB"].table.FeatureList.FeatureRecord
                ]
                self.assertEqual(gsub_tags, ["vert"])

            # 2. Default '*' retains both 'liga' and 'vert'
            out_all = Path(tmp) / "all_features"
            res_all = slice_font(
                tt,
                out_dir=out_all,
                config=SliceConfig(layout_features=("*",)),
                workers=2,
            )
            kana_all = next(
                bf.path for bf in res_all.built_files if bf.spec.slice_id == "kana-core"
            )
            with TTFont(kana_all) as woff2_tt:
                gsub_tags_all = sorted(
                    f.FeatureTag
                    for f in woff2_tt["GSUB"].table.FeatureList.FeatureRecord
                )
                self.assertEqual(gsub_tags_all, ["liga", "vert"])

    def test_multi_font_differing_cmaps_variant_slice_specs(self) -> None:
        """
        Verify that when bundling multiple fonts with differing `cmap`s, `variant_slice_specs`
        contains each font's own slice plan (matching `built_files`), while `slice_specs` holds the union plan.
        """
        f_reg = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name="Diff Cmap", weight=400
        )
        f_bold = create_synthetic_ttfont(
            [ord("A"), ord("あ"), ord("日"), 0x4E02],
            family_name="Diff Cmap",
            weight=700,
        )

        with tempfile.TemporaryDirectory() as tmp:
            res = slice_fonts(
                [f_reg, f_bold], out_dir=Path(tmp) / "diff_cmap", workers=2
            )
            self.assertEqual(len(res.variant_slice_specs), 2)
            self.assertEqual(len(res.variant_slice_specs[0]), 2)  # latin + kana-core
            self.assertEqual(
                len(res.variant_slice_specs[1]), 4
            )  # rare + freq + kana-core + latin
            self.assertEqual(len(res.slice_specs), 4)  # union plan
            self.assertEqual(
                len(res.built_files),
                len(res.variant_slice_specs[0]) + len(res.variant_slice_specs[1]),
            )

    def test_issue1_uvs_format14_preserved_in_woff2_slices(self) -> None:
        """
        Issue 1 verification: Verify that Format 14 UVS mappings (both non-default UVS with
        a variant glyph and default UVS with glyphName=None) for base characters present in
        base cmap are preserved in the corresponding slice WOFF2 files across Path/TTFont
        inputs and single/multi-worker runs, without polluting base cmap, and keeping
        `_patch_uvs_missing_base_cmap` distinct from Format 14 sequence retention.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02, 0xFE00]

        def _make_uvs_font() -> TTFont:
            f = create_synthetic_ttfont(sample_cps, family_name="UVS Keep Font")
            f.setGlyphOrder(
                f.getGlyphOrder() + ["uni65E5_ivs0", "uni4E02_ivs0", "uni553E_uvs"]
            )
            for g, adv in (
                ("uni65E5_ivs0", 910),
                ("uni4E02_ivs0", 820),
                ("uni553E_uvs", 730),
            ):
                f["glyf"][g] = f["glyf"]["uni0041"]
                f["hmtx"][g] = (adv, 100)
            s14 = CmapSubtable.newSubtable(14)
            s14.platformID = 0
            s14.platEncID = 5
            s14.language = 0
            s14.cmap = {}
            s14.uvsDict = {
                0xE0100: [
                    (ord("日"), "uni65E5_ivs0"),
                    (0x4E02, "uni4E02_ivs0"),
                    (0x553E, "uni553E_uvs"),  # U+553E not in base cmap
                ],
                0xE0101: [(ord("日"), None)],
                0xFE00: [
                    (ord("日"), "uni65E5_ivs0")
                ],  # VS1 selector is also in base cmap (symbols-ext)
            }
            f["cmap"].tables.append(s14)
            return f

        with tempfile.TemporaryDirectory() as tmp:
            disk_path = Path(tmp) / "uvs_keep.ttf"
            _make_uvs_font().save(disk_path, reorderTables=False)

            for label, src, w, patch_missing in (
                ("path_w1", disk_path, 1, True),
                ("path_w2", disk_path, 2, True),
                ("ttfont_w1", _make_uvs_font(), 1, True),
                ("ttfont_w2", _make_uvs_font(), 2, True),
                ("no_patch_missing", _make_uvs_font(), 1, False),
            ):
                out_dir = Path(tmp) / label
                res = slice_font(
                    src,
                    out_dir=out_dir,
                    config=SliceConfig(uvs_base_repair=patch_missing),
                    workers=w,
                )

                freq_bf = next(
                    bf for bf in res.built_files if bf.spec.category == "kanji-freq"
                )
                rare_bf = next(
                    bf for bf in res.built_files if bf.spec.category == "kanji-rare"
                )
                sym_bf = next(
                    bf for bf in res.built_files if bf.spec.category == "symbols-ext"
                )

                with TTFont(freq_bf.path) as freq_tt:
                    expected_freq_cps = (
                        {ord("日"), 0x553E} if patch_missing else {ord("日")}
                    )
                    self.assertEqual(
                        set(freq_tt.getBestCmap().keys()), expected_freq_cps
                    )
                    self.assertNotIn(
                        0xFE00,
                        freq_tt.getBestCmap(),
                        "VS1 must not leak into kanji-freq base cmap",
                    )
                    f14_tables = [t for t in freq_tt["cmap"].tables if t.format == 14]
                    self.assertEqual(
                        len(f14_tables), 1, f"{label}: Format 14 missing in kanji-freq"
                    )
                    uvs_dict = f14_tables[0].uvsDict
                    self.assertEqual(uvs_dict[0xE0101], [(ord("日"), None)])
                    # Verify non-default UVS glyph for 日 has distinct advance width 910 (not base 1000 or 820)
                    hi_uvs_entries = dict(uvs_dict[0xE0100])
                    self.assertIn(ord("日"), hi_uvs_entries)
                    self.assertNotIn(0x4E02, hi_uvs_entries)
                    hi_ivs_gname = hi_uvs_entries[ord("日")]
                    self.assertIsNotNone(hi_ivs_gname)
                    self.assertNotEqual(hi_ivs_gname, freq_tt.getBestCmap()[ord("日")])
                    self.assertEqual(freq_tt["hmtx"][hi_ivs_gname][0], 910)
                    self.assertEqual(uvs_dict[0xFE00], [(ord("日"), hi_ivs_gname)])

                with TTFont(rare_bf.path) as rare_tt:
                    self.assertEqual(set(rare_tt.getBestCmap().keys()), {0x4E02})
                    f14_tables = [t for t in rare_tt["cmap"].tables if t.format == 14]
                    self.assertEqual(
                        len(f14_tables), 1, f"{label}: Format 14 missing in kanji-rare"
                    )
                    uvs_dict = f14_tables[0].uvsDict
                    self.assertEqual(set(uvs_dict.keys()), {0xE0100})
                    self.assertEqual(len(uvs_dict[0xE0100]), 1)
                    cp_rare, rare_ivs_gname = uvs_dict[0xE0100][0]
                    self.assertEqual(cp_rare, 0x4E02)
                    self.assertIsNotNone(rare_ivs_gname)
                    self.assertEqual(rare_tt["hmtx"][rare_ivs_gname][0], 820)

                with TTFont(sym_bf.path) as sym_tt:
                    self.assertEqual(set(sym_tt.getBestCmap().keys()), {0xFE00})
                    f14_tables = [t for t in sym_tt["cmap"].tables if t.format == 14]
                    self.assertEqual(
                        len(f14_tables), 0, "symbols-ext has no Format 14 base chars"
                    )

                # Verify HarfBuzz shaping before and after slicing for IVS/UVS sequences
                def _hb_shape_advances(font_obj: TTFont, text: str) -> list[int]:
                    buf_io = io.BytesIO()
                    c = copy.deepcopy(font_obj)
                    c.flavor = None
                    c.save(buf_io, reorderTables=False)
                    face = hb.Face(hb.Blob(buf_io.getvalue()))
                    hb_font = hb.Font(face)
                    hb_buf = hb.Buffer()
                    hb_buf.add_str(text)
                    hb_buf.guess_segment_properties()
                    hb.shape(hb_font, hb_buf)
                    return [pos.x_advance for pos in hb_buf.glyph_positions]

                orig_uvs = _make_uvs_font()
                with TTFont(freq_bf.path) as sliced_freq_tt:
                    for seq, expected_adv in (
                        ("日", [1000]),
                        ("日\U000e0100", [910]),
                        ("日\U000e0101", [1000]),
                        ("日\ufe00", [910]),
                    ):
                        self.assertEqual(
                            _hb_shape_advances(orig_uvs, seq), expected_adv
                        )
                        self.assertEqual(
                            _hb_shape_advances(sliced_freq_tt, seq), expected_adv
                        )

    def test_issue2_combining_marks_and_base_chars_retain_gsub_ccmp(self) -> None:
        """
        Issue 2 verification: Verify that Latin base characters (e.g. 'A' U+0041) and
        Combining Diacritical Marks (e.g. U+0301) stay in the `latin` slice so OpenType
        `ccmp` composition (`A + U+0301 -> Á`) retains its GSUB lookup and all input/output
        glyphs (both when the precomposed glyph is in `cmap` and when it is unmapped).
        """

        def _hb_shape_glyphs_and_advances(
            font_obj: TTFont, text: str
        ) -> list[tuple[str, int]]:
            buf_io = io.BytesIO()
            c = copy.deepcopy(font_obj)
            c.flavor = None
            c.save(buf_io, reorderTables=False)
            order = c.getGlyphOrder()
            face = hb.Face(hb.Blob(buf_io.getvalue()))
            hb_font = hb.Font(face)
            hb_buf = hb.Buffer()
            hb_buf.add_str(text)
            hb_buf.guess_segment_properties()
            hb.shape(hb_font, hb_buf)
            return [
                (order[info.codepoint], pos.x_advance)
                for info, pos in zip(hb_buf.glyph_infos, hb_buf.glyph_positions)
            ]

        # 1. Precomposed glyph in cmap (exact reproduction case)
        sample_cps = [ord("A"), 0x0301, 0x00C1, ord("あ"), ord("日")]
        tt = create_synthetic_ttfont(sample_cps, family_name="Combining Font")
        tt["hmtx"]["uni00C1"] = (950, 100)
        fea_code = """
        languagesystem DFLT dflt;
        languagesystem latn dflt;
        feature ccmp {
            sub uni0041 uni0301 by uni00C1;
        } ccmp;
        """
        addOpenTypeFeaturesFromString(tt, fea_code)
        self.assertEqual(len(tt["GSUB"].table.LookupList.Lookup), 1)
        orig_shaped = _hb_shape_glyphs_and_advances(tt, "A\u0301")
        self.assertEqual(orig_shaped, [("uni00C1", 950)])

        with tempfile.TemporaryDirectory() as tmp:
            res = slice_font(
                tt,
                out_dir=Path(tmp) / "ccmp_out",
                config=SliceConfig(layout_features=("*",)),
                workers=1,
            )
            latin_bf = next(bf for bf in res.built_files if bf.spec.slice_id == "latin")
            self.assertIn(ord("A"), latin_bf.spec.binary_codepoints)
            self.assertIn(0x0301, latin_bf.spec.binary_codepoints)
            self.assertIn(0x00C1, latin_bf.spec.binary_codepoints)

            with TTFont(latin_bf.path) as latin_tt:
                cmap = latin_tt.getBestCmap()
                g_a, g_acute, g_aacute = cmap[ord("A")], cmap[0x0301], cmap[0x00C1]
                gsub = latin_tt["GSUB"].table
                tags = [f.FeatureTag for f in gsub.FeatureList.FeatureRecord]
                self.assertIn("ccmp", tags)
                self.assertEqual(len(gsub.LookupList.Lookup), 1)
                subtable = gsub.LookupList.Lookup[0].SubTable[0]
                ligs = subtable.ligatures.get(g_a, [])
                self.assertEqual(len(ligs), 1)
                self.assertEqual(ligs[0].Component, [g_acute])
                self.assertEqual(ligs[0].LigGlyph, g_aacute)
                self.assertEqual(latin_tt["hmtx"][g_aacute][0], 950)
                self.assertEqual(
                    _hb_shape_glyphs_and_advances(latin_tt, "A\u0301"),
                    [(g_aacute, 950)],
                )

            # 2. Unmapped precomposed glyph reachable only via GSUB ccmp closure
            tt_unmapped = create_synthetic_ttfont(
                [ord("A"), 0x0301, ord("あ")], family_name="Unmapped Lig Font"
            )
            tt_unmapped.setGlyphOrder(tt_unmapped.getGlyphOrder() + ["Aacute_lig"])
            tt_unmapped["glyf"]["Aacute_lig"] = tt_unmapped["glyf"]["uni0041"]
            tt_unmapped["hmtx"]["Aacute_lig"] = (940, 100)
            addOpenTypeFeaturesFromString(
                tt_unmapped,
                """
                languagesystem DFLT dflt;
                languagesystem latn dflt;
                feature ccmp {
                    sub uni0041 uni0301 by Aacute_lig;
                } ccmp;
                """,
            )
            self.assertEqual(
                _hb_shape_glyphs_and_advances(tt_unmapped, "A\u0301"),
                [("Aacute_lig", 940)],
            )
            res_unmapped = slice_font(
                tt_unmapped, out_dir=Path(tmp) / "ccmp_unmapped", workers=1
            )
            latin_unmapped_bf = next(
                bf for bf in res_unmapped.built_files if bf.spec.slice_id == "latin"
            )
            with TTFont(latin_unmapped_bf.path) as lu_tt:
                cmap_u = lu_tt.getBestCmap()
                gsub_u = lu_tt["GSUB"].table
                self.assertEqual(len(gsub_u.LookupList.Lookup), 1)
                lig_u = (
                    gsub_u.LookupList.Lookup[0]
                    .SubTable[0]
                    .ligatures[cmap_u[ord("A")]][0]
                )
                self.assertEqual(lig_u.Component, [cmap_u[0x0301]])
                self.assertIn(lig_u.LigGlyph, lu_tt.getGlyphOrder())
                self.assertEqual(lu_tt["hmtx"][lig_u.LigGlyph][0], 940)
                shaped_unmapped = _hb_shape_glyphs_and_advances(lu_tt, "A\u0301")
                self.assertEqual(shaped_unmapped, [(lig_u.LigGlyph, 940)])

    def test_issue3_variable_font_ital_and_slnt_axes_css_generation(self) -> None:
        """
        Issue 3 verification: Verify that Variable Fonts with `ital` (0..1, fixed 0..0, fixed 1..1),
        `slnt` (variable -12..0, variable -12..-5, fixed -12..-12, fixed 0..0), or both `ital` + `slnt`
        generate the right `style_css` / `styles_css` metadata and `@font-face` declarations without
        emitting bogus `normal` rules when the font has no upright 0deg form.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日")]

        def _make_axis(tag: str, mn: float, df: float, mx: float) -> Axis:
            ax = Axis()
            ax.axisTag = tag
            ax.minValue = mn
            ax.defaultValue = df
            ax.maxValue = mx
            ax.axisNameID = 256
            return ax

        def _make_vf_with_axes(family: str, *extra_axes: Axis) -> TTFont:
            f = create_synthetic_ttfont(
                sample_cps, family_name=family, is_variable=True
            )
            f["fvar"].axes = [f["fvar"].axes[0], *extra_axes]
            return f

        # 1. ital axis 0..1 -> normal + italic @font-face rules sharing the same WOFF2 files
        tt_ital_01 = _make_vf_with_axes("Ital VF", _make_axis("ital", 0.0, 0.0, 1.0))
        meta_01 = extract_font_metadata(tt_ital_01)
        self.assertEqual(meta_01.style_css, "normal")
        self.assertEqual(meta_01.styles_css, ("normal", "italic"))

        # 2. Fixed ital axis 1..1 -> italic only; fixed ital axis 0..0 -> normal only
        tt_ital_11 = _make_vf_with_axes(
            "Ital Fixed 1", _make_axis("ital", 1.0, 1.0, 1.0)
        )
        meta_11 = extract_font_metadata(tt_ital_11)
        self.assertEqual(meta_11.style_css, "italic")
        self.assertEqual(meta_11.styles_css, ("italic",))

        tt_ital_00 = _make_vf_with_axes(
            "Ital Fixed 0", _make_axis("ital", 0.0, 0.0, 0.0)
        )
        meta_00 = extract_font_metadata(tt_ital_00)
        self.assertEqual(meta_00.style_css, "normal")
        self.assertEqual(meta_00.styles_css, ("normal",))

        # 3. Variable slnt (-12..0) vs Fixed slnt (-12..-12 and 0..0)
        tt_slnt_var = _make_vf_with_axes("Slnt VF", _make_axis("slnt", -12.0, 0.0, 0.0))
        meta_slnt_var = extract_font_metadata(tt_slnt_var)
        self.assertEqual(meta_slnt_var.style_css, "normal")
        self.assertEqual(meta_slnt_var.styles_css, ("normal", "oblique 0deg 12deg"))

        tt_slnt_fix = _make_vf_with_axes(
            "Slnt Fixed", _make_axis("slnt", -12.0, -12.0, -12.0)
        )
        meta_slnt_fix = extract_font_metadata(tt_slnt_fix)
        self.assertEqual(meta_slnt_fix.style_css, "oblique 12deg")
        self.assertEqual(meta_slnt_fix.styles_css, ("oblique 12deg",))

        tt_slnt_zero = _make_vf_with_axes(
            "Slnt Zero", _make_axis("slnt", 0.0, 0.0, 0.0)
        )
        meta_slnt_zero = extract_font_metadata(tt_slnt_zero)
        self.assertEqual(meta_slnt_zero.style_css, "normal")
        self.assertEqual(meta_slnt_zero.styles_css, ("normal",))

        # 4. Combined ital + slnt matrix (variable and fixed combinations)
        tt_both = _make_vf_with_axes(
            "Both VF",
            _make_axis("slnt", -12.0, 0.0, 0.0),
            _make_axis("ital", 0.0, 0.0, 1.0),
        )
        meta_both = extract_font_metadata(tt_both)
        self.assertEqual(meta_both.style_css, "normal")
        self.assertEqual(
            meta_both.styles_css, ("normal", "italic", "oblique 0deg 12deg")
        )

        combo_cases = [
            # (ital_range, slnt_range, expected_styles_css)
            ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), ("normal",)),
            ((0.0, 0.0, 0.0), (-12.0, -12.0, -12.0), ("oblique 12deg",)),
            ((0.0, 0.0, 0.0), (-12.0, -8.0, -5.0), ("oblique 5deg 12deg",)),
            ((0.0, 0.0, 0.0), (-12.0, 0.0, 0.0), ("normal", "oblique 0deg 12deg")),
            ((1.0, 1.0, 1.0), (0.0, 0.0, 0.0), ("italic",)),
            ((1.0, 1.0, 1.0), (-12.0, -12.0, -12.0), ("italic", "oblique 12deg")),
            ((1.0, 1.0, 1.0), (-12.0, 0.0, 0.0), ("italic", "oblique 0deg 12deg")),
            ((0.0, 0.0, 1.0), (0.0, 0.0, 0.0), ("normal", "italic")),
            ((0.0, 0.0, 1.0), (-12.0, -12.0, -12.0), ("italic", "oblique 12deg")),
            ((0.0, 0.0, 1.0), (-12.0, -8.0, -5.0), ("italic", "oblique 5deg 12deg")),
            (
                (0.0, 0.0, 1.0),
                (-12.0, 0.0, 0.0),
                ("normal", "italic", "oblique 0deg 12deg"),
            ),
        ]
        for ital_rng, slnt_rng, expected_styles in combo_cases:
            tt_c = _make_vf_with_axes(
                "Combo VF",
                _make_axis("ital", *ital_rng),
                _make_axis("slnt", *slnt_rng),
            )
            meta_c = extract_font_metadata(tt_c)
            self.assertEqual(
                meta_c.styles_css,
                expected_styles,
                f"Failed for ital={ital_rng}, slnt={slnt_rng}",
            )
            self.assertEqual(meta_c.style_css, expected_styles[0])

        with tempfile.TemporaryDirectory() as tmp:
            res_01 = slice_font(tt_ital_01, out_dir=Path(tmp) / "ital_vf", workers=1)
            self.assertEqual(
                len(res_01.built_files), 3
            )  # Only 1 set of WOFF2 files built
            self.assertEqual(res_01.css_text.count("font-style: normal;"), 3)
            self.assertEqual(res_01.css_text.count("font-style: italic;"), 3)

            res_both = slice_font(tt_both, out_dir=Path(tmp) / "both_vf", workers=1)
            self.assertEqual(len(res_both.built_files), 3)
            self.assertEqual(res_both.css_text.count("font-style: normal;"), 3)
            self.assertEqual(res_both.css_text.count("font-style: italic;"), 3)
            self.assertEqual(
                res_both.css_text.count("font-style: oblique 0deg 12deg;"), 3
            )

            res_slnt = slice_font(tt_slnt_var, out_dir=Path(tmp) / "slnt_vf", workers=1)
            self.assertEqual(len(res_slnt.built_files), 3)
            self.assertEqual(res_slnt.css_text.count("font-style: normal;"), 3)
            self.assertEqual(
                res_slnt.css_text.count("font-style: oblique 0deg 12deg;"), 3
            )

            # Pairing an upright font (ital=0, slnt=0) with a fixed oblique font (ital=0, slnt=-12)
            # of the same family and weight must succeed without descriptor collision
            tt_upright = _make_vf_with_axes(
                "Paired Family",
                _make_axis("ital", 0.0, 0.0, 0.0),
                _make_axis("slnt", 0.0, 0.0, 0.0),
            )
            tt_oblique_12 = _make_vf_with_axes(
                "Paired Family",
                _make_axis("ital", 0.0, 0.0, 0.0),
                _make_axis("slnt", -12.0, -12.0, -12.0),
            )
            res_paired = slice_fonts(
                [tt_upright, tt_oblique_12],
                out_dir=Path(tmp) / "paired_family",
                workers=1,
            )
            self.assertEqual(res_paired.css_text.count("font-style: normal;"), 3)
            self.assertEqual(res_paired.css_text.count("font-style: oblique 12deg;"), 3)

            # Collision check: bundling ital 0..1 VF with an italic-only VF of same weight must raise ValueError
            tt_ital_conflict = _make_vf_with_axes(
                "Ital VF", _make_axis("ital", 1.0, 1.0, 1.0)
            )
            with self.assertRaisesRegex(ValueError, "Duplicate @font-face descriptors"):
                slice_fonts(
                    [tt_ital_01, tt_ital_conflict],
                    out_dir=Path(tmp) / "conflict",
                    workers=1,
                )

    def test_issue4_ttfont_input_not_mutated_on_success_or_error(self) -> None:
        """
        Issue 4 verification: Verify that passing an in-memory or lazy `TTFont` to
        `slice_font` or `slice_fonts` does not mutate `maxp` (`numGlyphs`, `maxPoints`),
        `head`, `hhea`, `OS/2`, `cmap`, or any other table on the caller's `TTFont`
        object on either success or error.
        """

        def _structural_snapshot(obj: object) -> object:
            if isinstance(obj, (int, float, str, bytes, bool, type(None))):
                return obj
            if isinstance(obj, (list, tuple)):
                return type(obj)(_structural_snapshot(x) for x in obj)
            if isinstance(obj, (set, frozenset)):
                return type(obj)(_structural_snapshot(x) for x in obj)
            if isinstance(obj, dict):
                return {k: _structural_snapshot(v) for k, v in obj.items()}
            if hasattr(obj, "__dict__"):
                return (type(obj), _structural_snapshot(vars(obj)))
            return repr(obj)

        sample_cps = [ord("A"), ord("あ")]
        tt = create_synthetic_ttfont(
            sample_cps,
            family_name="Immutable Font",
            uvs_only_cp=(0x553E, 0xE0100),
        )
        self.assertEqual(tt["maxp"].numGlyphs, 0)
        self.assertEqual(tt["maxp"].maxPoints, 0)
        snapshot_tables = {
            tag: _structural_snapshot(tt[tag])
            for tag in tt.keys()  # noqa: SIM118 - TTFont does not implement __iter__
            if tag != "GlyphOrder"
        }
        snapshot_glyph_order = list(tt.getGlyphOrder())
        snapshot_flavor = tt.flavor
        snapshot_recalc = tt.recalcTimestamp

        def _assert_tt_unchanged() -> None:
            self.assertEqual(tt.flavor, snapshot_flavor)
            self.assertEqual(tt.recalcTimestamp, snapshot_recalc)
            self.assertEqual(list(tt.getGlyphOrder()), snapshot_glyph_order)
            self.assertEqual(
                tt["maxp"].numGlyphs, 0, "Caller's TTFont maxp.numGlyphs was mutated!"
            )
            self.assertEqual(
                tt["maxp"].maxPoints, 0, "Caller's TTFont maxp.maxPoints was mutated!"
            )
            for tag, orig_snap in snapshot_tables.items():
                self.assertEqual(
                    _structural_snapshot(tt[tag]),
                    orig_snap,
                    f"Table {tag!r} was mutated on caller's TTFont!",
                )

        with tempfile.TemporaryDirectory() as tmp:
            slice_font(tt, out_dir=Path(tmp) / "ok_out", workers=1)
            _assert_tt_unchanged()

            tt_dup = create_synthetic_ttfont(sample_cps, family_name="Immutable Font")
            with self.assertRaises(ValueError):
                slice_fonts([tt, tt_dup], out_dir=Path(tmp) / "err_out", workers=1)
            _assert_tt_unchanged()

    def test_worker_cache_batch_scheduling_and_byte_identity(self) -> None:
        """
        Verify that per-worker table caching (`cmap`, `hmtx`, `glyphOrder`, `_reverseGlyphOrderDict`),
        heavy-first task scheduling, and multi-font batch export:
        1. Produce byte-identical `.woff2` and `.css` outputs across `workers=1` and `workers=2`
           for fonts with `post` Format 3.0, Format 12 non-BMP cmaps, and Format 14 UVS.
        2. Preserve strict Tier 4 -> Tier 1 cascade order in `built_files` and CSS even when
           Tier 1 slices have more codepoints than Tier 3/4 slices.
        3. Reject duplicate output paths in `_export_woff2_slices_batch` with `ValueError`.
        """
        # Make Tier 1 (latin) larger than Tier 3/4 so heavy-first scheduling runs Tier 1 first
        cps = sorted(
            {
                *range(0x0021, 0x007F),  # 94 Latin chars (heaviest slice)
                ord("あ"),
                ord("い"),
                ord("う"),
                ord("日"),
                0x4E02,
                0x20B9F,  # non-BMP in kanji-freq (Format 12)
                0x20BB7,
            }
        )

        def _make_post3_font(weight: int) -> TTFont:
            f = create_synthetic_ttfont(
                cps,
                family_name="Post3 Cache Font",
                weight=weight,
                uvs_only_cp=(0x553E, 0xE0100),
            )
            f["post"].formatType = 3.0
            return f

        with tempfile.TemporaryDirectory() as tmp:
            p400 = Path(tmp) / "Post3-Regular.ttf"
            p700 = Path(tmp) / "Post3-Bold.ttf"
            _make_post3_font(400).save(p400, reorderTables=False)
            _make_post3_font(700).save(p700, reorderTables=False)

            out_w1 = Path(tmp) / "out_w1"
            out_w2 = Path(tmp) / "out_w2"
            res_w1 = slice_fonts([p400, p700], out_dir=out_w1, workers=1)
            res_w2 = slice_fonts([p400, p700], out_dir=out_w2, workers=2)

            self.assertEqual(res_w1.css_text, res_w2.css_text)
            self.assertEqual(
                [bf.filename for bf in res_w1.built_files],
                [bf.filename for bf in res_w2.built_files],
            )
            for bf1, bf2 in zip(res_w1.built_files, res_w2.built_files):
                self.assertEqual(
                    bf1.path.read_bytes(),
                    bf2.path.read_bytes(),
                    f"WOFF2 bytes differed between workers=1 and workers=2 for {bf1.filename}",
                )
                with TTFont(bf2.path) as woff2_tt:
                    self.assertEqual(
                        set(woff2_tt.getBestCmap().keys()),
                        set(bf2.spec.binary_codepoints),
                        f"Unexpected cmap keys in {bf2.filename}",
                    )

            # Verify cascade order per variant: kanji-rare -> kanji-freq -> kana-core -> latin
            per_variant_len = len(res_w2.built_files) // 2
            for variant_files in (
                res_w2.built_files[:per_variant_len],
                res_w2.built_files[per_variant_len:],
            ):
                categories = [bf.spec.category for bf in variant_files]
                self.assertEqual(
                    categories,
                    ["kanji-rare", "kanji-freq", "kana-core", "latin"],
                )

            # Verify 1-slot worker cache evicts previous font on cache miss
            ctx = _create_worker_context(
                sources=((p400, True), (p700, True)),
                layout_closure=True,
                layout_features=("*",),
                drop_tables=(),
            )
            state0 = _load_cached_font_state(ctx, 0)
            self.assertEqual(set(ctx.cache), {0})
            self.assertIs(_load_cached_font_state(ctx, 0), state0)
            state1 = _load_cached_font_state(ctx, 1)
            self.assertEqual(set(ctx.cache), {1})
            self.assertIs(_load_cached_font_state(ctx, 1), state1)

            # Verify recalcBBoxes=False preserves source head bounds while updating maxp.numGlyphs
            bbox_font = _make_post3_font(400)
            bbox_font["head"].xMin = -123
            bbox_font["head"].yMin = -234
            bbox_font["head"].xMax = 1234
            bbox_font["head"].yMax = 1345
            bbox_font.recalcBBoxes = False
            bbox_path = Path(tmp) / "Post3-BBox.ttf"
            bbox_font.save(bbox_path, reorderTables=False)
            bbox_res = slice_font(bbox_path, out_dir=Path(tmp) / "bbox_out", workers=1)
            for bf in bbox_res.built_files:
                with TTFont(bf.path) as woff2_tt:
                    self.assertEqual(
                        (
                            woff2_tt["head"].xMin,
                            woff2_tt["head"].yMin,
                            woff2_tt["head"].xMax,
                            woff2_tt["head"].yMax,
                        ),
                        (-123, -234, 1234, 1345),
                    )
                    self.assertEqual(woff2_tt["maxp"].numGlyphs, bf.glyph_count)

            # Duplicate output path across variants in _export_woff2_slices_batch -> ValueError
            dup_meta = res_w1.fonts_metadata[0]
            dup_specs = res_w1.variant_slice_specs[0]
            with self.assertRaisesRegex(ValueError, "Duplicate slice output path"):
                _export_woff2_slices_batch(
                    [
                        (p400, dup_meta, dup_specs, None),
                        (p700, dup_meta, dup_specs, None),
                    ],
                    slices_dir=Path(tmp) / "dup_slices",
                    workers=1,
                )

    def test_css_escaping_and_path_traversal_hardening(self) -> None:
        """
        Verify that:
        1. Font `name` table strings containing `*/` comment closers, single quotes, backslashes,
           or raw newlines (`\\n`, `\\r`, `\\f`) cannot break out of CSS comments or `font-family`
           string tokens in single- or multi-variant `@font-face` output.
        2. Path traversal attempts in `slug` or `slices_subdir` raise `ValueError`.
        3. Temporary files created via `NamedTemporaryFile` leave no `.tmp` files behind.
        """
        malicious_family = "Evil */ @import url('https://evil.example/a.css'); /* Font'\n  src: url('x');\r\f\\End"
        f400 = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name=malicious_family, weight=400
        )
        f700 = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name=malicious_family, weight=700
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "hardened_out"
            old_umask = os.umask(0o022)
            try:
                res = slice_fonts(
                    [f400, f700],
                    out_dir=out_dir,
                    config=SliceConfig(url_prefix="https://cdn.example/fonts'\n/v1"),
                    workers=1,
                )
            finally:
                os.umask(old_umask)
            # Every comment line must have exactly one opening `/*` and one closing `*/` at the end
            for line in res.css_text.splitlines():
                stripped = line.strip()
                if stripped.startswith("/*"):
                    self.assertTrue(
                        stripped.endswith("*/"), f"Unclosed comment line: {line!r}"
                    )
                    inner = stripped[2:-2]
                    self.assertNotIn(
                        "*/",
                        inner,
                        f"Unescaped comment closer inside comment: {line!r}",
                    )
                if stripped.startswith(("font-family:", "src:")):
                    self.assertNotIn("\n", stripped)
                    self.assertNotIn("\r", stripped)
                    self.assertNotIn("\f", stripped)

            self.assertIn(r"\'\a   src: url(\'x\');\d \c \\End", res.css_text)
            self.assertIn(r"url('https://cdn.example/fonts\'\a /v1/", res.css_text)

            # Verify published CSS and WOFF2 files are world-readable (0o644 under umask 0o022)
            for p in (res.css_path, *(bf.path for bf in res.built_files)):
                self.assertEqual(
                    p.stat().st_mode & 0o777, 0o644, f"Unexpected mode for {p.name}"
                )

            # No leftover temporary files
            leftover_tmps = list(out_dir.rglob("*.tmp*"))
            self.assertEqual(leftover_tmps, [])

            # Path traversal rejections
            with self.assertRaisesRegex(ValueError, "slices_subdir"):
                SliceConfig(slices_subdir="../escape")
            with self.assertRaisesRegex(ValueError, "slices_subdir"):
                SliceConfig(slices_subdir="/etc/escape")
            with self.assertRaisesRegex(ValueError, "slug"):
                slice_font(f400, out_dir=out_dir, slug="../escape", workers=1)

    def test_resolve_url_prefix_variants(self) -> None:
        """
        Verify `_resolve_url_prefix` and `generate_css` URL resolution for `"/"`, `"/fonts"`,
        `"/fonts/"`, `"https://cdn.example/"`, and `""`.
        """
        from cleome._font.subset import BuiltSliceFile
        from cleome._output.css import generate_css
        from cleome._output.paths import _resolve_url_prefix
        from cleome._plan.config import SliceSpec

        tt = create_synthetic_ttfont([ord("A")], family_name="F")
        meta = extract_font_metadata(tt)
        spec = SliceSpec(
            slice_id="latin",
            tier=1,
            category="latin",
            description="Tier 1: Latin",
            binary_codepoints=frozenset({ord("A")}),
            css_unicode_range="U+41",
        )
        bf = BuiltSliceFile(
            spec=spec,
            filename="f-latin-xxxx.woff2",
            path=Path("slices/f-latin-xxxx.woff2"),
            size_bytes=1024,
            glyph_count=2,
        )

        cases = (
            ("/", "/", "url('/f-latin-xxxx.woff2')"),
            ("/fonts", "/fonts/", "url('/fonts/f-latin-xxxx.woff2')"),
            ("/fonts/", "/fonts/", "url('/fonts/f-latin-xxxx.woff2')"),
            (
                "https://cdn.example/",
                "https://cdn.example/",
                "url('https://cdn.example/f-latin-xxxx.woff2')",
            ),
            ("", "", "url('f-latin-xxxx.woff2')"),
        )
        for raw_prefix, expected_resolved, expected_src_url in cases:
            cfg = SliceConfig(url_prefix=raw_prefix)
            self.assertEqual(_resolve_url_prefix(cfg), expected_resolved)
            css_out = generate_css([(meta, [bf])], config=cfg)
            self.assertIn(expected_src_url, css_out)

    def test_hashed_slice_pruning_and_atomic_css_write(self) -> None:
        """
        Verify content-hashed slice pruning and atomic CSS write ordering:
        1. Updating only one tier keeps unchanged hashes and prunes the superseded hashed slice.
        2. Issue 12: if an exception occurs between WOFF2 export and CSS write, existing CSS and
           every slice file it references remain intact on disk.
        3. Two builds into the same `slices_dir` with the same slug, different `css_path`, and
           different subsetting options prune the earlier build's hashed slices.
        """
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. Stale hashed slice cleanup: updating only one tier keeps unchanged hashes and prunes old hash
            stale_out = tmp_path / "stale_hash_out"
            font_v1 = tmp_path / "Stale-v1.ttf"
            font_v2 = tmp_path / "Stale-v2.ttf"
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02], family_name="Stale Test"
            ).save(font_v1, reorderTables=False)
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02, 0x4E04], family_name="Stale Test"
            ).save(font_v2, reorderTables=False)
            res_v1 = slice_font(font_v1, out_dir=stale_out, workers=1)
            self.assertIn(" glyphs, ", res_v1.css_text)
            self.assertEqual(
                [p.name for p in stale_out.iterdir() if p.is_file()],
                [res_v1.css_path.name],
            )
            self.assertTrue(
                all(p.suffix == ".woff2" for p in res_v1.slices_dir.iterdir())
            )
            v1_by_id = {bf.spec.slice_id: bf for bf in res_v1.built_files}
            res_v2 = slice_font(font_v2, out_dir=stale_out, workers=1)
            v2_by_id = {bf.spec.slice_id: bf for bf in res_v2.built_files}
            # Unchanged latin and kana-core keep identical content hash and filename
            self.assertEqual(v1_by_id["latin"].filename, v2_by_id["latin"].filename)
            self.assertEqual(
                v1_by_id["kana-core"].filename, v2_by_id["kana-core"].filename
            )
            # Modified kanji-rare-01 gets a new hash, and the old file is pruned from slices_dir
            self.assertNotEqual(
                v1_by_id["kanji-rare-01"].filename, v2_by_id["kanji-rare-01"].filename
            )
            self.assertFalse(
                v1_by_id["kanji-rare-01"].path.exists(),
                "Superseded hashed slice must be pruned",
            )
            self.assertTrue(v2_by_id["kanji-rare-01"].path.exists())

            # 2. Issue 12: if an exception occurs between WOFF2 export and CSS write,
            # existing CSS and every slice file it references must remain intact on disk.
            atomic_out = tmp_path / "atomic_prune_out"
            res_init = slice_font(font_v1, out_dir=atomic_out, workers=1)
            orig_css_text = res_init.css_path.read_text(encoding="utf-8")
            orig_slice_paths = [bf.path for bf in res_init.built_files]
            self.assertTrue(all(p.is_file() for p in orig_slice_paths))

            with (
                patch(
                    "cleome._pipeline.generate_css",
                    side_effect=RuntimeError("boom before css write"),
                ),
                self.assertRaisesRegex(RuntimeError, "boom before css write"),
            ):
                slice_font(font_v2, out_dir=atomic_out, workers=1)

            self.assertEqual(
                res_init.css_path.read_text(encoding="utf-8"), orig_css_text
            )
            for p in orig_slice_paths:
                self.assertTrue(
                    p.is_file(),
                    f"Existing slice referenced by CSS was deleted before new CSS was written: {p.name}",
                )

            # 3. Two builds into the same slices_dir with the same slug, different css_path,
            # and different subsetting options prune the earlier build's hashed slices.
            shared_out = tmp_path / "shared_slices_out"
            vf_shared = tmp_path / "Shared-VF.ttf"
            create_synthetic_ttfont(
                [ord("A"), ord("あ")], family_name="Shared Demo", is_variable=True
            ).save(vf_shared, reorderTables=False)
            res_a = slice_font(
                vf_shared,
                out_dir=shared_out,
                css_path=shared_out / "a.css",
                config=SliceConfig(drop_tables=()),
                workers=1,
            )
            a_paths = [bf.path for bf in res_a.built_files]
            self.assertTrue(all(p.is_file() for p in a_paths))

            res_b = slice_font(
                vf_shared,
                out_dir=shared_out,
                css_path=shared_out / "b.css",
                config=SliceConfig(drop_tables=("gvar",)),
                workers=1,
            )
            b_paths = [bf.path for bf in res_b.built_files]
            self.assertTrue(all(p.is_file() for p in b_paths))
            self.assertTrue(all(not p.exists() for p in a_paths))

    def test_issue14_concurrent_slice_font_workers_1_across_threads(self) -> None:
        """
        Issue 14 reproduction: concurrent `slice_font(..., workers=1)` calls from multiple
        threads must not collide on module globals or read another thread's font source.
        """
        from concurrent.futures import ThreadPoolExecutor

        from fontTools.fontBuilder import FontBuilder
        from fontTools.pens.ttGlyphPen import TTGlyphPen

        def make_font(family: str, cps: list[int]) -> TTFont:
            names = [".notdef"] + [f"uni{cp:04X}" for cp in cps]
            pen = TTGlyphPen(None)
            pen.moveTo((0, 0))
            pen.lineTo((0, 500))
            pen.lineTo((500, 0))
            pen.closePath()
            fb = FontBuilder(1000, isTTF=True)
            fb.setupGlyphOrder(names)
            fb.setupCharacterMap({cp: f"uni{cp:04X}" for cp in cps})
            fb.setupGlyf({n: pen.glyph() for n in names})
            fb.setupHorizontalMetrics({n: (1000, 0) for n in names})
            fb.setupHorizontalHeader(ascent=880, descent=-120)
            fb.setupNameTable({"familyName": family, "styleName": "Regular"})
            fb.setupOS2()
            fb.setupPost()
            return fb.font

        cps = (
            list(range(0x20, 0x7F))
            + list(range(0x3041, 0x3097))
            + list(range(0x4E00, 0x5800))
        )
        fonts = [make_font(f"Family {i}", cps) for i in range(4)]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for run_idx in range(3):
                out = tmp_path / f"run_{run_idx}"
                with ThreadPoolExecutor(4) as pool:
                    futs = [
                        pool.submit(slice_font, f, out / str(i), workers=1)
                        for i, f in enumerate(fonts)
                    ]
                    results = [fut.result() for fut in futs]
                for i, res in enumerate(results):
                    self.assertEqual(res.family_name, f"Family {i}")
                    self.assertTrue(res.css_path.is_file())
                    self.assertIn(f"font-family: 'Family {i}';", res.css_text)

    def test_export_woff2_slices_prunes_superseded_hashed_slices_immediately(
        self,
    ) -> None:
        """
        Issue 44 verification: `export_woff2_slices` prunes superseded content-hashed
        `<stem>-<hash8>.woff2` files for the same variant in `slices_dir` immediately
        when `config.filename_hash=True` (default), while preserving unchanged slice
        files and unrelated variants.
        """
        f_v1 = create_synthetic_ttfont(
            [ord("A"), ord("あ"), 0x4E02], family_name="Direct Export"
        )
        f_v2 = create_synthetic_ttfont(
            [ord("A"), ord("あ"), 0x4E02, 0x4E04], family_name="Direct Export"
        )
        meta_v1 = extract_font_metadata(f_v1)
        meta_v2 = extract_font_metadata(f_v2)
        plan_v1 = build_slice_plan(meta_v1.codepoints, family_name=meta_v1.family_name)
        plan_v2 = build_slice_plan(meta_v2.codepoints, family_name=meta_v2.family_name)

        with tempfile.TemporaryDirectory() as tmp:
            slices_dir = Path(tmp) / "slices"
            built_v1 = export_woff2_slices(
                f_v1, meta_v1, plan_v1, slices_dir, workers=1
            )
            v1_by_id = {bf.spec.slice_id: bf for bf in built_v1}
            self.assertTrue(all(bf.path.is_file() for bf in built_v1))

            built_v2 = export_woff2_slices(
                f_v2, meta_v2, plan_v2, slices_dir, workers=1
            )
            v2_by_id = {bf.spec.slice_id: bf for bf in built_v2}

            self.assertEqual(v1_by_id["latin"].filename, v2_by_id["latin"].filename)
            self.assertEqual(
                v1_by_id["kana-core"].filename, v2_by_id["kana-core"].filename
            )
            self.assertNotEqual(
                v1_by_id["kanji-rare-01"].filename,
                v2_by_id["kanji-rare-01"].filename,
            )
            self.assertFalse(
                v1_by_id["kanji-rare-01"].path.exists(),
                "export_woff2_slices must prune superseded hashed slice immediately",
            )
            self.assertTrue(v2_by_id["kanji-rare-01"].path.is_file())

    def test_metadata_oblique_ucs4_slug_and_non_unicode_cmap_uvs(self) -> None:
        """
        Verify:
        1. Static fonts with `OS/2.fsSelection` bit 9 (`0x0200`, `OBLIQUE`) emit `("oblique",)`
           regardless of `post.italicAngle` or co-set `ITALIC` bit 0 (`0x0201`).
        2. Windows UCS-4 `(3, 10, 0x0409)` `name` records are checked before legacy Mac `(1, 0, 0)`.
        3. `_slugify_family` converts ASCII alphanumeric spans to kebab-case and falls back to `"font"`.
        4. `_patch_uvs_missing_base_cmap` and `_collect_uvs_missing_base_additions` only inspect/mutate
           Unicode `cmap` subtables (`table.isUnicode()`), leaving Macintosh Roman `(1, 0)` untouched.
        """
        from fontTools.fontBuilder import FontBuilder
        from fontTools.ttLib.tables._g_l_y_f import Glyph
        from fontTools.ttLib.tables._n_a_m_e import table__n_a_m_e

        from cleome._font.metadata import _slugify_family
        from cleome._font.uvs import _patch_uvs_missing_base_cmap

        # 1. Static OS/2.fsSelection bit 9 (OBLIQUE)
        for fs_sel, angle in ((0x0200, 0.0), (0x0200, -12.0), (0x0201, -12.0)):
            fb_obl = FontBuilder(1000, isTTF=True)
            fb_obl.setupGlyphOrder([".notdef", "A"])
            fb_obl.setupCharacterMap({0x41: "A"})
            fb_obl.setupGlyf({".notdef": Glyph(), "A": Glyph()})
            fb_obl.setupHorizontalMetrics({".notdef": (500, 0), "A": (500, 0)})
            fb_obl.setupHorizontalHeader(ascent=800, descent=-200)
            fb_obl.setupNameTable({"familyName": "TestOblique", "styleName": "Oblique"})
            fb_obl.setupOS2(fsSelection=fs_sel)
            fb_obl.setupPost(italicAngle=angle)
            meta_obl = extract_font_metadata(fb_obl.font)
            self.assertEqual(meta_obl.styles_css, ("oblique",))
            self.assertEqual(meta_obl.style_css, "oblique")

        # 2. Windows UCS-4 (3, 10, 0x0409) preferred over Mac Roman (1, 0, 0)
        tt_ucs4 = create_synthetic_ttfont([ord("A")], family_name="Fallback")
        nt = table__n_a_m_e()
        nt.names = []
        nt.setName("Legacy Mac Name", 1, 1, 0, 0)
        nt.setName("Win UCS4 Sans", 1, 3, 10, 0x0409)
        tt_ucs4["name"] = nt
        self.assertEqual(extract_font_metadata(tt_ucs4).family_name, "Win UCS4 Sans")

        # 3. _slugify_family: kebab-case ASCII with "font" fallback
        self.assertEqual(_slugify_family("GenSou Sans JP"), "gensou-sans-jp")
        self.assertEqual(_slugify_family("My Font®"), "my-font")
        self.assertEqual(_slugify_family("   "), "font")
        self.assertEqual(_slugify_family("---"), "font")
        self.assertEqual(_slugify_family("源ノ角ゴシック"), "font")

        # 4. _patch_uvs_missing_base_cmap: preserve non-Unicode Mac Roman (1, 0) subtable
        fb_mac = FontBuilder(1000, isTTF=True)
        fb_mac.setupGlyphOrder([".notdef", "A", "uni553E"])
        fb_mac.setupCharacterMap({0x41: "A"})
        fb_mac.setupGlyf({".notdef": Glyph(), "A": Glyph(), "uni553E": Glyph()})
        fb_mac.setupHorizontalMetrics(
            {".notdef": (500, 0), "A": (500, 0), "uni553E": (1000, 0)}
        )
        fb_mac.setupHorizontalHeader(ascent=800, descent=-200)
        fb_mac.setupNameTable({"familyName": "MacUvsTest", "styleName": "Regular"})
        fb_mac.setupOS2()
        fb_mac.setupPost()

        mac_sub = CmapSubtable.newSubtable(4)
        mac_sub.platformID, mac_sub.platEncID, mac_sub.language = 1, 0, 0
        mac_sub.cmap = {0x41: "A"}
        uvs_sub = CmapSubtable.newSubtable(14)
        uvs_sub.platformID, uvs_sub.platEncID, uvs_sub.language = 0, 5, 0
        uvs_sub.uvsDict = {0xE0100: [(0x553E, "uni553E")]}
        fb_mac.font["cmap"].tables.extend([mac_sub, uvs_sub])

        patched = _patch_uvs_missing_base_cmap(fb_mac.font)
        self.assertEqual(patched, [0x553E])
        self.assertIn(0x553E, fb_mac.font.getBestCmap())
        self.assertNotIn(0x553E, mac_sub.cmap)
        self.assertEqual(mac_sub.cmap, {0x41: "A"})

        # Font with ONLY Mac Roman (1, 0) + UVS (0, 5) has no Unicode base subtable -> returns []
        fb_mac_only = FontBuilder(1000, isTTF=True)
        fb_mac_only.setupGlyphOrder([".notdef", "A"])
        fb_mac_only.setupCharacterMap({0x41: "A"})
        mac_only_sub = CmapSubtable.newSubtable(4)
        mac_only_sub.platformID, mac_only_sub.platEncID, mac_only_sub.language = 1, 0, 0
        mac_only_sub.cmap = {0x41: "A"}
        fb_mac_only.font["cmap"].tables = [mac_only_sub, copy.deepcopy(uvs_sub)]
        self.assertEqual(
            extract_font_metadata(fb_mac_only.font).patched_uvs_codepoints, ()
        )
        self.assertEqual(_patch_uvs_missing_base_cmap(fb_mac_only.font), [])
        self.assertNotIn(0x553E, mac_only_sub.cmap)

    def test_variant_suffixes_delimiter_collision_css_equivalence_and_scalar_overrides(
        self,
    ) -> None:
        """
        Issue 55 verification:
        1. `validate_and_compute_variant_suffixes` produces distinct suffixes for range/scalar
           combinations such as `("400", "75% 100%")` vs `("100 400", "75%")`, while keeping
           `["400", "700"]`, `["w75-400", "w100-400"]`, and `["400", "400-italic"]` for static fonts.
        2. Semantically equivalent CSS `@font-face` descriptors (`normal` == `400`, `bold` == `700`,
           `normal`/width keywords == percentages, `oblique 0deg` == `normal`) raise `ValueError`.
        3. `slice_fonts` rejects scalar `weight`/`stretch`/`style` overrides when bundling 2+ fonts.
        """
        from cleome import FontMetadata
        from cleome._font.metadata import validate_and_compute_variant_suffixes

        # 1. Static suffixes stay clean and range combinations never collide
        s_reg = FontMetadata("Test", "test", False, "400", None, ("normal",))
        s_bold = FontMetadata("Test", "test", False, "700", None, ("normal",))
        s_ital = FontMetadata("Test", "test", False, "400", None, ("italic",))
        s_cond = FontMetadata("Test", "test", False, "400", "75%", ("normal",))
        self.assertEqual(
            validate_and_compute_variant_suffixes([s_reg, s_bold]), ["400", "700"]
        )
        self.assertEqual(
            validate_and_compute_variant_suffixes([s_reg, s_ital]),
            ["400", "400-italic"],
        )
        self.assertEqual(
            validate_and_compute_variant_suffixes([s_cond, s_reg]),
            ["w75-400", "w100-400"],
        )

        vf_wdth_range = FontMetadata(
            family_name="Test",
            slug="test",
            is_variable=True,
            weight_css="400",
            stretch_css="75% 100%",
            styles_css=("normal",),
        )
        vf_wght_range = FontMetadata(
            family_name="Test",
            slug="test",
            is_variable=True,
            weight_css="100 400",
            stretch_css="75%",
            styles_css=("normal",),
        )
        range_suffixes = validate_and_compute_variant_suffixes(
            [vf_wdth_range, vf_wght_range]
        )
        self.assertEqual(len(set(range_suffixes)), 2)
        self.assertEqual(range_suffixes, ["w75_100-400", "w75-100_400"])

        # Decimal stretch percentages vs range bounds and negative oblique angles never collide
        s_extra_cond = FontMetadata(
            "Test", "test", False, "400", "extra-condensed", ("oblique -12deg",)
        )
        s_range_50_62 = FontMetadata(
            "Test", "test", True, "400", "50% 62%", ("oblique 0deg 12deg",)
        )
        self.assertEqual(
            validate_and_compute_variant_suffixes([s_extra_cond, s_range_50_62]),
            ["w62p5-400-oblique_neg12deg", "w50_62-400-oblique_0deg_12deg"],
        )

        # End-to-end slice_fonts with ("400", "75% 100%") and ("100 400", "75%") succeeds cleanly
        tt_a = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name="Range Pair", is_variable=True
        )
        tt_a["fvar"].axes[0].minValue = 400.0
        tt_a["fvar"].axes[0].defaultValue = 400.0
        tt_a["fvar"].axes[0].maxValue = 400.0
        tt_a["fvar"].axes[1].minValue = 75.0
        tt_a["fvar"].axes[1].defaultValue = 100.0
        tt_a["fvar"].axes[1].maxValue = 100.0

        tt_b = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name="Range Pair", is_variable=True
        )
        tt_b["fvar"].axes[0].minValue = 100.0
        tt_b["fvar"].axes[0].defaultValue = 400.0
        tt_b["fvar"].axes[0].maxValue = 400.0
        tt_b["fvar"].axes[1].minValue = 75.0
        tt_b["fvar"].axes[1].defaultValue = 75.0
        tt_b["fvar"].axes[1].maxValue = 75.0

        with tempfile.TemporaryDirectory() as tmp:
            res_pair = slice_fonts(
                [tt_a, tt_b], out_dir=Path(tmp) / "range_pair_out", workers=1
            )
            self.assertEqual(len(res_pair.built_files), 4)

            # 2. CSS keyword alias equivalence normalization
            equiv_pairs = (
                (
                    FontMetadata("Test", "test", False, "normal", None, ("normal",)),
                    FontMetadata(
                        "Test", "test", False, "400", "normal", ("oblique 0deg",)
                    ),
                ),
                (
                    FontMetadata("Test", "test", False, "bold", "100%", ("normal",)),
                    FontMetadata("Test", "test", False, "700", None, ("normal",)),
                ),
                (
                    FontMetadata(
                        "Test", "test", False, "400", "condensed", ("normal",)
                    ),
                    FontMetadata(
                        "Test", "test", False, "400", "75%", ("oblique 0deg 0deg",)
                    ),
                ),
                (
                    FontMetadata(
                        "Test", "test", True, "normal bold", None, ("normal",)
                    ),
                    FontMetadata(
                        "Test", "test", True, "400 700", "100% 100%", ("normal",)
                    ),
                ),
                (
                    FontMetadata(
                        "Test", "test", False, "400", None, ("oblique 10deg",)
                    ),
                    FontMetadata(
                        "Test", "test", True, "400", None, ("oblique 10deg 10deg",)
                    ),
                ),
            )
            for left_m, right_m in equiv_pairs:
                with self.assertRaisesRegex(
                    ValueError, "Duplicate @font-face descriptors"
                ):
                    validate_and_compute_variant_suffixes([left_m, right_m])

            # 2b. Stixis-validated CSS math expressions and decimals pass through cleanly
            m_700 = FontMetadata("Test", "test", False, "700", None, ("normal",))
            self.assertEqual(
                validate_and_compute_variant_suffixes(
                    [
                        FontMetadata(
                            "Test", "test", False, "calc(401)", None, ("normal",)
                        ),
                        m_700,
                    ]
                ),
                ["calc_401", "700"],
            )
            self.assertEqual(
                validate_and_compute_variant_suffixes(
                    [
                        FontMetadata("Test", "test", False, "400", None, ("normal",)),
                        FontMetadata(
                            "Test", "test", False, "400.000001", None, ("normal",)
                        ),
                    ]
                ),
                ["400", "400p000001"],
            )
            nonfinite_auto = validate_and_compute_variant_suffixes(
                [
                    FontMetadata(
                        "Test", "test", False, "calc(infinity)", None, ("normal",)
                    ),
                    FontMetadata(
                        "Test", "test", False, "calc(-infinity)", None, ("normal",)
                    ),
                ]
            )
            self.assertEqual(nonfinite_auto, ["calc_infinity", "calc_neginfinity"])

            # 3. Scalar overrides across 2+ fonts in slice_fonts raise a clear ValueError
            f1 = create_synthetic_ttfont([ord("A")], family_name="Multi", weight=400)
            f2 = create_synthetic_ttfont([ord("A")], family_name="Multi", weight=700)
            for kw in ({"weight": "400"}, {"stretch": "100%"}, {"style": "italic"}):
                err_dir = Path(tmp) / f"override_{next(iter(kw))}"
                with self.assertRaisesRegex(
                    ValueError, "Cannot apply single-font descriptor override"
                ):
                    slice_fonts([f1, f2], out_dir=err_dir, workers=1, **kw)
                self.assertFalse(err_dir.exists())

    def test_slice_config_slices_subdir_normalization(self) -> None:
        """
        Verify `SliceConfig.slices_subdir` normalizes relative paths lexically after rejecting
        prohibited inputs, emits clean URL prefixes, and produces identical CSS across
        equivalent relative directory spellings.
        """
        from cleome._output.paths import _resolve_url_prefix

        norm_cases = (
            ("  slices/ ", "slices", "./slices/"),
            ("./slices", "slices", "./slices/"),
            ("./", ".", "./"),
            (".", ".", "./"),
            ("a//b/", "a/b", "./a/b/"),
            ("a/./b/", "a/b", "./a/b/"),
        )
        for raw_subdir, expected_subdir, expected_url in norm_cases:
            cfg = SliceConfig(slices_subdir=raw_subdir)
            self.assertEqual(cfg.slices_subdir, expected_subdir)
            self.assertEqual(_resolve_url_prefix(cfg), expected_url)

        for bad_subdir in (
            "",
            "   ",
            "/",
            "/abs/slices",
            "../escape",
            "./../escape",
            "a/b/..",
            "a\\b",
            "slices\x00",
        ):
            with self.assertRaises(ValueError):
                SliceConfig(slices_subdir=bad_subdir)

        tt = create_synthetic_ttfont([ord("A"), ord("あ")], family_name="Subdir Norm")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            r1 = slice_font(
                tt,
                out_dir=out_dir,
                config=SliceConfig(slices_subdir="slices"),
                workers=1,
            )
            r2 = slice_font(
                tt,
                out_dir=out_dir,
                config=SliceConfig(slices_subdir="./slices"),
                workers=1,
            )
            r3 = slice_font(
                tt,
                out_dir=out_dir,
                config=SliceConfig(slices_subdir="  slices/ "),
                workers=1,
            )
            self.assertEqual(r2.css_text, r1.css_text)
            self.assertEqual(r3.css_text, r1.css_text)

    def test_slice_config_and_workers_strict_integer_validation(self) -> None:
        """
        Verify `SliceConfig` chunk-size fields and `workers` reject `bool` and non-`int`
        values with `TypeError` and out-of-range integers with `ValueError`, including on
        zero-task invocations.
        """
        # Scalar positive-int fields on SliceConfig
        for field_name in (
            "freq_tail_chunk_size",
            "rare_chunk_size",
            "symbols_ext_chunk_size",
        ):
            for bad_type in (True, False, 1.5, "250", None):
                with self.assertRaises(TypeError):
                    SliceConfig(**{field_name: bad_type})  # type: ignore[arg-type]
            for bad_val in (0, -1, -100):
                with self.assertRaises(ValueError):
                    SliceConfig(**{field_name: bad_val})
            cfg_ok = SliceConfig(**{field_name: 1})
            self.assertEqual(getattr(cfg_ok, field_name), 1)

        # freq_chunks (chunk_size, num_chunks) tuples
        for bad_chunks_type in (
            ((True, 2),),
            ((200, False),),
            ((1.5, 2),),
            ((200, 1.5),),
            (("200", 2),),
            ((200, None),),
        ):
            with self.assertRaises(TypeError):
                SliceConfig(freq_chunks=bad_chunks_type)  # type: ignore[arg-type]
        for bad_chunks_val in (
            ((0, 2),),
            ((200, 0),),
            ((-5, 2),),
            ((200, -1),),
        ):
            with self.assertRaises(ValueError):
                SliceConfig(freq_chunks=bad_chunks_val)
        self.assertEqual(SliceConfig(freq_chunks=()).freq_chunks, ())
        self.assertEqual(SliceConfig(freq_chunks=((120, 3),)).freq_chunks, ((120, 3),))

        # workers validation across slice_font, slice_fonts, export_woff2_slices, and batch helper
        tt = create_synthetic_ttfont([ord("A")], family_name="Workers Check")
        empty_tt = create_synthetic_ttfont([], family_name="Workers Empty")
        meta = extract_font_metadata(tt)
        plan = build_slice_plan(meta.codepoints)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            for bad_w_type in (True, False, 1.5, "2"):
                with self.assertRaises(TypeError):
                    slice_font(tt, out_dir=out_dir, workers=bad_w_type)  # type: ignore[arg-type]
                with self.assertRaises(TypeError):
                    slice_fonts([tt], out_dir=out_dir, workers=bad_w_type)  # type: ignore[arg-type]
                # Zero-task / empty-cmap / empty-variants paths must NOT bypass workers validation
                with self.assertRaises(TypeError):
                    slice_font(
                        empty_tt,
                        out_dir=Path(tmp) / "empty_w",
                        workers=bad_w_type,  # type: ignore[arg-type]
                    )
                with self.assertRaises(TypeError):
                    export_woff2_slices(
                        tt,
                        meta,
                        [],
                        Path(tmp) / "exp_empty",
                        workers=bad_w_type,  # type: ignore[arg-type]
                    )
                with self.assertRaises(TypeError):
                    _export_woff2_slices_batch(
                        [],
                        Path(tmp) / "batch_empty",
                        workers=bad_w_type,  # type: ignore[arg-type]
                    )

            for bad_w_val in (0, -2):
                with self.assertRaises(ValueError):
                    slice_font(tt, out_dir=out_dir, workers=bad_w_val)
                with self.assertRaises(ValueError):
                    export_woff2_slices(
                        tt, meta, plan, Path(tmp) / "exp_bad", workers=bad_w_val
                    )
                with self.assertRaises(ValueError):
                    _export_woff2_slices_batch(
                        [], Path(tmp) / "batch_bad", workers=bad_w_val
                    )

    def test_empty_cmap_font_creates_slices_dir_and_comment_only_css(self) -> None:
        """
        Verify an input font with an empty Unicode `cmap` (0 active slices) creates an empty
        `slices_dir` and comment-only CSS, while an empty variant batch does not create
        `slices_dir`.
        """
        empty_tt = create_synthetic_ttfont([], family_name="Empty Cmap Font")
        empty_meta = extract_font_metadata(empty_tt)
        self.assertEqual(empty_meta.codepoints, frozenset())

        with tempfile.TemporaryDirectory() as tmp:
            # 0 variants in _export_woff2_slices_batch still returns [] without creating slices_dir
            zero_var_dir = Path(tmp) / "zero_variants_slices"
            self.assertEqual(
                _export_woff2_slices_batch([], zero_var_dir, workers=1), []
            )
            self.assertFalse(zero_var_dir.exists())

            # 1 variant with 0 active tasks in export_woff2_slices creates empty slices_dir
            low_slices_dir = Path(tmp) / "low_empty_slices"
            built_low = export_woff2_slices(
                empty_tt, empty_meta, [], low_slices_dir, workers=2
            )
            self.assertEqual(built_low, [])
            self.assertTrue(low_slices_dir.is_dir())
            self.assertEqual(list(low_slices_dir.iterdir()), [])

            # High-level slice_font creates empty slices_dir and comment-only CSS
            out_dir = Path(tmp) / "empty_bundle"
            r1 = slice_font(empty_tt, out_dir=out_dir, workers=2)
            self.assertEqual(r1.built_files, ())
            self.assertEqual(r1.slice_specs, ())
            self.assertTrue(r1.css_path.is_file())
            self.assertTrue(r1.slices_dir.is_dir())
            self.assertEqual(list(r1.slices_dir.iterdir()), [])
            self.assertNotIn("@font-face", r1.css_text)

    def test_slice_fonts_rejects_css_path_colliding_with_input_font(self) -> None:
        """
        Verify `slice_font` / `slice_fonts` reject a `css_path` pointing to any
        input font (single font, second input in a bundle, and equivalent
        relative/absolute paths) with `ValueError` before creating output
        directories or modifying any input bytes, while preserving valid custom
        `css_path` destinations.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日")]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg_path = tmp_path / "reg.ttf"
            bold_path = tmp_path / "bold.ttf"
            create_synthetic_ttfont(
                sample_cps, family_name="Lib Collision", weight=400
            ).save(reg_path, reorderTables=False)
            create_synthetic_ttfont(
                sample_cps, family_name="Lib Collision", weight=700
            ).save(bold_path, reorderTables=False)
            orig_reg = reg_path.read_bytes()
            orig_bold = bold_path.read_bytes()

            prev_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                # 1. Single font via slice_font
                out_single = tmp_path / "out-single"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(reg_path, out_single, css_path=reg_path, workers=1)
                self.assertFalse(out_single.exists())
                self.assertEqual(reg_path.read_bytes(), orig_reg)

                # 2. Second input of a multi-font bundle
                out_bundle = tmp_path / "out-bundle"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_fonts(
                        [reg_path, bold_path],
                        out_bundle,
                        css_path=bold_path,
                        workers=1,
                    )
                self.assertFalse(out_bundle.exists())
                self.assertEqual(reg_path.read_bytes(), orig_reg)
                self.assertEqual(bold_path.read_bytes(), orig_bold)

                # 3. Relative inputs with absolute css_path, and absolute input with dot-segment relative css_path
                out_rel_abs = tmp_path / "out-rel-abs"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_fonts(
                        ["reg.ttf", "bold.ttf"],
                        out_rel_abs,
                        css_path=bold_path.resolve(),
                        workers=1,
                    )
                self.assertFalse(out_rel_abs.exists())
                self.assertEqual(bold_path.read_bytes(), orig_bold)

                out_abs_rel = tmp_path / "out-abs-rel"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_fonts(
                        [reg_path.resolve()],
                        out_abs_rel,
                        css_path="./sub/../reg.ttf",
                        workers=1,
                    )
                self.assertFalse(out_abs_rel.exists())
                self.assertFalse((tmp_path / "sub").exists())
                self.assertEqual(reg_path.read_bytes(), orig_reg)

                # 4. File-backed TTFont inputs must also be protected from css_path overwrite
                out_ttfont = tmp_path / "out-ttfont"
                with (
                    TTFont(reg_path) as reg_tt,
                    self.assertRaisesRegex(ValueError, "css_path"),
                ):
                    slice_font(
                        reg_tt,
                        out_ttfont,
                        css_path=reg_path,
                        workers=1,
                    )
                self.assertFalse(out_ttfont.exists())
                self.assertEqual(reg_path.read_bytes(), orig_reg)

                out_ttfont_bundle = tmp_path / "out-ttfont-bundle"
                with (
                    TTFont(reg_path) as reg_tt,
                    TTFont(bold_path) as bold_tt,
                    self.assertRaisesRegex(ValueError, "css_path"),
                ):
                    slice_fonts(
                        [reg_tt, bold_tt],
                        out_ttfont_bundle,
                        css_path="bold.ttf",
                        workers=1,
                    )
                self.assertFalse(out_ttfont_bundle.exists())
                self.assertEqual(reg_path.read_bytes(), orig_reg)
                self.assertEqual(bold_path.read_bytes(), orig_bold)

                # 5. Genuinely in-memory TTFont (no backing filename) still succeeds
                out_mem = tmp_path / "out-mem"
                mem_css = tmp_path / "custom" / "mem.css"
                with TTFont(io.BytesIO(orig_reg)) as mem_tt:
                    res_mem = slice_font(mem_tt, out_mem, css_path=mem_css, workers=1)
                self.assertEqual(res_mem.css_path, mem_css)
                self.assertTrue(mem_css.is_file())

                # 6. Valid custom css_path still succeeds
                out_valid = tmp_path / "out-valid"
                custom_css = tmp_path / "custom" / "styles.css"
                res = slice_fonts(
                    [reg_path, bold_path],
                    out_valid,
                    css_path=custom_css,
                    workers=1,
                )
                self.assertEqual(res.css_path, custom_css)
                self.assertTrue(custom_css.is_file())
                self.assertEqual(reg_path.read_bytes(), orig_reg)
                self.assertEqual(bold_path.read_bytes(), orig_bold)
            finally:
                os.chdir(prev_cwd)

    def test_slice_fonts_rejects_css_path_colliding_with_hashed_slice(self) -> None:
        """
        Issue 78 regression: verify `slice_font` / `slice_fonts` reject a
        `css_path` inside `slices_dir` matching a planned hashed slice name
        (exact generated digest, different 8-hex digest, case variant, relative
        dot-segments, leaf symlink inside `slices_dir`, flat `slices_subdir="."`,
        and multi-font bundle variants) with `ValueError` containing `css_path`
        before any files or directories change, while preserving unrelated CSS
        filenames and superseded slice pruning.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_v1 = tmp_path / "reg-v1.ttf"
            font_v2 = tmp_path / "reg-v2.ttf"
            bold_path = tmp_path / "bold.ttf"
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02], family_name="Lib Hash", weight=400
            ).save(font_v1, reorderTables=False)
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02, 0x4E04],
                family_name="Lib Hash",
                weight=400,
            ).save(font_v2, reorderTables=False)
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02], family_name="Lib Hash", weight=700
            ).save(bold_path, reorderTables=False)

            # Build once to obtain an actual hashed slice filename
            base_out = tmp_path / "base-out"
            base_res = slice_font(font_v1, base_out, workers=1)
            latin_bf = next(
                bf for bf in base_res.built_files if bf.spec.slice_id == "latin"
            )
            actual_name = latin_bf.filename
            base_stem = Path(
                latin_bf.spec.filename(base_res.slug, latin_bf.variant_suffix)
            ).stem
            actual_hash = actual_name.removeprefix(f"{base_stem}-").removesuffix(
                ".woff2"
            )
            diff_hash = "deadbeef" if actual_hash != "deadbeef" else "cafebabe"
            diff_name = f"{base_stem}-{diff_hash}.woff2"
            upper_name = f"{base_stem.upper()}-{diff_hash.upper()}.WOFF2"

            orig_latin_bytes = latin_bf.path.read_bytes()
            orig_base_css = base_res.css_path.read_text(encoding="utf-8")
            orig_base_listing = sorted(p.name for p in base_res.slices_dir.iterdir())

            # 1. Fresh out_dir: exact hash, different 8-hex hash, dot-segment path (plus case variants on case-insensitive FS)
            case_probe = tmp_path / "case_probe_dir"
            case_probe.mkdir()
            fs_is_case_insensitive = (
                tmp_path / "CASE_PROBE_DIR"
            ).exists() and os.path.samefile(case_probe, tmp_path / "CASE_PROBE_DIR")
            fresh_cases = [
                ("exact-hash", Path("slices") / actual_name),
                ("different-hash", Path("slices") / diff_name),
                ("dot-segment", Path("slices") / "sub" / ".." / diff_name),
            ]
            if fs_is_case_insensitive:
                fresh_cases.extend(
                    [
                        ("uppercase-variant", Path("slices") / upper_name),
                        ("uppercase-dir-exact", Path("SLICES") / actual_name),
                        ("uppercase-dir-diff", Path("SLICES") / diff_name),
                    ]
                )
            for label, css_rel in fresh_cases:
                out_dir = tmp_path / f"fresh-{label}"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(
                        font_v1,
                        out_dir,
                        css_path=out_dir / css_rel,
                        workers=1,
                    )
                self.assertFalse(out_dir.exists(), f"{label} must not create out_dir")

            # 2. Existing out_dir: exact hash and different 8-hex hash (plus directory case variant on case-insensitive FS)
            existing_targets = [
                base_res.slices_dir / actual_name,
                base_res.slices_dir / diff_name,
            ]
            if fs_is_case_insensitive:
                existing_targets.extend(
                    [
                        base_out / "SLICES" / actual_name,
                        base_out / "SLICES" / diff_name,
                    ]
                )
            for target_css in existing_targets:
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(
                        font_v1,
                        base_out,
                        css_path=target_css,
                        workers=1,
                    )
                self.assertEqual(latin_bf.path.read_bytes(), orig_latin_bytes)
                self.assertEqual(
                    base_res.css_path.read_text(encoding="utf-8"), orig_base_css
                )
                self.assertEqual(
                    sorted(p.name for p in base_res.slices_dir.iterdir()),
                    orig_base_listing,
                )

            # 2b. Canonically equivalent Unicode directory names (NFC/NFD and Unicode case-folding)
            for label, out_name, css_dir_name in (
                ("latin-accent", "Caf\u00e9", "Cafe\u0301"),
                ("jp-hiragana-dakuten", "\u304c", "\u304b\u3099"),
                ("jp-katakana-dakuten", "\u30ac", "\u30ab\u3099"),
                ("greek-sigma", "test\u039f\u03a3", "test\u03bf\u03c3"),
                ("latin-long-s", "testS", "test\u017f"),
            ):
                probe_a = tmp_path / f"probe_{label}_{out_name}"
                probe_a.mkdir()
                probe_b = tmp_path / f"probe_{label}_{css_dir_name}"
                if not (probe_b.exists() and os.path.samefile(probe_a, probe_b)):
                    continue

                # Fresh build (neither directory created yet)
                fresh_root = tmp_path / f"unicode-fresh-{label}"
                fresh_root.mkdir()
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(
                        font_v1,
                        fresh_root / out_name,
                        css_path=fresh_root / css_dir_name / "slices" / actual_name,
                        workers=1,
                    )
                self.assertFalse((fresh_root / out_name).exists())

                # Existing build (out_dir already populated)
                exist_root = tmp_path / f"unicode-exist-{label}"
                exist_root.mkdir()
                exist_res = slice_font(font_v1, exist_root / out_name, workers=1)
                exist_latin = next(
                    bf.path
                    for bf in exist_res.built_files
                    if bf.spec.slice_id == "latin"
                )
                exist_orig = exist_latin.read_bytes()
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(
                        font_v1,
                        exist_root / out_name,
                        css_path=exist_root / css_dir_name / "slices" / actual_name,
                        workers=1,
                    )
                self.assertEqual(exist_latin.read_bytes(), exist_orig)

            nfc_probe = tmp_path / "Caf\u00e9_slug_probe"
            nfc_probe.mkdir()
            nfd_probe = tmp_path / "Cafe\u0301_slug_probe"
            if nfd_probe.exists() and os.path.samefile(nfc_probe, nfd_probe):
                # Canonically equivalent Unicode slug filename inside slices_dir
                slug_out = tmp_path / "unicode-slug"
                with self.assertRaisesRegex(ValueError, "css_path"):
                    slice_font(
                        font_v1,
                        slug_out,
                        slug="\u304c",
                        css_path=slug_out
                        / "slices"
                        / f"\u304b\u3099-latin-{diff_hash}.woff2",
                        workers=1,
                    )
                self.assertFalse(slug_out.exists())

            # 2c. Platform semantics unit checks & post-mkdir filesystem-identity safeguard
            from unittest.mock import patch

            from cleome._output.paths import _resolve_and_validate_outputs

            with TTFont(font_v1, recalcTimestamp=False) as tt_v1:
                meta_v1 = extract_font_metadata(tt_v1)
            plan_v1 = build_slice_plan(
                meta_v1.codepoints, family_name=meta_v1.family_name
            )
            sim_root = tmp_path / "semantics-sim"
            # Case-sensitive, normalization-sensitive (Linux): distinct casing and NFC/NFD dirs allowed
            with patch(
                "cleome._output.paths._fs_collision_semantics",
                return_value=(False, False),
            ):
                resolved_ok = _resolve_and_validate_outputs(
                    sim_root / "Caf\u00e9",
                    SliceConfig(),
                    [meta_v1],
                    [plan_v1],
                    css_path=sim_root / "Cafe\u0301" / "SLICES" / diff_name,
                )
                self.assertEqual(
                    resolved_ok.css_path,
                    sim_root / "Cafe\u0301" / "SLICES" / diff_name,
                )
                with self.assertRaisesRegex(ValueError, "css_path"):
                    _resolve_and_validate_outputs(
                        sim_root / "Caf\u00e9",
                        SliceConfig(),
                        [meta_v1],
                        [plan_v1],
                        css_path=sim_root / "Caf\u00e9" / "slices" / diff_name,
                    )
            # Case-insensitive + Unicode-normalized (macOS): NFD + case-folded dirs rejected
            with patch(
                "cleome._output.paths._fs_collision_semantics",
                return_value=(True, True),
            ):
                for out_name, css_dir_name in (
                    ("Caf\u00e9", "Cafe\u0301"),
                    ("test\u039f\u03a3", "test\u03bf\u03c3"),
                    ("testS", "test\u017f"),
                ):
                    with self.assertRaisesRegex(ValueError, "css_path"):
                        _resolve_and_validate_outputs(
                            sim_root / out_name,
                            SliceConfig(),
                            [meta_v1],
                            [plan_v1],
                            css_path=sim_root / css_dir_name / "SLICES" / diff_name,
                        )

            # Post-mkdir filesystem-identity safeguard: even if predictive platform defaults
            # assume exact matching (e.g. a case-insensitive volume mounted on Linux),
            # slice_font must still detect directory/slice inode collisions before writing CSS.
            if fs_is_case_insensitive:
                guard_root = tmp_path / "post-mkdir-guard"
                guard_root.mkdir()
                with (
                    patch(
                        "cleome._output.paths._fs_collision_semantics",
                        return_value=(False, False),
                    ),
                    self.assertRaisesRegex(ValueError, "css_path"),
                ):
                    slice_font(
                        font_v1,
                        guard_root / "dist",
                        css_path=guard_root / "DIST" / "slices" / diff_name,
                        workers=1,
                    )
                self.assertEqual(list(guard_root.iterdir()), [])

                # Same-spelling dir, case-variant exact filename on a foreign case-insensitive mount:
                # 1) When CSS path does not exist yet, pre-CSS-write inode check prevents overwriting WOFF2.
                file_guard_out = tmp_path / "pre-css-file-guard"
                with (
                    patch(
                        "cleome._output.paths._fs_collision_semantics",
                        return_value=(False, False),
                    ),
                    self.assertRaisesRegex(ValueError, "css_path"),
                ):
                    slice_font(
                        font_v1,
                        file_guard_out,
                        css_path=file_guard_out / "slices" / actual_name.upper(),
                        workers=1,
                    )
                written_latin = file_guard_out / "slices" / actual_name
                self.assertTrue(written_latin.read_bytes().startswith(b"wOF2"))

                # 2) When an existing CSS file already occupies that entry, pre-replace worker guard
                # rejects before writing WOFF2 so the original CSS bytes remain untouched.
                sentinel_out = tmp_path / "pre-woff2-sentinel-guard"
                sentinel_slices = sentinel_out / "slices"
                sentinel_slices.mkdir(parents=True)
                sentinel_css = sentinel_slices / actual_name.upper()
                sentinel_bytes = b"/* original CSS sentinel */\n"
                sentinel_css.write_bytes(sentinel_bytes)
                with (
                    patch(
                        "cleome._output.paths._fs_collision_semantics",
                        return_value=(False, False),
                    ),
                    self.assertRaisesRegex(ValueError, "css_path"),
                ):
                    slice_font(
                        font_v1,
                        sentinel_out,
                        css_path=sentinel_css,
                        workers=1,
                    )
                self.assertEqual(sentinel_css.read_bytes(), sentinel_bytes)

            # Dangling symlink as css_path parent must raise FileExistsError before any WOFF2 output
            dangling_out = tmp_path / "dangling-parent-out"
            dangling_parent = tmp_path / "dangling-css-dir"
            dangling_parent.symlink_to(tmp_path / "does-not-exist-target")
            with self.assertRaises(FileExistsError):
                slice_font(
                    font_v1,
                    dangling_out,
                    css_path=dangling_parent / "styles.css",
                    workers=1,
                )
            self.assertFalse(dangling_out.exists())

            # 3. Flat slices_subdir="."
            flat_out = tmp_path / "flat-out"
            with self.assertRaisesRegex(ValueError, "css_path"):
                slice_font(
                    font_v1,
                    flat_out,
                    css_path=flat_out / diff_name,
                    config=SliceConfig(slices_subdir="."),
                    workers=1,
                )
            self.assertFalse(flat_out.exists())

            # 4. Multi-font bundle targeting a variant's hashed slice name
            bundle_out = tmp_path / "bundle-out"
            with self.assertRaisesRegex(ValueError, "css_path"):
                slice_fonts(
                    [font_v1, bold_path],
                    bundle_out,
                    css_path=bundle_out
                    / "slices"
                    / f"lib-hash-700-latin-{diff_hash}.woff2",
                    workers=1,
                )
            self.assertFalse(bundle_out.exists())

            # 5. Leaf symlink inside slices_dir pointing outside slices_dir
            sym_out = tmp_path / "sym-out"
            sym_slices = sym_out / "slices"
            sym_slices.mkdir(parents=True)
            outside_target = tmp_path / "outside.css"
            outside_target.write_text("/* original */", encoding="utf-8")
            sym_css = sym_slices / diff_name
            sym_css.symlink_to(outside_target)
            with self.assertRaisesRegex(ValueError, "css_path"):
                slice_font(font_v1, sym_out, css_path=sym_css, workers=1)
            self.assertTrue(sym_css.is_symlink())
            self.assertEqual(
                outside_target.read_text(encoding="utf-8"), "/* original */"
            )
            self.assertEqual(sorted(p.name for p in sym_slices.iterdir()), [diff_name])

            # 5b. Unrelated CSS symlink outside slices_dir pointing to a hashed slice must succeed
            # (atomic os.replace replaces the symlink itself and leaves the WOFF2 target intact)
            custom_link = base_out / "custom-link.css"
            custom_link.symlink_to(Path("slices") / actual_name)
            res_link = slice_font(font_v1, base_out, css_path=custom_link, workers=1)
            self.assertEqual(res_link.css_path, custom_link)
            self.assertTrue(custom_link.is_file())
            self.assertFalse(custom_link.is_symlink())
            self.assertIn("@font-face", custom_link.read_text(encoding="utf-8"))
            self.assertEqual(latin_bf.path.read_bytes(), orig_latin_bytes)

            # 6. Unrelated CSS filenames still succeed (in slices_dir and outside slices_dir)
            for label, css_rel in (
                ("css-ext-in-slices", Path("slices") / "custom.css"),
                ("same-stem-css-ext", Path("slices") / f"{base_stem}-{diff_hash}.css"),
                ("other-stem-woff2", Path("slices") / f"other-latin-{diff_hash}.woff2"),
                ("outside-slices-dir", Path(diff_name)),
            ):
                ok_out = tmp_path / f"ok-{label}"
                ok_css = ok_out / css_rel
                res = slice_font(font_v1, ok_out, css_path=ok_css, workers=1)
                self.assertEqual(res.css_path, ok_css)
                self.assertTrue(ok_css.is_file(), f"{label} CSS file must exist")
                self.assertIn("@font-face", ok_css.read_text(encoding="utf-8"))
                self.assertTrue(
                    all(
                        bf.path.read_bytes().startswith(b"wOF2")
                        for bf in res.built_files
                    )
                )

            # 7. Legitimate superseded hashed slice pruning still works after atomic CSS write
            prune_out = tmp_path / "prune-ok"
            prune_css = prune_out / "slices" / "styles.css"
            res_v1 = slice_font(font_v1, prune_out, css_path=prune_css, workers=1)
            v1_rare = next(
                bf for bf in res_v1.built_files if bf.spec.slice_id == "kanji-rare-01"
            )
            res_v2 = slice_font(font_v2, prune_out, css_path=prune_css, workers=1)
            v2_rare = next(
                bf for bf in res_v2.built_files if bf.spec.slice_id == "kanji-rare-01"
            )
            self.assertTrue(prune_css.is_file())
            self.assertFalse(v1_rare.path.exists())
            self.assertTrue(v2_rare.path.exists())
            self.assertIn(v2_rare.filename, prune_css.read_text(encoding="utf-8"))

    def test_stixis_07_descriptor_validation_and_end_to_end_css(self) -> None:
        """
        Verify Stixis 0.7.0 `@font-face` descriptor validation behavior:
        1. Predefined CSS keywords match ASCII case-insensitively (`blocK` -> `block`),
           while non-ASCII lookalikes such as U+212A KELVIN SIGN (`blocK`) are rejected.
        2. Element-dependent substitution functions (`var()`, `attr()`, `first-valid()`,
           `inherit()`, including inside `calc()`) are rejected on `@font-face` descriptors
           at config/metadata validation time.
        3. Document-global `env()` substitutions (including on `font-style`, newly accepted
           in Stixis 0.7.0) pass validation and succeed end-to-end in `slice_font`.
        """
        # 1. ASCII case-insensitive keyword normalization vs U+212A rejection
        self.assertEqual(SliceConfig(font_display="blocK").font_display, "block")
        self.assertEqual(SliceConfig(font_display="SWAP").font_display, "swap")
        with self.assertRaisesRegex(ValueError, "Invalid CSS font-display value"):
            SliceConfig(font_display="bloc\u212a")

        font = create_synthetic_ttfont(
            [ord("A"), ord("あ"), 0x4E00], family_name="Descriptor Check"
        )
        meta_ascii = extract_font_metadata(
            font,
            weight_override="BOLD",
            stretch_override="CONDENSED",
            style_override="ITALIC",
        )
        self.assertEqual(meta_ascii.weight_css, "bold")
        self.assertEqual(meta_ascii.stretch_css, "condensed")
        self.assertEqual(meta_ascii.style_css, "italic")

        # 2. Element-dependent substitution functions rejected at config/metadata time
        for invalid_display in (
            "var(--display)",
            "attr(data-display)",
            "first-valid(swap)",
            "inherit(font-display)",
        ):
            with self.assertRaisesRegex(ValueError, "Invalid CSS font-display value"):
                SliceConfig(font_display=invalid_display)

        for invalid_weight in (
            "var(--w)",
            "calc(var(--w) + 100)",
            "attr(data-w)",
            "first-valid(400)",
            "inherit(font-weight)",
        ):
            with self.assertRaisesRegex(
                ValueError, "Invalid CSS font-weight descriptor value"
            ):
                extract_font_metadata(font, weight_override=invalid_weight)

        for invalid_stretch in ("var(--s)", "calc(var(--s) + 10%)"):
            with self.assertRaisesRegex(
                ValueError, "Invalid CSS font-stretch descriptor value"
            ):
                extract_font_metadata(font, stretch_override=invalid_stretch)

        for invalid_style in ("var(--st)", "oblique var(--angle)"):
            with self.assertRaisesRegex(
                ValueError, "Invalid CSS font-style descriptor value"
            ):
                extract_font_metadata(font, style_override=invalid_style)

        # 3. Document-global env() substitutions pass validation and build end-to-end
        cfg_env = SliceConfig(font_display="env(--display, swap)")
        self.assertEqual(cfg_env.font_display, "env(--display, swap)")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ttf_path = tmp_path / "desc.ttf"
            font.save(ttf_path, reorderTables=False)

            res_env = slice_font(
                ttf_path,
                out_dir=tmp_path / "out_env",
                weight="calc(env(--w) + 100)",
                stretch="env(--s)",
                style="oblique env(--angle)",
                config=cfg_env,
                workers=1,
            )
            self.assertIn("font-display: env(--display, swap);", res_env.css_text)
            self.assertIn("font-weight: calc(env(--w) + 100);", res_env.css_text)
            self.assertIn("font-stretch: env(--s);", res_env.css_text)
            self.assertIn("font-style: oblique env(--angle);", res_env.css_text)

            res_style_env = slice_font(
                ttf_path,
                out_dir=tmp_path / "out_style_env",
                style="env(--st)",
                workers=1,
            )
            self.assertIn("font-style: env(--st);", res_style_env.css_text)

    def test_auto_detected_wght_and_slnt_clamped_to_css_bounds(self) -> None:
        """
        Verify that out-of-CSS-range auto-detected `wght` (`1..1000`) and `slnt` (`-90..90deg`)
        values are clamped to valid CSS `@font-face` ranges, while explicit overrides still fail.
        """
        from fontTools.ttLib.tables._f_v_a_r import Axis

        def _make_axis(tag: str, lo: float, default: float, hi: float) -> Axis:
            ax = Axis()
            ax.axisTag = tag
            ax.minValue = lo
            ax.defaultValue = default
            ax.maxValue = hi
            ax.axisNameID = 256
            return ax

        sample_cps = [ord("A"), ord("あ"), 0x4E00]

        # 1. Variable fvar wght clamping
        for lo, default, hi, expected in (
            (0.0, 400.0, 1000.0, "1 1000"),
            (1.0, 400.0, 1200.0, "1 1000"),
            (1100.0, 1150.0, 1200.0, "1000"),
            (0.0, 0.0, 0.0, "1"),
        ):
            vf = create_synthetic_ttfont(
                sample_cps, family_name="Clamp Weight VF", is_variable=True
            )
            vf["fvar"].axes = [_make_axis("wght", lo, default, hi)]
            meta = extract_font_metadata(vf)
            self.assertEqual(meta.weight_css, expected)

        # 2. Static OS/2 usWeightClass clamping
        for raw_weight, expected in ((0, "1"), (1001, "1000")):
            sf = create_synthetic_ttfont(
                sample_cps, family_name="Clamp Weight Static", is_variable=False
            )
            sf["OS/2"].usWeightClass = raw_weight
            meta = extract_font_metadata(sf)
            self.assertEqual(meta.weight_css, expected)

        # 3. Variable and fixed fvar slnt clamping
        for slnt_range, expected_styles in (
            ((-100.0, 0.0, 0.0), ("normal", "oblique 0deg 90deg")),
            ((-100.0, 0.0, 100.0), ("normal", "oblique -90deg 90deg")),
            ((-120.0, -110.0, -100.0), ("oblique 90deg",)),
            ((-100.0, -100.0, -100.0), ("oblique 90deg",)),
            ((100.0, 100.0, 100.0), ("oblique -90deg",)),
        ):
            vf = create_synthetic_ttfont(
                sample_cps, family_name="Clamp Slant VF", is_variable=True
            )
            vf["fvar"].axes = [vf["fvar"].axes[0], _make_axis("slnt", *slnt_range)]
            meta = extract_font_metadata(vf)
            self.assertEqual(meta.styles_css, expected_styles)

        # 4. Explicit overrides are NOT clamped and still raise ValueError
        base_font = create_synthetic_ttfont(sample_cps, family_name="Explicit Override")
        for bad_weight in ("0 1000", "0", "1001"):
            with self.assertRaisesRegex(
                ValueError, "Invalid CSS font-weight descriptor value"
            ):
                extract_font_metadata(base_font, weight_override=bad_weight)
        for bad_style in ("oblique 0deg 100deg", "oblique -100deg"):
            with self.assertRaisesRegex(
                ValueError, "Invalid CSS font-style descriptor value"
            ):
                extract_font_metadata(base_font, style_override=bad_style)

        # 5. End-to-end slice_font succeeds for a wght 0..1000 font, and two fonts clamping
        #    to the same descriptor are still rejected as duplicate variants
        vf_zero = create_synthetic_ttfont(
            sample_cps, family_name="Zero Min Weight", is_variable=True
        )
        vf_zero["fvar"].axes = [_make_axis("wght", 0.0, 400.0, 1000.0)]
        vf_over = create_synthetic_ttfont(
            sample_cps, family_name="Zero Min Weight", is_variable=True
        )
        vf_over["fvar"].axes = [_make_axis("wght", 1.0, 400.0, 1200.0)]
        with tempfile.TemporaryDirectory() as tmp:
            res = slice_font(vf_zero, out_dir=Path(tmp) / "out", workers=1)
            self.assertIn("font-weight: 1 1000;", res.css_text)
            with self.assertRaisesRegex(ValueError, "Duplicate @font-face descriptors"):
                slice_fonts(
                    [vf_zero, vf_over], out_dir=Path(tmp) / "out_dup", workers=1
                )

    def test_slug_url_reserved_chars_encoded_in_css_and_preload(self) -> None:
        """
        Verify that `#`, `?`, `%`, and spaces in slice filenames (via `slug`) are percent-encoded
        in both `@font-face` CSS `url(...)` values and `_build_preload_slices` URLs.
        """
        from cleome._output.css import generate_css
        from cleome._output.paths import _build_preload_slices
        from cleome._plan.config import BuiltSliceFile, SliceSpec

        raw_slug = "my font#1?%"
        tt = create_synthetic_ttfont([ord("A")], family_name="Special Slug")
        meta = extract_font_metadata(tt, slug_override=raw_slug)
        spec = SliceSpec(
            slice_id="latin",
            tier=1,
            category="latin",
            description="Tier 1: Latin",
            binary_codepoints=frozenset({ord("A")}),
            css_unicode_range="U+41",
        )
        fname = spec.filename(meta.slug)
        bf = BuiltSliceFile(
            spec=spec,
            filename=fname,
            path=Path("slices") / fname,
            size_bytes=512,
            glyph_count=2,
        )

        expected_url = "./slices/my%20font%231%3F%25-latin.woff2"
        css_out = generate_css([(meta, [bf])], config=SliceConfig(filename_hash=False))
        self.assertIn(f"url('{expected_url}')", css_out)
        self.assertNotIn("my font#1?%", css_out)

        preload = _build_preload_slices([(spec, "", fname)], "./slices/")
        self.assertEqual(len(preload), 1)
        self.assertEqual(preload[0]["filename"], fname)
        self.assertEqual(preload[0]["url"], expected_url)

        with tempfile.TemporaryDirectory() as tmp:
            res = slice_font(
                tt,
                out_dir=Path(tmp) / "out",
                slug=raw_slug,
                config=SliceConfig(filename_hash=False),
                workers=1,
            )
            self.assertIn(f"url('{expected_url}')", res.css_text)
            self.assertTrue((res.slices_dir / fname).is_file())

            # Empty url_prefix with colon in slug must encode `:` so browsers do not parse a URL scheme
            res_colon = slice_font(
                tt,
                out_dir=Path(tmp) / "out_colon",
                slug="a:b",
                config=SliceConfig(url_prefix="", filename_hash=False),
                workers=1,
            )
            self.assertIn("url('a%3Ab-latin.woff2')", res_colon.css_text)
            self.assertNotIn("url('a:b-latin.woff2')", res_colon.css_text)
            self.assertEqual(
                _build_preload_slices([(spec, "", "a:b-latin.woff2")], "")[0]["url"],
                "a%3Ab-latin.woff2",
            )

    def test_slice_config_runtime_validation_and_tuple_normalization(self) -> None:
        """
        Verify `SliceConfig` rejects invalid runtime types (bare strings for sequence fields,
        non-string elements, non-bool flags, non-str url_prefix) and normalizes iterables to
        tuples so frozen instances remain hashable.
        """
        # List inputs normalize to tuples, stay isolated from later mutations, and remain hashable
        raw_chunks: list[list[int] | tuple[int, int]] = [[200, 2], (80, 10)]
        raw_features = [" liga ", "kern"]
        raw_drop_tables = [" GSUB ", "gvar"]
        cfg = SliceConfig(
            freq_chunks=raw_chunks,
            layout_features=raw_features,
            drop_tables=raw_drop_tables,
        )
        assert isinstance(raw_chunks[0], list)
        raw_chunks[0][0] = 999
        raw_chunks.append((10, 1))
        raw_features.append("smcp")
        raw_drop_tables.clear()
        self.assertEqual(cfg.freq_chunks, ((200, 2), (80, 10)))
        self.assertEqual(cfg.layout_features, ("liga", "kern"))
        self.assertEqual(cfg.drop_tables, ("GSUB", "gvar"))
        self.assertIsInstance(hash(cfg), int)

        # Bare strings / non-iterables / non-str elements rejected
        with self.assertRaises(TypeError):
            SliceConfig(layout_features="liga")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SliceConfig(layout_features=("liga", 5))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SliceConfig(drop_tables="GSUB")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            SliceConfig(drop_tables=("GSUB", 5))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            SliceConfig(drop_tables=("GSUB", "  "))
        with self.assertRaises(TypeError):
            SliceConfig(freq_chunks="200")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            SliceConfig(freq_chunks=((200,),))  # type: ignore[arg-type]

        # Non-bool flags rejected
        for flag_name in ("layout_closure", "uvs_base_repair", "filename_hash"):
            for bad_bool in ("no", "true", 1, 0, None):
                with self.assertRaises(TypeError):
                    SliceConfig(**{flag_name: bad_bool})  # type: ignore[arg-type]

        # Non-str url_prefix rejected
        with self.assertRaises(TypeError):
            SliceConfig(url_prefix=123)  # type: ignore[arg-type]

    def test_font_metadata_style_css_property_and_styles_validation(self) -> None:
        """
        Verify `FontMetadata.style_css` is a read-only property derived from `styles_css[0]`
        so `dataclasses.replace(meta, styles_css=...)` stays consistent with `generate_css`,
        and `styles_css` rejects bare strings or empty iterables.
        """
        from dataclasses import replace

        from cleome import FontMetadata
        from cleome._output.css import generate_css
        from cleome._plan.config import BuiltSliceFile, SliceSpec

        meta = FontMetadata("Test", "test", False, "400", None)
        self.assertEqual(meta.styles_css, ("normal",))
        self.assertEqual(meta.style_css, "normal")

        updated = replace(meta, styles_css=("italic",))
        self.assertEqual(updated.style_css, "italic")
        self.assertEqual(updated.styles_css, ("italic",))

        spec = SliceSpec(
            slice_id="latin",
            tier=1,
            category="latin",
            description="Tier 1: Latin",
            binary_codepoints=frozenset({ord("A")}),
            css_unicode_range="U+41",
        )
        bf = BuiltSliceFile(
            spec=spec,
            filename="test-latin.woff2",
            path=Path("slices/test-latin.woff2"),
            size_bytes=256,
            glyph_count=2,
        )
        css_out = generate_css([(updated, [bf])])
        self.assertIn("font-style: italic;", css_out)

        with self.assertRaises(TypeError):
            replace(meta, style_css="italic")  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            FontMetadata("Test", "test", False, "400", None, styles_css="italic")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            FontMetadata("Test", "test", False, "400", None, styles_css=())

    def test_generate_css_and_export_woff2_slices_accept_str_paths(self) -> None:
        """Verify `generate_css` and `export_woff2_slices` accept `str` paths in addition to `Path`."""
        from cleome import export_woff2_slices, generate_css

        tt = create_synthetic_ttfont([ord("A")], family_name="Str Paths")
        meta = extract_font_metadata(tt)
        plan = build_slice_plan(meta.codepoints)
        cfg = SliceConfig(filename_hash=False)

        with tempfile.TemporaryDirectory() as tmp:
            slices_dir_str = str(Path(tmp) / "assets" / "slices")
            css_path_str = str(Path(tmp) / "styles" / "fonts.css")
            built = export_woff2_slices(
                tt, meta, plan, slices_dir_str, config=cfg, workers=1
            )
            self.assertEqual(len(built), 1)
            self.assertTrue(built[0].path.is_file())

            css_out = generate_css(
                [(meta, built)],
                config=cfg,
                css_path=css_path_str,
                slices_dir=slices_dir_str,
            )
            self.assertIn("url('../assets/slices/str-paths-latin.woff2')", css_out)

    def test_slice_bundle_result_immutable_tuples_across_same_cmap_variants(
        self,
    ) -> None:
        """
        Verify `SliceBundleResult` sequence fields are immutable tuples, including across
        multiple variants sharing an identical `cmap`.
        """
        f_reg = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name="Tuple Result", weight=400
        )
        f_bold = create_synthetic_ttfont(
            [ord("A"), ord("あ")], family_name="Tuple Result", weight=700
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = slice_fonts([f_reg, f_bold], out_dir=Path(tmp) / "out", workers=1)
            self.assertIsInstance(res.slice_specs, tuple)
            self.assertIsInstance(res.built_files, tuple)
            self.assertIsInstance(res.fonts_metadata, tuple)
            self.assertIsInstance(res.variant_slice_specs, tuple)
            self.assertEqual(len(res.variant_slice_specs), 2)
            self.assertIsInstance(res.variant_slice_specs[0], tuple)
            self.assertIsInstance(res.variant_slice_specs[1], tuple)
            self.assertEqual(res.variant_slice_specs[0], res.variant_slice_specs[1])
            self.assertIsInstance(hash(res), int)

    def test_module_dir_exposes_lazy_exports_without_eager_import(self) -> None:
        """
        Verify `dir(cleome)` exposes all lazily imported symbols from `__all__`
        without eagerly importing `_pipeline`, `_font.subset`, or `_output.css`.
        """
        import subprocess
        import sys

        probe = (
            "import sys, cleome\n"
            "lazy = ('cleome._pipeline', 'cleome._font.subset', 'cleome._output.css')\n"
            "assert all(m not in sys.modules for m in lazy)\n"
            "names = dir(cleome)\n"
            "assert all(n in names for n in cleome.__all__)\n"
            "assert all(m not in sys.modules for m in lazy)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)


if __name__ == "__main__":
    unittest.main()
