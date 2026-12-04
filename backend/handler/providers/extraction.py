"""Smart archive inspection, safe extraction, and atomic artifact publishing."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import uuid4

from endpoints.responses.providers import CollisionPolicy, ExtractMode
from handler.providers.downloads import filename_safe
from utils.archives import SEVEN_ZIP_PATH

# Arcade / multi-chip ROMsets must remain archived for emulators and RomM.
KEEP_ARCHIVE_PLATFORMS = frozenset(
    {
        "arcade",
        "neogeoaes",
        "neogeomvs",
        "fba",
        "fbneo",
        "mame",
        "cps1",
        "cps2",
        "cps3",
        "naomi",
        "atomiswave",
    }
)

MULTIFILE_DESCRIPTOR_EXTS = frozenset({".cue", ".gdi", ".m3u", ".ccd"})

SIDECAR_EXTS = frozenset(
    {".txt", ".nfo", ".sfv", ".md5", ".sha1", ".jpg", ".jpeg", ".png", ".url", ".htm", ".html"}
)

IGNORED_MEMBER_PREFIXES = ("__macosx/",)
IGNORED_MEMBER_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})

# Opaque console container filenames (Xbox 360 STFS CON/LIVE/PIRS hashes, UUIDs, Title Updates)
_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{24,64}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_XBOX_TU_RE = re.compile(r"^(?:tu|TU)[0-9a-fA-F_]{6,}$")
_CONSOLE_FOLDER_MARKERS = frozenset(
    {"ps3_game", "00000002", "00007000", "000b0000", "000d0000", "content"}
)


class CollisionError(FileExistsError):
    """Raised when destination already exists under collision_policy='skip'."""

    def __init__(
        self,
        message: str,
        *,
        dest_name: str,
        existing_rom_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.dest_name = dest_name
        self.existing_rom_id = existing_rom_id


@dataclass(frozen=True)
class ExtractionPlan:
    strategy: Literal["keep_archive", "single", "folder"]
    target_name: str
    total_bytes: int
    reason: str


def is_ignored_member(member_path: str) -> bool:
    norm = member_path.replace("\\", "/").lstrip("/")
    lower = norm.lower()
    if any(lower.startswith(prefix) for prefix in IGNORED_MEMBER_PREFIXES):
        return True
    name = PurePosixPath(norm).name.lower()
    return not name or name in IGNORED_MEMBER_NAMES


def is_opaque_inner_name(member_path: str) -> bool:
    """Detect extensionless console hashes/IDs that lose all identity if dumped bare."""
    base = PurePosixPath(member_path.replace("\\", "/")).name
    if "." in base:
        return False
    return bool(
        _HEX_HASH_RE.fullmatch(base)
        or _UUID_RE.fullmatch(base)
        or _XBOX_TU_RE.fullmatch(base)
        or base.lower() in {"content", "data", "default"}
    )


def sanitize_folder_name(archive_name: str) -> str:
    """Turn an archive filename into a clean, filesystem-safe ROM folder name."""
    stem = Path(archive_name).stem.strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).rstrip(". ")
    cleaned = cleaned[:200].strip() or "imported_rom"
    return filename_safe(cleaned)


def choose_extraction_plan(
    archive_name: str,
    members: list[tuple[str, int]],
    *,
    platform_slug: str = "",
    extract_mode: ExtractMode = "auto",
) -> ExtractionPlan:
    """Decide whether to keep the archive, extract one ROM file, or extract into a named folder."""
    filtered = [(m, sz) for m, sz in members if not is_ignored_member(m)]
    total_bytes = sum(sz for _, sz in filtered)

    if extract_mode == "keep_archive" or (
        extract_mode == "auto" and platform_slug.lower() in KEEP_ARCHIVE_PLATFORMS
    ):
        return ExtractionPlan(
            strategy="keep_archive",
            target_name=filename_safe(archive_name),
            total_bytes=total_bytes,
            reason="Archive preserved for arcade/keep-archive mode",
        )

    if not filtered:
        return ExtractionPlan(
            strategy="single",
            target_name=filename_safe(archive_name),
            total_bytes=0,
            reason="Empty archive member list",
        )

    folder_name = sanitize_folder_name(archive_name)

    if extract_mode == "folder":
        return ExtractionPlan(
            strategy="folder",
            target_name=folder_name,
            total_bytes=total_bytes,
            reason="Explicit folder extraction requested",
        )

    if extract_mode == "single":
        largest_member, largest_size = max(filtered, key=lambda item: item[1])
        return ExtractionPlan(
            strategy="single",
            target_name=filename_safe(PurePosixPath(largest_member.replace("\\", "/")).name),
            total_bytes=largest_size,
            reason="Explicit single-file extraction requested",
        )

    # Auto mode: inspect archive contents intelligently.
    payload_members = [
        (m, sz)
        for m, sz in filtered
        if PurePosixPath(m.replace("\\", "/")).suffix.lower() not in SIDECAR_EXTS
    ] or filtered

    # 1. Multi-file disc sets (.cue/.bin, .gdi, .m3u, .ccd) -> named ROM folder
    if any(
        PurePosixPath(m.replace("\\", "/")).suffix.lower() in MULTIFILE_DESCRIPTOR_EXTS
        for m, _ in payload_members
    ):
        return ExtractionPlan(
            strategy="folder",
            target_name=folder_name,
            total_bytes=total_bytes,
            reason="Multi-file disc set extracted into ROM folder",
        )

    # 2. Console directory layouts (PS3_GAME, Xbox 360 Content/00000002/...) -> named ROM folder
    for m, _ in payload_members:
        parts = [p.lower() for p in PurePosixPath(m.replace("\\", "/")).parts[:-1]]
        if any(part in _CONSOLE_FOLDER_MARKERS for part in parts):
            return ExtractionPlan(
                strategy="folder",
                target_name=folder_name,
                total_bytes=total_bytes,
                reason="Console package folder preserved under game title",
            )

    # 3. Opaque inner payload (Xbox 360 STFS hex hash, UUID, Title Update) -> named ROM folder
    largest_member, largest_size = max(payload_members, key=lambda item: item[1])
    if is_opaque_inner_name(largest_member):
        return ExtractionPlan(
            strategy="folder",
            target_name=folder_name,
            total_bytes=total_bytes,
            reason="Opaque console payload wrapped in titled folder to preserve identity and prevent collisions",
        )

    # 4. Multiple substantial payload files (e.g. multi-track or multi-file game) -> named ROM folder
    if len(payload_members) > 1:
        substantial = [
            (m, sz)
            for m, sz in payload_members
            if sz >= max(1024 * 64, int(largest_size * 0.01))
        ]
        if len(substantial) > 1:
            return ExtractionPlan(
                strategy="folder",
                target_name=folder_name,
                total_bytes=total_bytes,
                reason="Multi-file ROM archive extracted into ROM folder",
            )

    # 5. Standard single-file ROM inside archive
    return ExtractionPlan(
        strategy="single",
        target_name=filename_safe(PurePosixPath(largest_member.replace("\\", "/")).name),
        total_bytes=largest_size,
        reason="Single ROM file extracted",
    )


def _safe_relative_parts(member_path: str) -> tuple[str, ...]:
    norm = member_path.replace("\\", "/").lstrip("/")
    if not norm or re.match(r"^[A-Za-z]:", norm):
        raise ValueError("Unsafe archive member path")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError("Archive contains path traversal")
    return tuple(parts)


def extract_archive_to_folder(
    archive_path: Path,
    dest_folder: Path,
    *,
    max_bytes: int | None = None,
    timeout: int = 900,
) -> Path:
    """Safely extract all non-junk members of an archive into `dest_folder`.

    Strips a redundant single top-level directory wrapper if every member shares one,
    validates every path against zip-slip, and enforces `max_bytes`.
    """
    dest_folder.mkdir(parents=True, exist_ok=True)
    resolved_root = dest_folder.resolve()

    if archive_path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                entries = [
                    info
                    for info in zf.infolist()
                    if not info.is_dir() and not is_ignored_member(info.filename)
                ]
                total = sum(info.file_size for info in entries)
                if max_bytes is not None and total > max_bytes:
                    raise ValueError(
                        "Extracted archive exceeds available disk space"
                    )
                if not entries:
                    raise ValueError("Archive contains no extractable files")

                parsed = [(info, _safe_relative_parts(info.filename)) for info in entries]
                strip_prefix = (
                    len(parsed[0][1]) > 1
                    and len({parts[0] for _, parts in parsed}) == 1
                )

                for info, parts in parsed:
                    rel_parts = parts[1:] if strip_prefix else parts
                    target = (resolved_root.joinpath(*rel_parts)).resolve()
                    if not target.is_relative_to(resolved_root):
                        raise ValueError("Archive member escapes destination directory")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
            return dest_folder
        except NotImplementedError:
            # Fall back to 7zz for unsupported zip compression methods (Deflate64/LZMA/PPMd).
            shutil.rmtree(dest_folder, ignore_errors=True)
            dest_folder.mkdir(parents=True, exist_ok=True)

    # Generic extraction via 7zz (.7z, .rar, .tar.*, exotic .zip)
    staging = dest_folder.parent / (dest_folder.name + ".7zz-raw")
    staging.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [SEVEN_ZIP_PATH, "x", "-y", f"-o{staging}", "--", str(archive_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            raise ValueError(
                f"Archive extraction failed ({proc.stderr.strip() or '7zz error'})"
            )

        extracted_files: list[tuple[Path, tuple[str, ...]]] = []
        total = 0
        staging_resolved = staging.resolve()
        for root_dir, _dirs, files in os.walk(staging_resolved):
            for fname in files:
                fp = Path(root_dir) / fname
                if fp.is_symlink():
                    raise ValueError("Archive contains unsafe symlinks")
                rel = fp.relative_to(staging_resolved).as_posix()
                if is_ignored_member(rel):
                    continue
                total += fp.stat().st_size
                if max_bytes is not None and total > max_bytes:
                    raise ValueError("Extracted archive exceeds available disk space")
                extracted_files.append((fp, _safe_relative_parts(rel)))

        if not extracted_files:
            raise ValueError("Archive contains no extractable files")

        strip_prefix = (
            len(extracted_files[0][1]) > 1
            and len({parts[0] for _, parts in extracted_files}) == 1
        )
        for fp, parts in extracted_files:
            rel_parts = parts[1:] if strip_prefix else parts
            target = (resolved_root.joinpath(*rel_parts)).resolve()
            if not target.is_relative_to(resolved_root):
                raise ValueError("Archive member escapes destination directory")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(fp), str(target))
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return dest_folder


def resolve_collision_destination(
    directory: Path,
    name: str,
    policy: CollisionPolicy,
    *,
    is_dir: bool = False,
    existing_rom_id: int | None = None,
) -> Path:
    """Resolve destination path under `skip`, `overwrite`, or `rename` policy."""
    candidate = directory / name
    if not candidate.exists():
        return candidate
    if policy == "skip":
        raise CollisionError(
            f'A ROM named "{name}" already exists; nothing was overwritten',
            dest_name=name,
            existing_rom_id=existing_rom_id,
        )
    if policy == "overwrite":
        return candidate
    # Rename policy: generate a clean unique name like "Game (2).zip" or "Game (2)"
    if is_dir:
        stem, suffix = name, ""
    else:
        p = Path(name)
        stem, suffix = p.stem, p.suffix
    for idx in range(2, 1000):
        alt_name = filename_safe(f"{stem} ({idx}){suffix}")
        alt = directory / alt_name
        if not alt.exists():
            return alt
    raise CollisionError(
        f'Too many existing copies of "{name}" in this platform',
        dest_name=name,
        existing_rom_id=existing_rom_id,
    )


def _dir_size(path: Path) -> int:
    total = 0
    for root_dir, _dirs, files in os.walk(path):
        for fname in files:
            total += (Path(root_dir) / fname).stat().st_size
    return total


def publish_artifact(
    source: Path,
    directory: Path,
    name: str,
    report: Callable,
    *,
    collision_policy: CollisionPolicy = "skip",
    existing_rom_id: int | None = None,
) -> Path:
    """Atomically publish a single ROM file OR multi-file ROM folder into the library."""
    directory.mkdir(parents=True, exist_ok=True)
    is_dir = source.is_dir()
    destination = resolve_collision_destination(
        directory,
        name,
        collision_policy,
        is_dir=is_dir,
        existing_rom_id=existing_rom_id,
    )
    size = _dir_size(source) if is_dir else source.stat().st_size
    free = shutil.disk_usage(directory).free
    if free < size + 64 * 1024**2:
        raise ValueError("Not enough library disk space")

    if not is_dir:
        temporary = destination.with_name("." + uuid4().hex + ".provider-part")
        try:
            with source.open("rb") as incoming, temporary.open("xb") as output:
                copied = 0
                while chunk := incoming.read(1024 * 1024):
                    output.write(chunk)
                    copied += len(chunk)
                    report(
                        phase="importing",
                        completed_bytes=copied,
                        total_bytes=size,
                        progress=copied / size if size else 1.0,
                    )
                output.flush()
                os.fsync(output.fileno())
            if collision_policy == "skip" and destination.exists():
                raise CollisionError(
                    f'A ROM named "{destination.name}" already exists; nothing was overwritten',
                    dest_name=destination.name,
                    existing_rom_id=existing_rom_id,
                )
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    # Folder publication: copy into hidden sibling staging dir, then swap atomically.
    staging_dir = directory / ("." + uuid4().hex + ".provider-dir")
    backup_dir: Path | None = None
    try:
        staging_dir.mkdir()
        copied = 0
        for root_dir, _dirs, files in os.walk(source):
            rel_root = Path(root_dir).relative_to(source)
            target_root = staging_dir / rel_root
            target_root.mkdir(parents=True, exist_ok=True)
            for fname in files:
                src_file = Path(root_dir) / fname
                dst_file = target_root / fname
                with src_file.open("rb") as incoming, dst_file.open("wb") as output:
                    while chunk := incoming.read(1024 * 1024):
                        output.write(chunk)
                        copied += len(chunk)
                        report(
                            phase="importing",
                            completed_bytes=copied,
                            total_bytes=size,
                            progress=copied / size if size else 1.0,
                        )
                    output.flush()
                    os.fsync(output.fileno())
        if destination.exists():
            if collision_policy == "skip":
                raise CollisionError(
                    f'A ROM named "{destination.name}" already exists; nothing was overwritten',
                    dest_name=destination.name,
                    existing_rom_id=existing_rom_id,
                )
            backup_dir = directory / ("." + uuid4().hex + ".provider-old")
            destination.rename(backup_dir)
        staging_dir.rename(destination)
        if backup_dir and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    except BaseException:
        if backup_dir and backup_dir.exists() and not destination.exists():
            backup_dir.rename(destination)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return destination
