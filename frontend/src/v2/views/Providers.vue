<script setup lang="ts">
import {
  RAlert,
  RBtn,
  RDialog,
  RProgressLinear,
  RSelect,
  RTextField,
} from "@v2/lib";
import { useIntervalFn } from "@vueuse/core";
import { isAxiosError } from "axios";
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import type {
  ProviderJob,
  ProviderMegaFile,
  ProviderResult,
  ProviderSearch,
  ProviderStatus,
} from "@/__generated__";
import { ROUTES } from "@/plugins/router";
import api from "@/services/api";
import {
  cachedProviderData,
  providerData,
  rememberProviderView,
} from "@/services/api/providers";
import storeAuth from "@/stores/auth";
import storePlatforms from "@/stores/platforms";
import { formatBytes, formatTimestamp, toBrowserLocale } from "@/utils";
import ProvidersDownloadsTab from "@/v2/components/providers/ProvidersDownloadsTab.vue";
import {
  CONTENT_KIND_LABELS,
  isJobActive,
  PROVIDER_LABELS,
  TRANSPORT_LABELS,
} from "@/v2/components/providers/formatters";
import { useCan } from "@/v2/composables/useCan";
import { useIsAlive } from "@/v2/composables/useIsAlive";
import { useSnackbar } from "@/v2/composables/useSnackbar";
import { useSocketEvent } from "@/v2/composables/useSocketEvent";

type CollisionPolicy = "skip" | "overwrite" | "rename";
type ExtractMode = "auto" | "single" | "folder" | "keep_archive";

const { t, locale } = useI18n();
const numberFormat = computed(
  () => new Intl.NumberFormat(toBrowserLocale(locale.value)),
);
const n = (value: number) => numberFormat.value.format(value);
const route = useRoute();
const router = useRouter();
const snackbar = useSnackbar();
const canManage = useCan("app.admin");
const platforms = storePlatforms();
const auth = storeAuth();
const alive = useIsAlive();

const providers = [
  "all",
  "minerva",
  "romstime",
  "edgeemu",
  "axekin",
  "startgame",
  "vimm",
].map((id) => ({
  id,
  name: PROVIDER_LABELS[id] || id,
}));

const regionOptions = computed(() => [
  { id: "", name: t("providers.all-regions") },
  { id: "USA", name: "USA" },
  { id: "Europe", name: "Europe" },
  { id: "Japan", name: "Japan" },
  { id: "World", name: "World" },
]);

const typeOptions = computed(() => [
  { id: "", name: t("providers.all-types") },
  { id: "game", name: t("providers.type-game") },
  { id: "dlc", name: t("providers.type-dlc") },
  { id: "update", name: t("providers.type-update") },
  { id: "demo", name: t("providers.type-demo") },
  { id: "bios", name: t("providers.type-bios") },
]);

const sortOptions = computed(() => [
  { id: "relevance", name: t("providers.sort-relevance") },
  { id: "size_desc", name: t("providers.sort-size-desc") },
  { id: "size_asc", name: t("providers.sort-size-asc") },
  { id: "name", name: t("providers.sort-name") },
]);

const extractOptions = computed(() => [
  { id: "auto", name: t("providers.extract-auto") },
  { id: "folder", name: t("providers.extract-folder") },
  { id: "single", name: t("providers.extract-single") },
  { id: "keep_archive", name: t("providers.extract-keep") },
]);

const collisionOptions = computed(() => [
  { id: "skip", name: t("providers.collision-skip") },
  { id: "overwrite", name: t("providers.collision-overwrite") },
  { id: "rename", name: t("providers.collision-rename") },
]);

const provider = ref(String(route.query.provider || "minerva"));
const query = ref(String(route.query.query || ""));
const platform = ref(String(route.query.platform || ""));
const region = ref(String(route.query.region || ""));
const contentKind = ref(String(route.query.content_kind || ""));
const sort = ref(String(route.query.sort || "relevance"));
const page = ref(Math.max(1, Number(route.query.page) || 1));
const tab = ref(route.query.tab === "downloads" ? "downloads" : "search");

const state = ref<ProviderStatus>();
const results = ref<ProviderSearch>();
const error = ref("");
const statusError = ref("");
const loading = ref(false);
const busy = ref(false);

// Single-item import dialog state
const selected = ref<ProviderResult>();
const dialog = ref(false);
const option = ref(0);
const destination = ref<number>();
const extractMode = ref<ExtractMode>("auto");
const collisionPolicy = ref<CollisionPolicy>("skip");
const verifiedUrl = ref("");
const megaFiles = ref<ProviderMegaFile[]>([]);
const megaNode = ref<string>();
const filesLoading = ref(false);
const dialogError = ref("");

// Multi-select batch import state
const checkedIds = ref<Set<string>>(new Set());
const batchPlatform = ref<number>();
const batchExtractMode = ref<ExtractMode>("auto");
const batchCollisionPolicy = ref<CollisionPolicy>("skip");

const selectedOption = computed(() => selected.value?.options?.[option.value]);
const isMega = computed(
  () =>
    selectedOption.value?.method === "mega" ||
    /^https:\/\/mega\.(?:nz|co\.nz)\/(?:folder|file)\/[\w-]{8}#[\w-]{22}(?:[\w-]{21})?$/.test(
      verifiedUrl.value,
    ),
);
const indexBusy = computed(() =>
  state.value?.jobs?.some((job) => job.kind === "index" && isJobActive(job)),
);
const activeJobCount = computed(
  () => state.value?.jobs?.filter((job) => isJobActive(job)).length || 0,
);
const failedJobCount = computed(
  () => state.value?.jobs?.filter((job) => job.state === "failed").length || 0,
);

const platformOptions = computed(() => [
  { id: "", name: t("common.all-platforms") },
  ...(state.value?.platforms || []).map((slug) => ({
    id: slug,
    name:
      platforms.allPlatforms.find((p) => p.slug === slug)?.display_name || slug,
  })),
]);

const checkedItems = computed(() =>
  (results.value?.items || []).filter((item) => checkedIds.value.has(item.id)),
);
const checkedTotalBytes = computed(() =>
  checkedItems.value.reduce((acc, item) => acc + (item.size || 0), 0),
);

let controller: AbortController | undefined;
let filesController: AbortController | undefined;
const optionsLoading = ref(false);
let detailsRequest = 0;
let restoring = false;

function message(cause: unknown) {
  return isAxiosError(cause) && typeof cause.response?.data?.detail === "string"
    ? cause.response.data.detail
    : t("providers.failed");
}

function size(bytes?: number | null) {
  return bytes == null ? t("providers.unknown-size") : formatBytes(bytes, 1);
}

function canQuickQueue(item: ProviderResult): boolean {
  if (!item.options || item.options.length !== 1) return false;
  const opt = item.options[0];
  if (opt.method !== "torrent" && opt.method !== "http") return false;
  if (opt.method === "torrent" && !state.value?.torrent_configured) return false;
  return Boolean(
    item.platform &&
      platforms.allPlatforms.some((p) => p.slug === item.platform),
  );
}

function canBatchSelect(item: ProviderResult): boolean {
  if (!item.options?.length) return false;
  const opt = item.options[0];
  return opt.method === "torrent" || opt.method === "http";
}

function toggleChecked(item: ProviderResult) {
  const next = new Set(checkedIds.value);
  if (next.has(item.id)) {
    next.delete(item.id);
  } else {
    next.add(item.id);
    if (!batchPlatform.value && item.platform) {
      batchPlatform.value = platforms.allPlatforms.find(
        (p) => p.slug === item.platform,
      )?.id;
    }
  }
  checkedIds.value = next;
}

function clearChecked() {
  checkedIds.value = new Set();
}

function upsertJob(updated: ProviderJob) {
  if (!state.value) return;
  const jobs = [...(state.value.jobs || [])];
  const idx = jobs.findIndex((j) => j.id === updated.id);
  if (idx >= 0) {
    jobs[idx] = updated;
  } else {
    jobs.unshift(updated);
  }
  state.value = { ...state.value, jobs };
}

useSocketEvent<ProviderJob>(
  "provider:job_updated",
  (job) => {
    if (!alive.value || !canManage.value) return;
    upsertJob(job);
    if (job.kind === "index" && job.state === "finished") {
      void loadStatus();
    }
  },
  { connect: true },
);

useSocketEvent(
  "provider:queue_changed",
  () => {
    if (!alive.value || !canManage.value) return;
    void loadStatus();
  },
  { connect: true },
);

async function loadStatus() {
  if (!alive.value || !canManage.value || !auth.user) return;
  const user = auth.user.id;
  try {
    const data = await providerData<ProviderStatus>(
      user,
      "/providers/status",
      {},
      true,
    );
    if (auth.user?.id !== user) return;
    if (alive.value) {
      state.value = data;
      statusError.value = "";
    }
  } catch (cause) {
    if (alive.value && auth.user?.id === user)
      statusError.value = message(cause);
  }
}

async function saveQuery() {
  if (auth.user)
    rememberProviderView(auth.user.id, {
      provider: provider.value,
      query: query.value,
      platform: platform.value,
      region: region.value,
      content_kind: contentKind.value,
      sort: sort.value,
      page: page.value,
      tab: tab.value,
    });
  await router.replace({
    query: {
      provider: provider.value,
      query: query.value || undefined,
      platform: platform.value || undefined,
      region: region.value || undefined,
      content_kind: contentKind.value || undefined,
      sort: sort.value !== "relevance" ? sort.value : undefined,
      page: page.value,
      tab: tab.value,
    },
  });
}

async function search(reset = true, force = false) {
  if (reset) page.value = 1;
  controller?.abort();
  const request = new AbortController();
  controller = request;
  error.value = "";
  results.value = undefined;
  checkedIds.value = new Set();
  const user = auth.user?.id;
  if (!canManage.value || user == null) return;
  loading.value = true;
  const params: Record<string, string | number> = {
    provider: provider.value,
    query: query.value.trim(),
    platform: platform.value,
    page: page.value,
    limit: 20,
    revision:
      provider.value === "minerva" || provider.value === "all"
        ? state.value?.indexed_at || ""
        : "",
  };
  if (region.value) params.region = region.value;
  if (contentKind.value) params.content_kind = contentKind.value;
  if (sort.value && sort.value !== "relevance") params.sort = sort.value;
  try {
    void saveQuery();
    const data = await providerData<ProviderSearch>(
      user,
      "/providers/search",
      params,
      force,
    );
    if (!request.signal.aborted && alive.value && auth.user?.id === user)
      results.value = data;
  } catch (cause) {
    if (!request.signal.aborted && alive.value) error.value = message(cause);
  } finally {
    if (!request.signal.aborted && alive.value) loading.value = false;
  }
}

async function action(path: string, body?: Record<string, unknown>) {
  busy.value = true;
  try {
    const { data } = await api.post(path, body);
    if (data && typeof data === "object" && "id" in data && "state" in data) {
      upsertJob(data as ProviderJob);
    } else {
      await loadStatus();
    }
  } catch (cause) {
    snackbar.error(message(cause));
  } finally {
    if (alive.value) busy.value = false;
  }
}

async function pruneStaging() {
  busy.value = true;
  try {
    const { data } = await api.post<{
      removed_files: number;
      reclaimed_bytes: number;
    }>("/providers/storage/prune");
    snackbar.success(
      t("providers.prune-done", {
        count: n(data.removed_files),
        size: formatBytes(data.reclaimed_bytes, 1),
      }),
    );
    await loadStatus();
  } catch (cause) {
    snackbar.error(message(cause));
  } finally {
    if (alive.value) busy.value = false;
  }
}

async function quickQueue(item: ProviderResult) {
  const plat = platforms.allPlatforms.find((p) => p.slug === item.platform);
  if (!plat) {
    await choose(item);
    return;
  }
  busy.value = true;
  try {
    const { data } = await api.post<ProviderJob>("/providers/downloads", {
      result_id: item.id,
      option: 0,
      platform_id: plat.id,
      extract_mode: "auto",
      collision_policy: "skip",
    });
    upsertJob(data);
    snackbar.success(`${t("providers.queued")}: ${item.name}`);
  } catch (cause) {
    snackbar.error(message(cause));
  } finally {
    if (alive.value) busy.value = false;
  }
}

async function queueBatch() {
  if (!checkedItems.value.length || !batchPlatform.value) return;
  busy.value = true;
  try {
    const items = checkedItems.value.map((item) => ({
      result_id: item.id,
      option: 0,
      platform_id: batchPlatform.value,
      extract_mode: batchExtractMode.value,
      collision_policy: batchCollisionPolicy.value,
    }));
    const { data } = await api.post<ProviderJob[]>(
      "/providers/downloads/batch",
      { items },
    );
    for (const job of data) upsertJob(job);
    clearChecked();
    snackbar.success(t("providers.batch-queued", { count: n(data.length) }));
  } catch (cause) {
    snackbar.error(message(cause));
  } finally {
    if (alive.value) busy.value = false;
  }
}

async function choose(item: ProviderResult) {
  selected.value = item;
  option.value = 0;
  destination.value = platforms.allPlatforms.find(
    (p) => p.slug === item.platform,
  )?.id;
  extractMode.value = "auto";
  collisionPolicy.value = "skip";
  verifiedUrl.value = "";
  megaNode.value = undefined;
  dialogError.value = "";
  dialog.value = true;
  const sequence = ++detailsRequest;
  optionsLoading.value = item.provider === "romstime";
  if (!optionsLoading.value || !auth.user) return;
  const user = auth.user.id;
  try {
    const data = await providerData<ProviderResult>(
      user,
      "/providers/results/" + item.id,
    );
    if (alive.value && sequence === detailsRequest && auth.user?.id === user)
      selected.value = data;
  } catch (cause) {
    if (alive.value && sequence === detailsRequest)
      dialogError.value = message(cause);
  } finally {
    if (alive.value && sequence === detailsRequest)
      optionsLoading.value = false;
  }
}

watch([selected, option], () => {
  verifiedUrl.value = "";
});

watch([selected, option, verifiedUrl], async () => {
  filesController?.abort();
  megaFiles.value = [];
  megaNode.value = undefined;
  if (!isMega.value) {
    filesLoading.value = false;
    return;
  }
  const request = new AbortController();
  filesController = request;
  filesLoading.value = true;
  try {
    const { data } = await api.post<ProviderMegaFile[]>(
      "/providers/files",
      {
        result_id: selected.value?.id,
        option: option.value,
        verified_url: verifiedUrl.value || undefined,
      },
      { signal: request.signal },
    );
    if (!request.signal.aborted && alive.value) megaFiles.value = data;
  } catch (cause) {
    if (!request.signal.aborted && alive.value)
      dialogError.value = message(cause);
  } finally {
    if (!request.signal.aborted && alive.value) filesLoading.value = false;
  }
});

async function download() {
  busy.value = true;
  dialogError.value = "";
  try {
    const { data } = await api.post<ProviderJob>("/providers/downloads", {
      result_id: selected.value?.id,
      option: option.value,
      platform_id: destination.value,
      verified_url: verifiedUrl.value || undefined,
      mega_node_id: megaNode.value,
      extract_mode: extractMode.value,
      collision_policy: collisionPolicy.value,
    });
    dialog.value = false;
    upsertJob(data);
    snackbar.success(t("providers.queued"));
  } catch (cause) {
    dialogError.value = message(cause);
  } finally {
    if (alive.value) busy.value = false;
  }
}

watch(tab, saveQuery);

watch(
  () => state.value?.indexed_at,
  (updated, previous) => {
    if (
      previous &&
      updated !== previous &&
      (provider.value === "minerva" || provider.value === "all") &&
      query.value
    )
      void search(false);
  },
);

watch(
  provider,
  () => {
    if (restoring) return;
    controller?.abort();
    results.value = undefined;
    checkedIds.value = new Set();
    loading.value = false;
    platform.value = "";
    page.value = 1;
    if (canManage.value && (query.value || provider.value === "startgame"))
      void search(false);
    else void saveQuery();
  },
  { flush: "sync" },
);

watch(
  () => (canManage.value ? auth.user?.id : undefined),
  (user) => {
    controller?.abort();
    state.value = undefined;
    results.value = undefined;
    checkedIds.value = new Set();
    dialog.value = false;
    selected.value = undefined;
    detailsRequest++;
    if (user == null) return;
    if (!route.query.provider) {
      const saved = cachedProviderData<Record<string, string | number>>(
        user,
        "/view",
      );
      if (saved && providers.some((p) => p.id === saved.provider)) {
        restoring = true;
        provider.value = String(saved.provider);
        query.value = String(saved.query || "");
        platform.value = String(saved.platform || "");
        region.value = String(saved.region || "");
        contentKind.value = String(saved.content_kind || "");
        sort.value = String(saved.sort || "relevance");
        page.value = Math.max(1, Number(saved.page) || 1);
        tab.value = saved.tab === "downloads" ? "downloads" : "search";
        restoring = false;
      }
    }
    state.value = cachedProviderData<ProviderStatus>(user, "/providers/status");
    void loadStatus();
    if (query.value || provider.value === "startgame") void search(false);
  },
  { immediate: true },
);

// Light fallback sync every 15s (live updates arrive immediately over Socket.IO).
useIntervalFn(() => {
  if (!document.hidden && (activeJobCount.value > 0 || tab.value === "downloads"))
    void loadStatus();
}, 15000);

onMounted(() => {
  if (!platforms.allPlatforms.length)
    void platforms
      .fetchPlatforms()
      .catch((cause: unknown) => snackbar.error(message(cause)));
});

onBeforeUnmount(() => {
  detailsRequest++;
  controller?.abort();
  filesController?.abort();
});
</script>

<template>
  <main class="providers">
    <header class="providers__header">
      <div>
        <h1>{{ t("providers.title") }}</h1>
        <p>{{ t("providers.intro") }}</p>
      </div>
      <RBtn
        :to="{ name: ROUTES.UPLOAD }"
        variant="text"
        prepend-icon="mdi-cloud-upload-outline"
        >{{ t("common.upload-roms") }}</RBtn
      >
    </header>

    <RAlert v-if="!canManage" type="warning">{{
      t("providers.admin-only")
    }}</RAlert>

    <template v-else>
      <RAlert v-if="statusError" type="error"
        >{{ statusError }}
        <RBtn variant="text" @click="loadStatus">{{
          t("providers.retry")
        }}</RBtn></RAlert
      >
      <RAlert v-if="state && !state.enabled" type="info">{{
        t("providers.disabled")
      }}</RAlert>

      <section class="providers__strip" :aria-label="t('providers.index')">
        <div class="providers__strip-main">
          <div class="providers__index-info">
            <div class="providers__index-title">
              <h2>{{ t("providers.index") }}</h2>
              <span
                v-if="state?.index_version"
                class="providers__badge"
              >
                v{{ state.index_version }}
              </span>
              <span
                v-if="state?.index_update_available"
                class="providers__badge providers__badge--accent"
              >
                {{
                  t("providers.index-update-available", {
                    version: state.index_update_available,
                  })
                }}
              </span>
            </div>
            <p v-if="!state && !statusError">{{ t("common.loading") }}</p>
            <p v-else-if="state?.index_ready" class="providers__tabular">
              {{ t("providers.index-ready", { count: n(state.records || 0) }) }}
              <span v-if="state.indexed_at">{{
                formatTimestamp(state.indexed_at, locale)
              }}</span>
            </p>
            <p v-else-if="state">{{ t("providers.index-empty") }}</p>
          </div>
          <div class="providers__strip-actions">
            <RBtn
              v-if="(state?.storage?.staging_bytes || 0) > 0"
              variant="text"
              size="small"
              :disabled="busy"
              prepend-icon="mdi-broom"
              @click="pruneStaging"
              >{{ t("providers.prune-staging") }} ({{
                formatBytes(state?.storage?.staging_bytes || 0, 1)
              }})</RBtn
            >
            <RBtn
              :disabled="!state?.enabled || indexBusy || busy"
              prepend-icon="mdi-database-sync-outline"
              @click="action('/providers/index')"
              >{{
                indexBusy ? t("providers.refreshing") : t("providers.refresh")
              }}</RBtn
            >
          </div>
        </div>

        <div
          v-if="state && (state.storage?.library_free_bytes || state.providers?.length)"
          class="providers__strip-meta"
        >
          <div v-if="state.storage?.library_free_bytes" class="providers__storage">
            <span>
              {{ t("providers.library-free") }}:
              <strong>{{ formatBytes(state.storage.library_free_bytes, 1) }}</strong>
            </span>
            <span>
              · {{ t("providers.staging") }}:
              <strong>{{ formatBytes(state.storage.staging_bytes || 0, 1) }}</strong>
            </span>
          </div>
          <div v-if="state.providers?.length" class="providers__health">
            <span
              v-for="item in state.providers"
              :key="item.provider"
              class="providers__health-dot"
              :title="item.message || `${item.label} (${TRANSPORT_LABELS[item.transport] || item.transport})`"
            >
              <span
                class="providers__dot"
                :class="`providers__dot--${item.status || 'ok'}`"
              />
              {{ item.label }}
            </span>
          </div>
        </div>
      </section>

      <nav class="providers__tabs" :aria-label="t('providers.title')">
        <RBtn
          :variant="tab === 'search' ? 'translucent' : 'text'"
          :aria-pressed="tab === 'search'"
          prepend-icon="mdi-magnify"
          @click="tab = 'search'"
          >{{ t("common.search") }}</RBtn
        >
        <RBtn
          :variant="tab === 'downloads' ? 'translucent' : 'text'"
          :aria-pressed="tab === 'downloads'"
          prepend-icon="mdi-tray-arrow-down"
          @click="tab = 'downloads'"
          >{{ t("providers.downloads") }}
          <span
            v-if="activeJobCount > 0"
            class="providers__tab-count providers__tab-count--active"
          >
            {{ n(activeJobCount) }}
          </span>
          <span
            v-else-if="failedJobCount > 0"
            class="providers__tab-count providers__tab-count--danger"
          >
            {{ n(failedJobCount) }}
          </span>
        </RBtn>
      </nav>

      <section v-if="tab === 'search'" :aria-label="t('common.search')">
        <form v-if="state" class="providers__search" @submit.prevent="search()">
          <RSelect
            v-model="provider"
            :items="providers"
            item-title="name"
            item-value="id"
            :label="t('providers.provider')"
            hide-details
          />
          <RTextField
            v-model="query"
            :label="t('common.search')"
            :placeholder="t('providers.search-placeholder')"
            hide-details
          />
          <RSelect
            v-model="platform"
            :items="platformOptions"
            item-title="name"
            item-value="id"
            :label="t('common.platform')"
            searchable
            hide-details
          />
          <RBtn
            type="submit"
            :loading="loading"
            :disabled="
              !state?.enabled || (provider === 'minerva' && !state.index_ready)
            "
            >{{ t("common.search") }}</RBtn
          >
        </form>

        <div v-if="state" class="providers__subfilters">
          <RSelect
            v-model="region"
            :items="regionOptions"
            item-title="name"
            item-value="id"
            :label="t('providers.region')"
            hide-details
            @update:model-value="query && search()"
          />
          <RSelect
            v-model="contentKind"
            :items="typeOptions"
            item-title="name"
            item-value="id"
            :label="t('providers.content-kind')"
            hide-details
            @update:model-value="(query || provider === 'minerva') && search()"
          />
          <RSelect
            v-model="sort"
            :items="sortOptions"
            item-title="name"
            item-value="id"
            :label="t('providers.sort')"
            hide-details
            @update:model-value="(query || provider === 'minerva') && search()"
          />
        </div>

        <RProgressLinear
          v-if="!state && !statusError"
          indeterminate
          :aria-label="t('common.loading')"
        />
        <RAlert v-if="error" type="error" class="mt-4">{{ error }}</RAlert>
        <p
          v-if="state && !results && !loading && !error"
          class="providers__empty"
        >
          {{ t("providers.search-hint") }}
        </p>
        <p v-if="results?.items?.length === 0" class="providers__empty">
          {{ t("providers.no-results") }}
        </p>
        <RProgressLinear
          v-if="loading"
          indeterminate
          :aria-label="t('common.loading')"
          class="mt-4"
        />

        <div v-if="results" aria-live="polite">
          <div class="providers__results-bar">
            <div class="providers__results-count">
              <span class="providers__tabular">
                {{ t("providers.results", { count: n(results.total) }) }}
              </span>
              <RBtn
                variant="text"
                size="small"
                :disabled="loading"
                prepend-icon="mdi-refresh"
                @click="search(false, true)"
                >{{ t("providers.refresh-results") }}</RBtn
              >
            </div>
            <div
              v-if="results.provider_statuses && results.provider_statuses.length > 1"
              class="providers__fanout"
            >
              <span
                v-for="ps in results.provider_statuses"
                :key="ps.provider"
                class="providers__fanout-pill"
                :class="`providers__fanout-pill--${ps.status}`"
                :title="ps.message || undefined"
              >
                {{ PROVIDER_LABELS[ps.provider] || ps.provider }}:
                <template v-if="ps.status === 'ok'">{{ n(ps.count || 0) }}</template>
                <template v-else>{{ ps.status }}</template>
              </span>
            </div>
          </div>

          <div v-if="checkedItems.length > 0" class="providers__batch-bar">
            <div class="providers__batch-summary">
              <strong>{{ n(checkedItems.length) }} selected</strong>
              <span v-if="checkedTotalBytes > 0" class="providers__tabular">
                ({{ formatBytes(checkedTotalBytes, 1) }})
              </span>
              <RBtn variant="text" size="small" @click="clearChecked">
                {{ t("common.cancel") }}
              </RBtn>
            </div>
            <div class="providers__batch-controls">
              <RSelect
                v-model="batchPlatform"
                :items="platforms.allPlatforms"
                item-title="display_name"
                item-value="id"
                :label="t('providers.destination')"
                searchable
                hide-details
              />
              <RSelect
                v-model="batchExtractMode"
                :items="extractOptions"
                item-title="name"
                item-value="id"
                :label="t('providers.extract-mode')"
                hide-details
              />
              <RSelect
                v-model="batchCollisionPolicy"
                :items="collisionOptions"
                item-title="name"
                item-value="id"
                :label="t('providers.collision-policy')"
                hide-details
              />
              <RBtn
                :loading="busy"
                :disabled="!batchPlatform"
                prepend-icon="mdi-download-multiple"
                @click="queueBatch"
                >{{
                  t("providers.batch-queue", { count: n(checkedItems.length) })
                }}</RBtn
              >
            </div>
          </div>

          <article
            v-for="item in results.items"
            :key="item.id"
            class="providers__result"
            :class="{ 'providers__result--selected': checkedIds.has(item.id) }"
          >
            <div class="providers__result-left">
              <input
                v-if="canBatchSelect(item)"
                type="checkbox"
                class="providers__checkbox"
                :checked="checkedIds.has(item.id)"
                :aria-label="item.name"
                @change="toggleChecked(item)"
              />
              <div class="providers__description">
                <div class="providers__result-head">
                  <h3>{{ item.name }}</h3>
                  <span
                    v-if="item.content_kind && item.content_kind !== 'game'"
                    class="providers__badge providers__badge--kind"
                  >
                    {{ CONTENT_KIND_LABELS[item.content_kind] || item.content_kind }}
                  </span>
                  <router-link
                    v-if="item.in_library"
                    :to="{
                      name: ROUTES.ROM,
                      params: { rom: item.in_library.rom_id },
                    }"
                    class="providers__badge providers__badge--owned"
                    :title="item.in_library.fs_name"
                  >
                    {{ t("providers.in-library") }}
                  </router-link>
                </div>
                <p class="providers__tabular">
                  {{ item.platform || t("providers.unknown-platform") }} ·
                  {{ item.region }} · {{ size(item.size) }} ·
                  {{ PROVIDER_LABELS[item.provider] || item.provider }}
                  <template v-if="item.options?.[0]?.method">
                    ({{ TRANSPORT_LABELS[item.options[0].method] || item.options[0].method }})
                  </template>
                </p>
                <p v-if="item.filename" class="providers__filename">
                  {{ item.filename }}
                </p>
                <p v-if="item.collection" class="providers__filename">
                  {{ item.collection }}
                </p>
                <a
                  :href="item.source_url"
                  target="_blank"
                  rel="noopener noreferrer"
                  >{{ t("providers.source") }}</a
                >
              </div>
            </div>

            <div class="providers__result-actions">
              <RBtn
                v-if="canQuickQueue(item)"
                :disabled="busy"
                prepend-icon="mdi-download-outline"
                @click="quickQueue(item)"
                >{{ t("providers.queue-now") }}</RBtn
              >
              <RBtn
                :variant="canQuickQueue(item) ? 'text' : undefined"
                :disabled="!item.options?.length && item.provider !== 'romstime'"
                :prepend-icon="canQuickQueue(item) ? 'mdi-tune' : 'mdi-download-outline'"
                @click="choose(item)"
                >{{
                  canQuickQueue(item)
                    ? t("providers.options")
                    : t("providers.import")
                }}</RBtn
              >
            </div>
          </article>

          <nav
            class="d-flex align-center justify-space-between mt-4"
            :aria-label="t('common.search')"
          >
            <RBtn
              :disabled="page <= 1 || loading"
              variant="text"
              @click="
                page--;
                search(false);
              "
              >{{ t("common.previous-page") }}</RBtn
            >
            <span class="providers__tabular">{{ n(page) }}</span>
            <RBtn
              :disabled="page * results.limit >= results.total || loading"
              variant="text"
              @click="
                page++;
                search(false);
              "
              >{{ t("common.next-page") }}</RBtn
            >
          </nav>
        </div>
      </section>

      <ProvidersDownloadsTab
        v-else
        :jobs="state?.jobs || []"
        :busy="busy"
        :loading="!state && !statusError"
        @cancel="(id) => action(`/providers/jobs/${id}/cancel`)"
        @pause="(id) => action(`/providers/jobs/${id}/pause`)"
        @resume="(id) => action(`/providers/jobs/${id}/resume`)"
        @prioritize="(id) => action(`/providers/jobs/${id}/prioritize`)"
        @retry="(id, overrides) => action(`/providers/jobs/${id}/retry`, overrides)"
        @bulk="(act) => action('/providers/jobs/bulk', { action: act })"
      />
    </template>

    <RDialog v-model="dialog" :width="620" scroll-content>
      <template #header
        ><h2>{{ t("providers.import") }}</h2></template
      >
      <template #content>
        <div class="pa-4 d-flex flex-column ga-4">
          <h3>{{ selected?.name }}</h3>
          <RSelect
            v-model="option"
            :items="
              selected?.options?.map((o, index) => ({
                id: index,
                name: o.label,
              }))
            "
            item-title="name"
            item-value="id"
            :label="t('providers.download-option')"
            :loading="optionsLoading"
            :disabled="optionsLoading"
            searchable
          />
          <RSelect
            v-model="destination"
            :items="platforms.allPlatforms"
            item-title="display_name"
            item-value="id"
            :label="t('providers.destination')"
            searchable
          />
          <div class="providers__dialog-grid">
            <RSelect
              v-model="extractMode"
              :items="extractOptions"
              item-title="name"
              item-value="id"
              :label="t('providers.extract-mode')"
            />
            <RSelect
              v-model="collisionPolicy"
              :items="collisionOptions"
              item-title="name"
              item-value="id"
              :label="t('providers.collision-policy')"
            />
          </div>
          <RAlert
            v-if="
              selectedOption?.method === 'torrent' && !state?.torrent_configured
            "
            type="warning"
            >{{ t("providers.torrent-disabled") }}</RAlert
          >
          <template v-if="selectedOption?.method === 'verify'">
            <p>{{ t("providers.verification") }}</p>
            <RBtn
              :href="selectedOption.url"
              target="_blank"
              rel="noopener noreferrer"
              variant="translucent"
              >{{ t("providers.open-provider") }}</RBtn
            >
            <RTextField
              v-model="verifiedUrl"
              type="url"
              :label="t('providers.generated-url')"
            />
          </template>
          <RSelect
            v-if="isMega"
            v-model="megaNode"
            :items="megaFiles"
            item-title="name"
            item-value="id"
            :label="t('providers.choose-file')"
            :loading="filesLoading"
            searchable
          />
          <p>{{ t("providers.import-hint") }}</p>
          <RAlert v-if="dialogError" type="error">{{ dialogError }}</RAlert>
        </div>
      </template>
      <template #footer
        ><div class="d-flex justify-end ga-2">
          <RBtn variant="text" @click="dialog = false">{{
            t("common.cancel")
          }}</RBtn>
          <RBtn
            :loading="busy"
            :disabled="
              optionsLoading ||
              !destination ||
              !selectedOption ||
              (selectedOption.method === 'verify' && !verifiedUrl) ||
              (isMega && !megaNode) ||
              (selectedOption.method === 'torrent' &&
                !state?.torrent_configured)
            "
            @click="download"
            >{{ t("providers.import") }}</RBtn
          >
        </div></template
      >
    </RDialog>
  </main>
</template>

<style scoped>
.providers {
  max-width: 1200px;
  min-width: 0;
  margin: 0 auto;
  padding: 24px;
  color: var(--r-color-fg);
}
.providers__tabular {
  font-variant-numeric: tabular-nums;
}
.providers__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 24px;
}
.providers h1 {
  font-size: 1.75rem;
  font-weight: 700;
}
.providers h2 {
  font-size: 1.05rem;
  font-weight: 600;
}
.providers h3 {
  font-size: 0.975rem;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.providers p {
  color: var(--r-color-fg-secondary);
  margin-top: 4px;
  line-height: 1.55;
}
.providers__strip {
  padding: 18px 0;
  margin-bottom: 20px;
  border-block: 1px solid var(--r-color-border);
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.providers__strip-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.providers__index-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.providers__strip-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.providers__strip-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 0.8125rem;
  color: var(--r-color-fg-secondary);
  font-variant-numeric: tabular-nums;
}
.providers__storage strong {
  color: var(--r-color-fg);
  font-weight: 600;
}
.providers__health {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.providers__health-dot {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.providers__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}
.providers__dot--ok {
  background: var(--r-color-success);
}
.providers__dot--degraded {
  background: var(--r-color-warning);
}
.providers__dot--unconfigured {
  background: var(--r-color-fg-secondary);
  opacity: 0.5;
}
.providers__tabs {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 20px;
}
.providers__tab-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  margin-left: 6px;
  border-radius: var(--r-radius-pill);
  font-size: 0.72rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.providers__tab-count--active {
  background: color-mix(in srgb, var(--r-color-brand-primary) 26%, transparent);
  color: var(--r-color-fg);
}
.providers__tab-count--danger {
  background: color-mix(in srgb, var(--r-color-danger) 24%, transparent);
  color: var(--r-color-danger-fg);
}
.providers__search {
  display: grid;
  grid-template-columns: 170px minmax(180px, 1fr) 200px auto;
  align-items: end;
  gap: 12px;
}
.providers__subfilters {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 190px));
  gap: 12px;
  margin-top: 12px;
}
.providers__results-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 18px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--r-color-border);
}
.providers__results-count {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 0.875rem;
  color: var(--r-color-fg-secondary);
}
.providers__fanout {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.providers__fanout-pill {
  font-size: 0.75rem;
  padding: 2px 8px;
  border-radius: var(--r-radius-pill);
  border: 1px solid var(--r-color-border);
  color: var(--r-color-fg-secondary);
  font-variant-numeric: tabular-nums;
}
.providers__fanout-pill--ok {
  color: var(--r-color-fg);
}
.providers__fanout-pill--blocked,
.providers__fanout-pill--timeout,
.providers__fanout-pill--error {
  border-color: color-mix(in srgb, var(--r-color-warning) 35%, transparent);
  color: var(--r-color-warning);
}
.providers__batch-bar {
  position: sticky;
  top: 12px;
  z-index: 10;
  margin-top: 14px;
  padding: 12px 16px;
  border-radius: var(--r-radius-md);
  border: 1px solid
    color-mix(in srgb, var(--r-color-brand-primary) 45%, var(--r-color-border));
  background: var(--r-color-surface);
  backdrop-filter: blur(18px);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.providers__batch-summary {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 0.875rem;
}
.providers__batch-controls {
  display: grid;
  grid-template-columns: minmax(170px, 1fr) repeat(2, minmax(150px, 200px)) auto;
  align-items: end;
  gap: 10px;
}
.providers__result {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 18px 8px;
  border-bottom: 1px solid var(--r-color-border);
  transition: background-color 150ms ease;
}
.providers__result--selected {
  background: color-mix(in srgb, var(--r-color-brand-primary) 8%, transparent);
}
.providers__result-left {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  min-width: 0;
  flex: 1;
}
.providers__checkbox {
  width: 17px;
  height: 17px;
  margin-top: 3px;
  accent-color: var(--r-color-brand-primary);
  cursor: pointer;
  flex-shrink: 0;
}
.providers__description {
  min-width: 0;
}
.providers__result-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.providers__result-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.providers__badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: var(--r-radius-chip);
  font-size: 0.72rem;
  font-weight: 600;
  background: color-mix(in srgb, var(--r-color-fg) 8%, transparent);
  color: var(--r-color-fg-secondary);
  text-decoration: none;
}
.providers__badge--accent {
  background: color-mix(in srgb, var(--r-color-brand-primary) 22%, transparent);
  color: var(--r-color-brand-primary-hover);
}
.providers__badge--kind {
  background: color-mix(in srgb, var(--r-color-info) 16%, transparent);
  color: var(--r-color-info);
}
.providers__badge--owned {
  background: color-mix(in srgb, var(--r-color-success) 16%, transparent);
  color: var(--r-color-success);
}
.providers__filename {
  overflow-wrap: anywhere;
  font-size: 0.84rem;
}
.providers a {
  color: var(--r-color-fg);
  text-underline-offset: 3px;
}
.providers__empty {
  padding: 56px 0;
  text-align: center;
}
.providers__dialog-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
html[data-bp~="md-and-down"] .providers__search,
html[data-bp~="md-and-down"] .providers__batch-controls {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
html[data-bp~="sm-and-down"] .providers {
  padding: 16px;
}
html[data-bp~="sm-and-down"] .providers__header,
html[data-bp~="sm-and-down"] .providers__strip-main {
  align-items: flex-start;
  flex-direction: column;
  gap: 12px;
}
html[data-bp~="sm-and-down"] .providers__search,
html[data-bp~="sm-and-down"] .providers__subfilters,
html[data-bp~="sm-and-down"] .providers__batch-controls,
html[data-bp~="sm-and-down"] .providers__dialog-grid {
  grid-template-columns: 1fr;
}
html[data-bp~="sm-and-down"] .providers__result {
  flex-wrap: wrap;
  gap: 12px;
}
</style>
