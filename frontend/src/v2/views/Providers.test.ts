/* eslint-disable vue/one-component-per-file */
import { flushPromises, mount } from "@vue/test-utils";
import { beforeEach, expect, it, vi } from "vitest";
import { defineComponent, ref } from "vue";
import api from "@/services/api";
import { cachedProviderData, providerData } from "@/services/api/providers";
import Providers from "./Providers.vue";

const socketHandlers: Record<string, (payload: unknown) => void> = {};

vi.mock("vue-i18n", () => ({
  useI18n: () => ({ t: (key: string) => key, locale: ref("en_US") }),
}));
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: { provider: "romstime", query: "game" } }),
  useRouter: () => ({ replace: vi.fn().mockResolvedValue(undefined) }),
}));
vi.mock("@/plugins/router", () => ({
  ROUTES: { UPLOAD: "upload", ROM: "rom" },
}));
vi.mock("@/services/api", () => ({ default: { post: vi.fn() } }));
vi.mock("@/services/api/providers", () => ({
  cachedProviderData: vi.fn(),
  providerData: vi.fn(),
  rememberProviderView: vi.fn(),
}));
vi.mock("@/stores/auth", () => ({ default: () => ({ user: { id: 7 } }) }));
vi.mock("@/stores/platforms", () => ({
  default: () => ({
    allPlatforms: [{ id: 1, slug: "3ds", display_name: "3DS" }],
    fetchPlatforms: vi.fn(),
  }),
}));
vi.mock("@/utils", () => ({
  formatBytes: String,
  formatTimestamp: String,
  toBrowserLocale: () => "en-US",
}));
vi.mock("@/v2/composables/useCan", () => ({ useCan: () => ref(true) }));
vi.mock("@/v2/composables/useSnackbar", () => ({
  useSnackbar: () => ({ error: vi.fn(), success: vi.fn() }),
}));
vi.mock("@/v2/composables/useSocketEvent", () => ({
  useSocketEvent: (event: string, handler: (payload: unknown) => void) => {
    socketHandlers[event] = handler;
    return { stop: vi.fn() };
  },
}));
vi.mock("@v2/lib", () => ({
  RAlert: defineComponent({ template: "<div><slot /></div>" }),
  RBtn: defineComponent({ template: "<button><slot /></button>" }),
  RDialog: defineComponent({
    props: { modelValue: Boolean },
    template:
      '<div v-if="modelValue"><slot name="header"/><slot name="content"/><slot name="footer"/></div>',
  }),
  RProgressLinear: defineComponent({ template: "<progress />" }),
  RTextField: defineComponent({
    props: {
      modelValue: { type: String, default: "" },
      label: { type: String, default: "" },
    },
    template: '<input :aria-label="label" :value="modelValue" />',
  }),
  RSelect: defineComponent({
    props: {
      items: { type: Array, default: () => [] },
      itemTitle: { type: String, default: "name" },
      itemValue: { type: String, default: "id" },
      label: { type: String, default: "" },
      modelValue: { type: [String, Number], default: "" },
    },
    emits: ["update:modelValue"],
    template:
      '<select :aria-label="label" :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value)"><option v-for="item in items" :key="item[itemValue]" :value="item[itemValue]">{{ item[itemTitle] }}</option></select>',
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  for (const key of Object.keys(socketHandlers)) delete socketHandlers[key];
});

it("starts a deep-linked search without waiting for status and loads RomsTime versions on demand", async () => {
  const state = {
    enabled: true,
    torrent_configured: true,
    index_ready: true,
    jobs: [],
    platforms: ["3ds"],
  };
  const item = {
    id: "romstime:game",
    provider: "romstime",
    name: "Game",
    platform: "3ds",
    region: "USA",
    source_url: "https://romstime.com/download/game",
    options: [],
  };
  vi.mocked(cachedProviderData).mockReturnValue(state);
  vi.mocked(providerData).mockImplementation(async (_user, path) => {
    if (path === "/providers/status") return new Promise(() => {});
    if (path === "/providers/search")
      return { items: [item], total: 1, limit: 24, page: 1 };
    return {
      ...item,
      options: [
        {
          label: "USA · 3DS · decrypted",
          method: "http",
          url: "https://romstime.com/api/roms/game/download",
        },
      ],
    };
  });
  const wrapper = mount(Providers, {
    global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
  });
  await flushPromises();
  expect(wrapper.text()).toContain("Game");
  expect(providerData).toHaveBeenCalledTimes(2);
  expect(providerData).not.toHaveBeenCalledWith(
    7,
    "/providers/results/romstime:game",
  );
  await wrapper.find("article button").trigger("click");
  await flushPromises();
  expect(
    wrapper.find('select[aria-label="providers.download-option"]').text(),
  ).toContain("USA · 3DS · decrypted");
  await wrapper
    .find('select[aria-label="providers.provider"]')
    .setValue("axekin");
  await flushPromises();
  expect(providerData).toHaveBeenLastCalledWith(
    7,
    "/providers/search",
    expect.objectContaining({ provider: "axekin", platform: "" }),
    false,
  );
  wrapper.unmount();
});

it("updates jobs live from Socket.IO and renders collision recovery actions", async () => {
  const state = {
    enabled: true,
    torrent_configured: true,
    index_ready: true,
    jobs: [
      {
        id: "job-1",
        kind: "download",
        state: "failed",
        phase: "failed",
        provider: "minerva",
        method: "torrent",
        name: "Forza DLC",
        error_code: "FILE_EXISTS",
        error: 'A ROM named "Forza DLC" already exists',
        existing_rom_id: 99,
      },
    ],
    platforms: ["3ds"],
  };
  vi.mocked(cachedProviderData).mockReturnValue(state);
  vi.mocked(providerData).mockImplementation(async (_user, path) => {
    if (path === "/providers/search")
      return { items: [], total: 0, limit: 20, page: 1 };
    return state;
  });
  vi.mocked(api.post).mockResolvedValue({
    data: { ...state.jobs[0], state: "queued", phase: "queued", error: null },
  });

  const wrapper = mount(Providers, {
    global: { stubs: { RouterLink: { template: "<a><slot /></a>" } } },
  });
  await flushPromises();

  // Switch to Downloads tab
  const downloadsBtn = wrapper
    .findAll("nav button")
    .find((b) => b.text().includes("providers.downloads"));
  expect(downloadsBtn).toBeTruthy();
  await downloadsBtn!.trigger("click");
  await flushPromises();

  expect(wrapper.text()).toContain("providers.collision-overwrite");
  expect(wrapper.text()).toContain("providers.collision-rename");

  // Trigger live Socket.IO update
  socketHandlers["provider:job_updated"]?.({
    ...state.jobs[0],
    state: "started",
    phase: "downloading",
    progress: 0.5,
    completed_bytes: 50,
    total_bytes: 100,
    speed_bps: 2_097_152,
    eta_seconds: 25,
    seeders: 8,
    peers: 2,
    error: null,
    error_code: null,
  });
  await flushPromises();
  expect(wrapper.text()).toContain("2.0 MB/s");
  expect(wrapper.text()).toContain("8 seeders / 2 peers");
  wrapper.unmount();
});
