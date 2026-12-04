/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
export type ProviderImportRequest = {
  result_id: string;
  option?: number;
  platform_id: number;
  verified_url?: string | null;
  mega_node_id?: string | null;
  collision_policy?: "skip" | "overwrite" | "rename";
  extract_mode?: "auto" | "single" | "folder" | "keep_archive";
};
