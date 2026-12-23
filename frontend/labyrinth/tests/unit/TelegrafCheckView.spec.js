import { config, mount } from "@vue/test-utils";
import Vue from "vue";
import BootstrapVue from "bootstrap-vue";
import TelegrafCheckView from "@/components/DiskSpace/TelegrafCheckView.vue";
import ProxmoxGuestCheck from "@/components/DiskSpace/ProxmoxGuestCheck.vue";
import Helper from "@/helper";

Vue.use(BootstrapVue);

config.mocks["$auth"] = {
  profile: { name: "Test User", email: "test@example.com" },
  getAccessToken: jest.fn(() => Promise.resolve("access-token")),
};

jest.mock("@/helper", () => ({
  apiCall: jest.fn(),
  apiPost: jest.fn(() => Promise.resolve("Success")),
}));

const guest = (name, check_status, extra = {}) => ({
  cluster_name: "home",
  node: "pv3",
  type: "vm",
  id: name.length,
  name,
  status: check_status === "stopped" ? "stopped" : "running",
  labyrinth_matches: [],
  telegraf_last_seen: null,
  check_status,
  ...extra,
});

const flush = () => new Promise((resolve) => setTimeout(resolve));

describe("TelegrafCheckView.vue", () => {
  let wrapper;
  const check = () => wrapper.findComponent(ProxmoxGuestCheck).vm;

  beforeEach(() => {
    jest.clearAllMocks();
  });

  afterEach(() => {
    if (wrapper) wrapper.destroy();
  });

  test("loads the telegraf check and shows only issues by default", async () => {
    Helper.apiCall.mockResolvedValue({
      guests: [
        guest("web01", "ok", {
          labyrinth_matches: [{ ip: "10.0.0.10", host: "web01" }],
          telegraf_last_seen: "2026-10-07 12:00:00",
        }),
        guest("orphan", "unmatched"),
        guest("db01", "no_telegraf"),
        guest("template", "stopped"),
      ],
      errors: [],
      summary: {
        guest_count: 4,
        ok_count: 1,
        unmatched_count: 1,
        no_telegraf_count: 1,
        stopped_count: 1,
        stale_minutes: 15,
      },
    });

    wrapper = mount(TelegrafCheckView, {
      mocks: { $auth: config.mocks["$auth"] },
    });
    await flush();

    expect(Helper.apiCall).toHaveBeenCalledWith(
      "disk-space/proxmox",
      "telegraf-check",
      config.mocks["$auth"]
    );
    const names = check().filteredGuests.map((g) => g.name);
    expect(names).toEqual(["orphan", "db01"]);
    expect(wrapper.text()).toContain("No Labyrinth host");
    expect(wrapper.text()).toContain("No Telegraf");

    check().filter = "all";
    expect(check().filteredGuests.length).toBe(4);

    check().filter = "ok";
    expect(check().filteredGuests.map((g) => g.name)).toEqual(["web01"]);
  });

  test("defers a guest on the list shared with the Graylog check", async () => {
    const haos = {
      cluster_name: "home",
      id: 4,
      until: null,
      reason: "left out on purpose",
    };
    Helper.apiCall.mockResolvedValue({
      guests: [
        guest("haos", "deferred", {
          result_status: "no_telegraf",
          deferral: haos,
        }),
        guest("orphan", "unmatched", { deferral: null }),
        guest("web01", "ok", { deferral: null }),
      ],
      errors: [],
      deferrals: [haos],
      summary: { guest_count: 3, deferred_count: 1, unmatched_count: 1 },
    });
    wrapper = mount(TelegrafCheckView, {
      mocks: { $auth: config.mocks["$auth"] },
    });
    await flush();

    // Not a gap, but still there to look at, with what the check found
    expect(check().filteredGuests.map((g) => g.name)).toEqual(["orphan"]);
    check().filter = "all";
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).toContain("left out on purpose");
    expect(wrapper.text()).toContain("(actual: No Telegraf)");
    const buttons = wrapper
      .findAll("tbody button")
      .wrappers.map((b) => b.text());
    expect(buttons).toEqual(["Undefer", "Defer"]);

    await wrapper.findAll("tbody button").at(1).trigger("click");
    expect(check().deferModal.show).toBe(true);
    check().deferModal.days = null;
    check().deferModal.reason = "appliance";
    await check().saveDeferral();

    const form = Helper.apiPost.mock.calls[0][4];
    expect(form.get("name")).toBe("proxmox_graylog_deferrals");
    expect(JSON.parse(form.get("value"))).toEqual([
      haos,
      {
        cluster_name: "home",
        id: 6,
        name: "orphan",
        until: null,
        reason: "appliance",
      },
    ]);
  });

  test("surfaces cluster errors and request failures", async () => {
    Helper.apiCall.mockResolvedValueOnce(
      JSON.stringify({
        guests: [],
        errors: [
          { cluster_name: "broken", error: "Failed to get Proxmox data" },
        ],
        summary: { guest_count: 0, stale_minutes: 15 },
      })
    );
    wrapper = mount(TelegrafCheckView, {
      mocks: { $auth: config.mocks["$auth"] },
    });
    await flush();
    expect(wrapper.text()).toContain("broken: Failed to get Proxmox data");

    Helper.apiCall.mockRejectedValueOnce("Error 500: boom");
    await check().load();
    await wrapper.vm.$nextTick();
    expect(wrapper.text()).toContain("Error 500: boom");
  });
});
