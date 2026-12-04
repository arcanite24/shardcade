/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ProviderJob } from "./ProviderJob";

export type ProviderHealthItem = {
  provider:
    | "minerva"
    | "axekin"
    | "vimm"
    | "edgeemu"
    | "startgame"
    | "romstime";
  label: string;
  transport: "torrent" | "http" | "mega" | "verify" | "mixed";
  supports_platform?: boolean;
  supports_region?: boolean;
  configured?: boolean;
  status?: "ok" | "degraded" | "unconfigured";
  message?: string | null;
};

export type ProviderStorageStats = {
  library_free_bytes?: number | null;
  library_total_bytes?: number | null;
  staging_bytes?: number;
  staging_files?: number;
};

export type ProviderStatus = {
  enabled: boolean;
  torrent_configured: boolean;
  index_ready: boolean;
  records?: number;
  indexed_at?: string | null;
  index_version?: number | null;
  index_update_available?: number | null;
  platforms?: Array<string>;
  providers?: Array<ProviderHealthItem>;
  storage?: ProviderStorageStats;
  jobs?: Array<ProviderJob>;
};
