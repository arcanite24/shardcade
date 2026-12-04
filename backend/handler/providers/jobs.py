"""Persistent provider jobs with concurrent HTTP workers, batched torrents, and live Socket.IO updates."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import shutil
import tempfile
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import socketio  # type: ignore
from rq.job import Job
from sqlalchemy import case, delete, func, select

from config import (
    PROVIDER_DOWNLOAD_PATH,
    PROVIDER_KEEP_SEEDING_MINUTES,
    PROVIDER_MAX_CONCURRENT_HTTP,
    PROVIDER_MAX_CONCURRENT_TORRENTS,
    REDIS_URL,
)
from endpoints.responses.providers import (
    CollisionPolicy,
    ExtractMode,
    ProviderJob,
    ProviderLibraryMatch,
    ProviderResult,
)
from handler.database.base_handler import sync_session
from handler.providers import minerva
from handler.providers.downloads import (
    TransferError,
    cleanup_torrent_if_unused,
    filename_safe,
    http_download,
    prune_staging,
    publish_file,
    staging_usage,
    torrent_download,
    torrent_download_batch,
)
from handler.providers.extraction import (
    CollisionError,
    choose_extraction_plan,
    extract_archive_to_folder,
    publish_artifact,
)
from handler.providers.platforms import normalize
from handler.redis_handler import low_prio_queue, redis_client
from models.provider_job import ProviderJobRecord
from utils.archives import _list_archive_file_members, extract_largest_archive_member
from utils.context import initialize_context
from utils.filesystem import COMPRESSED_FILE_EXTENSIONS

logger = logging.getLogger(__name__)

DISPATCHER_JOB_ID = "provider_dispatcher"
DISPATCHER_LOCK_KEY = "provider:dispatcher:running"

_SIO_LOCK = threading.Lock()
_SIO_MANAGER: socketio.RedisManager | None = None


class Cancelled(Exception):
    pass


class Paused(Exception):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _get_sio_manager() -> socketio.RedisManager | None:
    global _SIO_MANAGER
    if _SIO_MANAGER is not None:
        return _SIO_MANAGER
    with _SIO_LOCK:
        if _SIO_MANAGER is None:
            try:
                _SIO_MANAGER = socketio.RedisManager(REDIS_URL, write_only=True)
            except Exception:
                return None
    return _SIO_MANAGER


def emit_job_update(job: ProviderJob) -> None:
    """Broadcast a single job update over Socket.IO (best-effort)."""
    try:
        mgr = _get_sio_manager()
        if mgr is not None:
            mgr.emit("provider:job_updated", job.model_dump())
    except Exception:
        pass


def emit_queue_changed() -> None:
    """Broadcast a lightweight queue-changed signal (for bulk clears/reorders)."""
    try:
        mgr = _get_sio_manager()
        if mgr is not None:
            mgr.emit("provider:queue_changed", {"ts": time.time()})
    except Exception:
        pass


def to_schema(row: ProviderJobRecord) -> ProviderJob:
    return ProviderJob(
        id=row.id,
        kind=row.kind,
        state=row.state,
        phase=row.phase,
        provider=row.provider,
        method=row.method,
        name=row.name,
        platform_id=row.platform_id,
        platform_slug=row.platform_slug,
        priority=row.priority,
        collision_policy=row.collision_policy,  # type: ignore[arg-type]
        extract_mode=row.extract_mode,  # type: ignore[arg-type]
        progress=row.progress,
        completed_bytes=row.completed_bytes,
        total_bytes=row.total_bytes,
        speed_bps=row.speed_bps,
        eta_seconds=row.eta_seconds,
        seeders=row.seeders,
        peers=row.peers,
        records=row.records,
        torrent_state=row.torrent_state,
        error_code=row.error_code,
        error=row.error,
        warning=row.warning,
        rom_id=row.rom_id,
        existing_rom_id=row.existing_rom_id,
        dest_name=row.dest_name,
        created_at=_iso(row.created_at),
        started_at=_iso(row.started_at),
        finished_at=_iso(row.finished_at),
    )


def status(job: Job) -> ProviderJob:
    """Legacy RQ Job status adapter retained for unit-test compatibility."""
    meta = job.get_meta()
    actual = job.get_status().value
    state = (
        actual
        if actual in ("failed", "stopped", "canceled")
        else meta.get("state", actual)
    )
    if state == "canceled":
        state = "cancelled"
    return ProviderJob(
        id=job.id,
        state=state,
        **{
            key: meta[key]
            for key in (
                "kind",
                "name",
                "phase",
                "progress",
                "completed_bytes",
                "total_bytes",
                "records",
                "error",
                "rom_id",
            )
            if key in meta
        },
    )


def ensure_dispatcher() -> None:
    """Ensure the singleton provider dispatcher is scheduled on low_prio_queue."""
    try:
        existing = Job.fetch(DISPATCHER_JOB_ID, connection=redis_client)
        status_val = existing.get_status().value
        if status_val in ("queued", "started", "deferred", "scheduled"):
            return
        existing.delete()
    except Exception:
        pass
    try:
        low_prio_queue.enqueue(
            run_dispatcher,
            job_id=DISPATCHER_JOB_ID,
            description="Provider download dispatcher",
            job_timeout=8 * 86400,
            result_ttl=3600,
            failure_ttl=86400,
        )
    except Exception as exc:
        logger.error("Failed to enqueue provider dispatcher: %s", exc)


def ensure_dispatcher_if_pending() -> None:
    """Self-heal: wake the dispatcher if DB has queued/orphaned jobs and no dispatcher holds the lock."""
    try:
        if redis_client.exists(DISPATCHER_LOCK_KEY):
            return
        with sync_session() as session:
            has_pending = session.execute(
                select(ProviderJobRecord.id)
                .where(ProviderJobRecord.state.in_(("queued", "started")))
                .limit(1)
            ).scalar()
        if has_pending:
            ensure_dispatcher()
    except Exception:
        pass


def enqueue(kind: str, name: str, payload: dict[str, Any], *, priority: int = 0) -> ProviderJob:
    """Persist a new provider job in MariaDB and wake the concurrent dispatcher."""
    provider = ""
    method = kind
    platform_id: int | None = None
    platform_slug = ""
    result_id = ""
    option_index = 0
    collision_policy: CollisionPolicy = payload.get("collision_policy", "skip")
    extract_mode: ExtractMode = payload.get("extract_mode", "auto")
    total_bytes: int | None = None
    torrent_hash = ""

    if kind == "download" and "result" in payload:
        result = ProviderResult.model_validate(payload["result"])
        option_index = int(payload.get("option", 0))
        selected = result.options[option_index]
        provider = result.provider
        method = selected.method
        result_id = result.id
        platform_id = int(payload["platform_id"])
        total_bytes = selected.size or result.size
        platform_slug = str(payload.get("platform_slug") or result.platform or "")
        if not platform_slug and platform_id:
            try:
                from handler.database import db_platform_handler

                plat = db_platform_handler.get_platform(platform_id)
                if plat:
                    platform_slug = plat.fs_slug
            except Exception:
                pass
        if selected.method == "torrent" and result.id.startswith("minerva:"):
            try:
                entry = minerva.get_entry(result.id)
                torrent_hash = str(entry.get("info_hash", ""))
                total_bytes = total_bytes or int(entry.get("size", 0))
            except Exception:
                pass
    elif kind == "index":
        provider = "minerva"
        method = "index"

    record = ProviderJobRecord(
        id=uuid4().hex,
        kind=kind,
        state="queued",
        phase="queued",
        provider=provider,
        method=method,
        name=name[:500],
        platform_id=platform_id,
        platform_slug=platform_slug[:100],
        result_id=result_id[:255],
        option_index=option_index,
        priority=priority,
        collision_policy=collision_policy,
        extract_mode=extract_mode,
        total_bytes=total_bytes,
        torrent_hash=torrent_hash[:64],
        payload=payload,
    )
    with sync_session() as session:
        session.add(record)
        session.commit()
        session.refresh(record)
        schema = to_schema(record)

    emit_job_update(schema)
    ensure_dispatcher()
    return schema


def list_jobs(limit: int = 200) -> list[ProviderJob]:
    """Return jobs ordered with active first, queued in execution order, then recent history."""
    state_rank = case(
        (ProviderJobRecord.state == "started", 0),
        (ProviderJobRecord.state == "queued", 1),
        (ProviderJobRecord.state == "paused", 2),
        else_=3,
    )
    with sync_session() as session:
        rows = (
            session.execute(
                select(ProviderJobRecord)
                .order_by(
                    state_rank.asc(),
                    case(
                        (ProviderJobRecord.state == "queued", -ProviderJobRecord.priority),
                        else_=0,
                    ).asc(),
                    ProviderJobRecord.created_at.desc(),
                )
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [to_schema(row) for row in rows]


def _update_job(job_id: str, **fields: Any) -> ProviderJob | None:
    allowed = {
        "state",
        "phase",
        "progress",
        "completed_bytes",
        "total_bytes",
        "speed_bps",
        "eta_seconds",
        "seeders",
        "peers",
        "records",
        "torrent_state",
        "rom_id",
        "existing_rom_id",
        "dest_name",
        "error_code",
        "error",
        "warning",
        "priority",
        "collision_policy",
        "extract_mode",
        "platform_id",
        "platform_slug",
        "payload",
        "started_at",
        "finished_at",
    }
    clean = {k: v for k, v in fields.items() if k in allowed}
    if not clean:
        return None
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            return None
        for key, value in clean.items():
            setattr(row, key, value)
        session.commit()
        session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    return schema


def cancel(job_id: str) -> ProviderJob:
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            raise ValueError("Provider job not found")
        redis_client.setex(f"provider:cancel:{job_id}", 8 * 86400, "1")
        if row.state in ("queued", "paused"):
            row.state = "cancelled"
            row.phase = "cancelled"
            row.speed_bps = 0
            row.eta_seconds = None
            row.warning = None
            row.finished_at = _utc_now()
            session.commit()
            session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    return schema


def pause(job_id: str) -> ProviderJob:
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            raise ValueError("Provider job not found")
        if row.state not in ("queued", "started"):
            raise ValueError("Only queued or active jobs can be paused")
        redis_client.setex(f"provider:pause:{job_id}", 8 * 86400, "1")
        if row.state == "queued":
            row.state = "paused"
            row.phase = "paused"
            row.speed_bps = 0
            row.eta_seconds = None
            session.commit()
            session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    return schema


def resume(job_id: str) -> ProviderJob:
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            raise ValueError("Provider job not found")
        if row.state != "paused":
            raise ValueError("Only paused jobs can be resumed")
        redis_client.delete(f"provider:pause:{job_id}", f"provider:cancel:{job_id}")
        row.state = "queued"
        row.phase = "queued"
        row.warning = None
        session.commit()
        session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    ensure_dispatcher()
    return schema


def prioritize(job_id: str) -> ProviderJob:
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            raise ValueError("Provider job not found")
        if row.state != "queued":
            raise ValueError("Only queued jobs can be prioritized")
        max_prio = (
            session.execute(
                select(func.max(ProviderJobRecord.priority)).where(
                    ProviderJobRecord.state == "queued"
                )
            ).scalar()
            or 0
        )
        row.priority = int(max_prio) + 1
        session.commit()
        session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    emit_queue_changed()
    return schema


def retry(
    job_id: str,
    *,
    collision_policy: CollisionPolicy | None = None,
    extract_mode: ExtractMode | None = None,
    platform_id: int | None = None,
) -> ProviderJob:
    with sync_session() as session:
        row = session.get(ProviderJobRecord, job_id)
        if row is None:
            raise ValueError("Provider job not found")
        if row.state not in ("failed", "cancelled", "stopped"):
            raise ValueError("Only failed or cancelled jobs can be retried")
        payload = dict(row.payload or {})
        if collision_policy is not None:
            row.collision_policy = collision_policy
            payload["collision_policy"] = collision_policy
        if extract_mode is not None:
            row.extract_mode = extract_mode
            payload["extract_mode"] = extract_mode
        if platform_id is not None:
            from handler.database import db_platform_handler

            plat = db_platform_handler.get_platform(platform_id)
            if not plat:
                raise ValueError("Destination platform does not exist")
            row.platform_id = platform_id
            row.platform_slug = plat.fs_slug
            payload["platform_id"] = platform_id
            payload["platform_slug"] = plat.fs_slug

        redis_client.delete(f"provider:cancel:{job_id}", f"provider:pause:{job_id}")
        row.payload = payload
        row.state = "queued"
        row.phase = "queued"
        row.progress = 0.0
        row.completed_bytes = 0
        row.speed_bps = 0
        row.eta_seconds = None
        row.error = None
        row.error_code = None
        row.warning = None
        row.existing_rom_id = None
        row.started_at = None
        row.finished_at = None
        session.commit()
        session.refresh(row)
        schema = to_schema(row)
    emit_job_update(schema)
    ensure_dispatcher()
    return schema


def bulk_action(action: str) -> int:
    affected = 0
    with sync_session() as session:
        if action == "retry_failed":
            rows = (
                session.execute(
                    select(ProviderJobRecord).where(ProviderJobRecord.state == "failed")
                )
                .scalars()
                .all()
            )
            for row in rows:
                redis_client.delete(
                    f"provider:cancel:{row.id}", f"provider:pause:{row.id}"
                )
                row.state = "queued"
                row.phase = "queued"
                row.progress = 0.0
                row.completed_bytes = 0
                row.speed_bps = 0
                row.eta_seconds = None
                row.error = None
                row.error_code = None
                row.warning = None
                row.existing_rom_id = None
                row.started_at = None
                row.finished_at = None
                affected += 1
            session.commit()
            if affected:
                ensure_dispatcher()
        elif action == "cancel_queued":
            rows = (
                session.execute(
                    select(ProviderJobRecord).where(
                        ProviderJobRecord.state.in_(("queued", "paused"))
                    )
                )
                .scalars()
                .all()
            )
            now = _utc_now()
            for row in rows:
                redis_client.setex(f"provider:cancel:{row.id}", 8 * 86400, "1")
                row.state = "cancelled"
                row.phase = "cancelled"
                row.speed_bps = 0
                row.eta_seconds = None
                row.finished_at = now
                affected += 1
            session.commit()
        elif action == "clear_completed":
            res = session.execute(
                delete(ProviderJobRecord).where(
                    ProviderJobRecord.state.in_(("finished", "cancelled"))
                )
            )
            affected = int(res.rowcount or 0)
            session.commit()
        elif action == "clear_failed":
            res = session.execute(
                delete(ProviderJobRecord).where(ProviderJobRecord.state == "failed")
            )
            affected = int(res.rowcount or 0)
            session.commit()
        else:
            raise ValueError("Unsupported bulk action")
    if affected:
        emit_queue_changed()
    return affected


def active_torrent_hashes() -> set[str]:
    with sync_session() as session:
        rows = (
            session.execute(
                select(ProviderJobRecord.torrent_hash).where(
                    ProviderJobRecord.state.in_(("queued", "started", "paused")),
                    ProviderJobRecord.torrent_hash != "",
                )
            )
            .scalars()
            .all()
        )
        return {h for h in rows if h}


def prune_unused_staging() -> tuple[int, int]:
    return prune_staging(active_torrent_hashes())


def storage_overview() -> dict[str, Any]:
    from config import ROMM_BASE_PATH

    lib_free: int | None = None
    lib_total: int | None = None
    for candidate in (Path(ROMM_BASE_PATH) / "library" / "roms", Path(ROMM_BASE_PATH)):
        if candidate.exists():
            usage = shutil.disk_usage(candidate)
            lib_free = usage.free
            lib_total = usage.total
            break
    stg_bytes, stg_files = staging_usage()
    return {
        "library_free_bytes": lib_free,
        "library_total_bytes": lib_total,
        "staging_bytes": stg_bytes,
        "staging_files": stg_files,
    }


def find_existing_rom(
    platform_id: int, *candidate_names: str
) -> ProviderLibraryMatch | None:
    """Check if any candidate filename/stem already exists in RomM's database for this platform."""
    from models.platform import Platform
    from models.rom import Rom

    stems = {
        Path(n).stem.casefold()
        for n in candidate_names
        if n and Path(n).stem
    }
    exact = {n.casefold() for n in candidate_names if n}
    if not exact and not stems:
        return None
    try:
        with sync_session() as session:
            plat = session.get(Platform, platform_id)
            plat_slug = plat.fs_slug if plat else ""
            rows = session.execute(
                select(Rom.id, Rom.fs_name, Rom.fs_name_no_ext).where(
                    Rom.platform_id == platform_id
                )
            ).all()
            for rom_id, fs_name, fs_name_no_ext in rows:
                if (
                    fs_name.casefold() in exact
                    or (fs_name_no_ext and fs_name_no_ext.casefold() in stems)
                ):
                    return ProviderLibraryMatch(
                        rom_id=rom_id,
                        fs_name=fs_name,
                        platform_id=platform_id,
                        platform_slug=plat_slug,
                    )
    except Exception:
        return None
    return None


def annotate_library_matches(items: list[ProviderResult]) -> list[ProviderResult]:
    """Batch-annotate search results that already exist in RomM's library."""
    if not items:
        return items
    from models.platform import Platform
    from models.rom import Rom

    try:
        with sync_session() as session:
            platforms = {
                p.fs_slug.lower(): p
                for p in session.execute(select(Platform)).scalars().all()
            }
            needed_platform_ids = {
                platforms[item.platform.lower()].id
                for item in items
                if item.platform and item.platform.lower() in platforms
            }
            if not needed_platform_ids:
                return items
            rows = session.execute(
                select(Rom.id, Rom.platform_id, Rom.fs_name, Rom.fs_name_no_ext, Rom.name).where(
                    Rom.platform_id.in_(needed_platform_ids)
                )
            ).all()
    except Exception:
        return items

    by_platform_exact: dict[int, dict[str, tuple[int, str]]] = {}
    by_platform_norm: dict[int, dict[str, tuple[int, str]]] = {}
    for rom_id, plat_id, fs_name, fs_name_no_ext, rom_name in rows:
        exact_map = by_platform_exact.setdefault(plat_id, {})
        norm_map = by_platform_norm.setdefault(plat_id, {})
        exact_map[fs_name.casefold()] = (rom_id, fs_name)
        if fs_name_no_ext:
            exact_map[fs_name_no_ext.casefold()] = (rom_id, fs_name)
            norm_map[normalize(fs_name_no_ext)] = (rom_id, fs_name)
        if rom_name:
            norm_map[normalize(rom_name)] = (rom_id, fs_name)

    for item in items:
        plat = platforms.get(item.platform.lower()) if item.platform else None
        if not plat:
            continue
        exact_map = by_platform_exact.get(plat.id, {})
        norm_map = by_platform_norm.get(plat.id, {})
        match: tuple[int, str] | None = None
        if item.filename:
            match = exact_map.get(item.filename.casefold()) or exact_map.get(
                Path(item.filename).stem.casefold()
            )
            if not match:
                match = norm_map.get(normalize(Path(item.filename).stem))
        if not match and item.name:
            match = norm_map.get(normalize(item.name))
        if match:
            item.in_library = ProviderLibraryMatch(
                rom_id=match[0],
                fs_name=match[1],
                platform_id=plat.id,
                platform_slug=plat.fs_slug,
            )
    return items


def sync_index(report) -> None:
    minerva.INDEX_ROOT.mkdir(parents=True, exist_ok=True)
    _, latest = minerva.latest_remote_bundle()
    bundle = minerva.INDEX_ROOT / latest
    if not bundle.exists():
        temporary = bundle.with_suffix(".part")
        http_download(
            urljoin(minerva.MINERVA_CDN, latest),
            temporary,
            report,
            maximum=minerva.MAX_INDEX_BYTES,
            trusted_index=True,
            resume_key=f"minerva-bundle:{latest}",
        )
        temporary.replace(bundle)
    minerva.build_index(bundle, report)


@initialize_context()
async def register_rom(platform_id: int, name: str, fs_path: str) -> int:
    from handler.database import db_platform_handler, db_rom_handler
    from handler.filesystem import fs_rom_handler
    from handler.rom_files import refresh_rom_files
    from models.rom import Rom

    platform = db_platform_handler.get_platform(platform_id)
    if not platform:
        raise ValueError("Destination platform no longer exists")
    tags = fs_rom_handler.parse_tags(name)
    existing = db_rom_handler.get_roms_by_fs_name(
        platform_id=platform.id, fs_names=[name]
    )
    rom = next((r for r in existing.values() if r.fs_path == fs_path), None)
    if rom is None:
        rom = db_rom_handler.add_rom(
            Rom(
                platform_id=platform.id,
                fs_name=name,
                fs_path=fs_path,
                name=fs_rom_handler.get_file_name_with_no_tags(name),
                regions=tags.regions,
                languages=tags.languages,
                revision=tags.revision,
                version=tags.version,
                tags=tags.other_tags,
            )
        )
    await refresh_rom_files(rom)
    return rom.id


def scan_imported_rom(platform_id: int, rom_id: int) -> None:
    """Enqueue a targeted unmatched metadata scan without blocking the download worker."""
    from config import SCAN_TIMEOUT, TASK_RESULT_TTL
    from endpoints.sockets.scan import (
        report_scan_failure,
        scan_job_meta,
        scan_platforms,
    )
    from handler.redis_handler import scan_queue
    from handler.scan_handler import ScanType
    from tasks.scheduled.scan_library import enabled_metadata_sources

    sources = enabled_metadata_sources()
    if not sources:
        raise ValueError("No metadata sources enabled")
    scan_queue.enqueue(
        scan_platforms,
        at_front=True,
        on_failure=report_scan_failure,
        platform_ids=[platform_id],
        metadata_sources=sources,
        scan_type=ScanType.UNMATCHED,
        roms_ids=[rom_id],
        job_timeout=SCAN_TIMEOUT,
        result_ttl=TASK_RESULT_TTL,
        meta=scan_job_meta(ScanType.UNMATCHED),
    )


def finalize_downloaded_source(
    source: Path,
    downloaded_name: str,
    payload: dict[str, Any],
    report,
    *,
    cleanup_source: bool = False,
) -> int:
    """Extract (smartly), publish (with collision policy), register, and enqueue metadata scan."""
    from handler.database import db_platform_handler
    from handler.filesystem import fs_rom_handler

    platform = db_platform_handler.get_platform(payload["platform_id"])
    if not platform:
        raise ValueError("Destination platform no longer exists")
    fs_path = fs_rom_handler.get_roms_upload_path(platform.fs_slug)
    directory = fs_rom_handler.validate_path(fs_path)
    directory.mkdir(parents=True, exist_ok=True)

    collision_policy: CollisionPolicy = payload.get("collision_policy", "skip")
    extract_mode: ExtractMode = payload.get("extract_mode", "auto")
    name = filename_safe(downloaded_name)
    compressed = Path(name).suffix.lower() in COMPRESSED_FILE_EXTENSIONS

    extraction = (
        tempfile.TemporaryDirectory(
            prefix="provider-extract-", dir=PROVIDER_DOWNLOAD_PATH
        )
        if compressed
        else nullcontext(None)
    )
    with extraction as temporary:
        if temporary:
            report(phase="extracting", speed_bps=0, eta_seconds=None, warning=None)
            free = shutil.disk_usage(temporary).free - 64 * 1024**2
            archive_dir = Path(temporary) / "archive"
            extracted_dir = Path(temporary) / "extracted"
            archive_dir.mkdir()
            extracted_dir.mkdir()
            archive = archive_dir / name
            archive.symlink_to(source)

            members = _list_archive_file_members(archive)
            plan = choose_extraction_plan(
                name,
                members,
                platform_slug=platform.fs_slug,
                extract_mode=extract_mode,
            )

            if plan.strategy == "keep_archive":
                source_to_publish = source
                final_name = plan.target_name
            elif plan.strategy == "folder":
                if free <= 0:
                    raise TransferError(
                        "Not enough disk space to extract this archive",
                        error_code="INSUFFICIENT_SPACE",
                    )
                folder_dest = extracted_dir / plan.target_name
                extract_archive_to_folder(archive, folder_dest, max_bytes=free // 2)
                source_to_publish = folder_dest
                final_name = plan.target_name
            else:
                extracted = (
                    extract_largest_archive_member(
                        archive, extracted_dir, max_bytes=free // 2
                    )
                    if free > 0
                    else None
                )
                if extracted is None:
                    raise ValueError(
                        "Archive could not be extracted safely or lacks disk space"
                    )
                source_to_publish = extracted
                final_name = filename_safe(extracted.name)
        else:
            source_to_publish = source
            final_name = name

        existing_match = find_existing_rom(platform.id, final_name, name)
        existing_rom_id = existing_match.rom_id if existing_match else None
        destination = publish_artifact(
            source_to_publish,
            directory,
            final_name,
            report,
            collision_policy=collision_policy,
            existing_rom_id=existing_rom_id,
        )
        published_name = destination.name

    report(
        phase="registering",
        dest_name=published_name,
        speed_bps=0,
        eta_seconds=None,
        import_committed=True,
    )
    try:
        rom_id = asyncio.run(register_rom(platform.id, published_name, fs_path))
    except Exception as exc:
        raise ValueError(
            "File imported safely, but registration failed. Run a library scan to register it"
        ) from exc

    report(phase="scanning", rom_id=rom_id, progress=0.98)
    warning: str | None = None
    try:
        scan_imported_rom(platform.id, rom_id)
    except Exception:
        warning = "ROM imported, but metadata scan could not be queued; refresh metadata manually"

    report(
        phase="completed",
        progress=1.0,
        rom_id=rom_id,
        dest_name=published_name,
        speed_bps=0,
        eta_seconds=0,
        warning=warning,
    )
    if cleanup_source:
        source.unlink(missing_ok=True)
    return rom_id


def import_rom(payload: dict[str, Any], report) -> None:
    """Download a single ROM (HTTP/MEGA/single torrent) and finalize it into the library."""
    from handler.database import db_platform_handler
    from handler.filesystem import fs_rom_handler

    result = ProviderResult.model_validate(payload["result"])
    selected = result.options[payload["option"]]
    platform = db_platform_handler.get_platform(payload["platform_id"])
    if not platform:
        raise ValueError("Destination platform no longer exists")
    fs_path = fs_rom_handler.get_roms_upload_path(platform.fs_slug)
    directory = fs_rom_handler.validate_path(fs_path)
    directory.mkdir(parents=True, exist_ok=True)
    collision_policy: CollisionPolicy = payload.get("collision_policy", "skip")

    staging = Path(PROVIDER_DOWNLOAD_PATH) / "http" / result.id.replace(":", "_")
    resume_key = f"{result.provider}:{result.id}:{payload['option']}"

    if selected.method == "torrent":
        entry = minerva.get_entry(result.id)
        name = filename_safe(entry["filename"])
        if collision_policy == "skip":
            pre_match = find_existing_rom(platform.id, name)
            if (directory / name).exists() or (
                (directory / Path(name).stem).exists()
                and Path(name).suffix.lower() in COMPRESSED_FILE_EXTENSIONS
            ):
                raise CollisionError(
                    f'A ROM matching "{Path(name).stem}" already exists; nothing was overwritten',
                    dest_name=name,
                    existing_rom_id=pre_match.rom_id if pre_match else None,
                )
        source = torrent_download(entry, report)
        cleanup_src = False
    elif selected.method == "mega" or urlsplit(
        payload.get("verified_url") or ""
    ).hostname in ("mega.nz", "mega.co.nz"):
        from handler.providers.mega import download

        source, name = download(
            payload.get("verified_url") or selected.url,
            payload.get("mega_node_id"),
            staging,
            report,
        )
        name = filename_safe(name)
        cleanup_src = True
    else:
        url = payload.get("verified_url") or selected.url
        if selected.method == "verify" and not payload.get("verified_url"):
            raise ValueError(
                "Complete provider verification and supply its generated download link"
            )
        if collision_policy == "skip" and selected.filename:
            pre_name = filename_safe(selected.filename)
            if (directory / pre_name).exists():
                pre_match = find_existing_rom(platform.id, pre_name)
                raise CollisionError(
                    f'A ROM named "{pre_name}" already exists; nothing was overwritten',
                    dest_name=pre_name,
                    existing_rom_id=pre_match.rom_id if pre_match else None,
                )
        name = http_download(
            url,
            staging,
            report,
            expected_size=selected.size,
            resume_key=resume_key,
        )
        name = filename_safe(selected.filename or name)
        source = staging
        cleanup_src = True

    finalize_downloaded_source(
        source, name, payload, report, cleanup_source=cleanup_src
    )


def _check_control(job_id: str) -> str | None:
    if redis_client.exists(f"provider:cancel:{job_id}"):
        return "cancelled"
    if redis_client.exists(f"provider:pause:{job_id}"):
        return "paused"
    return None


def _make_reporter(job_id: str):
    state = {"last_save": 0.0, "phase": "starting", "committed": False}

    def report(**values: Any) -> None:
        if values.get("import_committed"):
            state["committed"] = True
        if not state["committed"]:
            ctrl = _check_control(job_id)
            if ctrl == "cancelled":
                raise Cancelled()
            if ctrl == "paused":
                raise Paused()
        values.pop("import_committed", None)
        phase = values.get("phase")
        changed = (phase is not None and phase != state["phase"]) or (
            "warning" in values or "rom_id" in values
        )
        now = time.monotonic()
        if changed or now - state["last_save"] >= 0.9:
            if phase is not None:
                state["phase"] = phase
            _update_job(job_id, **values)
            state["last_save"] = now

    return report


def _error_fields(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, CollisionError):
        return {
            "state": "failed",
            "phase": "failed",
            "speed_bps": 0,
            "eta_seconds": None,
            "error_code": "FILE_EXISTS",
            "error": str(exc),
            "dest_name": exc.dest_name,
            "existing_rom_id": exc.existing_rom_id,
            "finished_at": _utc_now(),
        }
    if isinstance(exc, TransferError):
        return {
            "state": "failed",
            "phase": "failed",
            "speed_bps": 0,
            "eta_seconds": None,
            "error_code": exc.error_code,
            "error": str(exc),
            "finished_at": _utc_now(),
        }
    message = (
        str(exc)
        if isinstance(exc, (ValueError, FileExistsError))
        else f"Provider operation failed ({type(exc).__name__}). Check configuration and retry"
    )
    code = "FILE_EXISTS" if isinstance(exc, FileExistsError) else "PROVIDER_ERROR"
    return {
        "state": "failed",
        "phase": "failed",
        "speed_bps": 0,
        "eta_seconds": None,
        "error_code": code,
        "error": message,
        "finished_at": _utc_now(),
    }


def _execute_single_job(job_id: str, kind: str, payload: dict[str, Any]) -> None:
    report = _make_reporter(job_id)
    _update_job(
        job_id,
        state="started",
        phase="starting",
        started_at=_utc_now(),
        error=None,
        error_code=None,
        warning=None,
    )
    try:
        if kind == "index":
            sync_index(report)
        else:
            import_rom(payload, report)
        _update_job(
            job_id,
            state="finished",
            phase="completed",
            progress=1.0,
            speed_bps=0,
            eta_seconds=0,
            finished_at=_utc_now(),
        )
    except Cancelled:
        _update_job(
            job_id,
            state="cancelled",
            phase="cancelled",
            speed_bps=0,
            eta_seconds=None,
            warning=None,
            finished_at=_utc_now(),
        )
    except Paused:
        _update_job(
            job_id,
            state="paused",
            phase="paused",
            speed_bps=0,
            eta_seconds=None,
        )
    except Exception as exc:  # noqa: BLE001
        _update_job(job_id, **_error_fields(exc))


def _execute_torrent_batch(
    info_hash: str,
    batch_rows: list[tuple[str, dict[str, Any]]],
    finalize_pool: concurrent.futures.ThreadPoolExecutor,
) -> None:
    """Coordinate all queued Minerva jobs sharing `info_hash` in one qBittorrent session."""
    payloads: dict[str, dict[str, Any]] = {}
    entries: dict[str, dict[str, Any]] = {}
    reporters: dict[str, Any] = {}
    finalize_futures: list[concurrent.futures.Future] = []

    def prepare_row(jid: str, payload: dict[str, Any]) -> bool:
        try:
            result = ProviderResult.model_validate(payload["result"])
            entry = minerva.get_entry(result.id)
            collision_policy: CollisionPolicy = payload.get("collision_policy", "skip")
            if collision_policy == "skip":
                from handler.database import db_platform_handler
                from handler.filesystem import fs_rom_handler

                plat = db_platform_handler.get_platform(payload["platform_id"])
                if not plat:
                    raise ValueError("Destination platform no longer exists")
                fs_path = fs_rom_handler.get_roms_upload_path(plat.fs_slug)
                directory = fs_rom_handler.validate_path(fs_path)
                fname = filename_safe(entry["filename"])
                stem = Path(fname).stem
                if (directory / fname).exists() or (
                    Path(fname).suffix.lower() in COMPRESSED_FILE_EXTENSIONS
                    and (directory / stem).exists()
                ):
                    pre = find_existing_rom(plat.id, fname, stem)
                    raise CollisionError(
                        f'A ROM matching "{stem}" already exists; nothing was overwritten',
                        dest_name=stem if (directory / stem).exists() else fname,
                        existing_rom_id=pre.rom_id if pre else None,
                    )
            payloads[jid] = payload
            entries[jid] = entry
            reporters[jid] = _make_reporter(jid)
            _update_job(
                jid,
                state="started",
                phase="metadata",
                started_at=_utc_now(),
                error=None,
                error_code=None,
                warning=None,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _update_job(jid, **_error_fields(exc))
            return False

    for jid, payload in batch_rows:
        prepare_row(jid, payload)

    if not entries:
        return

    def poll_new() -> dict[str, dict[str, Any]]:
        added: dict[str, dict[str, Any]] = {}
        with sync_session() as session:
            new_rows = (
                session.execute(
                    select(ProviderJobRecord).where(
                        ProviderJobRecord.state == "queued",
                        ProviderJobRecord.method == "torrent",
                        ProviderJobRecord.torrent_hash == info_hash,
                    )
                )
                .scalars()
                .all()
            )
            candidates = [(r.id, dict(r.payload or {})) for r in new_rows]
        for jid, payload in candidates:
            if jid not in payloads and prepare_row(jid, payload):
                added[jid] = entries[jid]
        return added

    def handle_control(jid: str) -> str | None:
        ctrl = _check_control(jid)
        if ctrl == "cancelled":
            _update_job(
                jid,
                state="cancelled",
                phase="cancelled",
                speed_bps=0,
                eta_seconds=None,
                warning=None,
                finished_at=_utc_now(),
            )
        elif ctrl == "paused":
            _update_job(
                jid,
                state="paused",
                phase="paused",
                speed_bps=0,
                eta_seconds=None,
            )
        return ctrl

    def finalize_one(jid: str, path: Path) -> None:
        try:
            entry = entries[jid]
            finalize_downloaded_source(
                path,
                entry["filename"],
                payloads[jid],
                reporters[jid],
                cleanup_source=False,
            )
            _update_job(
                jid,
                state="finished",
                phase="completed",
                progress=1.0,
                speed_bps=0,
                eta_seconds=0,
                finished_at=_utc_now(),
            )
        except Cancelled:
            _update_job(
                jid,
                state="cancelled",
                phase="cancelled",
                speed_bps=0,
                eta_seconds=None,
                finished_at=_utc_now(),
            )
        except Paused:
            _update_job(jid, state="paused", phase="paused", speed_bps=0, eta_seconds=None)
        except Exception as exc:  # noqa: BLE001
            _update_job(jid, **_error_fields(exc))

    def on_ready(jid: str, path: Path) -> None:
        finalize_futures.append(finalize_pool.submit(finalize_one, jid, path))

    def on_error(jid: str, exc: Exception) -> None:
        _update_job(jid, **_error_fields(exc))

    torrent_download_batch(
        info_hash,
        dict(entries),
        report_for=lambda jid: reporters[jid],
        is_cancelled_or_paused=handle_control,
        poll_new_entries=poll_new,
        on_file_ready=on_ready,
        on_file_error=on_error,
    )

    for fut in finalize_futures:
        try:
            fut.result()
        except Exception:
            pass

    # Clean up staging files for this torrent once no queued/paused jobs still need it.
    if PROVIDER_KEEP_SEEDING_MINUTES == 0 and info_hash not in active_torrent_hashes():
        cleanup_torrent_if_unused(info_hash, delete_files=True)


def _recover_orphaned_jobs() -> None:
    """Re-queue any jobs left in `started` after a worker crash or container restart."""
    with sync_session() as session:
        orphans = (
            session.execute(
                select(ProviderJobRecord).where(ProviderJobRecord.state == "started")
            )
            .scalars()
            .all()
        )
        for row in orphans:
            row.state = "queued"
            row.phase = "queued"
            row.speed_bps = 0
            row.eta_seconds = None
            row.warning = "Resumed automatically after worker restart"
        if orphans:
            session.commit()


def run_dispatcher() -> None:
    """Singleton RQ worker loop orchestrating concurrent HTTP/index lanes and multi-torrent batches."""
    lock = redis_client.lock(DISPATCHER_LOCK_KEY, timeout=300, blocking_timeout=2)
    if not lock.acquire(blocking=False):
        return
    try:
        _recover_orphaned_jobs()
        http_futures: dict[concurrent.futures.Future, str] = {}
        torrent_futures: dict[str, concurrent.futures.Future] = {}
        last_extend = time.monotonic()

        with (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=PROVIDER_MAX_CONCURRENT_HTTP
                + PROVIDER_MAX_CONCURRENT_TORRENTS
                + 2,
                thread_name_prefix="provider-worker",
            ) as pool,
            concurrent.futures.ThreadPoolExecutor(
                max_workers=3,
                thread_name_prefix="provider-finalize",
            ) as finalize_pool,
        ):
            while True:
                if time.monotonic() - last_extend > 60:
                    try:
                        lock.extend(300, replace_ttl=True)
                    except Exception:
                        pass
                    last_extend = time.monotonic()

                # Reap completed HTTP/index futures.
                for fut in [f for f in http_futures if f.done()]:
                    http_futures.pop(fut, None)
                    try:
                        fut.result()
                    except Exception:
                        pass

                # Reap completed torrent batch futures.
                for thash in [h for h, f in torrent_futures.items() if f.done()]:
                    fut = torrent_futures.pop(thash)
                    try:
                        fut.result()
                    except Exception:
                        pass

                # Query queued jobs ordered by priority DESC, created_at ASC.
                with sync_session() as session:
                    queued = (
                        session.execute(
                            select(ProviderJobRecord)
                            .where(ProviderJobRecord.state == "queued")
                            .order_by(
                                ProviderJobRecord.priority.desc(),
                                ProviderJobRecord.created_at.asc(),
                            )
                        )
                        .scalars()
                        .all()
                    )
                    queued_snapshot = [
                        (
                            r.id,
                            r.kind,
                            r.method,
                            r.torrent_hash,
                            dict(r.payload or {}),
                        )
                        for r in queued
                    ]

                active_ids = set(http_futures.values())

                # Launch concurrent batched torrent sessions up to PROVIDER_MAX_CONCURRENT_TORRENTS.
                if len(torrent_futures) < PROVIDER_MAX_CONCURRENT_TORRENTS:
                    seen_hashes: list[str] = []
                    for _jid, _kind, method, thash, _payload in queued_snapshot:
                        if (
                            method == "torrent"
                            and thash
                            and thash not in torrent_futures
                            and thash not in seen_hashes
                        ):
                            seen_hashes.append(thash)
                    for target_hash in seen_hashes:
                        if len(torrent_futures) >= PROVIDER_MAX_CONCURRENT_TORRENTS:
                            break
                        batch = [
                            (jid, payload)
                            for jid, _kind, method, thash, payload in queued_snapshot
                            if method == "torrent" and thash == target_hash
                        ]
                        torrent_futures[target_hash] = pool.submit(
                            _execute_torrent_batch, target_hash, batch, finalize_pool
                        )

                # Fill non-torrent slots up to PROVIDER_MAX_CONCURRENT_HTTP (+1 for index).
                for jid, kind, method, thash, payload in queued_snapshot:
                    if method == "torrent" and thash:
                        continue
                    if jid in active_ids:
                        continue
                    if len(http_futures) >= PROVIDER_MAX_CONCURRENT_HTTP + (
                        1 if kind == "index" else 0
                    ):
                        break
                    # Mark started immediately so next loop iteration never double-submits.
                    _update_job(jid, state="started", phase="starting")
                    fut = pool.submit(_execute_single_job, jid, kind, payload)
                    http_futures[fut] = jid
                    active_ids.add(jid)

                if not http_futures and not torrent_futures and not queued_snapshot:
                    break
                time.sleep(0.75)
    finally:
        try:
            lock.release()
        except Exception:
            pass
