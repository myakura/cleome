"""
Output directory, CSS path, slice path validation, and URL prefix resolution for Cleome.
"""

import os
import sys
import unicodedata
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from cleome._font.metadata import FontMetadata
from cleome._names import _split_hashed_stem, _validate_filename_token
from cleome._plan.config import BuiltSliceFile, SliceConfig, SliceSpec

_URL_PATH_SEGMENT_SAFE = "-._~:@!$&()*+,;="


def _encode_url_path_segment(segment: str) -> str:
    """Percent-encode a single URL path segment (directory or filename)."""
    return quote(segment, safe=_URL_PATH_SEGMENT_SAFE)


def _join_slice_url(url_prefix: str, filename: str) -> str:
    """Join a resolved URL prefix with a percent-encoded slice filename."""
    return f"{url_prefix}{_encode_url_path_segment(filename)}"


def _ensure_directory_creatable(dir_path: Path, label: str) -> None:
    """Raise `ValueError` if `dir_path` or any existing ancestor on disk is a non-directory file."""
    if dir_path.exists():
        if not dir_path.is_dir():
            raise ValueError(
                f"{label} must be a directory path, not an existing file: {dir_path!r}"
            )
        return
    for parent in dir_path.parents:
        if parent.exists():
            if not parent.is_dir():
                raise ValueError(
                    f"Cannot create {label} under existing file {parent!r}: {dir_path!r}"
                )
            return


def _resolve_url_prefix(
    config: SliceConfig,
    *,
    css_path: Path | str | None = None,
    slices_dir: Path | str | None = None,
) -> str:
    if config.url_prefix is not None:
        if not config.url_prefix:
            return ""
        prefix = config.url_prefix.rstrip("/")
        return f"{prefix}/" if prefix else "/"
    if css_path is not None and slices_dir is not None:
        css_dir_abs = os.path.abspath(Path(css_path).parent)
        slices_dir_abs = os.path.abspath(Path(slices_dir))
        try:
            rel_posix = Path(os.path.relpath(slices_dir_abs, css_dir_abs)).as_posix()
        except ValueError as exc:
            raise ValueError(
                "Cannot compute a relative URL from css_path to slices_dir across different drives; "
                "pass an explicit --url-prefix."
            ) from exc
        if rel_posix == ".":
            return "./"
        encoded_parts = [
            part if part in (".", "..") else _encode_url_path_segment(part)
            for part in rel_posix.split("/")
            if part
        ]
        encoded_rel = "/".join(encoded_parts)
        if not encoded_rel.startswith("."):
            return f"./{encoded_rel}/"
        return f"{encoded_rel}/"
    if config.slices_subdir == ".":
        return "./"
    encoded_subdir = "/".join(
        _encode_url_path_segment(part) for part in config.slices_subdir.split("/")
    )
    return f"./{encoded_subdir}/"


class _PreloadSlice(TypedDict):
    slice_id: str
    variant_suffix: str
    filename: str
    url: str


@dataclass(frozen=True, slots=True)
class _ResolvedOutputs:
    """Validated output paths and resolved URL prefix."""

    out_path: Path
    slices_dir: Path
    css_path: Path
    url_prefix: str


def _fs_collision_semantics() -> tuple[bool, bool]:
    """
    Return `(case_insensitive, unicode_normalize)` defaults for not-yet-created
    path components on the current platform:
    - macOS (`darwin`): case-insensitive and canonically Unicode-normalized (NFC/NFD).
    - Windows (`nt`): case-insensitive.
    - Other POSIX (e.g. Linux): case-sensitive and byte-exact.
    """
    return (sys.platform == "darwin" or os.name == "nt"), (sys.platform == "darwin")


def _normalize_component(
    name: str, *, case_insensitive: bool, unicode_normalize: bool
) -> str:
    """Normalize a path component for conservative not-yet-created collision checks."""
    if unicode_normalize:
        name = unicodedata.normalize("NFD", name)
    if case_insensitive:
        name = name.casefold()
    return name


def _same_existing_entry(path_a: Path, path_b: Path) -> bool:
    """Return True if both existing paths share the same directory-entry inode (without following leaf symlinks)."""
    try:
        return os.path.samestat(os.lstat(path_a), os.lstat(path_b))
    except OSError:
        return False


def _mkdir_output_dirs(*dirs: Path) -> list[Path]:
    """Create each directory in `dirs` (including missing parents) and return newly created paths."""
    created: list[Path] = []
    for target in dirs:
        missing: list[Path] = []
        cur = target
        while not cur.exists():
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        for part in reversed(missing):
            try:
                part.mkdir(exist_ok=False)
                created.append(part)
            except FileExistsError:
                if not part.is_dir():
                    for d in reversed(created):
                        with suppress(OSError):
                            d.rmdir()
                    raise
    return created


def _validate_css_against_existing_dirs(
    outputs: _ResolvedOutputs,
    config: SliceConfig,
    metas: Sequence[FontMetadata],
    variant_plans: Sequence[Sequence[SliceSpec]],
) -> None:
    """
    Re-check CSS vs output-directory and planned-slice collisions using actual
    filesystem identity (`lstat` + `samestat`) after output directories exist
    and before exporting any `.woff2` slices.
    """
    out_resolved = outputs.out_path.resolve()
    slices_resolved = outputs.slices_dir.resolve()
    css_entry_path = outputs.css_path.parent.resolve() / outputs.css_path.name

    if _same_existing_entry(css_entry_path, out_resolved) or _same_existing_entry(
        css_entry_path, slices_resolved
    ):
        raise ValueError(
            f"css_path {outputs.css_path!r} collides with output directory"
        )

    if not _same_existing_entry(css_entry_path.parent, slices_resolved):
        return

    case_insensitive, unicode_normalize = _fs_collision_semantics()
    if css_entry_path.parent != slices_resolved:
        case_insensitive = True
        unicode_normalize = True

    seen_slice_paths: set[str] = set()
    for m, plan in zip(metas, variant_plans):
        for spec in plan:
            _validate_slice_output_path(
                m,
                spec,
                outputs.slices_dir,
                slices_resolved,
                seen_slice_paths,
                filename_hash=config.filename_hash,
                css_resolved=outputs.css_path.resolve(),
                css_path_for_err=outputs.css_path,
                css_entry_path=css_entry_path,
                css_in_slices_dir=True,
                fs_semantics=(case_insensitive, unicode_normalize),
            )


def _reject_css_built_slice_collision(
    css_path: Path, built_files: Sequence[BuiltSliceFile]
) -> None:
    """Reject writing `css_path` if its directory entry already aliases any built `.woff2` slice on disk."""
    css_entry_path = css_path.parent.resolve() / css_path.name
    try:
        css_st = os.lstat(css_entry_path)
    except OSError:
        return
    for bf in built_files:
        try:
            if os.path.samestat(css_st, os.lstat(bf.path)):
                raise ValueError(
                    f"css_path {css_path!r} collides with built slice output {bf.path!r}"
                )
        except OSError:
            continue


def _split_existing_ancestor(path: Path) -> tuple[Path, tuple[str, ...]]:
    """Split `path` into `(deepest_existing_ancestor, remaining_parts)` using `lstat`."""
    tail: list[str] = []
    cur = path
    while True:
        try:
            os.lstat(cur)
            return cur, tuple(reversed(tail))
        except OSError:
            parent = cur.parent
            if parent == cur:
                return cur, tuple(reversed(tail))
            tail.append(cur.name)
            cur = parent


def _paths_refer_to_same_entry(
    path_a: Path,
    path_b: Path,
    *,
    case_insensitive: bool,
    unicode_normalize: bool,
) -> bool:
    """
    Return True if `path_a` and `path_b` refer to the same directory entry without
    following a leaf symlink, using `lstat` inode identity for existing paths and
    platform normalization semantics for not-yet-created components.
    """
    if path_a == path_b:
        return True
    anc_a, tail_a = _split_existing_ancestor(path_a)
    anc_b, tail_b = _split_existing_ancestor(path_b)
    if len(tail_a) != len(tail_b):
        return False
    if anc_a != anc_b:
        try:
            if not os.path.samestat(os.lstat(anc_a), os.lstat(anc_b)):
                return False
        except OSError:
            return False
    if tail_a == tail_b:
        return True
    if not case_insensitive and not unicode_normalize:
        return False
    return tuple(
        _normalize_component(
            part,
            case_insensitive=case_insensitive,
            unicode_normalize=unicode_normalize,
        )
        for part in tail_a
    ) == tuple(
        _normalize_component(
            part,
            case_insensitive=case_insensitive,
            unicode_normalize=unicode_normalize,
        )
        for part in tail_b
    )


def _matches_hashed_slice_filename(
    candidate_name: str,
    base_stem: str,
    base_suffix: str,
    *,
    case_insensitive: bool,
    unicode_normalize: bool,
) -> bool:
    """Return True if `candidate_name` matches `<base_stem>-<hash8><base_suffix>`."""
    candidate = Path(candidate_name)
    norm_suffix = _normalize_component(
        candidate.suffix,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    )
    norm_base_suffix = _normalize_component(
        base_suffix,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    )
    if norm_suffix != norm_base_suffix:
        return False
    norm_stem = _normalize_component(
        candidate.stem,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    )
    norm_base_stem = _normalize_component(
        base_stem,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    )
    split_res = _split_hashed_stem(norm_stem)
    return split_res is not None and split_res[0] == norm_base_stem


def _validate_slice_output_path(
    meta: FontMetadata,
    spec: SliceSpec,
    slices_dir: Path,
    slices_resolved: Path,
    seen_slice_paths: set[str],
    *,
    filename_hash: bool,
    css_resolved: Path | None = None,
    css_path_for_err: Path | None = None,
    css_entry_path: Path | None = None,
    css_in_slices_dir: bool | None = None,
    fs_semantics: tuple[bool, bool] | None = None,
) -> tuple[str, str]:
    """Validate a single planned slice output path and return `(base_fname, str(slice_out))`."""
    base_fname = _validate_filename_token(
        spec.filename(meta.slug, meta.variant_suffix), "slice filename"
    )
    slice_out = slices_dir / base_fname
    slice_resolved = slice_out.resolve()
    if not slice_resolved.is_relative_to(slices_resolved):
        raise ValueError(
            f"Slice output path {slice_out!r} resolves outside slices_dir {slices_dir!r}"
        )
    css_target = css_entry_path if css_entry_path is not None else css_resolved
    if css_target is not None:
        case_insensitive, unicode_normalize = (
            fs_semantics if fs_semantics is not None else _fs_collision_semantics()
        )
        in_slices_dir = (
            css_in_slices_dir
            if css_in_slices_dir is not None
            else _paths_refer_to_same_entry(
                css_target.parent,
                slices_resolved,
                case_insensitive=case_insensitive,
                unicode_normalize=unicode_normalize,
            )
        )
    else:
        case_insensitive, unicode_normalize = False, False
        in_slices_dir = False

    if not filename_hash:
        if slice_out.exists() and slice_out.is_dir():
            raise ValueError(
                f"Slice output path must be a file, not an existing directory: {slice_out!r}"
            )
        if (
            css_target is not None
            and in_slices_dir
            and _normalize_component(
                css_target.name,
                case_insensitive=case_insensitive,
                unicode_normalize=unicode_normalize,
            )
            == _normalize_component(
                base_fname,
                case_insensitive=case_insensitive,
                unicode_normalize=unicode_normalize,
            )
        ):
            raise ValueError(
                f"css_path {css_path_for_err!r} collides with planned slice output {slice_out!r}"
            )
    elif css_target is not None and in_slices_dir:
        if _matches_hashed_slice_filename(
            css_target.name,
            slice_out.stem,
            slice_out.suffix,
            case_insensitive=case_insensitive,
            unicode_normalize=unicode_normalize,
        ):
            planned_hashed = slices_dir / f"{slice_out.stem}-<hash8>{slice_out.suffix}"
            raise ValueError(
                f"css_path {css_path_for_err!r} collides with planned slice output {planned_hashed!r}"
            )
    slice_str = str(slice_out)
    if slice_str in seen_slice_paths:
        raise ValueError(f"Duplicate slice output path across variants: {slice_str}")
    seen_slice_paths.add(slice_str)
    return base_fname, slice_str


def _build_preload_slices(
    items: Sequence[tuple[SliceSpec, str, str]],
    url_prefix: str,
    *,
    hash_placeholder: str = "",
) -> list[_PreloadSlice]:
    """Build the Tier 1 preload summary entries from `(spec, variant_suffix, filename)` tuples."""
    placeholder_suffix = f"-{hash_placeholder}.woff2" if hash_placeholder else ""
    preload: list[_PreloadSlice] = []
    for spec, variant_suffix, filename in items:
        if spec.tier != 1:
            continue
        if placeholder_suffix and filename.endswith(placeholder_suffix):
            stem = filename[: -len(placeholder_suffix)]
            url = f"{url_prefix}{_encode_url_path_segment(stem)}{placeholder_suffix}"
        else:
            url = _join_slice_url(url_prefix, filename)
        preload.append(
            {
                "slice_id": spec.slice_id,
                "variant_suffix": variant_suffix,
                "filename": filename,
                "url": url,
            }
        )
    return preload


def _resolve_and_validate_outputs(
    out_dir: Path | str,
    config: SliceConfig,
    metas: Sequence[FontMetadata],
    variant_plans: Sequence[Sequence[SliceSpec]],
    *,
    css_path: Path | str | None = None,
    input_paths: Sequence[Path | str] = (),
) -> _ResolvedOutputs:
    """Validate all output directories, CSS path, URL prefix, and slice filenames without mutating disk."""
    out_path = Path(out_dir)
    _ensure_directory_creatable(out_path, "out_dir")
    out_resolved = out_path.resolve()

    slices_dir = (
        out_path if config.slices_subdir == "." else (out_path / config.slices_subdir)
    )
    slices_resolved = slices_dir.resolve()
    if not slices_resolved.is_relative_to(out_resolved):
        raise ValueError(
            f"slices_dir {slices_dir!r} resolves outside out_dir {out_path!r}"
        )
    _ensure_directory_creatable(slices_dir, "slices_dir")

    if css_path is not None:
        css_path_str = str(css_path).strip()
        if not css_path_str or "\x00" in css_path_str:
            raise ValueError(f"Invalid css_path: {css_path!r}")
        resolved_css_path = Path(css_path_str)
        if not resolved_css_path.name or resolved_css_path.name in (".", ".."):
            raise ValueError(f"css_path must point to a file path, got {css_path!r}")
    else:
        resolved_css_path = out_path / f"{metas[0].slug}.css"
        if not resolved_css_path.resolve().is_relative_to(out_resolved):
            raise ValueError(
                f"css_path {resolved_css_path!r} resolves outside out_dir {out_path!r}"
            )

    _ensure_directory_creatable(resolved_css_path.parent, "css_path parent directory")
    if resolved_css_path.exists() and resolved_css_path.is_dir():
        raise ValueError(
            f"css_path must be a file path, not an existing directory: {resolved_css_path!r}"
        )
    css_resolved = resolved_css_path.resolve()
    css_entry_path = resolved_css_path.parent.resolve() / resolved_css_path.name
    fs_semantics = _fs_collision_semantics()
    case_insensitive, unicode_normalize = fs_semantics
    if _paths_refer_to_same_entry(
        css_entry_path,
        out_resolved,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    ) or _paths_refer_to_same_entry(
        css_entry_path,
        slices_resolved,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    ):
        raise ValueError(
            f"css_path {resolved_css_path!r} collides with output directory"
        )
    for input_path in input_paths:
        input_resolved = Path(input_path).resolve()
        same_path = css_resolved == input_resolved
        if not same_path and css_resolved.exists() and input_resolved.exists():
            try:
                same_path = os.path.samefile(css_resolved, input_resolved)
            except OSError:
                same_path = False
        if same_path:
            raise ValueError(
                f"css_path {resolved_css_path!r} collides with input font {input_path!r}"
            )

    url_prefix = _resolve_url_prefix(
        config, css_path=resolved_css_path, slices_dir=slices_dir
    )

    css_in_slices_dir = _paths_refer_to_same_entry(
        css_entry_path.parent,
        slices_resolved,
        case_insensitive=case_insensitive,
        unicode_normalize=unicode_normalize,
    )

    seen_slice_paths: set[str] = set()
    for m, plan in zip(metas, variant_plans):
        for spec in plan:
            _validate_slice_output_path(
                m,
                spec,
                slices_dir,
                slices_resolved,
                seen_slice_paths,
                filename_hash=config.filename_hash,
                css_resolved=css_resolved,
                css_path_for_err=resolved_css_path,
                css_entry_path=css_entry_path,
                css_in_slices_dir=css_in_slices_dir,
                fs_semantics=fs_semantics,
            )

    return _ResolvedOutputs(
        out_path=out_path,
        slices_dir=slices_dir,
        css_path=resolved_css_path,
        url_prefix=url_prefix,
    )
