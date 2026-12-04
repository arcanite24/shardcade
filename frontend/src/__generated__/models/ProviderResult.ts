/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ProviderOption } from "./ProviderOption";

export type ProviderLibraryMatch = {
  rom_id: number;
  fs_name: string;
  platform_id: number;
  platform_slug?: string;
};

export type ProviderResult = {
  id: string;
  provider:
    | "minerva"
    | "axekin"
    | "vimm"
    | "edgeemu"
    | "startgame"
    | "romstime";
  name: string;
  platform?: string;
  region?: string;
  collection?: string;
  filename?: string;
  size?: number | null;
  source_url: string;
  content_kind?: "game" | "dlc" | "update" | "demo" | "bios" | "other";
  in_library?: ProviderLibraryMatch | null;
  options?: Array<ProviderOption>;
};
