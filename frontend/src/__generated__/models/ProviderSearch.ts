/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ProviderResult } from "./ProviderResult";

export type ProviderSearchStatus = {
  provider:
    | "minerva"
    | "axekin"
    | "vimm"
    | "edgeemu"
    | "startgame"
    | "romstime";
  status: "ok" | "timeout" | "blocked" | "error" | "skipped";
  count?: number;
  latency_ms?: number;
  message?: string | null;
};

export type ProviderSearch = {
  items: Array<ProviderResult>;
  total: number;
  page: number;
  limit: number;
  provider_statuses?: Array<ProviderSearchStatus>;
};
