"""
Output directory, CSS path, slice path validation, and URL prefix resolution for Cleome.
"""

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from cleome._font.metadata import FontMetadata
from cleome._names import _split_hashed_stem, _validate_filename_token
from cleome._plan.config import SliceConfig, SliceSpec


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
    css_path: Path | None = None,
    slices_dir: Path | None = None,
) -> str:
    if config.url_prefix is not None:
        if not config.url_prefix:
            return ""
        prefix = config.url_prefix.rstrip("/")
        return f"{prefix}/" if prefix else "/"
    if css_path is not None and slices_dir is not None:
        css_dir_abs = os.path.abspath(css_path.parent)
        slices_dir_abs = os.path.abspath(slices_dir)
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
            part if part in (".", "..") else quote(part, safe="-._~:@!$&()*+,;=")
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
        quote(part, safe="-._~:@!$&()*+,;=") for part in config.slices_subdir.split("/")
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


def _is_case_insensitive_dir(dir_path: Path) -> bool:
    """Return True if existing directory `dir_path` resides on a case-insensitive filesystem."""
    try:
        dir_st = os.lstat(dir_path)
    except OSError:
        return False

    cur = dir_path
    while cur != cur.parent:
        try:
            parent_st = os.lstat(cur.parent)
        except OSError:
            break
        if parent_st.st_dev != dir_st.st_dev:
            break
        alt_name = cur.name.swapcase()
        if alt_name != cur.name:
            try:
                return os.path.samestat(
                    os.lstat(cur), os.lstat(cur.with_name(alt_name))
                )
            except OSError:
                return False
        cur = cur.parent

    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                alt_name = entry.name.swapcase()
                if alt_name == entry.name:
                    continue
                try:
                    entry_st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry_st.st_dev != dir_st.st_dev:
                    continue
                if not stat.S_ISDIR(entry_st.st_mode) and entry_st.st_nlink > 1:
                    continue
                try:
                    return os.path.samestat(entry_st, os.lstat(dir_path / alt_name))
                except OSError:
                    return False
    except OSError:
        pass
    return os.name == "nt"


def _is_case_insensitive_path(path: Path) -> bool:
    """Return True if `path` (existing or not yet created) lies on a case-insensitive filesystem."""
    ancestor, _ = _split_existing_ancestor(path)
    return _is_case_insensitive_dir(ancestor)


def _paths_refer_to_same_entry(path_a: Path, path_b: Path) -> bool:
    """
    Return True if `path_a` and `path_b` refer to the same directory entry without
    following a leaf symlink, accounting for filesystem case sensitivity even when
    one or both paths have not been created yet.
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
    if tuple(part.lower() for part in tail_a) != tuple(part.lower() for part in tail_b):
        return False
    return _is_case_insensitive_dir(anc_a)


def _matches_hashed_slice_filename(
    candidate_name: str,
    base_stem: str,
    base_suffix: str,
    *,
    case_insensitive: bool,
) -> bool:
    """Return True if `candidate_name` matches `<base_stem>-<hash8><base_suffix>`."""
    candidate = Path(candidate_name)
    if case_insensitive:
        if candidate.suffix.lower() != base_suffix.lower():
            return False
        split_res = _split_hashed_stem(candidate.stem.lower())
        return split_res is not None and split_res[0] == base_stem.lower()
    if candidate.suffix != base_suffix:
        return False
    split_res = _split_hashed_stem(candidate.stem)
    return split_res is not None and split_res[0] == base_stem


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
    slices_case_insensitive: bool | None = None,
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
        in_slices_dir = (
            css_in_slices_dir
            if css_in_slices_dir is not None
            else _paths_refer_to_same_entry(css_target.parent, slices_resolved)
        )
    else:
        in_slices_dir = False

    if not filename_hash:
        if slice_out.exists() and slice_out.is_dir():
            raise ValueError(
                f"Slice output path must be a file, not an existing directory: {slice_out!r}"
            )
        if css_target is not None and in_slices_dir:
            case_insensitive = (
                slices_case_insensitive
                if slices_case_insensitive is not None
                else _is_case_insensitive_path(slices_resolved)
            )
            same_name = (
                css_target.name.lower() == base_fname.lower()
                if case_insensitive
                else css_target.name == base_fname
            )
            if same_name:
                raise ValueError(
                    f"css_path {css_path_for_err!r} collides with planned slice output {slice_out!r}"
                )
    elif css_target is not None and in_slices_dir:
        case_insensitive = (
            slices_case_insensitive
            if slices_case_insensitive is not None
            else _is_case_insensitive_path(slices_resolved)
        )
        if _matches_hashed_slice_filename(
            css_target.name,
            slice_out.stem,
            slice_out.suffix,
            case_insensitive=case_insensitive,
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
) -> list[_PreloadSlice]:
    """Build the Tier 1 preload summary entries from `(spec, variant_suffix, filename)` tuples."""
    return [
        {
            "slice_id": spec.slice_id,
            "variant_suffix": variant_suffix,
            "filename": filename,
            "url": f"{url_prefix}{filename}",
        }
        for spec, variant_suffix, filename in items
        if spec.tier == 1
    ]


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
    if _paths_refer_to_same_entry(
        css_entry_path, out_resolved
    ) or _paths_refer_to_same_entry(css_entry_path, slices_resolved):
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
        css_entry_path.parent, slices_resolved
    )
    slices_case_insensitive = (
        _is_case_insensitive_path(slices_resolved) if css_in_slices_dir else False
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
                slices_case_insensitive=slices_case_insensitive,
            )

    return _ResolvedOutputs(
        out_path=out_path,
        slices_dir=slices_dir,
        css_path=resolved_css_path,
        url_prefix=url_prefix,
    )
