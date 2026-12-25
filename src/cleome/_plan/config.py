"""
Configuration and specification types for dynamic `unicode-range` slicing.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from stixis import canonicalize

from cleome._plan.locale import SUPPORTED_LOCALES


def _require_bool(val: object, name: str) -> bool:
    if not isinstance(val, bool):
        raise TypeError(f"{name} must be a bool, got {type(val).__name__}")
    return val


def _require_positive_int(val: object, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"{name} must be an int, got {type(val).__name__}")
    if val <= 0:
        raise ValueError(f"{name} must be > 0, got {val}")
    return val


def _normalize_freq_chunks(val: object) -> tuple[tuple[int, int], ...]:
    if isinstance(val, (str, bytes)) or not isinstance(val, Iterable):
        raise TypeError(
            f"freq_chunks must be an iterable of (chunk_size, num_chunks) pairs, got {type(val).__name__}"
        )
    normalized: list[tuple[int, int]] = []
    for item in val:
        if isinstance(item, (str, bytes)) or not isinstance(item, Iterable):
            raise TypeError(
                f"freq_chunks entries must be (chunk_size, num_chunks) pairs, got {type(item).__name__}"
            )
        pair = tuple(item)
        if len(pair) != 2:
            raise ValueError(f"freq_chunks entries must have length 2, got {len(pair)}")
        chunk_size = _require_positive_int(pair[0], "freq_chunks chunk_size")
        num_chunks = _require_positive_int(pair[1], "freq_chunks num_chunks")
        normalized.append((chunk_size, num_chunks))
    return tuple(normalized)


def _normalize_str_tuple(
    val: object, name: str, *, allow_empty: bool
) -> tuple[str, ...]:
    if isinstance(val, (str, bytes)) or not isinstance(val, Iterable):
        raise TypeError(
            f"{name} must be an iterable of strings, got {type(val).__name__}"
        )
    cleaned: list[str] = []
    has_blank = False
    for item in val:
        if not isinstance(item, str):
            raise TypeError(f"{name} elements must be str, got {type(item).__name__}")
        stripped = item.strip()
        if not stripped:
            has_blank = True
        else:
            cleaned.append(stripped)
    if not allow_empty and not cleaned:
        raise ValueError(f"{name} cannot be empty")
    if has_blank:
        raise ValueError(f"{name} cannot contain empty strings")
    return tuple(cleaned)


def _validate_workers(workers: int | None) -> None:
    if workers is None:
        return
    if isinstance(workers, bool) or not isinstance(workers, int):
        raise TypeError(f"workers must be an int or None, got {type(workers).__name__}")
    if workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")


@dataclass(frozen=True, slots=True)
class SliceConfig:
    """Configuration parameters for dynamic unicode-range slicing.

    Attributes:
        locale: Target CJK slicing profile (`"auto"`, `"jp"`, `"kr"`, `"sc"`, `"tc"`, or `"hk"`).
        freq_chunks: Progressive `(chunk_size, num_chunks)` schedule for Tier 3 frequency-ranked
            characters from rank 1 downward; remaining ranked characters use `freq_tail_chunk_size`.
        freq_tail_chunk_size: Target character count per slice for remaining Tier 3 ranked characters.
        rare_chunk_size: Target character count per slice for Tier 4 rare characters.
        symbols_ext_chunk_size: Target character count per slice for Tier 2 `symbols-ext`.
    """

    locale: str = "auto"
    freq_chunks: tuple[tuple[int, int], ...] = (
        (200, 2),
        (80, 10),
    )
    freq_tail_chunk_size: int = 70
    rare_chunk_size: int = 250
    symbols_ext_chunk_size: int = 350

    layout_closure: bool = True
    layout_features: tuple[str, ...] = ("*",)
    drop_tables: tuple[str, ...] = ()
    uvs_base_repair: bool = True

    slices_subdir: str = "slices"
    url_prefix: str | None = None
    font_display: str = "swap"
    filename_hash: bool = True

    if TYPE_CHECKING:

        def __init__(
            self,
            locale: str = "auto",
            freq_chunks: Iterable[Iterable[int]] = ((200, 2), (80, 10)),
            freq_tail_chunk_size: int = 70,
            rare_chunk_size: int = 250,
            symbols_ext_chunk_size: int = 350,
            layout_closure: bool = True,
            layout_features: Iterable[str] = ("*",),
            drop_tables: Iterable[str] = (),
            uvs_base_repair: bool = True,
            slices_subdir: str = "slices",
            url_prefix: str | None = None,
            font_display: str = "swap",
            filename_hash: bool = True,
        ) -> None: ...

    def __post_init__(self) -> None:
        if not isinstance(self.locale, str):
            raise TypeError(f"locale must be a str, got {type(self.locale).__name__}")
        norm_locale = self.locale.strip().lower()
        if norm_locale not in SUPPORTED_LOCALES:
            raise ValueError(
                f"Unsupported locale {self.locale!r}; expected one of {SUPPORTED_LOCALES}"
            )
        object.__setattr__(self, "locale", norm_locale)
        object.__setattr__(
            self, "freq_chunks", _normalize_freq_chunks(self.freq_chunks)
        )
        _require_positive_int(self.freq_tail_chunk_size, "freq_tail_chunk_size")
        _require_positive_int(self.rare_chunk_size, "rare_chunk_size")
        _require_positive_int(self.symbols_ext_chunk_size, "symbols_ext_chunk_size")
        _require_bool(self.layout_closure, "layout_closure")
        object.__setattr__(
            self,
            "layout_features",
            _normalize_str_tuple(
                self.layout_features, "layout_features", allow_empty=False
            ),
        )
        object.__setattr__(
            self,
            "drop_tables",
            _normalize_str_tuple(self.drop_tables, "drop_tables", allow_empty=True),
        )
        _require_bool(self.uvs_base_repair, "uvs_base_repair")
        if not isinstance(self.slices_subdir, str):
            raise TypeError(
                f"slices_subdir must be a str, got {type(self.slices_subdir).__name__}"
            )
        subdir_str = self.slices_subdir.strip()
        if not subdir_str:
            raise ValueError("slices_subdir cannot be empty")
        subdir_norm = subdir_str.rstrip("/") or "."
        subdir_path = Path(subdir_norm)
        if (
            "\\" in subdir_str
            or "\x00" in subdir_str
            or subdir_str.startswith("/")
            or subdir_path.is_absolute()
            or bool(subdir_path.drive)
            or ".." in subdir_path.parts
        ):
            raise ValueError(
                f"slices_subdir must be a relative path inside out_dir without '..', got {self.slices_subdir!r}"
            )
        object.__setattr__(self, "slices_subdir", subdir_path.as_posix())
        if self.url_prefix is not None and not isinstance(self.url_prefix, str):
            raise TypeError(
                f"url_prefix must be a str or None, got {type(self.url_prefix).__name__}"
            )
        if not isinstance(self.font_display, str):
            raise TypeError(
                f"font_display must be a str, got {type(self.font_display).__name__}"
            )
        display_str = self.font_display.strip()
        if not display_str:
            raise ValueError("font_display cannot be empty")
        try:
            norm_display = canonicalize(
                "font-display",
                display_str,
                at_rule="@font-face",
            )
        except ValueError as exc:
            raise ValueError(
                f"Invalid CSS font-display value: {self.font_display!r}"
            ) from exc
        object.__setattr__(self, "font_display", norm_display)
        _require_bool(self.filename_hash, "filename_hash")


@dataclass(frozen=True, slots=True)
class SliceSpec:
    """Specification of a single unicode-range slice."""

    slice_id: str
    tier: int
    category: str
    description: str
    binary_codepoints: frozenset[int]
    css_unicode_range: str

    def filename(
        self, slug: str, variant_suffix: str = "", content_hash: str = ""
    ) -> str:
        stem = (
            f"{slug}-{variant_suffix}-{self.slice_id}"
            if variant_suffix
            else f"{slug}-{self.slice_id}"
        )
        if content_hash:
            return f"{stem}-{content_hash}.woff2"
        return f"{stem}.woff2"


@dataclass(frozen=True, slots=True)
class BuiltSliceFile:
    """Result metadata for a single generated `.woff2` slice file."""

    spec: SliceSpec
    filename: str
    path: Path
    size_bytes: int
    glyph_count: int
    variant_suffix: str = ""
