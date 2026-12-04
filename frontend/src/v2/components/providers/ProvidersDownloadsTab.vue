<script setup lang="ts">
import { RAlert, RBtn, RProgressLinear } from "@v2/lib";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import type { ProviderJob } from "@/__generated__";
import { ROUTES } from "@/plugins/router";
import { formatBytes } from "@/utils";
import {
  formatEta,
  formatSpeed,
  isJobRunning,
  jobPipelineStages,
  PROVIDER_LABELS,
  TRANSPORT_LABELS,
} from "./formatters";

type FilterKey = "all" | "active" | "queued" | "completed" | "failed";

const props = defineProps<{
  jobs: ProviderJob[];
  busy: boolean;
  loading: boolean;
}>();

const emit = defineEmits<{
  cancel: [jobId: string];
  pause: [jobId: string];
  resume: [jobId: string];
  prioritize: [jobId: string];
  retry: [
    jobId: string,
    overrides?: { collision_policy?: "skip" | "overwrite" | "rename" },
  ];
  bulk: [
    action: "retry_failed" | "cancel_queued" | "clear_completed" | "clear_failed",
  ];
}>();

const { t } = useI18n();
const filter = ref<FilterKey>("all");

const counts = computed(() => {
  const all = props.jobs.length;
  let active = 0;
  let queued = 0;
  let completed = 0;
  let failed = 0;
  let totalSpeed = 0;
  for (const job of props.jobs) {
    if (job.state === "started") {
      active++;
      totalSpeed += job.speed_bps || 0;
    } else if (job.state === "queued" || job.state === "paused" || job.state === "deferred") {
      queued++;
    } else if (job.state === "finished") {
      completed++;
    } else if (job.state === "failed") {
      failed++;
    }
  }
  return { all, active, queued, completed, failed, totalSpeed };
});

const filteredJobs = computed(() => {
  if (filter.value === "all") return props.jobs;
  if (filter.value === "active")
    return props.jobs.filter((j) => j.state === "started" || j.state === "paused");
  if (filter.value === "queued")
    return props.jobs.filter(
      (j) => j.state === "queued" || j.state === "deferred",
    );
  if (filter.value === "completed")
    return props.jobs.filter(
      (j) => j.state === "finished" || j.state === "cancelled",
    );
  return props.jobs.filter((j) => j.state === "failed");
});

const filterTabs = computed<{ key: FilterKey; label: string; count: number }[]>(
  () => [
    { key: "all", label: t("providers.filter-all"), count: counts.value.all },
    {
      key: "active",
      label: t("providers.filter-active"),
      count: counts.value.active,
    },
    {
      key: "queued",
      label: t("providers.filter-queued"),
      count: counts.value.queued,
    },
    {
      key: "completed",
      label: t("providers.filter-completed"),
      count: counts.value.completed,
    },
    {
      key: "failed",
      label: t("providers.filter-failed"),
      count: counts.value.failed,
    },
  ],
);

function formatSize(bytes?: number | null): string {
  return bytes == null ? t("providers.unknown-size") : formatBytes(bytes, 1);
}

function phaseLabel(job: ProviderJob): string {
  const key =
    job.state === "failed"
      ? "failed"
      : job.state === "paused"
        ? "paused"
        : job.state === "cancelled"
          ? "cancelled"
          : job.phase || "queued";
  return t(`providers.phase-${key}`);
}
</script>

<template>
  <section class="pdl" :aria-label="t('providers.downloads')">
    <RProgressLinear
      v-if="loading"
      indeterminate
      :aria-label="t('common.loading')"
    />
    <template v-else>
      <div v-if="jobs.length" class="pdl__toolbar">
        <div class="pdl__filters" role="tablist" :aria-label="t('providers.downloads')">
          <button
            v-for="item in filterTabs"
            :key="item.key"
            type="button"
            role="tab"
            class="pdl__pill"
            :class="{
              'pdl__pill--active': filter === item.key,
              'pdl__pill--danger': item.key === 'failed' && item.count > 0,
            }"
            :aria-selected="filter === item.key"
            @click="filter = item.key"
          >
            <span>{{ item.label }}</span>
            <span class="pdl__pill-count">{{ item.count }}</span>
          </button>
        </div>

        <div class="pdl__summary-actions">
          <span v-if="counts.totalSpeed > 0" class="pdl__live-speed">
            {{ formatSpeed(counts.totalSpeed) }}
          </span>
          <RBtn
            v-if="counts.failed > 0"
            variant="text"
            size="small"
            :disabled="busy"
            prepend-icon="mdi-refresh"
            @click="emit('bulk', 'retry_failed')"
            >{{ t("providers.retry-failed") }}</RBtn
          >
          <RBtn
            v-if="counts.queued > 0"
            variant="text"
            size="small"
            :disabled="busy"
            prepend-icon="mdi-close-circle-outline"
            @click="emit('bulk', 'cancel_queued')"
            >{{ t("providers.cancel-queued") }}</RBtn
          >
          <RBtn
            v-if="counts.completed > 0"
            variant="text"
            size="small"
            :disabled="busy"
            prepend-icon="mdi-broom"
            @click="emit('bulk', 'clear_completed')"
            >{{ t("providers.clear-completed") }}</RBtn
          >
          <RBtn
            v-if="counts.failed > 0"
            variant="text"
            size="small"
            :disabled="busy"
            prepend-icon="mdi-delete-sweep-outline"
            @click="emit('bulk', 'clear_failed')"
            >{{ t("providers.clear-failed") }}</RBtn
          >
        </div>
      </div>

      <p v-if="!jobs.length" class="pdl__empty">
        {{ t("providers.no-downloads") }}
      </p>
      <p v-else-if="!filteredJobs.length" class="pdl__empty">
        {{ t("providers.no-downloads-filter") }}
      </p>

      <article
        v-for="job in filteredJobs"
        :key="job.id"
        class="pdl__job"
        :class="`pdl__job--${job.state}`"
      >
        <div class="pdl__job-top">
          <div class="pdl__job-meta">
            <div class="pdl__title-row">
              <h3>{{ job.name }}</h3>
              <span v-if="job.platform_slug" class="pdl__tag">
                {{ job.platform_slug }}
              </span>
              <span v-if="job.provider" class="pdl__tag pdl__tag--muted">
                {{ PROVIDER_LABELS[job.provider] || job.provider }}
                <template v-if="job.method && TRANSPORT_LABELS[job.method]">
                  · {{ TRANSPORT_LABELS[job.method] }}
                </template>
              </span>
            </div>

            <div class="pdl__stats">
              <span class="pdl__phase" :class="`pdl__phase--${job.state}`">
                {{ phaseLabel(job) }}
              </span>
              <span v-if="job.total_bytes">
                · {{ formatSize(job.completed_bytes) }} /
                {{ formatSize(job.total_bytes) }}
                <template v-if="job.progress && job.progress > 0 && job.progress < 1">
                  ({{ Math.round(job.progress * 100) }}%)
                </template>
              </span>
              <span v-if="job.speed_bps && job.speed_bps > 0" class="pdl__speed">
                · {{ formatSpeed(job.speed_bps) }}
              </span>
              <span v-if="formatEta(job.eta_seconds)">
                · ETA {{ formatEta(job.eta_seconds) }}
              </span>
              <span
                v-if="
                  job.method === 'torrent' &&
                  isJobRunning(job) &&
                  (job.seeders != null || job.peers != null)
                "
              >
                · {{ job.seeders ?? 0 }} seeders / {{ job.peers ?? 0 }} peers
              </span>
              <span v-if="job.records">
                · {{ job.records.toLocaleString() }} records
              </span>
              <span v-if="job.dest_name && job.state === 'finished'" class="pdl__dest">
                · {{ job.dest_name }}
              </span>
            </div>
          </div>

          <div class="pdl__actions">
            <RBtn
              v-if="job.state === 'queued'"
              variant="text"
              size="small"
              :disabled="busy"
              prepend-icon="mdi-arrow-up-bold-outline"
              @click="emit('prioritize', job.id)"
              >{{ t("providers.move-to-top") }}</RBtn
            >
            <RBtn
              v-if="job.state === 'started' || job.state === 'queued'"
              variant="text"
              size="small"
              :disabled="busy"
              prepend-icon="mdi-pause"
              @click="emit('pause', job.id)"
              >{{ t("providers.pause") }}</RBtn
            >
            <RBtn
              v-if="job.state === 'paused'"
              variant="text"
              size="small"
              :disabled="busy"
              prepend-icon="mdi-play"
              @click="emit('resume', job.id)"
              >{{ t("providers.resume") }}</RBtn
            >
            <RBtn
              v-if="['queued', 'started', 'paused', 'deferred'].includes(job.state)"
              variant="text"
              size="small"
              :disabled="busy"
              @click="emit('cancel', job.id)"
              >{{ t("common.cancel") }}</RBtn
            >
            <RBtn
              v-else-if="['failed', 'cancelled', 'stopped'].includes(job.state)"
              variant="text"
              size="small"
              :disabled="busy"
              prepend-icon="mdi-refresh"
              @click="emit('retry', job.id)"
              >{{ t("providers.retry") }}</RBtn
            >
            <RBtn
              v-if="job.rom_id"
              :to="{ name: ROUTES.ROM, params: { rom: job.rom_id } }"
              variant="translucent"
              size="small"
              prepend-icon="mdi-open-in-new"
              >{{ t("providers.open-rom") }}</RBtn
            >
          </div>
        </div>

        <div
          v-if="isJobRunning(job) && job.kind === 'download'"
          class="pdl__stages"
          aria-hidden="true"
        >
          <span
            v-for="stage in jobPipelineStages(job)"
            :key="stage.key"
            class="pdl__stage"
            :class="`pdl__stage--${stage.status}`"
          >
            <span class="pdl__stage-dot" />
            {{ stage.label }}
          </span>
        </div>

        <RProgressLinear
          v-if="['queued', 'started', 'paused', 'deferred'].includes(job.state)"
          class="pdl__progress"
          :model-value="(job.progress || 0) * 100"
          :indeterminate="job.state === 'started' && !job.progress"
          :aria-label="job.name"
        />

        <RAlert v-if="job.warning" type="warning" class="mt-2">
          {{ job.warning }}
        </RAlert>

        <RAlert v-if="job.error" type="error" class="mt-2">
          <div class="pdl__error-row">
            <span>{{ job.error }}</span>
            <div
              v-if="job.error_code === 'FILE_EXISTS'"
              class="pdl__collision-actions"
            >
              <RBtn
                size="small"
                variant="translucent"
                :disabled="busy"
                @click="emit('retry', job.id, { collision_policy: 'overwrite' })"
                >{{ t("providers.collision-overwrite") }}</RBtn
              >
              <RBtn
                size="small"
                variant="text"
                :disabled="busy"
                @click="emit('retry', job.id, { collision_policy: 'rename' })"
                >{{ t("providers.collision-rename") }}</RBtn
              >
              <RBtn
                v-if="job.existing_rom_id"
                :to="{ name: ROUTES.ROM, params: { rom: job.existing_rom_id } }"
                size="small"
                variant="text"
                >{{ t("providers.open-existing") }}</RBtn
              >
            </div>
          </div>
        </RAlert>
      </article>
    </template>
  </section>
</template>

<style scoped>
.pdl__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--r-color-border);
}
.pdl__filters {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.pdl__pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: var(--r-radius-pill);
  border: 1px solid var(--r-color-border);
  background: transparent;
  color: var(--r-color-fg-secondary);
  font-size: 0.8125rem;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 150ms ease,
    border-color 150ms ease,
    color 150ms ease;
}
.pdl__pill:hover {
  color: var(--r-color-fg);
  border-color: var(--r-color-border-strong);
}
.pdl__pill--active {
  background: color-mix(in srgb, var(--r-color-brand-primary) 18%, transparent);
  border-color: color-mix(
    in srgb,
    var(--r-color-brand-primary) 45%,
    transparent
  );
  color: var(--r-color-fg);
}
.pdl__pill--danger:not(.pdl__pill--active) {
  border-color: color-mix(in srgb, var(--r-color-danger) 40%, transparent);
  color: var(--r-color-danger-fg);
}
.pdl__pill-count {
  font-variant-numeric: tabular-nums;
  opacity: 0.8;
}
.pdl__summary-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.pdl__live-speed {
  font-variant-numeric: tabular-nums;
  font-size: 0.8125rem;
  font-weight: 600;
  color: var(--r-color-success);
  padding: 3px 9px;
  border-radius: var(--r-radius-chip);
  background: color-mix(in srgb, var(--r-color-success) 12%, transparent);
}
.pdl__empty {
  padding: 56px 0;
  text-align: center;
  color: var(--r-color-fg-secondary);
}
.pdl__job {
  padding: 18px 0;
  border-bottom: 1px solid var(--r-color-border);
}
.pdl__job-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.pdl__job-meta {
  min-width: 0;
  flex: 1;
}
.pdl__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.pdl__title-row h3 {
  font-size: 0.975rem;
  font-weight: 600;
  overflow-wrap: anywhere;
  margin: 0;
}
.pdl__tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: var(--r-radius-chip);
  font-size: 0.75rem;
  font-weight: 500;
  background: color-mix(in srgb, var(--r-color-fg) 8%, transparent);
  color: var(--r-color-fg);
}
.pdl__tag--muted {
  color: var(--r-color-fg-secondary);
}
.pdl__stats {
  margin-top: 6px;
  font-size: 0.84rem;
  color: var(--r-color-fg-secondary);
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
}
.pdl__phase--started {
  color: var(--r-color-brand-primary-hover);
  font-weight: 600;
}
.pdl__phase--finished {
  color: var(--r-color-success);
  font-weight: 500;
}
.pdl__phase--failed {
  color: var(--r-color-danger-fg);
  font-weight: 600;
}
.pdl__phase--paused {
  color: var(--r-color-warning);
  font-weight: 500;
}
.pdl__speed {
  color: var(--r-color-fg);
  font-weight: 500;
}
.pdl__dest {
  opacity: 0.78;
}
.pdl__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  flex-shrink: 0;
}
.pdl__stages {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-top: 10px;
  font-size: 0.75rem;
  color: var(--r-color-fg-secondary);
}
.pdl__stage {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.pdl__stage-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--r-color-border-strong);
}
.pdl__stage--done {
  color: var(--r-color-success);
}
.pdl__stage--done .pdl__stage-dot {
  background: var(--r-color-success);
}
.pdl__stage--current {
  color: var(--r-color-fg);
  font-weight: 600;
}
.pdl__stage--current .pdl__stage-dot {
  background: var(--r-color-brand-primary);
}
.pdl__progress {
  margin-top: 10px;
}
.pdl__error-row {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pdl__collision-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
html[data-bp~="sm-and-down"] .pdl__job-top {
  flex-direction: column;
}
</style>
