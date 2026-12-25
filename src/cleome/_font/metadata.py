"""
OpenType table inspection (`name`, `fvar`, `OS/2`, `post`, `cmap`) and CSS `@font-face`
descriptor extraction for Cleome.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

from fontTools.ttLib import TTFont
from stixis import SerializationOptions, canonicalize

from cleome._font.uvs import _collect_uvs_missing_base_additions
from cleome._names import _validate_filename_token

OS2_WIDTH_CLASS_TO_CSS: frozendict[int, str] = frozendict(
    {
        1: "50%",
        2: "62.5%",
        3: "75%",
        4: "87.5%",
        6: "112.5%",
        7: "125%",
        8: "150%",
        9: "200%",
    }
)

_CLEOME_CSS_OPTIONS = SerializationOptions(
    quote_char="'",
    always_quote_family_name=True,
    normalize_zero_oblique=False,
    font_face_stretch_alias="font-stretch",
    quote_font_format=True,
    min_engines=2,
)

_CSS_MIN_WEIGHT = 1.0
_CSS_MAX_WEIGHT = 1000.0
_CSS_MIN_SLANT_DEG = -90.0
_CSS_MAX_SLANT_DEG = 90.0


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(val, hi))


_CSS_WEIGHT_KEYWORDS: frozendict[str, str] = frozendict(
    {
        "normal": "400",
        "bold": "700",
    }
)

_CSS_WIDTH_KEYWORDS: frozendict[str, str] = frozendict(
    {
        "ultra-condensed": "50%",
        "extra-condensed": "62.5%",
        "condensed": "75%",
        "semi-condensed": "87.5%",
        "normal": "100%",
        "semi-expanded": "112.5%",
        "expanded": "125%",
        "extra-expanded": "150%",
        "ultra-expanded": "200%",
    }
)


def _reject_multi_font_axis_overrides(
    font_count: int,
    *,
    weight: str | None = None,
    stretch: str | None = None,
    style: str | None = None,
) -> None:
    """Reject scalar single-font axis overrides when bundling multiple input fonts."""
    if font_count <= 1:
        return
    overridden = [
        name
        for name, val in (("weight", weight), ("stretch", stretch), ("style", style))
        if val is not None
    ]
    if overridden:
        names = ", ".join(overridden)
        raise ValueError(
            f"Cannot apply single-font descriptor override ({names}) across {font_count} input fonts; "
            "omit weight/stretch/style overrides to use per-font OpenType detection, or slice each font separately."
        )


def _validate_css_descriptor(val: str, field_name: str) -> str:
    cleaned = val.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    try:
        return canonicalize(
            field_name,
            cleaned,
            at_rule="@font-face",
            options=_CLEOME_CSS_OPTIONS,
        )
    except ValueError as exc:
        raise ValueError(f"Invalid CSS {field_name} descriptor value: {val!r}") from exc


def _normalize_weight_css(weight_css: str) -> str:
    cleaned = weight_css.lower()
    if "(" in cleaned:
        return cleaned
    tokens = [_CSS_WEIGHT_KEYWORDS.get(t, t) for t in cleaned.split()]
    if len(tokens) == 2 and tokens[0] == tokens[1]:
        return tokens[0]
    return " ".join(tokens)


def _normalize_stretch_css(stretch_css: str | None) -> str:
    if stretch_css is None:
        return "100%"
    cleaned = stretch_css.lower()
    if "(" in cleaned:
        return cleaned
    tokens = [_CSS_WIDTH_KEYWORDS.get(t, t) for t in cleaned.split()]
    if len(tokens) == 2 and tokens[0] == tokens[1]:
        return tokens[0]
    return " ".join(tokens)


def _normalize_style_css(style_css: str) -> str:
    cleaned = style_css.lower()
    if "(" not in cleaned and cleaned.startswith("oblique "):
        angles = cleaned[8:].split()
        if len(angles) == 2 and angles[0] == angles[1]:
            cleaned = f"oblique {angles[0]}"
    if cleaned == "oblique 0deg":
        return "normal"
    return cleaned


def _slug_axis_token(text: str, *, prefix: str = "") -> str:
    s = text.lower().replace("%", "").replace(".", "p")
    s = re.sub(r"(^|[\s(,])-", r"\1neg", s)
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return f"{prefix}{s or 'custom'}"


@dataclass(frozen=True, slots=True)
class FontMetadata:
    """Auto-detected or user-overridden CSS @font-face metadata for a single font."""

    family_name: str
    slug: str
    is_variable: bool
    weight_css: str
    stretch_css: str | None
    styles_css: tuple[str, ...] = ("normal",)
    variant_suffix: str = ""
    codepoints: frozenset[int] = field(default_factory=frozenset)
    patched_uvs_codepoints: tuple[int, ...] = ()

    @property
    def style_css(self) -> str:
        return self.styles_css[0]

    def __post_init__(self) -> None:
        object.__setattr__(self, "slug", _validate_filename_token(self.slug, "slug"))
        if self.variant_suffix:
            object.__setattr__(
                self,
                "variant_suffix",
                _validate_filename_token(self.variant_suffix, "variant_suffix"),
            )
        object.__setattr__(
            self, "weight_css", _validate_css_descriptor(self.weight_css, "font-weight")
        )
        if self.stretch_css is not None:
            object.__setattr__(
                self,
                "stretch_css",
                _validate_css_descriptor(self.stretch_css, "font-stretch"),
            )
        if isinstance(self.styles_css, (str, bytes)) or not isinstance(
            self.styles_css, Iterable
        ):
            raise TypeError(
                f"styles_css must be an iterable of CSS font-style strings, got {type(self.styles_css).__name__}"
            )
        validated_styles: list[str] = []
        for s in self.styles_css:
            if not isinstance(s, str):
                raise TypeError(
                    f"styles_css elements must be str, got {type(s).__name__}"
                )
            validated_styles.append(_validate_css_descriptor(s, "font-style"))
        if not validated_styles:
            raise ValueError("styles_css cannot be empty")
        object.__setattr__(self, "styles_css", tuple(validated_styles))


def _slugify_family(name: str) -> str:
    """Convert a font family name (e.g. 'GenSou Sans JP') into a URL/filename slug ('gensou-sans-jp')."""
    s = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip()).strip("-").lower()
    return s or "font"


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-4:
        return str(round(val))
    return f"{val:.2f}".rstrip("0").rstrip(".")


class _OS2Table(Protocol):
    usWeightClass: int
    usWidthClass: int
    fsSelection: int


def _get_os2_table(font: TTFont) -> _OS2Table | None:
    if "OS/2" not in font:
        return None
    # fontTools populates OS/2 fields dynamically via sstruct.unpack without static attributes.
    return cast(_OS2Table, font["OS/2"])


def _detect_family_name(font: TTFont) -> str:
    if "name" not in font:
        return "Custom Font"
    name_table = font["name"]
    for name_id in (16, 1, 4):
        rec = (
            name_table.getName(name_id, 3, 1, 0x0409)
            or name_table.getName(name_id, 3, 10, 0x0409)
            or name_table.getName(name_id, 1, 0, 0)
            or name_table.getDebugName(name_id)
        )
        if rec:
            val = rec if isinstance(rec, str) else rec.toUnicode()
            if val.strip():
                return val.strip()
    return "Custom Font"


def _extract_fvar_axes(font: TTFont) -> dict[str, tuple[float, float, float]]:
    if "fvar" not in font:
        return {}
    return {
        ax.axisTag: (
            float(ax.minValue),
            float(ax.defaultValue),
            float(ax.maxValue),
        )
        for ax in font["fvar"].axes
    }


def _detect_weight_css(
    font: TTFont,
    axes: dict[str, tuple[float, float, float]],
    weight_override: str | None,
) -> str:
    if weight_override is not None:
        return weight_override
    if "wght" in axes:
        w_min, _, w_max = axes["wght"]
        w_min = _clamp(w_min, _CSS_MIN_WEIGHT, _CSS_MAX_WEIGHT)
        w_max = _clamp(w_max, _CSS_MIN_WEIGHT, _CSS_MAX_WEIGHT)
        if w_min > w_max:
            w_min, w_max = w_max, w_min
        if abs(w_min - w_max) < 1e-4:
            return _fmt_num(w_min)
        return f"{_fmt_num(w_min)} {_fmt_num(w_max)}"
    os2 = _get_os2_table(font)
    if os2 is not None:
        w = int(_clamp(float(os2.usWeightClass), _CSS_MIN_WEIGHT, _CSS_MAX_WEIGHT))
        return str(w)
    return "400"


def _detect_stretch_css(
    font: TTFont,
    axes: dict[str, tuple[float, float, float]],
    *,
    is_variable: bool,
    stretch_override: str | None,
) -> str | None:
    if stretch_override is not None:
        return stretch_override
    if "wdth" in axes:
        d_min, _, d_max = axes["wdth"]
        if abs(d_min - d_max) < 1e-4:
            return f"{_fmt_num(d_min)}%" if abs(d_min - 100.0) > 1e-4 else None
        return f"{_fmt_num(d_min)}% {_fmt_num(d_max)}%"
    if not is_variable:
        os2 = _get_os2_table(font)
        if os2 is not None:
            return OS2_WIDTH_CLASS_TO_CSS.get(int(os2.usWidthClass))
    return None


def _detect_styles_css(
    font: TTFont,
    axes: dict[str, tuple[float, float, float]],
    style_override: str | None,
) -> tuple[str, ...]:
    if style_override is not None:
        return (style_override,)

    has_ital = "ital" in axes
    has_slnt = "slnt" in axes
    slnt_oblique: str | None = None
    slnt_has_zero = True
    if has_slnt:
        s_min, _, s_max = axes["slnt"]
        if abs(s_min - s_max) < 1e-4:
            deg = _clamp(-s_min, _CSS_MIN_SLANT_DEG, _CSS_MAX_SLANT_DEG)
            if abs(deg) >= 1e-4:
                slnt_oblique = f"oblique {_fmt_num(deg)}deg"
                slnt_has_zero = False
        else:
            lo_deg = _clamp(min(-s_min, -s_max), _CSS_MIN_SLANT_DEG, _CSS_MAX_SLANT_DEG)
            hi_deg = _clamp(max(-s_min, -s_max), _CSS_MIN_SLANT_DEG, _CSS_MAX_SLANT_DEG)
            if abs(lo_deg - hi_deg) < 1e-4:
                if abs(lo_deg) >= 1e-4:
                    slnt_oblique = f"oblique {_fmt_num(lo_deg)}deg"
                    slnt_has_zero = False
            else:
                slnt_oblique = f"oblique {_fmt_num(lo_deg)}deg {_fmt_num(hi_deg)}deg"
                slnt_has_zero = lo_deg - 1e-4 <= 0.0 <= hi_deg + 1e-4

    if has_ital or has_slnt:
        ital_has_normal = (axes["ital"][0] < 0.5) if has_ital else True
        ital_has_italic = (axes["ital"][2] >= 0.5) if has_ital else False
        styles_list: list[str] = []
        if ital_has_normal and slnt_has_zero:
            styles_list.append("normal")
        if ital_has_italic:
            styles_list.append("italic")
        if slnt_oblique is not None:
            styles_list.append(slnt_oblique)
        if not styles_list:
            styles_list.append("normal")
        return tuple(styles_list)

    os2 = _get_os2_table(font)
    static_oblique = os2 is not None and bool(os2.fsSelection & 0x0200)
    static_italic = (os2 is not None and bool(os2.fsSelection & 0x01)) or (
        "post" in font and getattr(font["post"], "italicAngle", 0.0) != 0.0
    )
    if static_oblique:
        return ("oblique",)
    if static_italic:
        return ("italic",)
    return ("normal",)


def extract_font_metadata(
    font: TTFont,
    *,
    family_override: str | None = None,
    slug_override: str | None = None,
    weight_override: str | None = None,
    stretch_override: str | None = None,
    style_override: str | None = None,
    variant_suffix: str = "",
    uvs_base_repair: bool = True,
) -> FontMetadata:
    """Inspect TTFont tables (`name`, `fvar`, `OS/2`, `post`, `cmap`) to build FontMetadata without mutating `font`."""
    patched_uvs = (
        tuple(sorted(_collect_uvs_missing_base_additions(font)))
        if uvs_base_repair
        else ()
    )

    family_name = family_override or _detect_family_name(font)
    is_variable = "fvar" in font
    axes = _extract_fvar_axes(font)
    weight_css = _detect_weight_css(font, axes, weight_override)
    stretch_css = _detect_stretch_css(
        font, axes, is_variable=is_variable, stretch_override=stretch_override
    )
    styles_css = _detect_styles_css(font, axes, style_override)
    slug = slug_override or _slugify_family(family_name)

    cmap = font.getBestCmap() or {}
    codepoints = frozenset(cmap.keys()) | frozenset(patched_uvs)

    return FontMetadata(
        family_name=family_name,
        slug=slug,
        is_variable=is_variable,
        weight_css=weight_css,
        stretch_css=stretch_css,
        styles_css=styles_css,
        variant_suffix=variant_suffix,
        codepoints=codepoints,
        patched_uvs_codepoints=patched_uvs,
    )


def validate_and_compute_variant_suffixes(
    raw_metas: Sequence[FontMetadata],
    *,
    family_override: str | None = None,
) -> list[str]:
    """
    Validate that multiple input fonts can be safely bundled into a single `@font-face`
    stylesheet without silent family mismatches or duplicate `(weight, stretch, style)` descriptors,
    and return collision-free filename suffixes (`400`, `700`, `w75-400`, `w75_100-400`, `400-italic`, etc.).
    """
    if len(raw_metas) <= 1:
        return [m.variant_suffix for m in raw_metas]

    distinct_families = sorted({m.family_name for m in raw_metas})
    if family_override is None and len(distinct_families) > 1:
        raise ValueError(
            f"Input fonts have different detected font-family names ({', '.join(repr(f) for f in distinct_families)}). "
            "Slice each family separately, or pass `--family` / `family_name=...` explicitly if unifying them."
        )

    normalized_axes: list[tuple[str, str, tuple[str, ...]]] = []
    seen_descriptors: set[tuple[str, str, str]] = set()
    for m in raw_metas:
        w_key = _normalize_weight_css(m.weight_css)
        s_key = _normalize_stretch_css(m.stretch_css)
        st_keys_dict: dict[str, None] = {}
        for st_raw in m.styles_css:
            st_key = _normalize_style_css(st_raw)
            if (w_key, s_key, st_key) in seen_descriptors:
                raise ValueError(
                    f"Duplicate @font-face descriptors across input fonts: "
                    f"weight={m.weight_css!r}, stretch={m.stretch_css or 'normal'!r}, style={st_raw!r}. "
                    "Each font in a multi-file bundle must have a unique (weight, stretch, style) combination."
                )
            st_keys_dict[st_key] = None
        st_keys = tuple(st_keys_dict)
        for st_key in st_keys:
            seen_descriptors.add((w_key, s_key, st_key))
        normalized_axes.append((w_key, s_key, st_keys))

    has_multiple_stretches = len({s_key for _, s_key, _ in normalized_axes}) > 1
    has_multiple_styles = (
        len({frozenset(st_keys) for _, _, st_keys in normalized_axes}) > 1
    )

    suffixes: list[str] = []
    seen_suffixes: set[str] = set()
    for m, (w_key, s_key, st_keys) in zip(raw_metas, normalized_axes):
        if m.variant_suffix:
            suf = m.variant_suffix
        else:
            parts: list[str] = []
            if has_multiple_stretches:
                parts.append(_slug_axis_token(s_key, prefix="w"))
            parts.append(_slug_axis_token(w_key))
            non_normal_styles = [sk for sk in st_keys if sk != "normal"]
            if has_multiple_styles and non_normal_styles:
                parts.append("-".join(_slug_axis_token(sk) for sk in non_normal_styles))
            suf = "-".join(parts)
        if suf in seen_suffixes:
            raise ValueError(
                f"Duplicate variant_suffix across input fonts: {suf!r}. "
                "Each font in a multi-file bundle must produce a unique slice filename suffix."
            )
        seen_suffixes.add(suf)
        suffixes.append(suf)
    return suffixes
