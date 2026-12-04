/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
export type ProviderJob = {
  id: string;
  kind: string;
  state: string;
  phase?: string;
  provider?: string;
  method?: string;
  name?: string;
  platform_id?: number | null;
  platform_slug?: string;
  priority?: number;
  collision_policy?: "skip" | "overwrite" | "rename";
  extract_mode?: "auto" | "single" | "folder" | "keep_archive";
  progress?: number;
  completed_bytes?: number;
  total_bytes?: number | null;
  speed_bps?: number;
  eta_seconds?: number | null;
  seeders?: number | null;
  peers?: number | null;
  records?: number;
  torrent_state?: string;
  error_code?: string | null;
  error?: string | null;
  warning?: string | null;
  rom_id?: number | null;
  existing_rom_id?: number | null;
  dest_name?: string;
  created_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
};
