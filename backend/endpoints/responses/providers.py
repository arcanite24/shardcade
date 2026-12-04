from typing import Literal

from pydantic import BaseModel, Field

ProviderId = Literal["minerva", "axekin", "vimm", "edgeemu", "startgame", "romstime"]
SearchProviderId = Literal[
    "all", "minerva", "axekin", "vimm", "edgeemu", "startgame", "romstime"
]
CollisionPolicy = Literal["skip", "overwrite", "rename"]
ExtractMode = Literal["auto", "single", "folder", "keep_archive"]
ContentKind = Literal["game", "dlc", "update", "demo", "bios", "other"]


class ProviderOption(BaseModel):
    label: str
    method: Literal["torrent", "http", "verify", "mega"]
    url: str
    filename: str = ""
    size: int | None = None


class ProviderLibraryMatch(BaseModel):
    rom_id: int
    fs_name: str
    platform_id: int
    platform_slug: str = ""


class ProviderResult(BaseModel):
    id: str
    provider: ProviderId
    name: str
    platform: str = ""
    region: str = "Unknown"
    collection: str = ""
    filename: str = ""
    size: int | None = None
    source_url: str
    content_kind: ContentKind = "game"
    in_library: ProviderLibraryMatch | None = None
    options: list[ProviderOption] = Field(default_factory=list)


class ProviderSearchStatus(BaseModel):
    provider: ProviderId
    status: Literal["ok", "timeout", "blocked", "error", "skipped"] = "ok"
    count: int = 0
    latency_ms: int = 0
    message: str | None = None


class ProviderSearch(BaseModel):
    items: list[ProviderResult]
    total: int
    page: int
    limit: int
    provider_statuses: list[ProviderSearchStatus] = Field(default_factory=list)


class ProviderJob(BaseModel):
    id: str
    kind: str
    state: str
    phase: str = "queued"
    provider: str = ""
    method: str = ""
    name: str = ""
    platform_id: int | None = None
    platform_slug: str = ""
    priority: int = 0
    collision_policy: CollisionPolicy = "skip"
    extract_mode: ExtractMode = "auto"
    progress: float = 0
    completed_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: int = 0
    eta_seconds: int | None = None
    seeders: int | None = None
    peers: int | None = None
    records: int = 0
    torrent_state: str = ""
    error_code: str | None = None
    error: str | None = None
    warning: str | None = None
    rom_id: int | None = None
    existing_rom_id: int | None = None
    dest_name: str = ""
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class ProviderHealthItem(BaseModel):
    provider: ProviderId
    label: str
    transport: Literal["torrent", "http", "mega", "verify", "mixed"]
    supports_platform: bool = True
    supports_region: bool = True
    configured: bool = True
    status: Literal["ok", "degraded", "unconfigured"] = "ok"
    message: str | None = None


class ProviderStorageStats(BaseModel):
    library_free_bytes: int | None = None
    library_total_bytes: int | None = None
    staging_bytes: int = 0
    staging_files: int = 0


class ProviderStatus(BaseModel):
    enabled: bool
    torrent_configured: bool
    index_ready: bool
    records: int = 0
    indexed_at: str | None = None
    index_version: int | None = None
    index_update_available: int | None = None
    platforms: list[str] = Field(default_factory=list)
    providers: list[ProviderHealthItem] = Field(default_factory=list)
    storage: ProviderStorageStats = Field(default_factory=ProviderStorageStats)
    jobs: list[ProviderJob] = Field(default_factory=list)


class ProviderImportRequest(BaseModel):
    result_id: str = Field(min_length=1, max_length=128)
    option: int = Field(default=0, ge=0, le=100)
    platform_id: int = Field(gt=0)
    verified_url: str | None = Field(default=None, max_length=4096)
    mega_node_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8}$")
    collision_policy: CollisionPolicy = "skip"
    extract_mode: ExtractMode = "auto"


class ProviderBatchImportRequest(BaseModel):
    items: list[ProviderImportRequest] = Field(min_length=1, max_length=100)


class ProviderRetryRequest(BaseModel):
    collision_policy: CollisionPolicy | None = None
    extract_mode: ExtractMode | None = None
    platform_id: int | None = Field(default=None, gt=0)


class ProviderBulkJobsRequest(BaseModel):
    action: Literal["retry_failed", "cancel_queued", "clear_completed", "clear_failed"]


class ProviderBulkJobsResponse(BaseModel):
    affected: int


class ProviderPruneResponse(BaseModel):
    removed_files: int
    reclaimed_bytes: int


class ProviderMegaFile(BaseModel):
    id: str
    name: str
    size: int


class ProviderFilesRequest(BaseModel):
    result_id: str = Field(min_length=1, max_length=128)
    option: int = Field(default=0, ge=0, le=100)
    verified_url: str | None = Field(default=None, max_length=4096)
