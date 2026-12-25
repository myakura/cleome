"""
Tests for the `cleome` CLI (`plan` and `build` subcommands, JSON output, and multiprocessing guards).
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from fontTools.ttLib.tables.DefaultTable import DefaultTable
from helpers import create_synthetic_ttfont

from cleome.cli import main as cli_main


class TestCleomeCLI(unittest.TestCase):
    def test_cli_validation_and_plan(self) -> None:
        """
        Verify CLI argument parsing for `cleome plan` and `cleome build`,
        `allow_abbrev=False`, build-only flag rejection on `plan`, and validation errors.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日")]
        with tempfile.TemporaryDirectory() as tmp:
            font_path = Path(tmp) / "CliTest.ttf"
            create_synthetic_ttfont(sample_cps, family_name="CLI Test").save(
                font_path, reorderTables=False
            )

            # 1. `plan` with `--rare-chunk-size`
            buf = StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "plan",
                        "--rare-chunk-size",
                        "100",
                        str(font_path),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("3 chars -> 3 slices", buf.getvalue())

            # 1b. Build-only flags (--layout-features, --display, --slices-dir) are rejected on `plan` with SystemExit(2)
            for build_only_flag in (
                ["--layout-features", "kern"],
                ["--display", "optional"],
                ["--slices-dir", "sub"],
            ):
                with (
                    redirect_stderr(StringIO()),
                    self.assertRaises(SystemExit) as cm_bo,
                ):
                    cli_main(["plan", *build_only_flag, str(font_path)])
                self.assertEqual(cm_bo.exception.code, 2)

            # 1c. Abbreviated flags (--rare-chunk) are rejected when allow_abbrev=False
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as cm_abbr:
                cli_main(["plan", "--rare-chunk", "100", str(font_path)])
            self.assertEqual(cm_abbr.exception.code, 2)

            # 2. Invalid --rare-chunk-size (0 or negative) must fail with SystemExit(2)
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as cm2:
                cli_main(["plan", "--rare-chunk-size", "0", str(font_path)])
            self.assertEqual(cm2.exception.code, 2)

            # 3. Invoking without a subcommand (`plan` or `build`) fails with SystemExit(2)
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as cm3:
                cli_main([str(font_path)])
            self.assertEqual(cm3.exception.code, 2)

            # 4. Empty --layout-features "" is rejected as a usage error (exit code 2)
            err_lf = StringIO()
            with redirect_stderr(err_lf):
                try:
                    rc_lf = cli_main(
                        [
                            "build",
                            str(font_path),
                            "-o",
                            str(Path(tmp) / "lf_out"),
                            "--layout-features",
                            "",
                        ]
                    )
                except SystemExit as exc_lf:
                    rc_lf = int(exc_lf.code)
            self.assertEqual(rc_lf, 2)
            self.assertIn("layout_features", err_lf.getvalue())

    def test_cli_plan_subcommand_and_import_isolation(self) -> None:
        """
        Verify `cleome plan` subcommand:
        1. `cleome plan <inputs...> [--locale LOCALE] [--json]` is strictly read-only
           and never creates `./dist` or imports `css`, `paths`, `subsetter`, or `pipeline`.
        2. `cleome plan --json` returns a structured JSON envelope with Tier 1-4 slice counts,
           codepoint counts, `unicode-range` character lengths, and detected locale.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_path = tmp_path / "SubcmdTest.ttf"
            create_synthetic_ttfont(sample_cps, family_name="Subcmd Test").save(
                font_path, reorderTables=False
            )

            orig_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)

                # 1. `cleome plan` must NOT create ./dist or import css / paths / subsetter / pipeline
                buf_plan = StringIO()
                with redirect_stdout(buf_plan):
                    rc_plan = cli_main(["plan", str(font_path)])
                self.assertEqual(rc_plan, 0)
                self.assertIn(
                    "Font Family : Subcmd Test (slug: subcmd-test)", buf_plan.getvalue()
                )
                self.assertIn("4 chars -> 4 slices", buf_plan.getvalue())
                self.assertFalse(
                    (tmp_path / "dist").exists(), "`cleome plan` must not create ./dist"
                )

                src_dir = Path(__file__).resolve().parent.parent / "src"
                uvs_font_path = tmp_path / "SubcmdUvsTest.ttf"
                create_synthetic_ttfont(
                    sample_cps,
                    family_name="Subcmd Test",
                    uvs_only_cp=(0x908A, 0xE0100),
                ).save(uvs_font_path, reorderTables=False)
                plan_iso = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            f"import sys; sys.path.insert(0, {str(src_dir)!r}); "
                            f"import cleome; "
                            f"from cleome.cli import main; "
                            f"rc = main(['plan', {str(uvs_font_path)!r}]); "
                            f"assert rc == 0; "
                            f"assert 'cleome._output.css' not in sys.modules; "
                            f"assert 'cleome._output.paths' not in sys.modules; "
                            f"assert 'cleome._font.subset' not in sys.modules; "
                            f"assert 'cleome._pipeline' not in sys.modules; "
                            f"from cleome._font.metadata import validate_and_compute_variant_suffixes; "
                            f"from cleome._font.uvs import _patch_uvs_missing_base_cmap"
                        ),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    plan_iso.returncode,
                    0,
                    f"Plan import isolation failed: {plan_iso.stderr}",
                )

                # 2. `cleome plan --json --locale kr`
                buf_plan_json = StringIO()
                with redirect_stdout(buf_plan_json):
                    rc_plan_json = cli_main(
                        [
                            "plan",
                            str(font_path),
                            "--locale",
                            "kr",
                            "--rare-chunk-size",
                            "120",
                            "--json",
                        ]
                    )
                self.assertEqual(rc_plan_json, 0)
                plan_data = json.loads(buf_plan_json.getvalue())
                self.assertTrue(plan_data["ok"])
                self.assertEqual(plan_data["command"], "plan")
                self.assertEqual(plan_data["locale"], "kr")
                self.assertEqual(plan_data["configured_locale"], "kr")
                self.assertFalse(plan_data["is_variable"])
                self.assertEqual(plan_data["font_type"], "static")
                self.assertEqual(plan_data["file_count"], 1)
                variant_info = plan_data["variants"][0]
                self.assertFalse(variant_info["is_variable"])
                self.assertEqual(variant_info["codepoints"], 4)
                for tier_key in ("1", "2", "3", "4"):
                    self.assertIn(tier_key, variant_info["tiers"])
                    self.assertIn("slices", variant_info["tiers"][tier_key])
                    self.assertIn("codepoints", variant_info["tiers"][tier_key])
                    self.assertIn(
                        "unicode_range_chars", variant_info["tiers"][tier_key]
                    )
                self.assertFalse(
                    (tmp_path / "dist").exists(),
                    "`cleome plan --json` must not create ./dist",
                )
            finally:
                os.chdir(orig_cwd)

    def test_cli_build_and_dry_run(self) -> None:
        """
        Verify `cleome build` JSON/text output, `--no-filename-hash`, and `--dry-run`.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_path = tmp_path / "SubcmdTest.ttf"
            create_synthetic_ttfont(sample_cps, family_name="Subcmd Test").save(
                font_path, reorderTables=False
            )

            # 1. `cleome build <input> -o <dir> --json` (content-hashed filenames by default + preload_slices)
            build_out = tmp_path / "built_subcmd"
            buf_build_json = StringIO()
            with redirect_stdout(buf_build_json):
                rc_build = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--locale",
                        "jp",
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_build, 0)
            build_data = json.loads(buf_build_json.getvalue())
            self.assertTrue(build_data["ok"])
            self.assertEqual(build_data["command"], "build")
            self.assertFalse(build_data["dry_run"])
            self.assertEqual(build_data["locale"], "jp")
            self.assertTrue(build_data["filename_hash"])
            self.assertEqual(build_data["slice_count"], 4)
            self.assertEqual(
                [p["slice_id"] for p in build_data["preload_slices"]],
                ["kana-core", "latin"],
            )
            for p in build_data["preload_slices"]:
                self.assertRegex(
                    p["filename"],
                    r"^subcmd-test-(kana-core|latin)-[0-9a-f]{8}\.woff2$",
                )
                self.assertEqual(p["url"], f"./slices/{p['filename']}")
            self.assertTrue((build_out / "subcmd-test.css").exists())
            self.assertEqual(len(list((build_out / "slices").glob("*.woff2"))), 4)

            # 2. `cleome build` in text mode prints `Built` and preload hints
            buf_build_text = StringIO()
            with redirect_stdout(buf_build_text):
                rc_build_txt = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--locale",
                        "jp",
                        "-j",
                        "1",
                    ]
                )
            self.assertEqual(rc_build_txt, 0)
            self.assertIn("[cleome] Built 4 WOFF2 slices", buf_build_text.getvalue())
            self.assertIn("Preload (Tier 1):", buf_build_text.getvalue())
            self.assertIn(
                'as="font" type="font/woff2" crossorigin>',
                buf_build_text.getvalue(),
            )

            # 3. `cleome build --no-filename-hash` writes unhashed filenames
            unhashed_out = tmp_path / "built_unhashed"
            buf_unhashed_json = StringIO()
            with redirect_stdout(buf_unhashed_json):
                rc_unhashed = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(unhashed_out),
                        "--locale",
                        "jp",
                        "--no-filename-hash",
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_unhashed, 0)
            unhashed_data = json.loads(buf_unhashed_json.getvalue())
            self.assertFalse(unhashed_data["filename_hash"])
            self.assertEqual(
                [p["filename"] for p in unhashed_data["preload_slices"]],
                ["subcmd-test-kana-core.woff2", "subcmd-test-latin.woff2"],
            )

            # 4. `cleome build --dry-run` validates inputs and paths without creating directories or files
            dry_out = tmp_path / "never_created_dir"
            dry_css = tmp_path / "never_created_css" / "fonts.css"
            buf_dry_json = StringIO()
            with redirect_stdout(buf_dry_json):
                rc_dry_json = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(dry_out),
                        "--css-out",
                        str(dry_css),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry_json, 0)
            self.assertFalse(
                dry_out.exists(), "build --dry-run must not create --out-dir"
            )
            self.assertFalse(
                dry_css.parent.exists(),
                "build --dry-run must not create --css-out parent",
            )
            dry_data = json.loads(buf_dry_json.getvalue())
            self.assertTrue(dry_data["ok"])
            self.assertTrue(dry_data["dry_run"])
            self.assertEqual(dry_data["slice_count"], 4)
            self.assertEqual(
                [p["filename"] for p in dry_data["preload_slices"]],
                [
                    "subcmd-test-kana-core-<hash8>.woff2",
                    "subcmd-test-latin-<hash8>.woff2",
                ],
            )
            self.assertEqual(
                [p["url"] for p in dry_data["preload_slices"]],
                [
                    "../never_created_dir/slices/subcmd-test-kana-core-<hash8>.woff2",
                    "../never_created_dir/slices/subcmd-test-latin-<hash8>.woff2",
                ],
            )

            buf_dry_slug = StringIO()
            with redirect_stdout(buf_dry_slug):
                rc_dry_slug = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(dry_out),
                        "--slug",
                        "my font#1?%",
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry_slug, 0)
            dry_slug_data = json.loads(buf_dry_slug.getvalue())
            self.assertEqual(
                [p["url"] for p in dry_slug_data["preload_slices"]],
                [
                    "./slices/my%20font%231%3F%25-kana-core-<hash8>.woff2",
                    "./slices/my%20font%231%3F%25-latin-<hash8>.woff2",
                ],
            )

            # Empty --url-prefix with colon in --slug must encode `:` in both dry-run and real build
            buf_colon_dry = StringIO()
            with redirect_stdout(buf_colon_dry):
                rc_colon_dry = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(dry_out),
                        "--slug",
                        "a:b",
                        "--url-prefix",
                        "",
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_colon_dry, 0)
            colon_dry_data = json.loads(buf_colon_dry.getvalue())
            self.assertEqual(
                [p["url"] for p in colon_dry_data["preload_slices"]],
                [
                    "a%3Ab-kana-core-<hash8>.woff2",
                    "a%3Ab-latin-<hash8>.woff2",
                ],
            )

            colon_out = tmp_path / "built_colon"
            buf_colon_real = StringIO()
            with redirect_stdout(buf_colon_real):
                rc_colon_real = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(colon_out),
                        "--slug",
                        "a:b",
                        "--url-prefix",
                        "",
                        "--no-filename-hash",
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_colon_real, 0)
            colon_real_data = json.loads(buf_colon_real.getvalue())
            self.assertEqual(
                [p["url"] for p in colon_real_data["preload_slices"]],
                [
                    "a%3Ab-kana-core.woff2",
                    "a%3Ab-latin.woff2",
                ],
            )
            colon_css = (colon_out / "a:b.css").read_text(encoding="utf-8")
            self.assertIn("url('a%3Ab-latin.woff2')", colon_css)
            self.assertNotIn("url('a:b-latin.woff2')", colon_css)

            buf_dry_txt = StringIO()
            with redirect_stdout(buf_dry_txt):
                rc_dry_txt = cli_main(
                    ["build", str(font_path), "-o", str(dry_out), "--dry-run"]
                )
            self.assertEqual(rc_dry_txt, 0)
            self.assertIn("Dry run: would build 4 WOFF2 slices", buf_dry_txt.getvalue())
            self.assertFalse(dry_out.exists())

    def test_cli_build_and_plan_multi_font_bundle_locale_agreement(self) -> None:
        """
        Issue 43 regression test: when bundling multiple fonts under `locale="auto"` whose
        first-font and union locales differ (for example a Latin-only companion font listed
        before a Simplified Chinese font), `cleome build --json`, `cleome build --dry-run --json`,
        `cleome plan --json`, and `SliceBundleResult.locale` all report the union-resolved locale.
        """
        from cleome import slice_fonts
        from cleome._plan.locale import _SC_ONLY_FREQ

        latin_cps = sorted(range(0x0020, 0x007F))
        sc_cps = sorted(
            {*range(0x0020, 0x007F), *sorted(_SC_ONLY_FREQ)[:50], 0x3001, 0x3002}
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_latin = tmp_path / "CustomSans-Regular.ttf"
            font_sc = tmp_path / "CustomSans-Bold.ttf"
            create_synthetic_ttfont(
                latin_cps, family_name="Custom Sans", weight=400
            ).save(font_latin, reorderTables=False)
            create_synthetic_ttfont(sc_cps, family_name="Custom Sans", weight=700).save(
                font_sc, reorderTables=False
            )

            buf_plan = StringIO()
            with redirect_stdout(buf_plan):
                rc_plan = cli_main(["plan", str(font_latin), str(font_sc), "--json"])
            self.assertEqual(rc_plan, 0)
            plan_data = json.loads(buf_plan.getvalue())
            self.assertEqual(plan_data["locale"], "sc")

            out_dir = tmp_path / "bundle_out"
            buf_dry = StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = cli_main(
                    [
                        "build",
                        str(font_latin),
                        str(font_sc),
                        "-o",
                        str(out_dir),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            dry_data = json.loads(buf_dry.getvalue())
            self.assertEqual(dry_data["locale"], plan_data["locale"])

            buf_build = StringIO()
            with redirect_stdout(buf_build):
                rc_build = cli_main(
                    [
                        "build",
                        str(font_latin),
                        str(font_sc),
                        "-o",
                        str(out_dir),
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_build, 0)
            build_data = json.loads(buf_build.getvalue())
            self.assertEqual(build_data["locale"], "sc")
            self.assertEqual(build_data["locale"], plan_data["locale"])

            res = slice_fonts([font_latin, font_sc], out_dir=out_dir, workers=1)
            self.assertEqual(res.locale, "sc")

            # Issue 55: scalar axis overrides (--weight / --stretch / --style) with 2+ fonts fail with exit code 2
            for axis_flag in (
                ["--weight", "400"],
                ["--stretch", "100%"],
                ["--style", "italic"],
            ):
                for sub_args in (
                    ["plan", str(font_latin), str(font_sc), *axis_flag],
                    [
                        "build",
                        str(font_latin),
                        str(font_sc),
                        "-o",
                        str(tmp_path / "never_override_dry"),
                        "--dry-run",
                        *axis_flag,
                    ],
                    [
                        "build",
                        str(font_latin),
                        str(font_sc),
                        "-o",
                        str(tmp_path / "never_override_build"),
                        *axis_flag,
                    ],
                ):
                    err_ov = StringIO()
                    with redirect_stderr(err_ov):
                        rc_ov = cli_main(sub_args)
                    self.assertEqual(rc_ov, 2)
                    self.assertIn(
                        "Cannot apply single-font descriptor override",
                        err_ov.getvalue(),
                    )
            self.assertFalse((tmp_path / "never_override_dry").exists())
            self.assertFalse((tmp_path / "never_override_build").exists())

            # Issue 55: mixed static + variable bundle in `cleome plan` reports per-variant is_variable and top-level mixed
            font_vf = tmp_path / "CustomSans-VF.ttf"
            create_synthetic_ttfont(
                latin_cps, family_name="Custom Sans", is_variable=True
            ).save(font_vf, reorderTables=False)

            for pair, expected_var_flags in (
                ([str(font_latin), str(font_vf)], [False, True]),
                ([str(font_vf), str(font_latin)], [True, False]),
            ):
                buf_mix_json = StringIO()
                with redirect_stdout(buf_mix_json):
                    rc_mix = cli_main(["plan", *pair, "--json"])
                self.assertEqual(rc_mix, 0)
                mix_data = json.loads(buf_mix_json.getvalue())
                self.assertIsNone(mix_data["is_variable"])
                self.assertEqual(mix_data["font_type"], "mixed")
                self.assertEqual(
                    [v["is_variable"] for v in mix_data["variants"]],
                    expected_var_flags,
                )

                buf_mix_txt = StringIO()
                with redirect_stdout(buf_mix_txt):
                    rc_mix_t = cli_main(["plan", *pair])
                self.assertEqual(rc_mix_t, 0)
                self.assertRegex(
                    buf_mix_txt.getvalue(),
                    r"Type\s*:\s*Mixed \(Variable \+ Static\) \(2 file\(s\)\)",
                )
                self.assertIn("type=static,", buf_mix_txt.getvalue())
                self.assertIn("type=variable,", buf_mix_txt.getvalue())

    def test_cli_build_css_out_and_relative_url_resolution(self) -> None:
        """
        Verify `cleome build --css-out` with explicit `--url-prefix`, relative URL calculation,
        URL percent-encoding, symlinked parent directories, and cross-drive error handling.
        """
        from unittest.mock import patch as mock_patch

        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_path = tmp_path / "SubcmdTest.ttf"
            create_synthetic_ttfont(sample_cps, family_name="Subcmd Test").save(
                font_path, reorderTables=False
            )

            # 1. `cleome build --css-out` writes stylesheet to a separate directory
            sep_slices_out = tmp_path / "public_fonts"
            sep_css_out = tmp_path / "src" / "styles" / "custom-fonts.css"
            buf_css_out = StringIO()
            with redirect_stdout(buf_css_out):
                rc_css_out = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(sep_slices_out),
                        "--url-prefix",
                        "/fonts/slices",
                        "--css-out",
                        str(sep_css_out),
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_css_out, 0)
            css_out_data = json.loads(buf_css_out.getvalue())
            self.assertEqual(Path(css_out_data["css_path"]), sep_css_out)
            self.assertTrue(sep_css_out.is_file())
            self.assertIn(
                "url('/fonts/slices/subcmd-test-",
                sep_css_out.read_text(encoding="utf-8"),
            )

            # 2. `cleome build --css-out` without `--url-prefix` computes a relative URL prefix to `slices_dir`
            rel_css_out = tmp_path / "src" / "styles" / "rel-fonts.css"
            buf_rel_css = StringIO()
            with redirect_stdout(buf_rel_css):
                rc_rel_css = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(sep_slices_out),
                        "--css-out",
                        str(rel_css_out),
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_rel_css, 0)
            rel_css_data = json.loads(buf_rel_css.getvalue())
            self.assertIn(
                "url('../../public_fonts/slices/subcmd-test-",
                rel_css_out.read_text(encoding="utf-8"),
            )
            for item in rel_css_data["preload_slices"]:
                self.assertTrue(item["url"].startswith("../../public_fonts/slices/"))
                self.assertTrue((rel_css_out.parent / item["url"]).is_file())

            # 3. `css_out` pointing to a symlink or directory with `#` / `?` encodes URL segments and resolves parent
            hash_slices_out = tmp_path / "fonts#v1?test"
            sym_target_dir = tmp_path / "deep" / "nested"
            sym_target_dir.mkdir(parents=True, exist_ok=True)
            old_target_css = sym_target_dir / "old.css"
            old_target_css.write_text("/* old */", encoding="utf-8")
            sym_css_out = tmp_path / "src" / "styles" / "sym-fonts.css"
            sym_css_out.symlink_to(old_target_css)
            buf_sym_css = StringIO()
            with redirect_stdout(buf_sym_css):
                rc_sym_css = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(hash_slices_out),
                        "--css-out",
                        str(sym_css_out),
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_sym_css, 0)
            self.assertFalse(sym_css_out.is_symlink())
            self.assertIn(
                "url('../../fonts%23v1%3Ftest/slices/subcmd-test-",
                sym_css_out.read_text(encoding="utf-8"),
            )

            # 4. Symlinked parent directory preserves logical URL path; cross-drive raises ValueError
            shared_styles = tmp_path / "shared" / "styles"
            shared_styles.mkdir(parents=True, exist_ok=True)
            site_dir = tmp_path / "site"
            site_dir.mkdir(parents=True, exist_ok=True)
            (site_dir / "styles").symlink_to(shared_styles, target_is_directory=True)
            symdir_css = site_dir / "styles" / "site-fonts.css"
            buf_symdir = StringIO()
            with redirect_stdout(buf_symdir):
                rc_symdir = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(site_dir / "fonts"),
                        "--css-out",
                        str(symdir_css),
                        "-j",
                        "1",
                        "--json",
                    ]
                )
            self.assertEqual(rc_symdir, 0)
            self.assertIn(
                "url('../fonts/slices/subcmd-test-",
                symdir_css.read_text(encoding="utf-8"),
            )

            err_xdrive = StringIO()
            with (
                mock_patch("os.path.relpath", side_effect=ValueError("cross-drive")),
                redirect_stderr(err_xdrive),
            ):
                rc_xdrive = cli_main(
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(site_dir / "fonts"),
                        "--css-out",
                        str(symdir_css),
                        "-j",
                        "1",
                    ]
                )
            self.assertEqual(rc_xdrive, 2)
            self.assertIn("pass an explicit --url-prefix", err_xdrive.getvalue())

    def test_cli_exit_codes_for_usage_input_permission_and_runtime_errors(self) -> None:
        """
        Verify CLI exit codes:
        - 2 for invalid arguments, CSS descriptors, or path collisions/traversals
        - 3 for PermissionError
        - 4 for missing, directory, or corrupt input font files
        - 1 for RuntimeError or output-side OSError
        """
        from unittest.mock import patch as mock_patch

        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_path = tmp_path / "SubcmdTest.ttf"
            create_synthetic_ttfont(sample_cps, family_name="Subcmd Test").save(
                font_path, reorderTables=False
            )
            build_out = tmp_path / "built_subcmd"
            build_out.mkdir(parents=True, exist_ok=True)
            dry_out = tmp_path / "never_created_dir"

            # Exit code 2: invalid CSS/path tokens and directory/slice collisions
            blocker_file = tmp_path / "blocker_file"
            blocker_file.write_text("file", encoding="utf-8")
            slices_conflict_dir = tmp_path / "slices_conflict_out"
            slices_conflict_dir.mkdir(exist_ok=True)
            (slices_conflict_dir / "slices").write_text("not a dir", encoding="utf-8")
            (build_out / "existing_dir.css").mkdir(exist_ok=True)

            for bad_args, expected_err in (
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--display",
                        "   ",
                    ],
                    "font_display cannot be empty",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--slices-dir",
                        "../outside",
                    ],
                    "slices_subdir",
                ),
                (["plan", str(font_path), "--slug", "../outside"], "slug"),
                (
                    ["plan", str(font_path), "--weight", "400; } @import url(x)"],
                    "font-weight",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--css-out",
                        str(build_out),
                    ],
                    "css_path must be a file path, not an existing directory",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--css-out",
                        str(build_out),
                        "--dry-run",
                    ],
                    "css_path must be a file path, not an existing directory",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(blocker_file / "sub"),
                        "--dry-run",
                    ],
                    "Cannot create out_dir under existing file",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(slices_conflict_dir),
                        "--dry-run",
                    ],
                    "slices_dir must be a directory path, not an existing file",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(build_out),
                        "--css-out",
                        str(build_out / "existing_dir.css"),
                        "--dry-run",
                    ],
                    "css_path must be a file path, not an existing directory",
                ),
                (
                    [
                        "build",
                        str(font_path),
                        "-o",
                        str(dry_out),
                        "--slices-dir",
                        ".",
                        "--no-filename-hash",
                        "--css-out",
                        str(dry_out / "subcmd-test-latin.woff2"),
                        "--dry-run",
                    ],
                    "collides with planned slice output",
                ),
            ):
                err_buf = StringIO()
                with redirect_stderr(err_buf):
                    rc_bad = cli_main(bad_args)
                self.assertEqual(rc_bad, 2, f"Expected exit code 2 for {bad_args}")
                self.assertIn(expected_err, err_buf.getvalue())

            # Exit code 4: missing input file, directory passed as input, or corrupt font file
            corrupt_font = tmp_path / "corrupt.ttf"
            corrupt_font.write_bytes(b"not a valid opentype font")
            for input_err_args in (
                ["plan", str(tmp_path / "missing.ttf")],
                ["build", str(tmp_path), "-o", str(build_out)],
                ["plan", str(corrupt_font)],
                ["build", str(corrupt_font), "-o", str(tmp_path / "corrupt_out")],
            ):
                with redirect_stderr(StringIO()):
                    self.assertEqual(
                        cli_main(input_err_args),
                        4,
                        f"Expected exit code 4 for {input_err_args}",
                    )
            self.assertFalse((tmp_path / "corrupt_out").exists())

            # Exit code 3: PermissionError
            with (
                mock_patch(
                    "cleome._pipeline.slice_fonts",
                    side_effect=PermissionError(13, "Denied", str(build_out)),
                ),
                redirect_stderr(StringIO()),
            ):
                self.assertEqual(
                    cli_main(["build", str(font_path), "-o", str(build_out)]), 3
                )

            # Exit code 1: RuntimeError or output-side OSError (not input font)
            for runtime_exc in (
                RuntimeError("worker pool failed"),
                FileNotFoundError(
                    2,
                    "No such file or directory",
                    str(build_out / "missing_tmp.woff2"),
                ),
            ):
                with (
                    mock_patch("cleome._pipeline.slice_fonts", side_effect=runtime_exc),
                    redirect_stderr(StringIO()),
                ):
                    self.assertEqual(
                        cli_main(["build", str(font_path), "-o", str(build_out)]), 1
                    )

    def test_subprocess_script_with_and_without_main_guard(self) -> None:
        """
        Verify that:
        1. A top-level script with `if __name__ == "__main__":` and `workers=2` succeeds.
        2. A top-level script WITHOUT `if __name__ == "__main__":` on a multi-MB font (triggering
           BrokenPipeError in the parent while sending initargs) exits with our wrapped RuntimeError
           as the final line of stderr.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E00]
        with tempfile.TemporaryDirectory() as tmp:
            font_path = Path(tmp) / "SubprocFont.ttf"
            out_dir = Path(tmp) / "subproc_out"
            tt = create_synthetic_ttfont(sample_cps, family_name="Subproc Font")
            pad = DefaultTable("PAD ")
            pad.data = b"\x00" * (4 * 1024 * 1024)
            tt["PAD "] = pad
            tt.save(font_path, reorderTables=False)

            src_dir = Path(__file__).resolve().parent.parent / "src"

            # 1. With `if __name__ == "__main__":` -> succeeds
            script_ok = Path(tmp) / "run_slice_ok.py"
            script_ok.write_text(
                f"import sys\n"
                f"sys.path.insert(0, {str(src_dir)!r})\n"
                f"from pathlib import Path\n"
                f"from cleome import slice_font\n"
                f"if __name__ == '__main__':\n"
                f"    res = slice_font({str(font_path)!r}, out_dir=Path({str(out_dir)!r}), workers=2)\n"
                f"    assert res.css_path.exists()\n",
                encoding="utf-8",
            )
            proc_ok = subprocess.run(
                [sys.executable, str(script_ok)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc_ok.returncode, 0, f"Subprocess failed: {proc_ok.stderr}"
            )

            # 2. Without `if __name__ == "__main__":` -> parent catches BrokenPipeError/BrokenProcessPool
            # and prints wrapped RuntimeError on the final line of stderr
            script_bad = Path(tmp) / "run_slice_no_guard.py"
            out_bad = Path(tmp) / "subproc_bad_out"
            script_bad.write_text(
                f"import sys\n"
                f"sys.path.insert(0, {str(src_dir)!r})\n"
                f"from pathlib import Path\n"
                f"from cleome import slice_font\n"
                f"slice_font({str(font_path)!r}, out_dir=Path({str(out_bad)!r}), workers=2)\n",
                encoding="utf-8",
            )
            proc_bad = subprocess.run(
                [sys.executable, str(script_bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_bad.returncode, 0)
            stderr_lines = [
                ln
                for ln in proc_bad.stderr.strip().splitlines()
                if ln.strip()
                and "resource_tracker:" not in ln
                and not ln.lstrip().startswith("warnings.warn(")
            ]
            self.assertTrue(
                stderr_lines, "Expected non-empty stderr from unguarded script"
            )
            self.assertIn(
                "RuntimeError: Failed to run parallel WOFF2 worker processes.",
                stderr_lines[-1],
                f"Final stderr line did not contain wrapped RuntimeError. Got:\n{proc_bad.stderr}",
            )

    def test_package_version_matches_metadata(self) -> None:
        """
        Verify that `cleome.__version__` matches the installed package metadata version.
        """
        import importlib.metadata

        import cleome

        self.assertEqual(cleome.__version__, importlib.metadata.version("cleome"))

    def test_consumer_skill_and_readme_stay_in_sync_with_public_api(self) -> None:
        """
        Verify that `skills/cleome/SKILL.md` and `README.md` stay synchronized with `cleome.__all__`
        and runnable Python code blocks.
        """
        import ast
        import re

        import cleome

        repo_root = Path(__file__).resolve().parent.parent
        src_dir = repo_root / "src"
        skill_path = repo_root / "skills" / "cleome" / "SKILL.md"
        readme_path = repo_root / "README.md"
        skill_text = skill_path.read_text(encoding="utf-8")
        readme_text = readme_path.read_text(encoding="utf-8")

        # 1. Every runtime symbol in `cleome.__all__` must be documented in `skills/cleome/SKILL.md`
        missing_symbols = [sym for sym in cleome.__all__ if sym not in skill_text]
        self.assertFalse(
            missing_symbols,
            f"Public exports in cleome.__all__ missing from skills/cleome/SKILL.md: {missing_symbols}",
        )

        # 2. Every fenced `python` code block in `SKILL.md` and `README.md` must parse and execute cleanly
        code_block_re = re.compile(r"```python\n(.*?)```", re.DOTALL)
        sample_cps = [ord("A"), ord("あ"), ord("日"), 0x4E02]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            create_synthetic_ttfont(
                sample_cps, family_name="Source Han Sans JP", is_variable=True
            ).save(tmp_path / "SourceHanSansJP-VF.otf", reorderTables=False)
            create_synthetic_ttfont(
                sample_cps, family_name="My Font JP", is_variable=False, weight=400
            ).save(tmp_path / "MyFontJP-Regular.ttf", reorderTables=False)
            create_synthetic_ttfont(
                sample_cps, family_name="My Font JP", is_variable=False, weight=700
            ).save(tmp_path / "MyFontJP-Bold.ttf", reorderTables=False)

            env = os.environ.copy()
            existing_pypath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{src_dir}{os.pathsep}{existing_pypath}"
                if existing_pypath
                else str(src_dir)
            )

            for doc_name, doc_content in (
                ("SKILL.md", skill_text),
                ("README.md", readme_text),
            ):
                blocks = code_block_re.findall(doc_content)
                self.assertTrue(
                    blocks, f"Expected at least one ```python block in {doc_name}"
                )
                for idx, block in enumerate(blocks):
                    tree = ast.parse(block, filename=f"{doc_name}#block-{idx}")
                    self.assertTrue(tree.body)
                    res = subprocess.run(
                        [sys.executable, "-c", block],
                        cwd=tmp_path,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        res.returncode,
                        0,
                        f"{doc_name}#block-{idx} failed:\n{res.stderr}",
                    )

    def test_cli_build_rejects_css_out_colliding_with_input_font(self) -> None:
        """
        Verify `cleome build` rejects `--css-out` targeting any input font
        (single font, second input in a bundle, and equivalent relative/absolute
        paths) in both `--dry-run` and real builds before writing any files,
        while preserving valid custom CSS destinations.
        """
        sample_cps = [ord("A"), ord("あ"), ord("日")]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            reg_path = tmp_path / "reg.ttf"
            bold_path = tmp_path / "bold.ttf"
            create_synthetic_ttfont(
                sample_cps, family_name="Collision Test", weight=400
            ).save(reg_path, reorderTables=False)
            create_synthetic_ttfont(
                sample_cps, family_name="Collision Test", weight=700
            ).save(bold_path, reorderTables=False)
            orig_reg = reg_path.read_bytes()
            orig_bold = bold_path.read_bytes()

            prev_cwd = Path.cwd()
            try:
                os.chdir(tmp_path)
                cases = [
                    ("single-same-rel", ["reg.ttf"], "reg.ttf"),
                    ("bundle-second-input", ["reg.ttf", "bold.ttf"], "bold.ttf"),
                    ("rel-input-abs-css", ["reg.ttf"], str(reg_path.resolve())),
                    (
                        "abs-input-dotdot-css",
                        [str(reg_path.resolve()), str(bold_path.resolve())],
                        "./sub/../bold.ttf",
                    ),
                ]
                for label, inputs, css_out in cases:
                    for mode_name, extra_args in (
                        ("dry-run", ["--dry-run"]),
                        ("real", ["-j", "1"]),
                    ):
                        out_dir = tmp_path / f"dist-{label}-{mode_name}"
                        err_buf = StringIO()
                        with redirect_stderr(err_buf):
                            rc = cli_main(
                                [
                                    "build",
                                    *inputs,
                                    "-o",
                                    str(out_dir),
                                    "--css-out",
                                    css_out,
                                    *extra_args,
                                ]
                            )
                        self.assertEqual(
                            rc,
                            2,
                            f"Expected exit code 2 for {label} ({mode_name}), got {rc}",
                        )
                        self.assertIn("css_path", err_buf.getvalue())
                        self.assertFalse(
                            out_dir.exists(),
                            f"{label} ({mode_name}) must not create out_dir",
                        )
                        self.assertFalse(
                            (tmp_path / "sub").exists(),
                            f"{label} ({mode_name}) must not create css_out parent",
                        )
                        self.assertEqual(reg_path.read_bytes(), orig_reg)
                        self.assertEqual(bold_path.read_bytes(), orig_bold)

                # Valid custom CSS destination still succeeds and leaves inputs intact
                custom_out = tmp_path / "dist-valid"
                custom_css = tmp_path / "custom" / "bundle.css"
                with redirect_stdout(StringIO()):
                    rc_ok = cli_main(
                        [
                            "build",
                            "reg.ttf",
                            "bold.ttf",
                            "-o",
                            str(custom_out),
                            "--css-out",
                            str(custom_css),
                            "-j",
                            "1",
                        ]
                    )
                self.assertEqual(rc_ok, 0)
                self.assertTrue(custom_css.is_file())
                self.assertEqual(reg_path.read_bytes(), orig_reg)
                self.assertEqual(bold_path.read_bytes(), orig_bold)
            finally:
                os.chdir(prev_cwd)

    def test_cli_build_rejects_css_out_colliding_with_hashed_slice(self) -> None:
        """
        Issue 78 regression: verify `cleome build` rejects `--css-out` inside
        `slices_dir` matching a planned hashed slice name (exact generated
        digest, different 8-hex digest, and flat `--slices-dir .`) with exit
        code 2 in both `--dry-run` and real `-j 1` builds before any files
        change, while allowing unrelated CSS symlinks/filenames and preserving
        superseded slice pruning.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            font_v1 = tmp_path / "demo-v1.ttf"
            font_v2 = tmp_path / "demo-v2.ttf"
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02], family_name="Hash Collision"
            ).save(font_v1, reorderTables=False)
            create_synthetic_ttfont(
                [ord("A"), ord("あ"), 0x4E02, 0x4E04], family_name="Hash Collision"
            ).save(font_v2, reorderTables=False)

            # Build once to obtain an actual hashed slice filename
            base_out = tmp_path / "base-dist"
            with redirect_stdout(StringIO()):
                rc_base = cli_main(
                    ["build", str(font_v1), "-o", str(base_out), "-j", "1"]
                )
            self.assertEqual(rc_base, 0)

            base_slices_dir = base_out / "slices"
            latin_slice = next(
                p for p in base_slices_dir.iterdir() if "-latin-" in p.name
            )
            actual_name = latin_slice.name
            base_stem = actual_name.rsplit("-", 1)[0]
            actual_hash = actual_name.removeprefix(f"{base_stem}-").removesuffix(
                ".woff2"
            )
            diff_hash = "deadbeef" if actual_hash != "deadbeef" else "cafebabe"
            diff_name = f"{base_stem}-{diff_hash}.woff2"

            orig_latin_bytes = latin_slice.read_bytes()
            base_css = base_out / "hash-collision.css"
            orig_base_css = base_css.read_text(encoding="utf-8")
            orig_base_listing = sorted(p.name for p in base_slices_dir.iterdir())

            # 1. Fresh out_dir: reject exact hash, different 8-hex hash, and flat layout
            for label, slices_subdir, target_name in (
                ("exact-hash", "slices", actual_name),
                ("different-hash", "slices", diff_name),
                ("flat-different-hash", ".", diff_name),
            ):
                for mode_name, extra_args in (
                    ("dry-run", ["--dry-run"]),
                    ("real", ["-j", "1"]),
                ):
                    out_dir = tmp_path / f"fresh-{label}-{mode_name}"
                    css_target = (
                        out_dir / target_name
                        if slices_subdir == "."
                        else out_dir / slices_subdir / target_name
                    )
                    err_buf = StringIO()
                    with redirect_stderr(err_buf):
                        rc = cli_main(
                            [
                                "build",
                                str(font_v1),
                                "-o",
                                str(out_dir),
                                "--slices-dir",
                                slices_subdir,
                                "--css-out",
                                str(css_target),
                                *extra_args,
                            ]
                        )
                    self.assertEqual(
                        rc,
                        2,
                        f"Expected exit code 2 for {label} ({mode_name}), got {rc}",
                    )
                    self.assertIn("css_path", err_buf.getvalue())
                    self.assertFalse(
                        out_dir.exists(),
                        f"{label} ({mode_name}) must not create out_dir",
                    )

            # 2. Existing out_dir: reject exact and different-hash destinations without mutating disk
            for label, target_name in (
                ("existing-exact-hash", actual_name),
                ("existing-different-hash", diff_name),
            ):
                for mode_name, extra_args in (
                    ("dry-run", ["--dry-run"]),
                    ("real", ["-j", "1"]),
                ):
                    err_buf = StringIO()
                    with redirect_stderr(err_buf):
                        rc = cli_main(
                            [
                                "build",
                                str(font_v1),
                                "-o",
                                str(base_out),
                                "--css-out",
                                str(base_slices_dir / target_name),
                                *extra_args,
                            ]
                        )
                    self.assertEqual(
                        rc,
                        2,
                        f"Expected exit code 2 for {label} ({mode_name}), got {rc}",
                    )
                    self.assertIn("css_path", err_buf.getvalue())
                    self.assertEqual(latin_slice.read_bytes(), orig_latin_bytes)
                    self.assertEqual(
                        base_css.read_text(encoding="utf-8"), orig_base_css
                    )
                    self.assertEqual(
                        sorted(p.name for p in base_slices_dir.iterdir()),
                        orig_base_listing,
                    )

            # 3. Unrelated CSS symlink pointing to a hashed slice succeeds and leaves the WOFF2 intact
            symlink_css = base_out / "custom-link.css"
            symlink_css.symlink_to(Path("slices") / actual_name)
            for mode_name, extra_args in (
                ("dry-run", ["--dry-run"]),
                ("real", ["-j", "1"]),
            ):
                with redirect_stdout(StringIO()):
                    rc_link = cli_main(
                        [
                            "build",
                            str(font_v1),
                            "-o",
                            str(base_out),
                            "--css-out",
                            str(symlink_css),
                            *extra_args,
                        ]
                    )
                self.assertEqual(
                    rc_link,
                    0,
                    f"Expected unrelated CSS symlink to succeed ({mode_name}), got {rc_link}",
                )
            self.assertTrue(symlink_css.is_file())
            self.assertFalse(symlink_css.is_symlink())
            self.assertIn("@font-face", symlink_css.read_text(encoding="utf-8"))
            self.assertEqual(latin_slice.read_bytes(), orig_latin_bytes)

            # 4. Unrelated CSS filename inside slices_dir succeeds and preserves superseded pruning
            unrelated_out = tmp_path / "unrelated-dist"
            unrelated_css = unrelated_out / "slices" / f"{base_stem}-{diff_hash}.css"
            with redirect_stdout(StringIO()):
                rc_v1 = cli_main(
                    [
                        "build",
                        str(font_v1),
                        "-o",
                        str(unrelated_out),
                        "--css-out",
                        str(unrelated_css),
                        "-j",
                        "1",
                    ]
                )
            self.assertEqual(rc_v1, 0)
            self.assertTrue(unrelated_css.is_file())
            self.assertIn("@font-face", unrelated_css.read_text(encoding="utf-8"))
            v1_rare = next(
                p
                for p in (unrelated_out / "slices").iterdir()
                if "kanji-rare-01-" in p.name
            )

            with redirect_stdout(StringIO()):
                rc_v2 = cli_main(
                    [
                        "build",
                        str(font_v2),
                        "-o",
                        str(unrelated_out),
                        "--css-out",
                        str(unrelated_css),
                        "-j",
                        "1",
                    ]
                )
            self.assertEqual(rc_v2, 0)
            self.assertTrue(unrelated_css.is_file())
            self.assertFalse(
                v1_rare.exists(),
                "Superseded hashed slice must still be pruned after atomic CSS write",
            )
            v2_rare = next(
                p
                for p in (unrelated_out / "slices").iterdir()
                if "kanji-rare-01-" in p.name
            )
            self.assertNotEqual(v1_rare.name, v2_rare.name)
            self.assertIn(v2_rare.name, unrelated_css.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
