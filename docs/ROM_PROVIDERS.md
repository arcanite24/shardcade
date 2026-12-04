# ROM providers

This fork adds an administrator-only **ROM providers** page to the new RomM UI.
Enable the new UI in User interface settings, then open ROM providers from the
account menu or Settings sidebar. Set `ROM_PROVIDERS_ENABLED=true` to enable its
API and downloads. Native RomM authentication and library APIs are unchanged.

## Sources

| Provider       | Catalog                                                       | Download                                                                         |
| -------------- | ------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Minerva        | Local SQLite full-text index from published torrent manifests | Selective qBittorrent transfer of the chosen file                                |
| Axekin         | Website catalog search                                        | Direct links, MEGA, or browser-generated host links                              |
| Edge Emulation | Website search                                                | HTTP download                                                                    |
| Vimm's Lair    | Vault search                                                  | Open the source, complete its verification, paste the generated URL              |
| StartGame      | WordPress platform collections; an empty search browses them  | Open the collection, sign in when required, paste its direct or public MEGA link |
| RomsTime       | Website search with platform filters and pagination          | Select a region, format, and encryption variant; single-file MoonDL and UploadG downloads |

Providers and download hosts can change availability or impose account, quota,
verification, or regional restrictions. RomM does not bypass those gates or store
provider account passwords. Public MEGA file/folder links support a file picker,
streamed decryption, and integrity verification. Unsupported hosts can be downloaded
in the browser and imported with RomM's existing Upload ROMs screen.

## Browser caching and RomsTime versions

Search results and RomsTime version options are cached in the browser for six hours,
scoped to the signed-in account, with at most 80 entries and 3 MiB of persistent data. Repeated requests share one
network call. Refresh results bypasses the cache. The queue and index status refresh
on entry and every five seconds while the page is visible. Minerva search cache keys
include the index timestamp. The last provider, query, filters, page, and tab are restored
when returning without a deep link. Browser storage failures fall back to a bounded memory cache.

RomsTime search loads its version options only when importing a game. Options show
region, format, encryption, filename, and host. Cached descriptors use the stable
download API, which generates a fresh signed URL when the worker starts. Multi-part,
password-protected, inactive, and unsupported sources are excluded from automatic imports.
Imports use the existing extraction, library registration, and metadata scan pipeline.
Programmatic clients can inspect `GET /api/providers/results/{result_id}` before choosing
the zero-based option for `POST /api/providers/downloads`. The assistant exposes the same
details through `get_provider_result`.

## Minerva without the unreliable search API

Refresh index downloads the latest versioned manifest ZIP listed at
<https://cdn.minerva-archive.org/torrents/>. It parses exact torrent info hashes and
file paths into SQLite FTS5. Searching never calls Minerva's search API. The
published snapshot may lag new uploads; Refresh index checks for a newer bundle.

Search supports title tokens, accents, platform browsing, and pagination. Results
show collection names to distinguish duplicate releases. Platform inference is
heuristic: confirm the destination platform before importing. The index includes
non-ROM files too, so filter by platform when appropriate.

Index builds checkpoint each manifest and atomically replace the searchable
snapshot only after validation. Interrupted refreshes preserve the previous index.
Keep `/romm/resources/providers/minerva` persistent, preferably on a Linux Docker
volume: SQLite bulk indexing through a Windows bind mount is much slower. Reserve
several GB for the bundle, database, staging snapshot, and extracted manifests.

The April 2026 v3 bundle indexed **2,427,933** safe, nonempty files during validation.
Four GBA-filtered searches took **9–36 ms** locally. These are measured examples,
not latency guarantees. A real 125,123-byte 240p Test Suite homebrew ROM was
selectively downloaded, registered, and served through the authenticated library API.

## Download configuration

Use a dedicated qBittorrent instance on the private Docker network. Do not publish
its Web UI. Configure credentials using your deployment's secret environment file:

```dotenv
ROM_PROVIDERS_ENABLED=true
PROVIDER_QBITTORRENT_URL=http://qbittorrent:8091
PROVIDER_QBITTORRENT_USERNAME=romm
PROVIDER_QBITTORRENT_PASSWORD=
PROVIDER_QBITTORRENT_SAVE_PATH=/downloads/romm
PROVIDER_DOWNLOAD_PATH=/downloads/romm
PROVIDER_MAX_CONCURRENT_HTTP=4
PROVIDER_MAX_CONCURRENT_TORRENTS=3
PROVIDER_KEEP_SEEDING_MINUTES=0
PROVIDER_STALL_TIMEOUT_SECONDS=1800
PROVIDER_HTTP_RETRIES=4
```

Set a real qBittorrent password privately. Mount the same staging storage at
`/downloads` in both containers. If their mount paths differ, the save path is the
qBittorrent path and `PROVIDER_DOWNLOAD_PATH` is the corresponding RomM path.
The library's platform directories must be writable for imports. Keep enough free
space for staging plus the final copy; MEGA also needs its encrypted staging file.
Pre-create the shared save directory with ownership matching qBittorrent's runtime
user. Storage errors stop the job with an actionable permissions error.

Provider jobs are persisted in MariaDB (`provider_jobs`) and orchestrated by a
singleton RQ dispatcher with concurrent HTTP/MEGA workers and a batched qBittorrent
coordinator that downloads multiple queued files sharing the same Minerva torrent
info-hash in a single torrent session. Only torrents in the dedicated
`romm-providers` category are managed; pre-existing torrents outside that category
are rejected. Finished provider torrents are removed from staging automatically
when `PROVIDER_KEEP_SEEDING_MINUTES=0`, and stale staging files can also be
reclaimed from the UI via `POST /api/providers/storage/prune`.

The Downloads tab receives real-time updates over Socket.IO (`provider:job_updated`
and `provider:queue_changed`) with live transfer speed, ETA, seeders/peers, a
4-stage pipeline indicator (Download, Extract, Import, Scan), pause/resume,
move-to-top priority, bulk actions (retry failed, cancel queued, clear completed),
and inline collision recovery (replace existing, keep both, or open existing ROM).
Smart extraction (`extract_mode=auto`) keeps arcade ROMsets archived, extracts
multi-file disc sets (`.cue`/`.bin`, `.gdi`, `.m3u`) and opaque console payloads
(such as Xbox 360 STFS hex hashes and Title Updates) into cleanly named ROM
folders, and extracts single-file archives directly. Library metadata scans are
queued asynchronously onto RomM's dedicated scan worker so downloads are never
blocked waiting for metadata lookups.

## API and handheld clients

Provider routes are under `/api/providers`. Every route requires native authentication,
the `tasks.run` scope, and administrator permission. Downloads also require
`roms.write`. Search results are resolved server-side; arbitrary download descriptors
from clients are not accepted. URLs are restricted to supported HTTPS hosts and the
existing SSRF-protected HTTP transport validates public destinations.

Keep `/api` reachable through the normal RomM reverse proxy, without an extra Google
login wall. NeoStation uses ordinary RomM credentials/tokens and `/api/roms` content
endpoints, not provider administrator access. Native token creation, refresh, anonymous
denial, and a 16-byte HTTP 206 range download were validated with an imported ROM.

## Development checks

```sh
cd backend
uv run python -m unittest tools.test_providers
uv run pytest tests/endpoints/test_providers.py
cd ../frontend
npm run typecheck
npm test
npm run build
```

The provider checks cover torrent identity/selection, interrupted index rebuilds,
path and URL boundaries, atomic no-overwrite publication, HTTP resume, provider HTML
contracts, worker status, and independent MEGA integrity vectors including tampering.
Endpoint tests cover authentication, administrator access, disabled operation, input
validation, and expired server-side search results. External provider availability
and actual handheld hardware still require live checks.
