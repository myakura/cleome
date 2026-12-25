"""
High-level font slicing pipeline (`slice_font` / `slice_fonts`) for Cleome.
"""

import io
import os
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path

from fontTools.ttLib import TTFont

from cleome._font.metadata import (
    FontMetadata,
    _reject_multi_font_axis_overrides,
    extract_font_metadata,
)
from cleome._font.subset import (
    _atomic_output_file,
    _export_woff2_slices_batch,
    _prune_superseded_hashed_slices,
    serialize_font_to_bytes,
)
from cleome._output.css import generate_css
from cleome._output.paths import (
    _mkdir_output_dirs,
    _reject_css_built_slice_collision,
    _resolve_and_validate_outputs,
    _validate_css_against_existing_dirs,
)
from cleome._plan.bundle import _prepare_font_bundle
from cleome._plan.config import (
    BuiltSliceFile,
    SliceConfig,
    SliceSpec,
    _validate_workers,
)


def _extract_ttfont_source_path(font: TTFont) -> Path | None:
    """
    Return the backing file path of an open file-backed `TTFont`, if any.

    Relies on `font.reader.file.name`, which retains relative paths as originally
    opened; callers that change working directories should open `TTFont` with
    an absolute path.
    """
    reader = getattr(font, "reader", None)
    reader_file = getattr(reader, "file", None)
    file_name = getattr(reader_file, "name", None)
    if isinstance(file_name, (str, bytes, os.PathLike)):
        decoded = os.fsdecode(file_name)
        if decoded:
            return Path(decoded)
    return None


@dataclass(frozen=True, slots=True)
class _LoadedFont:
    """Opened probe `TTFont`, worker export source, flavor hint, and optional source file path."""

    probe_tt: TTFont
    export_source: Path | bytes
    is_woff_hint: bool | None
    source_path: Path | None = None


@dataclass(frozen=True, slots=True)
class SliceBundleResult:
    """
    Complete result returned by `slice_font` / `slice_fonts`.

    - `slice_specs`: Slice plan for a single font, or the union plan across all input
      codepoints when bundling multiple fonts.
    - `variant_slice_specs`: Per-font slice plans aligned 1:1 with `fonts_metadata`
      (matching the `BuiltSliceFile.spec` items in `built_files` for each variant).
    - `locale`: Resolved CJK slicing locale (`"jp"`, `"kr"`, `"sc"`, `"tc"`, or `"hk"`).
    """

    family_name: str
    slug: str
    css_path: Path
    css_text: str
    slices_dir: Path
    slice_specs: tuple[SliceSpec, ...]
    built_files: tuple[BuiltSliceFile, ...]
    fonts_metadata: tuple[FontMetadata, ...]
    variant_slice_specs: tuple[tuple[SliceSpec, ...], ...] = ()
    locale: str = "jp"

    @property
    def total_woff2_bytes(self) -> int:
        return sum(f.size_bytes for f in self.built_files)

    @property
    def css_bytes(self) -> int:
        return len(self.css_text.encode("utf-8"))


def slice_fonts(
    fonts: Sequence[Path | str | TTFont],
    out_dir: Path | str,
    *,
    family_name: str | None = None,
    slug: str | None = None,
    css_path: Path | str | None = None,
    weight: str | None = None,
    stretch: str | None = None,
    style: str | None = None,
    config: SliceConfig | None = None,
    workers: int | None = None,
) -> SliceBundleResult:
    """
    Slice one or more input fonts (Variable or Static `.ttf`/`.otf` paths or in-memory `TTFont`s)
    into optimized `unicode-range` `.woff2` slices and generate a unified `@font-face` CSS file.

    Important: When `workers` > 1 (or `None` on multi-core machines), `ProcessPoolExecutor` is used.
    When calling this function from a script on macOS/Windows/Linux (`spawn`/`forkserver`), guard
    the script's entry point with `if __name__ == "__main__":` (or pass `workers=1`).
    """
    if isinstance(fonts, (str, bytes, Path, TTFont)) or not fonts:
        raise ValueError("At least one input font must be provided in a sequence.")
    _validate_workers(workers)
    if config is None:
        config = SliceConfig()
    _reject_multi_font_axis_overrides(
        len(fonts), weight=weight, stretch=stretch, style=style
    )

    loaded_fonts: list[_LoadedFont] = []
    with ExitStack() as stack:
        for f in fonts:
            if isinstance(f, TTFont):
                source_path = _extract_ttfont_source_path(f)
                raw_bytes = serialize_font_to_bytes(f)
                probe_tt = stack.enter_context(
                    TTFont(io.BytesIO(raw_bytes), lazy=True, recalcTimestamp=False)
                )
                loaded_fonts.append(
                    _LoadedFont(probe_tt, raw_bytes, False, source_path=source_path)
                )
            else:
                p = Path(f)
                probe_tt = stack.enter_context(
                    TTFont(p, lazy=True, recalcTimestamp=False)
                )
                loaded_fonts.append(
                    _LoadedFont(probe_tt, p, probe_tt.flavor is not None, source_path=p)
                )

        raw_metas = [
            extract_font_metadata(
                lf.probe_tt,
                family_override=family_name,
                slug_override=slug,
                weight_override=weight,
                stretch_override=stretch,
                style_override=style,
                uvs_base_repair=config.uvs_base_repair,
            )
            for lf in loaded_fonts
        ]
        prepared = _prepare_font_bundle(
            raw_metas,
            config,
            family_override=family_name,
            slug_override=slug,
        )
        outputs = _resolve_and_validate_outputs(
            out_dir,
            config,
            prepared.metas,
            prepared.variant_plans,
            css_path=css_path,
            input_paths=[
                lf.source_path for lf in loaded_fonts if lf.source_path is not None
            ],
        )

        created_dirs = _mkdir_output_dirs(
            outputs.out_path, outputs.slices_dir, outputs.css_path.parent
        )
        try:
            _validate_css_against_existing_dirs(
                outputs, config, prepared.metas, prepared.variant_plans
            )
        except ValueError:
            for d in reversed(created_dirs):
                with suppress(OSError):
                    d.rmdir()
            raise

        batch_variants: list[
            tuple[
                TTFont | bytes | Path | str,
                FontMetadata,
                Sequence[SliceSpec],
                bool | None,
            ]
        ] = [
            (lf.export_source, m, variant_specs, lf.is_woff_hint)
            for lf, m, variant_specs in zip(
                loaded_fonts, prepared.metas, prepared.variant_plans
            )
        ]
        css_entry_path = outputs.css_path.parent.resolve() / outputs.css_path.name
        variant_built_lists = _export_woff2_slices_batch(
            batch_variants,
            slices_dir=outputs.slices_dir,
            config=config,
            workers=workers,
            prune_superseded=False,
            css_entry_path=css_entry_path,
            css_path_for_err=outputs.css_path,
        )

        fonts_and_files = list(zip(prepared.metas, variant_built_lists))
        all_built_files = [bf for built in variant_built_lists for bf in built]

        css_text = generate_css(
            fonts_and_files,
            config=config,
            css_path=outputs.css_path,
            slices_dir=outputs.slices_dir,
        )
        _reject_css_built_slice_collision(outputs.css_path, all_built_files)
        with _atomic_output_file(outputs.css_path, mode="w", encoding="utf-8") as tf:
            tf.write(css_text)

        if config.filename_hash:
            _prune_superseded_hashed_slices(
                outputs.slices_dir,
                all_built_files,
                prepared.slug,
            )

        return SliceBundleResult(
            family_name=prepared.family_name,
            slug=prepared.slug,
            css_path=outputs.css_path,
            css_text=css_text,
            slices_dir=outputs.slices_dir,
            slice_specs=prepared.union_plan,
            built_files=tuple(all_built_files),
            fonts_metadata=prepared.metas,
            variant_slice_specs=prepared.variant_plans,
            locale=prepared.resolved_locale,
        )


def slice_font(
    font: Path | str | TTFont,
    out_dir: Path | str,
    *,
    family_name: str | None = None,
    slug: str | None = None,
    css_path: Path | str | None = None,
    weight: str | None = None,
    stretch: str | None = None,
    style: str | None = None,
    config: SliceConfig | None = None,
    workers: int | None = None,
) -> SliceBundleResult:
    """
    Convenience Python API to slice a single font (Variable or Static `.ttf`/`.otf` path or `TTFont`)
    into optimized `unicode-range` `.woff2` slices and generate `@font-face` CSS.

    Important: When `workers` > 1 (or `None` on multi-core machines), `ProcessPoolExecutor` is used.
    When calling this function from a script on macOS/Windows/Linux (`spawn`/`forkserver`), guard
    the script's entry point with `if __name__ == "__main__":` (or pass `workers=1`).
    """
    return slice_fonts(
        [font],
        out_dir=out_dir,
        family_name=family_name,
        slug=slug,
        css_path=css_path,
        weight=weight,
        stretch=stretch,
        style=style,
        config=config,
        workers=workers,
    )
