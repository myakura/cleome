---
name: cleome
description: Slice Japanese, Korean, and Chinese (JP / KR / SC / TC / HK) variable and static fonts (.ttf / .otf) into 4-tier unicode-range .woff2 chunks and @font-face CSS using the Cleome (`cleome`) Python 3.15+ library and CLI. Activate when building CJK webfont subsets, inspecting font slice plans, or generating @font-face stylesheets.
---

# Cleome (`cleome`) consumer guide

Cleome (`cleome`) is a Python 3.15+ CLI tool and library that inspects a font's `cmap` and OpenType tables (`name`, `fvar`, `OS/2`, `post`, `GSUB`, `GPOS`) and generates 4-tier `unicode-range` `.woff2` slices and `@font-face` CSS. It preserves OpenType layout features, `cmap` Format 14 UVS/IVS variation sequences, license records (`nameID` `0`, `13`, `14`), and variable font axes without mutating caller-supplied `TTFont` instances in public inspection or slicing APIs.

## Core API signatures

Only the top-level `cleome` package (`cleome.__all__`) is public.

```python
from cleome import (
    BuiltSliceFile,
    FontMetadata,
    SUPPORTED_LOCALES,
    SliceBundleResult,
    SliceConfig,
    SliceSpec,
    build_slice_plan,
    detect_font_locale,
    export_woff2_slices,
    extract_font_metadata,
    generate_css,
    slice_font,
    slice_fonts,
)

if __name__ == "__main__":
    cfg = SliceConfig(locale="jp", rare_chunk_size=250)
    plan = build_slice_plan(
        {0x0041, 0x3042, 0x65E5, 0x4E02}, config=cfg, family_name="Demo JP"
    )
    assert [s.tier for s in plan] == [4, 3, 1, 1]
    assert detect_font_locale({0x0041, 0x3042}, family_name="Demo JP") == "jp"
```

* `SliceConfig(locale="auto", freq_chunks=((200, 2), (80, 10)), freq_tail_chunk_size=70, rare_chunk_size=250, symbols_ext_chunk_size=350, layout_closure=True, layout_features=("*",), drop_tables=(), uvs_base_repair=True, slices_subdir="slices", url_prefix=None, font_display="swap", filename_hash=True)`. Frozen configuration dataclass validated in `__post_init__`. `locale` accepts any value in `SUPPORTED_LOCALES` (`"auto"`, `"jp"`, `"kr"`, `"sc"`, `"tc"`, `"hk"`). `freq_chunks` accepts an iterable of `(chunk_size, num_chunks)` positive-`int` pairs and normalizes both outer and inner pairs to tuples (`bool` and non-`int` values or bare `str`/`bytes` raise `TypeError`; `<= 0` or wrong pair length raises `ValueError`); `freq_tail_chunk_size`, `rare_chunk_size`, and `symbols_ext_chunk_size` require positive `int` values (`bool` and non-`int` values raise `TypeError`; `<= 0` raises `ValueError`). `layout_features` and `drop_tables` accept iterables of non-empty strings, strip and normalize them to tuples (keeping `SliceConfig` hashable), and reject bare `str`/`bytes` or non-`str` elements with `TypeError` and blank strings with `ValueError` (`layout_features` cannot be empty; `drop_tables` may be empty). `layout_closure`, `uvs_base_repair`, and `filename_hash` require `bool`, and `url_prefix` requires `str | None`. `slices_subdir` rejects empty, leading-`/`, absolute or drive-prefixed, `..`, `\`, or NUL paths with `ValueError` and stores the normalized relative POSIX path (`"slices"`, `"."`, `"a/b"`). `font_display` is validated against `@font-face/font-display` via Stixis (ASCII case-insensitive CSS keywords or values containing document-global `env()`; element-dependent substitutions such as `var()`, `attr()`, `first-valid()`, and `inherit()` without `env()` raise `ValueError`, though the presence of `env()` triggers Stixis pending-substitution handling for the whole descriptor value). When `filename_hash=True` (default), each built `.woff2` filename includes an 8-character SHA-256 content digest (`<slug>(-<variant>)-<slice_id>-<hash8>.woff2`).
* `workers` (in `slice_font`, `slice_fonts`, and `export_woff2_slices`) accepts `None` or an `int >= 1` (`bool` and non-`int` raise `TypeError`; `< 1` raises `ValueError`).
* `slice_font(font, out_dir, *, family_name=None, slug=None, css_path=None, weight=None, stretch=None, style=None, config=None, workers=None) -> SliceBundleResult`. Slice one `.ttf` or `.otf` path or in-memory `TTFont` into `.woff2` files and `@font-face` CSS. Pass `css_path` to write the stylesheet to an explicit path outside `out_dir` (such as `src/styles/fonts.css` while `out_dir="public/fonts"`; when `config.url_prefix` is `None`, Cleome computes a relative URL prefix from `css_path`'s parent directory to `slices_dir`). `css_path` / `--css-out` must not collide with any input font, output directory, or planned slice output (including `<stem>-<hash8>.woff2` hashed slice names in `slices_dir` when `filename_hash=True`): predictive validation rejects known collisions with `ValueError` / CLI exit `2` before writing files, and runtime filesystem-identity safeguards prevent overwriting an existing CSS or slice file if an unexpected mount or filesystem equivalence triggers during export (which may leave unrelated `.woff2` slices written in `slices_dir`). For caller-supplied `TTFont` objects, collision detection depends on a recoverable backing filename (`reader.file.name`), so open fonts with absolute paths when changing working directories. Empty-`cmap` fonts emit an empty `slices_dir` and comment-only CSS with `built_files=()` without spawning workers. `SliceBundleResult` exposes `family_name`, `slug`, `css_path`, `css_text`, `slices_dir`, `slice_specs`, `built_files`, `fonts_metadata`, `variant_slice_specs` (all four sequence fields are immutable tuples), `locale` (the resolved CJK slicing locale), `total_woff2_bytes`, and `css_bytes`.
* `slice_fonts(fonts, out_dir, *, family_name=None, slug=None, css_path=None, weight=None, stretch=None, style=None, config=None, workers=None) -> SliceBundleResult`. Bundle multiple static or variable weights, widths, or styles into one `@font-face` stylesheet and `slices/` directory. Validates that all variants share a common family name (unless `family_name` is passed) and distinct Stixis-canonicalized `(font-weight, font-stretch, font-style)` descriptors (resolving CSS keyword aliases and identical 2-value bounds), assigns collision-free variant filename suffixes from normalized `(stretch, weight, styles)` tokens (such as `400`, `w75-400`, `400-italic`), rejects scalar single-font `weight` / `stretch` / `style` overrides when `len(fonts) > 1` with `ValueError`, and resolves `locale` once across the union of all input codepoints (`result.locale`).
* `build_slice_plan(codepoints, config=None, *, family_name="") -> list[SliceSpec]`. Build the ordered 4-tier slice plan from lowest CSS priority (`tier=4`, declared first) to highest CSS priority (`tier=1`, declared last).
* `detect_font_locale(codepoints, family_name="") -> str`. Auto-detect `"jp"`, `"kr"`, `"sc"`, `"tc"`, or `"hk"` from `family_name` tokens and `cmap` coverage ratios.
* `extract_font_metadata(font, *, family_override=None, slug_override=None, weight_override=None, stretch_override=None, style_override=None, variant_suffix="", uvs_base_repair=True) -> FontMetadata`. Extract CSS `@font-face` descriptors from `name` (preferring Windows `(3, 1, 0x0409)` and `(3, 10, 0x0409)` before legacy `(1, 0, 0)`), `fvar` (`wght` clamped to `1..1000`, `wdth`, `ital`, `slnt` clamped to `-90..90deg` - emitting `"normal"` alongside `"italic"` / `"oblique <min>deg <max>deg"` whenever the axes cover an upright `ital < 0.5` and `0deg` form), `OS/2` (`usWeightClass` clamped to `1..1000`, `fsSelection` bit 9 `OBLIQUE` and bit 0 `ITALIC`), and `post`, together with `slug`, `codepoints`, and `patched_uvs_codepoints`, without mutating `font`. `FontMetadata` stores `styles_css: tuple[str, ...] = ("normal",)` as its canonical style field (construct or update via `styles_css=("italic",)` rather than `style_css=`); `meta.style_css` is a read-only property returning `meta.styles_css[0]`. Descriptor overrides (`weight_override`, `stretch_override`, `style_override`, and the `weight` / `stretch` / `style` parameters on `slice_font` / `cleome build`) are validated via Stixis without clamping (ASCII case-insensitive CSS keywords and values containing `env()` are accepted; element-dependent substitutions such as `var()`, `attr()`, `first-valid()`, and `inherit()`, including inside `calc()`, raise `ValueError` unless `env()` is also present and triggers Stixis pending-substitution handling for the whole descriptor value).
* `export_woff2_slices(font_or_bytes, meta, slice_specs, slices_dir, config=None, workers=None) -> list[BuiltSliceFile]`. Export `.woff2` slices in parallel without mutating `font_or_bytes` (`slice_specs` accepts any `Sequence[SliceSpec]`, `slices_dir` accepts `Path | str`). When `slice_specs` yields zero active slices for `meta`, `slices_dir` is created empty and `[]` is returned without spawning workers. When `config.filename_hash=True` (default), superseded `<stem>-<hash8>.woff2` files matching stems built in the current run in `slices_dir` are pruned immediately, so callers maintaining an on-disk stylesheet must regenerate and write their CSS via `generate_css` right afterwards (or use `slice_font` / `slice_fonts`, which write CSS atomically before pruning).
* `generate_css(fonts_and_files, config=None, *, css_path=None, slices_dir=None) -> str`. Render the `@font-face` stylesheet using Stixis (`css_path` and `slices_dir` accept `Path | str | None`).

## Slicing tiers and runtime rules

See [`docs/architecture-and-rationale.md`](../../docs/architecture-and-rationale.md) for the full 4-tier cascade shadowing design and OpenType shaping rationale.

* **Four-tier CSS cascade shadowing (`Tier 4` -> `Tier 3` -> `Tier 2` -> `Tier 1`).** `Tier 4` rare ideograph/syllable slices sit at the top of the stylesheet with 1-token hex ranges (`U+XXXX-YYYY`) per Unicode block (never bridging across planes), shadowed by `Tier 3` inverted-pyramid frequency chunks (`200x2`, `80x10`, `~70` tail), `Tier 2` symbols (`symbols-ext`, `symbols-ui`), and `Tier 1` core phonetic and Latin slices (`kana-core`, `hangul-core`, `cjk-core`, `latin`) declared below.
* **Multiprocessing guard.** When `workers > 1` (or `workers=None` on multi-core systems), `slice_font`, `slice_fonts`, and `export_woff2_slices` spawn a `ProcessPoolExecutor`. Guard top-level scripts with `if __name__ == "__main__":` or pass `workers=1`.
* **Layout feature overrides.** `SliceConfig(layout_features=("*",))` keeps all OpenType layout features by default (`layout_features` cannot be empty; passing `()` or `--layout-features ""` raises a `ValueError` / usage error). Passing specific tags via `layout_features` or `--layout-features` replaces the entire list, so include vertical and composition tags (`ccmp,locl,kern,mark,mkmk,liga,palt,halt,vpal,vhal,vkrn,vert,vrt2,ruby`) when needed.

## CLI (`cleome`)

* Preview a 4-tier slice plan without writing files (read-only; validates variant descriptors, rejects `--weight` / `--stretch` / `--style` overrides across 2+ input fonts, validates planned slice filenames without importing subsetting or output modules, and reports per-variant `is_variable` plus top-level `font_type` `"variable"` / `"static"` / `"mixed"` and `is_variable` `true` / `false` / `null` in `--json` and `Type : Variable` / `Static` / `Mixed (Variable + Static)` in text output):
  * `uv run cleome plan <font.ttf> [--locale auto|jp|kr|sc|tc|hk] [--json]`
* Build `.woff2` slices and `@font-face` CSS (pass `--dry-run` to validate without writing files, `--no-filename-hash` to disable per-slice content hashes, or `--css-out` to place the stylesheet in a separate directory):
  * `uv run cleome build <font.ttf> -o dist/web [--locale auto|jp|kr|sc|tc|hk] [--css-out <path.css>] [--no-filename-hash] [--dry-run] [--json]`
  * `uv run cleome build MyFont-Regular.ttf MyFont-Bold.ttf -o dist/web-static --family "My Font"`
* Exit codes: `0` (success / `--dry-run`), `1` (runtime build or worker error), `2` (invalid arguments, CSS descriptors, or path configuration), `3` (permission denied), `4` (missing, directory, or unreadable/malformed input font).

## Host and consume generated CSS and slices

See [`docs/hosting-and-usage.md`](../../docs/hosting-and-usage.md) for complete deployment examples, HTML `<head>` ordering, preloading rules, CORS headers, and `Cache-Control` setup.

* **URL resolution (`--slices-dir`, `--url-prefix`, `--css-out`, and `--filename-hash`).** Keep defaults when serving `<slug>.css` and `slices/*.woff2` together from a static folder. Pass `--css-out` and `--url-prefix` when importing CSS into a bundler while serving `.woff2` slices from `public/` or a CDN, or pass `--no-filename-hash` when a bundler adds its own asset hash.
* **Preloading and HTTP headers.** Preload at most the Tier 1 core slices (`latin` and `kana-core`, `hangul-core`, or `cjk-core`) with `as="font" type="font/woff2" crossorigin`. Serve `.woff2` files with `Content-Type: font/woff2` (and `Access-Control-Allow-Origin` on cross-origin CDNs) without HTTP `Content-Encoding` re-compression, and use `Cache-Control: public, max-age=31536000, immutable` when content hashes are enabled.

## File Issues from consumer projects

When filing a GitHub Issue on `myakura/cleome` from a consumer project:

1. **Put one concern in each Issue.** Group related edge cases in the same area (such as slice planning, subsetting, or metadata extraction) into one Issue, and split unrelated changes into separate Issues.
2. **Use the three-section layout (`What Happens?`, `How to Reproduce?`, `What Should Happen?`).**
   * Name the Cleome function, class, or CLI command and its observed behavior.
   * Write a self-contained Python 3.15+ snippet using `cleome` and `fontTools` imports, or provide `cleome plan --json` output.
3. **Run every reproduction snippet before filing.**
   * Run the snippet with `uv run python -c "..."` or `uv run cleome plan ...` and include the actual output or traceback. Do not mix unexecuted guesses from reading source code with verified assertions.
4. **Add labels when creating the Issue.**
   * Pass `--label bug`, `--label enhancement`, or `--label documentation` to `gh issue create`, and use `--body-file <file>` when the Markdown body contains backticks.
