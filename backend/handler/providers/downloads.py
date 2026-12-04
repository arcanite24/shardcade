"""Bounded downloads and selective torrents staged outside the library."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urljoin
from uuid import uuid4

import httpx

from config import (
    PROVIDER_DOWNLOAD_PATH,
    PROVIDER_HTTP_RETRIES,
    PROVIDER_KEEP_SEEDING_MINUTES,
    PROVIDER_QBITTORRENT_PASSWORD,
    PROVIDER_QBITTORRENT_SAVE_PATH,
    PROVIDER_QBITTORRENT_URL,
    PROVIDER_QBITTORRENT_USERNAME,
    PROVIDER_STALL_TIMEOUT_SECONDS,
)
from handler.providers.minerva import INDEX_ROOT, safe_torrent_path
from handler.providers.sources import download_url
from utils.context import create_httpx_client

QBIT_CATEGORY = "romm-providers"
FILE_PRIO_CHUNK_SIZE = 500
STALL_WARNING_SECONDS = 120
RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class TransferError(ValueError):
    """Structured transfer failure with a machine-readable error_code."""

    def __init__(self, message: str, *, error_code: str = "TRANSFER_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


def filename_safe(name: str) -> str:
    if (
        not name
        or name in (".", "..")
        or name != Path(name).name
        or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or name.endswith((".", " "))
    ):
        raise ValueError("The provider filename is unsafe for this library")
    if name.split(".")[0].upper() in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }:
        raise ValueError("The provider filename is reserved")
    if len(name.encode()) > 240:
        raise ValueError("The provider filename is too long")
    return name


def _http_download_once(
    url: str,
    target: Path,
    report: Callable,
    *,
    expected_size: int | None = None,
    maximum: int = 1024**4,
    trusted_index: bool = False,
    resume_key: str | None = None,
) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = target.with_name(target.name + ".http.json")
    identity = hashlib.sha256((resume_key or url).encode()).hexdigest()
    metadata: dict = {}
    try:
        metadata = json.loads(metadata_path.read_text())
    except OSError, ValueError:
        pass
    etag = metadata.get("etag", "") if metadata.get("source") == identity else ""
    saved_length = (
        metadata.get("length") if metadata.get("source") == identity else None
    )
    can_resume_by_etag = bool(etag and not etag.startswith("W/"))
    can_resume_by_key = bool(resume_key and saved_length and target.exists())
    offset = (
        target.stat().st_size
        if target.exists() and (can_resume_by_etag or can_resume_by_key)
        else 0
    )
    if saved_length and offset >= saved_length:
        offset = 0

    with create_httpx_client() as client:
        # Validate each redirect; the shared transport also pins public DNS addresses.
        current_url = url
        for _ in range(6):
            if not trusted_index:
                download_url(current_url)
            headers: dict[str, str] = {}
            if offset:
                headers["Range"] = f"bytes={offset}-"
                if can_resume_by_etag:
                    headers["If-Range"] = etag
            with client.stream(
                "GET", current_url, headers=headers, follow_redirects=False, timeout=60
            ) as response:
                if response.is_redirect:
                    current_url = urljoin(current_url, response.headers["location"])
                    continue
                if response.status_code in (412, 416) and offset:
                    offset = 0
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if (
                    "text/" in content_type
                    or "json" in content_type
                    or "html" in content_type
                ):
                    raise ValueError(
                        "This link returned a web page. Complete provider verification and use its generated download link"
                    )
                length = int(response.headers.get("content-length", 0))
                if response.status_code == 206:
                    content_range = re.fullmatch(
                        r"bytes (\d+)-(\d+)/(\d+)",
                        response.headers.get("content-range", ""),
                    )
                    if (
                        not offset
                        or not content_range
                        or int(content_range[1]) != offset
                        or (
                            can_resume_by_etag
                            and response.headers.get("etag")
                            and response.headers.get("etag") != etag
                        )
                    ):
                        raise ValueError(
                            "The server returned an inconsistent download range"
                        )
                    length = int(content_range[3])
                    if saved_length and length != saved_length:
                        offset = 0
                        continue
                else:
                    offset = 0
                if (
                    length > maximum
                    or expected_size is not None
                    and length
                    and length != expected_size
                ):
                    raise ValueError("Download size does not match the selected file")
                if (
                    length
                    and shutil.disk_usage(target.parent).free
                    < length - offset + 64 * 1024**2
                ):
                    raise TransferError(
                        "Not enough free space for this download",
                        error_code="INSUFFICIENT_SPACE",
                    )
                disposition = response.headers.get("content-disposition", "")
                match = re.search(
                    r"filename\*=UTF-8''([^;]+)|filename=\"([^\"]+)\"|filename=([^;]+)",
                    disposition,
                    re.IGNORECASE,
                )
                name = (
                    unquote(next(v for v in match.groups() if v))
                    if match
                    else unquote(response.url.path.rsplit("/", 1)[-1])
                )
                metadata_path.write_text(
                    json.dumps(
                        {
                            "source": identity,
                            "etag": response.headers.get("etag", ""),
                            "length": length or expected_size or 0,
                        }
                    )
                )
                count = offset
                last_report = 0.0
                last_sample_time = time.monotonic()
                last_sample_bytes = count
                ewma_speed = 0.0
                with target.open("ab" if offset else "wb") as output:
                    for chunk in response.iter_bytes(1024 * 1024):
                        if count == 0 and chunk.lstrip().lower().startswith(
                            (b"<!doctype html", b"<html")
                        ):
                            raise ValueError(
                                "This link returned a verification page, not a ROM"
                            )
                        count += len(chunk)
                        if (
                            count > maximum
                            or expected_size is not None
                            and count > expected_size
                        ):
                            raise ValueError("Download exceeded the expected size")
                        output.write(chunk)
                        now = time.monotonic()
                        if now - last_report > 0.75:
                            dt = max(now - last_sample_time, 0.001)
                            inst_speed = (count - last_sample_bytes) / dt
                            ewma_speed = (
                                inst_speed
                                if ewma_speed <= 0
                                else 0.35 * inst_speed + 0.65 * ewma_speed
                            )
                            last_sample_time = now
                            last_sample_bytes = count
                            total = length or expected_size
                            eta = (
                                int((total - count) / ewma_speed)
                                if total and ewma_speed > 100
                                else None
                            )
                            report(
                                phase="downloading",
                                completed_bytes=count,
                                total_bytes=total,
                                progress=count / total if total else 0,
                                speed_bps=int(ewma_speed),
                                eta_seconds=eta,
                                warning=None,
                            )
                            last_report = now
                    output.flush()
                    os.fsync(output.fileno())
                if (
                    not count
                    or length
                    and count != length
                    or expected_size is not None
                    and count != expected_size
                ):
                    raise httpx.RemoteProtocolError("Download ended before completion")
                metadata_path.unlink(missing_ok=True)
                return name
        raise ValueError("Too many download redirects")


def http_download(
    url: str,
    target: Path,
    report: Callable,
    *,
    expected_size: int | None = None,
    maximum: int = 1024**4,
    trusted_index: bool = False,
    resume_key: str | None = None,
    max_attempts: int | None = None,
) -> str:
    """Download over HTTPS with automatic exponential-backoff retries on transient failures."""
    attempts = max(1, max_attempts if max_attempts is not None else PROVIDER_HTTP_RETRIES)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _http_download_once(
                url,
                target,
                report,
                expected_size=expected_size,
                maximum=maximum,
                trusted_index=trusted_index,
                resume_key=resume_key,
            )
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code if exc.response else 0
            if status_code not in RETRYABLE_HTTP_STATUS or attempt >= attempts:
                raise TransferError(
                    f"Download server returned HTTP {status_code}",
                    error_code="HTTP_ERROR",
                ) from exc
            last_exc = exc
            retry_after = exc.response.headers.get("retry-after") if exc.response else None
            delay = (
                min(60, int(retry_after))
                if retry_after and retry_after.isdigit()
                else min(30, 2**attempt)
            )
            report(
                phase="downloading",
                speed_bps=0,
                warning=f"Transient HTTP {status_code}; retrying in {delay}s (attempt {attempt + 1}/{attempts})",
            )
            time.sleep(delay)
        except (httpx.TransportError, TimeoutError) as exc:
            if attempt >= attempts:
                raise TransferError(
                    "Download connection dropped repeatedly; retry to resume",
                    error_code="HTTP_ERROR",
                ) from exc
            last_exc = exc
            delay = min(30, 2**attempt)
            report(
                phase="downloading",
                speed_bps=0,
                warning=f"Connection interrupted; retrying in {delay}s (attempt {attempt + 1}/{attempts})",
            )
            time.sleep(delay)
    raise TransferError(
        f"Download failed after {attempts} attempts", error_code="HTTP_ERROR"
    ) from last_exc


def selected_torrent_file(files: list[dict], entry: dict) -> dict:
    # Fast-path verified index check before falling back to full scan.
    idx = entry.get("file_index")
    if isinstance(idx, int) and 0 <= idx < len(files):
        candidate = files[idx]
        if (
            int(candidate.get("index", -1)) == idx
            and int(candidate["size"]) == entry["size"]
            and (
                candidate["name"] == entry["file_path"]
                or candidate["name"].split("/", 1)[-1] == entry["file_path"]
            )
        ):
            # Ensure no duplicate ambiguous match exists elsewhere in the list.
            other = [
                f
                for f in files
                if f is not candidate
                and int(f["size"]) == entry["size"]
                and (
                    f["name"] == entry["file_path"]
                    or f["name"].split("/", 1)[-1] == entry["file_path"]
                )
            ]
            if not other:
                return candidate
    matches = [
        f
        for f in files
        if int(f["size"]) == entry["size"]
        and (
            f["name"] == entry["file_path"]
            or f["name"].split("/", 1)[-1] == entry["file_path"]
        )
    ]
    if len(matches) != 1:
        raise ValueError("Torrent file list does not match the catalog entry")
    return matches[0]


def _qbit_login(client: httpx.Client) -> None:
    response = client.post(
        "auth/login",
        data={
            "username": PROVIDER_QBITTORRENT_USERNAME,
            "password": PROVIDER_QBITTORRENT_PASSWORD,
        },
    )
    response.raise_for_status()
    if response.text.strip() != "Ok.":
        raise TransferError(
            "qBittorrent authentication failed", error_code="AUTH_ERROR"
        )


def _qbit_stop(client: httpx.Client, info_hash: str) -> None:
    response = client.post("torrents/stop", data={"hashes": info_hash})
    if response.status_code == 404:
        r2 = client.post("torrents/pause", data={"hashes": info_hash})
        r2.raise_for_status()
    else:
        response.raise_for_status()


def _qbit_start(client: httpx.Client, info_hash: str) -> None:
    response = client.post("torrents/start", data={"hashes": info_hash})
    if response.status_code == 404:
        r2 = client.post("torrents/resume", data={"hashes": info_hash})
        r2.raise_for_status()
    else:
        response.raise_for_status()


def _qbit_set_priorities_chunked(
    client: httpx.Client, info_hash: str, indices: list[int], priority: int
) -> None:
    for start in range(0, len(indices), FILE_PRIO_CHUNK_SIZE):
        chunk = indices[start : start + FILE_PRIO_CHUNK_SIZE]
        if not chunk:
            continue
        response = client.post(
            "torrents/filePrio",
            data={
                "hash": info_hash,
                "id": "|".join(str(i) for i in chunk),
                "priority": priority,
            },
        )
        response.raise_for_status()


def _qbit_ensure_torrent(client: httpx.Client, info_hash: str) -> None:
    existing = client.get("torrents/info", params={"hashes": info_hash})
    existing.raise_for_status()
    if existing.json():
        if any(t.get("category") != QBIT_CATEGORY for t in existing.json()):
            raise TransferError(
                "This torrent is already managed outside RomM; it was left unchanged",
                error_code="TORRENT_ERROR",
            )
        _qbit_stop(client, info_hash)
        # If an older torrent was added with a global incomplete download_path outside
        # PROVIDER_QBITTORRENT_SAVE_PATH, re-add it cleanly with useDownloadPath=false.
        if any(
            t.get("download_path")
            and t.get("download_path") != PROVIDER_QBITTORRENT_SAVE_PATH
            for t in existing.json()
        ):
            client.post(
                "torrents/delete",
                data={"hashes": info_hash, "deleteFiles": "true"},
            ).raise_for_status()
        else:
            return

    cats = client.get("torrents/categories")
    cats.raise_for_status()
    if not cats.json().get(QBIT_CATEGORY):
        resp = client.post(
            "torrents/createCategory",
            data={
                "category": QBIT_CATEGORY,
                "savePath": PROVIDER_QBITTORRENT_SAVE_PATH,
            },
        )
        resp.raise_for_status()

    torrent_file = INDEX_ROOT / "torrents" / f"{info_hash}.torrent"
    if not torrent_file.exists():
        raise TransferError(
            "Torrent manifest is missing; refresh the Minerva index",
            error_code="TORRENT_ERROR",
        )
    data = torrent_file.read_bytes()
    response = client.post(
        "torrents/add",
        data={
            "savepath": PROVIDER_QBITTORRENT_SAVE_PATH,
            "category": QBIT_CATEGORY,
            "paused": "true",
            "stopped": "true",
            "autoTMM": "false",
            "useDownloadPath": "false",
            "contentLayout": "Original",
        },
        files={"torrents": ("manifest.torrent", data, "application/x-bittorrent")},
    )
    response.raise_for_status()
    if response.text.strip() != "Ok.":
        raise TransferError("qBittorrent rejected the torrent", error_code="TORRENT_ERROR")


def _qbit_wait_metadata(
    client: httpx.Client, info_hash: str, report: Callable
) -> list[dict]:
    deadline = time.monotonic() + 60
    files: list[dict] = []
    while not files:
        report(phase="metadata")
        response = client.get("torrents/files", params={"hash": info_hash})
        if response.status_code != 404:
            response.raise_for_status()
            files = response.json()
        if time.monotonic() > deadline:
            raise TransferError(
                "qBittorrent did not load the torrent metadata",
                error_code="TORRENT_ERROR",
            )
        if not files:
            time.sleep(1)
    return files


def _resolve_torrent_file_path(selected_name: str, expected_size: int) -> Path:
    path = (Path(PROVIDER_DOWNLOAD_PATH) / safe_torrent_path(selected_name)).resolve()
    root = Path(PROVIDER_DOWNLOAD_PATH).resolve()
    if not path.is_relative_to(root):
        raise TransferError(
            "The download volume mapping does not match qBittorrent",
            error_code="TORRENT_ERROR",
        )
    # Wait briefly for qBittorrent to flush final pieces or strip .!qB extension after progress==1.0.
    deadline = time.monotonic() + 15.0
    while True:
        if path.is_file() and path.stat().st_size == expected_size:
            return path
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    raise TransferError(
        "The download volume mapping does not match qBittorrent",
        error_code="TORRENT_ERROR",
    )


def cleanup_torrent_if_unused(info_hash: str, *, delete_files: bool = True) -> None:
    """Remove a finished provider-managed torrent from qBittorrent to reclaim staging space."""
    if not PROVIDER_QBITTORRENT_URL or PROVIDER_KEEP_SEEDING_MINUTES > 0:
        return
    try:
        with httpx.Client(
            base_url=PROVIDER_QBITTORRENT_URL.rstrip("/") + "/api/v2/",
            timeout=15,
            trust_env=False,
        ) as client:
            _qbit_login(client)
            existing = client.get("torrents/info", params={"hashes": info_hash})
            existing.raise_for_status()
            torrents = existing.json()
            if not torrents or any(t.get("category") != QBIT_CATEGORY for t in torrents):
                return
            client.post(
                "torrents/delete",
                data={
                    "hashes": info_hash,
                    "deleteFiles": "true" if delete_files else "false",
                },
            ).raise_for_status()
    except Exception:
        # Cleanup is best-effort; never fail an already-imported ROM.
        pass


def torrent_download(entry: dict, report: Callable) -> Path:
    """Download a single Minerva torrent file with live speed, ETA, seeders, and stall detection."""
    if not PROVIDER_QBITTORRENT_URL:
        raise TransferError(
            "Configure the provider qBittorrent connection first",
            error_code="TORRENT_ERROR",
        )
    info_hash = entry["info_hash"]
    download_root = Path(PROVIDER_DOWNLOAD_PATH)
    download_root.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(download_root).free < entry["size"] + 64 * 1024**2:
        raise TransferError(
            "Not enough free space for this torrent file",
            error_code="INSUFFICIENT_SPACE",
        )
    with httpx.Client(
        base_url=PROVIDER_QBITTORRENT_URL.rstrip("/") + "/api/v2/",
        timeout=30,
        trust_env=False,
    ) as client:
        _qbit_login(client)
        _qbit_ensure_torrent(client, info_hash)
        try:
            files = _qbit_wait_metadata(client, info_hash, report)
            selected = selected_torrent_file(files, entry)
            _qbit_set_priorities_chunked(
                client, info_hash, [int(f["index"]) for f in files], 0
            )
            _qbit_set_priorities_chunked(client, info_hash, [int(selected["index"])], 7)
            _qbit_start(client, info_hash)
            deadline = time.monotonic() + 7 * 86400
            stalled_since: float | None = None
            while True:
                info_resp = client.get("torrents/info", params={"hashes": info_hash})
                info_resp.raise_for_status()
                torrents = info_resp.json()
                torrent_info = torrents[0] if torrents else {}
                t_state = str(torrent_info.get("state", ""))
                if t_state in ("error", "missingFiles"):
                    raise TransferError(
                        "qBittorrent cannot access its download files. Check save-directory permissions and volume mappings, then retry",
                        error_code="TORRENT_ERROR",
                    )
                if t_state in ("pausedDL", "stoppedDL"):
                    _qbit_start(client, info_hash)

                files_resp = client.get("torrents/files", params={"hash": info_hash})
                files_resp.raise_for_status()
                selected = selected_torrent_file(files_resp.json(), entry)
                progress = float(selected["progress"])
                dlspeed = int(torrent_info.get("dlspeed", 0) or 0)
                seeders = torrent_info.get("num_seeds")
                peers = torrent_info.get("num_leechs")
                remaining = max(0, int(entry["size"] * (1.0 - progress)))
                eta = int(remaining / dlspeed) if dlspeed > 100 else None

                warning: str | None = None
                if progress < 1 and dlspeed == 0 and t_state in ("stalledDL", "metaDL"):
                    stalled_since = stalled_since or time.monotonic()
                    stalled_for = int(time.monotonic() - stalled_since)
                    if stalled_for >= PROVIDER_STALL_TIMEOUT_SECONDS and (seeders or 0) == 0:
                        raise TransferError(
                            f"Torrent stalled for {stalled_for // 60}m with 0 seeders; retry later",
                            error_code="STALLED",
                        )
                    if stalled_for >= STALL_WARNING_SECONDS:
                        warning = f"Stalled for {stalled_for // 60}m ({seeders or 0} seeders)"
                else:
                    stalled_since = None

                report(
                    phase="downloading",
                    progress=progress,
                    completed_bytes=int(entry["size"] * progress),
                    total_bytes=entry["size"],
                    speed_bps=dlspeed,
                    eta_seconds=eta,
                    seeders=seeders,
                    peers=peers,
                    torrent_state=t_state,
                    warning=warning,
                )
                if progress >= 1:
                    break
                if time.monotonic() > deadline:
                    raise TransferError(
                        "Torrent timed out; retry retains its completed pieces",
                        error_code="STALLED",
                    )
                time.sleep(2)
            return _resolve_torrent_file_path(selected["name"], entry["size"])
        finally:
            _qbit_stop(client, info_hash)


def torrent_download_batch(
    info_hash: str,
    initial_entries: dict[str, dict],
    *,
    report_for: Callable[[str], Callable],
    is_cancelled_or_paused: Callable[[str], str | None],
    poll_new_entries: Callable[[], dict[str, dict]],
    on_file_ready: Callable[[str, Path], None],
    on_file_error: Callable[[str, Exception], None],
) -> None:
    """Download multiple files from the same Minerva torrent in a single qBittorrent session.

    Dynamically absorbs newly queued jobs for the same `info_hash` without stopping
    the torrent, reports per-file progress/speed/ETA/seeders, and invokes `on_file_ready`
    immediately as each file reaches 100% so extraction and import overlap with remaining files.
    """
    if not PROVIDER_QBITTORRENT_URL:
        err = TransferError(
            "Configure the provider qBittorrent connection first",
            error_code="TORRENT_ERROR",
        )
        for job_id in initial_entries:
            on_file_error(job_id, err)
        return

    download_root = Path(PROVIDER_DOWNLOAD_PATH)
    download_root.mkdir(parents=True, exist_ok=True)
    active: dict[str, dict] = dict(initial_entries)
    selected_indices: dict[str, int] = {}
    selected_names: dict[str, str] = {}
    stalled_since: float | None = None

    with httpx.Client(
        base_url=PROVIDER_QBITTORRENT_URL.rstrip("/") + "/api/v2/",
        timeout=30,
        trust_env=False,
    ) as client:
        try:
            _qbit_login(client)
            _qbit_ensure_torrent(client, info_hash)
            first_report = report_for(next(iter(active)))
            files = _qbit_wait_metadata(client, info_hash, first_report)
            _qbit_set_priorities_chunked(
                client, info_hash, [int(f["index"]) for f in files], 0
            )
        except Exception as exc:
            for job_id in list(active):
                on_file_error(job_id, exc)
            return

        def activate_entries(new_map: dict[str, dict], current_files: list[dict]) -> None:
            to_prioritize: list[int] = []
            for jid, entry in new_map.items():
                if jid in selected_indices:
                    continue
                try:
                    if shutil.disk_usage(download_root).free < entry["size"] + 64 * 1024**2:
                        raise TransferError(
                            "Not enough free space for this torrent file",
                            error_code="INSUFFICIENT_SPACE",
                        )
                    sel = selected_torrent_file(current_files, entry)
                    idx = int(sel["index"])
                    selected_indices[jid] = idx
                    selected_names[jid] = sel["name"]
                    active[jid] = entry
                    to_prioritize.append(idx)
                except Exception as exc:
                    active.pop(jid, None)
                    on_file_error(jid, exc)
            if to_prioritize:
                _qbit_set_priorities_chunked(client, info_hash, to_prioritize, 7)

        try:
            activate_entries(active, files)
            if not active:
                return
            _qbit_start(client, info_hash)

            while active:
                # Absorb any newly queued jobs targeting this exact torrent hash.
                newly_queued = poll_new_entries()
                if newly_queued:
                    files_resp = client.get("torrents/files", params={"hash": info_hash})
                    files_resp.raise_for_status()
                    activate_entries(newly_queued, files_resp.json())

                # Handle per-job cancel/pause without disturbing sibling jobs.
                drop_indices: list[int] = []
                for jid in list(active):
                    control = is_cancelled_or_paused(jid)
                    if control in ("cancelled", "paused"):
                        idx = selected_indices.pop(jid, None)
                        selected_names.pop(jid, None)
                        active.pop(jid, None)
                        if idx is not None and idx not in selected_indices.values():
                            drop_indices.append(idx)
                if drop_indices:
                    _qbit_set_priorities_chunked(client, info_hash, drop_indices, 0)
                if not active:
                    break

                info_resp = client.get("torrents/info", params={"hashes": info_hash})
                info_resp.raise_for_status()
                torrents = info_resp.json()
                torrent_info = torrents[0] if torrents else {}
                t_state = str(torrent_info.get("state", ""))
                if t_state in ("error", "missingFiles"):
                    err = TransferError(
                        "qBittorrent cannot access its download files. Check save-directory permissions and volume mappings, then retry",
                        error_code="TORRENT_ERROR",
                    )
                    for jid in list(active):
                        on_file_error(jid, err)
                    active.clear()
                    break

                files_resp = client.get("torrents/files", params={"hash": info_hash})
                files_resp.raise_for_status()
                current_files = files_resp.json()
                by_index = {int(f["index"]): f for f in current_files}

                dlspeed = int(torrent_info.get("dlspeed", 0) or 0)
                seeders = torrent_info.get("num_seeds")
                peers = torrent_info.get("num_leechs")
                total_remaining = sum(
                    max(
                        0,
                        int(
                            active[jid]["size"]
                            * (1.0 - float(by_index[selected_indices[jid]]["progress"]))
                        ),
                    )
                    for jid in active
                    if selected_indices[jid] in by_index
                )

                warning: str | None = None
                if total_remaining > 0 and dlspeed == 0 and t_state in ("stalledDL", "metaDL"):
                    stalled_since = stalled_since or time.monotonic()
                    stalled_for = int(time.monotonic() - stalled_since)
                    if stalled_for >= PROVIDER_STALL_TIMEOUT_SECONDS and (seeders or 0) == 0:
                        err = TransferError(
                            f"Torrent stalled for {stalled_for // 60}m with 0 seeders; retry later",
                            error_code="STALLED",
                        )
                        for jid in list(active):
                            on_file_error(jid, err)
                        active.clear()
                        break
                    if stalled_for >= STALL_WARNING_SECONDS:
                        warning = f"Stalled for {stalled_for // 60}m ({seeders or 0} seeders)"
                else:
                    stalled_since = None

                # Divide aggregate torrent speed proportionally among incomplete jobs in batch.
                incomplete_count = max(
                    1,
                    sum(
                        1
                        for jid in active
                        if selected_indices[jid] in by_index
                        and float(by_index[selected_indices[jid]]["progress"]) < 1.0
                    ),
                )
                per_job_speed = dlspeed // incomplete_count

                completed_indices: list[int] = []
                for jid in list(active):
                    idx = selected_indices[jid]
                    finfo = by_index.get(idx)
                    if not finfo:
                        continue
                    entry = active[jid]
                    progress = float(finfo["progress"])
                    remaining = max(0, int(entry["size"] * (1.0 - progress)))
                    eta = int(remaining / per_job_speed) if per_job_speed > 100 else None
                    report_for(jid)(
                        phase="downloading",
                        progress=progress,
                        completed_bytes=int(entry["size"] * progress),
                        total_bytes=entry["size"],
                        speed_bps=per_job_speed if progress < 1 else 0,
                        eta_seconds=eta if progress < 1 else 0,
                        seeders=seeders,
                        peers=peers,
                        torrent_state=t_state,
                        warning=warning,
                    )
                    if progress >= 1.0:
                        selected_indices.pop(jid, None)
                        sel_name = selected_names.pop(jid, finfo["name"])
                        active.pop(jid, None)
                        if idx not in selected_indices.values():
                            completed_indices.append(idx)
                        try:
                            path = _resolve_torrent_file_path(sel_name, entry["size"])
                            on_file_ready(jid, path)
                        except Exception as exc:
                            on_file_error(jid, exc)

                if completed_indices and active:
                    _qbit_set_priorities_chunked(client, info_hash, completed_indices, 0)
                if active:
                    time.sleep(1.5)
        finally:
            try:
                _qbit_stop(client, info_hash)
            except Exception:
                pass


def staging_usage() -> tuple[int, int]:
    """Return (total_bytes, file_count) currently held in PROVIDER_DOWNLOAD_PATH."""
    root = Path(PROVIDER_DOWNLOAD_PATH)
    if not root.exists():
        return 0, 0
    total = 0
    count = 0
    for dirpath, _dirs, files in os.walk(root):
        for fname in files:
            try:
                total += (Path(dirpath) / fname).stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def prune_staging(active_hashes: set[str] | None = None) -> tuple[int, int]:
    """Delete inactive staging files and finished provider torrents from qBittorrent."""
    active = active_hashes or set()
    removed = 0
    reclaimed = 0

    # Remove inactive provider-category torrents from qBittorrent first.
    if PROVIDER_QBITTORRENT_URL:
        try:
            with httpx.Client(
                base_url=PROVIDER_QBITTORRENT_URL.rstrip("/") + "/api/v2/",
                timeout=15,
                trust_env=False,
            ) as client:
                _qbit_login(client)
                resp = client.get("torrents/info", params={"category": QBIT_CATEGORY})
                resp.raise_for_status()
                inactive_hashes = [
                    t["hash"]
                    for t in resp.json()
                    if t.get("hash") and t["hash"] not in active
                ]
                if inactive_hashes:
                    client.post(
                        "torrents/delete",
                        data={
                            "hashes": "|".join(inactive_hashes),
                            "deleteFiles": "true",
                        },
                    ).raise_for_status()
        except Exception:
            pass

    root = Path(PROVIDER_DOWNLOAD_PATH)
    if not root.exists():
        return 0, 0
    for dirpath, dirs, files in os.walk(root, topdown=False):
        p_dir = Path(dirpath)
        for fname in files:
            fp = p_dir / fname
            # Never touch .parts files belonging to active torrent hashes.
            if any(h and h in fname for h in active):
                continue
            try:
                sz = fp.stat().st_size
                fp.unlink()
                removed += 1
                reclaimed += sz
            except OSError:
                continue
        if p_dir != root:
            try:
                p_dir.rmdir()
            except OSError:
                pass
    return removed, reclaimed


def publish_file(source: Path, destination: Path, report: Callable) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(
            "A ROM with this filename already exists; nothing was overwritten"
        )
    size = source.stat().st_size
    if shutil.disk_usage(destination.parent).free < size + 64 * 1024**2:
        raise ValueError("Not enough library disk space")
    temporary = destination.with_name("." + uuid4().hex + ".provider-part")
    claimed = False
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
                    progress=copied / size,
                )
            output.flush()
            os.fsync(output.fileno())
        os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        claimed = True
        temporary.replace(destination)
    except BaseException:
        if claimed:
            destination.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)
