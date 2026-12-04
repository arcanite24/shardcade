import type { ProviderJob } from "@/__generated__";

export const PROVIDER_LABELS: Record<string, string> = {
  all: "All providers",
  minerva: "Minerva",
  romstime: "RomsTime",
  edgeemu: "Edge Emulation",
  axekin: "Axekin",
  startgame: "StartGame",
  vimm: "Vimm's Lair",
};

export const TRANSPORT_LABELS: Record<string, string> = {
  torrent: "Torrent",
  http: "Direct HTTP",
  mega: "MEGA",
  verify: "Browser verify",
  index: "Index",
  mixed: "Mixed",
};

export const CONTENT_KIND_LABELS: Record<string, string> = {
  game: "Game",
  dlc: "DLC",
  update: "Update",
  demo: "Demo",
  bios: "BIOS",
  other: "Other",
};

export function formatSpeed(bytesPerSec?: number | null): string {
  if (!bytesPerSec || bytesPerSec <= 0) return "";
  if (bytesPerSec >= 1024 * 1024) {
    return `${(bytesPerSec / (1024 * 1024)).toFixed(1)} MB/s`;
  }
  if (bytesPerSec >= 1024) {
    return `${Math.round(bytesPerSec / 1024)} KB/s`;
  }
  return `${bytesPerSec} B/s`;
}

export function formatEta(seconds?: number | null): string {
  if (seconds == null || seconds < 0 || !Number.isFinite(seconds)) return "";
  if (seconds === 0) return "";
  if (seconds < 60) return `${Math.ceil(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  const remSec = Math.floor(seconds % 60);
  if (mins < 60) return remSec ? `${mins}m ${remSec}s` : `${mins}m`;
  const hours = Math.floor(mins / 60);
  const remMin = mins % 60;
  return remMin ? `${hours}h ${remMin}m` : `${hours}h`;
}

export type PipelineStage = {
  key: string;
  label: string;
  status: "done" | "current" | "pending";
};

const DOWNLOAD_STAGES = [
  { key: "download", label: "Download" },
  { key: "extract", label: "Extract" },
  { key: "import", label: "Import" },
  { key: "scan", label: "Scan" },
] as const;

const PHASE_TO_STAGE_INDEX: Record<string, number> = {
  queued: -1,
  starting: 0,
  metadata: 0,
  downloading: 0,
  decrypting: 0,
  extracting: 1,
  importing: 2,
  registering: 2,
  scanning: 3,
  completed: 4,
};

export function jobPipelineStages(job: ProviderJob): PipelineStage[] {
  if (job.kind !== "download") return [];
  const idx = PHASE_TO_STAGE_INDEX[job.phase || "queued"] ?? -1;
  return DOWNLOAD_STAGES.map((stage, i) => ({
    key: stage.key,
    label: stage.label,
    status: i < idx ? "done" : i === idx ? "current" : "pending",
  }));
}

export function isJobActive(job: ProviderJob): boolean {
  return ["queued", "started", "deferred", "paused"].includes(job.state);
}

export function isJobRunning(job: ProviderJob): boolean {
  return job.state === "started";
}
