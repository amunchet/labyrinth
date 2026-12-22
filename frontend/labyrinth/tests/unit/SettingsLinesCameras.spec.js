import { shallowMount } from "@vue/test-utils";
import Instance from "@/views/Settings/LinesCameras.vue";
import Helper from "@/helper";

jest.mock("@/helper", () => ({
  apiCall: jest.fn(),
  apiPost: jest.fn(),
  apiDelete: jest.fn(),
}));

const flush = () => new Promise((r) => setTimeout(r, 0));

const router = {
  _id: "1",
  name: "South OPNsense",
  type: "opnsense",
  location: "South",
  url: "https://192.168.0.3",
  controller: "",
  verify_ssl: false,
  has_secret: true,
  status: "up",
  since: 1800000000,
  error: "",
  expires: null,
};
const line = {
  id: "WAN_DHCP",
  source: "1",
  kind: "line",
  name: "Volo",
  original_name: "WAN_DHCP",
  own_name: "Volo",
  watch: true,
  status: "down",
  since: 1800000000,
  detail: "It does not answer.",
  blind: false,
  told: true,
};
const status = {
  ran_at: 1800000000,
  mail_failed_since: null,
  sources: [router],
  items: [line],
  recipients: ["owner@example.com"],
  settings: { recipients: "", down_minutes: 5, picture_minutes: 10 },
};

let wrapper;
let commit;

const mount = async (changes = {}) => {
  const answers = {
    "outage-watch": { ...status, ...changes },
    locations: [{ name: "South" }],
    "unifi/controllers": [
      { _id: "7", name: "NVR", protect: true },
      { _id: "8", name: "Network only", protect: false },
    ],
  };
  Helper.apiCall.mockImplementation((url) =>
    Promise.resolve(JSON.parse(JSON.stringify(answers[url])))
  );
  wrapper = shallowMount(Instance, {
    mocks: { $auth: {}, $store: { commit } },
  });
  await flush();
};

beforeEach(() => {
  jest.clearAllMocks();
  commit = jest.fn();
});

afterEach(() => {
  wrapper.destroy();
});

describe("Settings/LinesCameras.vue", () => {
  test("shows each line's state, and warns when nobody can be told", async () => {
    await mount();
    expect(wrapper.text()).toContain("South: South OPNsense");
    expect(wrapper.text()).toContain("It does not answer.");
    expect(wrapper.text()).toContain("told");
    expect(wrapper.text()).not.toContain("Nobody gets the emails");
    expect(wrapper.vm.controller_options).toEqual([
      { value: "7", text: "NVR" },
    ]);
    wrapper.destroy();

    await mount({ recipients: [], mail_failed_since: 1800000000 });
    expect(wrapper.text()).toContain("Nobody gets the emails");
    expect(wrapper.text()).toContain("Emails could not be sent since");
  });

  test("never calls unknown fine", async () => {
    await mount();
    const label = (x) => wrapper.vm.itemState({ ...line, ...x }).label;
    expect(label({})).toBe("Down");
    expect(label({ status: "untested" })).toBe("Can't tell");
    expect(label({ status: "up", blind: true })).toBe(
      "Can't see it (last: works)"
    );
    expect(label({ watch: false })).toBe("Not watched");
    const source = (x) => wrapper.vm.sourceState({ ...router, ...x }).label;
    expect(source({})).toBe("Answers");
    expect(source({ status: "waiting" })).toBe("Waiting");
    expect(source({ status: "down", error: "It refuses our key." })).toBe(
      "It refuses our key."
    );
  });

  test("saved secrets are kept only at the address they were entered for", async () => {
    await mount();
    const vm = wrapper.vm;
    expect(vm.form_problem).toBe("Give it a name.");
    vm.edit(router);
    expect(vm.form_problem).toBe("");
    expect(vm.payload()).toEqual({
      _id: "1",
      type: "opnsense",
      name: "South OPNsense",
      location: "South",
      url: "https://192.168.0.3",
      key: "",
      secret: "",
      verify_ssl: false,
    });
    vm.form.url = "https://10.0.0.66";
    expect(vm.form_problem).toBe(
      "Enter the API key and secret again for the new URL."
    );
    vm.form.url = "https://192.168.0.3/api";
    expect(vm.form_problem).toContain("just the address");
  });

  test("Kremlin needs a token and verifies its certificate, UniFi a controller", async () => {
    await mount();
    const vm = wrapper.vm;
    vm.form.name = "Kremlin";
    vm.form.type = "kremlin";
    await vm.$nextTick();
    expect(vm.form.verify_ssl).toBe(true);
    expect(vm.form_problem).toContain("address of Kremlin");
    vm.form.url = "https://kremlin.example.com/kremlin-mcp/mcp";
    expect(vm.form_problem).toBe("Enter the token.");
    vm.form.token = "x";
    expect(vm.form_problem).toBe("");
    expect(Object.keys(vm.payload())).not.toContain("key");

    vm.form.type = "unifi";
    expect(vm.form_problem).toBe("Choose the UniFi controller.");
    vm.form.controller = "7";
    expect(vm.form_problem).toBe("");
  });

  test("a tick saves just that one line", async () => {
    await mount();
    await wrapper.vm.saveItem(line, { watch: false });
    const [url, , , , data] = Helper.apiPost.mock.calls[0];
    expect(url).toBe("outage-watch/source");
    expect(JSON.parse(data.get("data"))).toEqual({
      _id: "1",
      items: [{ id: "WAN_DHCP", watch: false }],
    });

    Helper.apiPost.mockRejectedValueOnce("Error 401");
    await wrapper.vm.saveItem(line, { name: "x" });
    expect(commit).toHaveBeenCalledWith("updateError", "Error 401");
  });

  test("check now shows the live answer", async () => {
    await mount();
    const now = { ...status, items: [{ ...line, status: "up", told: false }] };
    Helper.apiPost.mockResolvedValueOnce(JSON.stringify(now));
    await wrapper.vm.check();
    expect(Helper.apiPost.mock.calls[0][0]).toBe("outage-watch/check");
    expect(wrapper.vm.status.items[0].status).toBe("up");
    expect(wrapper.text()).toContain("Checked just now");

    Helper.apiPost.mockRejectedValueOnce("Error 500");
    await wrapper.vm.check();
    expect(commit).toHaveBeenCalledWith("updateError", "Error 500");
    expect(wrapper.vm.checking).toBe(false);
  });

  test.each([
    [{ down_minutes: 0 }, "1 to 1440"],
    [{ picture_minutes: "" }, "1 to 1440"],
    [{ recipients: "nobody" }, "email addresses"],
  ])("settings %o are refused before saving", async (change, message) => {
    await mount();
    expect(wrapper.vm.settings_problem).toBe("");
    Object.assign(wrapper.vm.settings, change);
    expect(wrapper.vm.settings_problem).toContain(message);
  });

  test("saves the settings", async () => {
    await mount();
    wrapper.vm.settings.recipients = "a@b.c, d@e.f";
    await wrapper.vm.saveSettings();
    const [url, , command, , body] = Helper.apiPost.mock.calls[0];
    expect([url, command]).toEqual(["outage-watch", "settings"]);
    expect(JSON.parse(body).recipients).toBe("a@b.c, d@e.f");
  });
});
