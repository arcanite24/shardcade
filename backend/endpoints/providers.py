from typing import Annotated, Literal

import httpx
from fastapi import HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from config import PROVIDER_QBITTORRENT_URL, ROM_PROVIDERS_ENABLED
from decorators.auth import protected_route
from endpoints.responses.providers import (
    ContentKind,
    ProviderBatchImportRequest,
    ProviderBulkJobsRequest,
    ProviderBulkJobsResponse,
    ProviderFilesRequest,
    ProviderImportRequest,
    ProviderJob,
    ProviderMegaFile,
    ProviderPruneResponse,
    ProviderResult,
    ProviderRetryRequest,
    ProviderSearch,
    ProviderStatus,
    ProviderStorageStats,
    SearchProviderId,
)
from handler.auth.constants import Scope
from handler.auth.dependencies import assert_admin
from handler.database import db_platform_handler
from handler.providers import jobs, minerva, sources
from handler.redis_handler import async_cache
from utils.router import APIRouter

router = APIRouter(prefix="/providers", tags=["providers"])

MINERVA_REMOTE_VERSION_CACHE_KEY = "provider:minerva:remote_version"


def enabled(request: Request) -> None:
    assert_admin(request)
    if not ROM_PROVIDERS_ENABLED:
        raise HTTPException(503, "ROM providers are disabled by the administrator")


async def resolve(result_id: str) -> ProviderResult:
    if result_id.startswith("minerva:"):
        try:
            return await run_in_threadpool(minerva.get_result, result_id)
        except (ValueError, OSError) as exc:
            raise HTTPException(404, "Minerva entry unavailable; search again") from exc
    raw = (
        await async_cache.get(f"provider:details:{result_id}")
        if result_id.startswith("romstime:")
        else None
    )
    raw = raw or await async_cache.get(f"provider:result:{result_id}")
    if not raw:
        raise HTTPException(404, "Search result expired; search again")
    item = ProviderResult.model_validate_json(raw)
    if item.provider == "romstime" and not item.options:
        try:
            item = await sources.romstime_options(item)
            key = f"provider:details:{item.id}"
            # Concurrent callers must receive the same option ordering.
            await async_cache.set(key, item.model_dump_json(), ex=86400, nx=True)
            raw = await async_cache.get(key)
            if raw:
                return ProviderResult.model_validate_json(raw)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, "RomsTime unavailable; try again later") from exc
    return item


async def _remote_minerva_version() -> int | None:
    try:
        cached = await async_cache.get(MINERVA_REMOTE_VERSION_CACHE_KEY)
        if cached:
            val = cached.decode() if isinstance(cached, bytes) else str(cached)
            return int(val) if val.isdigit() and int(val) > 0 else None
        version, _ = await run_in_threadpool(lambda: minerva.latest_remote_bundle(timeout=4))
        await async_cache.setex(MINERVA_REMOTE_VERSION_CACHE_KEY, 6 * 3600, str(version))
        return version
    except Exception:
        try:
            await async_cache.setex(MINERVA_REMOTE_VERSION_CACHE_KEY, 900, "0")
        except Exception:
            pass
        return None


@protected_route(router.get, "/status", [Scope.TASKS_RUN])
async def get_status(request: Request) -> ProviderStatus:
    assert_admin(request)
    if ROM_PROVIDERS_ENABLED:
        await run_in_threadpool(jobs.ensure_dispatcher_if_pending)
    state = await run_in_threadpool(minerva.index_status)
    torrent_configured = bool(PROVIDER_QBITTORRENT_URL)
    storage = await run_in_threadpool(jobs.storage_overview)
    remote_version = (
        await _remote_minerva_version() if ROM_PROVIDERS_ENABLED and state.get("index_ready") else None
    )
    local_version = state.get("index_version")
    update_available = (
        remote_version
        if (remote_version and (local_version is None or remote_version > local_version))
        else None
    )
    return ProviderStatus(
        enabled=ROM_PROVIDERS_ENABLED,
        torrent_configured=torrent_configured,
        index_update_available=update_available,
        providers=sources.provider_catalog(
            torrent_configured=torrent_configured,
            index_ready=bool(state.get("index_ready")),
        ),
        storage=ProviderStorageStats(**storage),
        jobs=await run_in_threadpool(jobs.list_jobs),
        **state,
    )


@protected_route(router.get, "/search", [Scope.TASKS_RUN])
async def search(
    request: Request,
    provider: SearchProviderId = "minerva",
    query: Annotated[str, Query(max_length=200)] = "",
    platform: Annotated[str, Query(max_length=100)] = "",
    region: Annotated[str, Query(max_length=100)] = "",
    content_kind: Annotated[Literal["", "game", "dlc", "update", "demo", "bios", "other"], Query()] = "",
    sort: Annotated[Literal["relevance", "size_desc", "size_asc", "name"], Query()] = "relevance",
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ProviderSearch:
    enabled(request)
    kind_filter: ContentKind | Literal[""] = content_kind
    try:
        if provider == "all":
            idx_state = await run_in_threadpool(minerva.index_status)

            async def _minerva_async(*args, **kwargs):
                return await run_in_threadpool(lambda: minerva.search_index(*args, **kwargs))

            res = await sources.search_all(
                _minerva_async,
                query,
                platform,
                region,
                page,
                limit,
                content_kind=kind_filter,
                sort=sort,
                index_ready=bool(idx_state.get("index_ready")),
            )
        elif provider == "minerva":
            res = await run_in_threadpool(
                lambda: minerva.search_index(
                    query,
                    platform,
                    region,
                    page,
                    limit,
                    content_kind=kind_filter,
                    sort=sort,
                )
            )
        else:
            res = await sources.search(
                provider,
                query,
                platform,
                region,
                page,
                limit,
                content_kind=kind_filter,
                sort=sort,
            )
        if res.items:
            res.items = await run_in_threadpool(jobs.annotate_library_matches, res.items)
        return res
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            502, "Provider unavailable or rate limited; try again later"
        ) from exc


@protected_route(router.get, "/results/{result_id}", [Scope.TASKS_RUN])
async def result_details(request: Request, result_id: str) -> ProviderResult:
    enabled(request)
    return await resolve(result_id)


@protected_route(router.post, "/index", [Scope.TASKS_RUN])
async def refresh_index(request: Request) -> ProviderJob:
    enabled(request)
    if any(
        j.kind == "index" and j.state in ("queued", "started")
        for j in await run_in_threadpool(jobs.list_jobs)
    ):
        raise HTTPException(409, "An index refresh is already queued or running")
    return await run_in_threadpool(jobs.enqueue, "index", "Minerva", {})


@protected_route(router.post, "/files", [Scope.TASKS_RUN])
async def mega_files(
    request: Request, body: ProviderFilesRequest
) -> list[ProviderMegaFile]:
    enabled(request)
    result = await resolve(body.result_id)
    if body.option >= len(result.options):
        raise HTTPException(422, "Select a MEGA download option")
    selected = result.options[body.option]
    if selected.method != "mega" and not (
        selected.method == "verify" and body.verified_url
    ):
        raise HTTPException(422, "Select a MEGA download option")
    from handler.providers.mega import listing

    try:
        files = await run_in_threadpool(
            listing,
            (body.verified_url or "") if selected.method == "verify" else selected.url,
        )
        return [
            ProviderMegaFile(id=f["id"], name=f["name"], size=f["size"]) for f in files
        ]
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(
            502, "MEGA folder unavailable; check the source link and try again"
        ) from exc


async def _validate_and_enqueue_download(body: ProviderImportRequest) -> ProviderJob:
    result = await resolve(body.result_id)
    if body.option >= len(result.options):
        raise HTTPException(422, "Download option does not exist")
    platform = db_platform_handler.get_platform(body.platform_id)
    if not platform:
        raise HTTPException(404, "Destination platform does not exist")
    selected = result.options[body.option]
    if selected.method == "torrent" and not PROVIDER_QBITTORRENT_URL:
        raise HTTPException(422, "Configure provider qBittorrent before downloading")
    if selected.method == "verify" and not body.verified_url:
        raise HTTPException(
            422, "Supply the generated download URL after provider verification"
        )
    if body.verified_url:
        if selected.method != "verify":
            raise HTTPException(422, "This provider does not need a replacement URL")
        try:
            sources.download_url(body.verified_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return await run_in_threadpool(
        jobs.enqueue,
        "download",
        result.name,
        {
            **body.model_dump(),
            "platform_slug": platform.fs_slug,
            "result": result.model_dump(),
        },
    )


@protected_route(router.post, "/downloads", [Scope.TASKS_RUN, Scope.ROMS_WRITE])
async def download(request: Request, body: ProviderImportRequest) -> ProviderJob:
    enabled(request)
    return await _validate_and_enqueue_download(body)


@protected_route(router.post, "/downloads/batch", [Scope.TASKS_RUN, Scope.ROMS_WRITE])
async def download_batch(
    request: Request, body: ProviderBatchImportRequest
) -> list[ProviderJob]:
    enabled(request)
    created: list[ProviderJob] = []
    for item in body.items:
        created.append(await _validate_and_enqueue_download(item))
    return created


@protected_route(router.post, "/jobs/{job_id}/cancel", [Scope.TASKS_RUN])
async def cancel(request: Request, job_id: str) -> ProviderJob:
    enabled(request)
    try:
        return await run_in_threadpool(jobs.cancel, job_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@protected_route(router.post, "/jobs/{job_id}/pause", [Scope.TASKS_RUN])
async def pause(request: Request, job_id: str) -> ProviderJob:
    enabled(request)
    try:
        return await run_in_threadpool(jobs.pause, job_id)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(code, str(exc)) from exc


@protected_route(router.post, "/jobs/{job_id}/resume", [Scope.TASKS_RUN])
async def resume(request: Request, job_id: str) -> ProviderJob:
    enabled(request)
    try:
        return await run_in_threadpool(jobs.resume, job_id)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(code, str(exc)) from exc


@protected_route(router.post, "/jobs/{job_id}/prioritize", [Scope.TASKS_RUN])
async def prioritize(request: Request, job_id: str) -> ProviderJob:
    enabled(request)
    try:
        return await run_in_threadpool(jobs.prioritize, job_id)
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(code, str(exc)) from exc


@protected_route(
    router.post, "/jobs/{job_id}/retry", [Scope.TASKS_RUN, Scope.ROMS_WRITE]
)
async def retry(
    request: Request,
    job_id: str,
    body: ProviderRetryRequest | None = None,
) -> ProviderJob:
    enabled(request)
    try:
        return await run_in_threadpool(
            lambda: jobs.retry(
                job_id,
                collision_policy=body.collision_policy if body else None,
                extract_mode=body.extract_mode if body else None,
                platform_id=body.platform_id if body else None,
            )
        )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(code, str(exc)) from exc


@protected_route(router.post, "/jobs/bulk", [Scope.TASKS_RUN, Scope.ROMS_WRITE])
async def bulk_jobs(
    request: Request, body: ProviderBulkJobsRequest
) -> ProviderBulkJobsResponse:
    enabled(request)
    try:
        affected = await run_in_threadpool(jobs.bulk_action, body.action)
        return ProviderBulkJobsResponse(affected=affected)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@protected_route(router.post, "/storage/prune", [Scope.TASKS_RUN])
async def prune_storage(request: Request) -> ProviderPruneResponse:
    enabled(request)
    removed, reclaimed = await run_in_threadpool(jobs.prune_unused_staging)
    return ProviderPruneResponse(removed_files=removed, reclaimed_bytes=reclaimed)
