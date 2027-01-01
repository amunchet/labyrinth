<template>
  <div class="text-left">
    <div class="d-flex flex-wrap align-items-center">
      <h3 class="mr-auto">Lines &amp; cameras</h3>
      <small v-if="status && status.ran_at" class="text-muted mr-3">
        {{ checked ? "Checked just now" : "Last run " + time(status.ran_at) }}
      </small>
      <b-button
        variant="outline-primary"
        size="sm"
        :disabled="checking || !status || !status.sources.length"
        @click="check()"
      >
        <b-spinner v-if="checking" small class="mr-1" />
        Check now
      </b-button>
    </div>
    <p class="text-muted">
      One message when an internet line or a camera is down, one more when it is
      back, by email and in Alertmanager (Slack). No reminders. A router, camera
      recorder or Kremlin that does not answer is a message of its own. "Check
      now" sends nothing.
    </p>
    <b-spinner v-if="!status" />
    <template v-else>
      <b-alert v-if="status.mail_failed_since" show variant="danger">
        Emails could not be sent since {{ time(status.mail_failed_since) }}.
        Labyrinth keeps trying every minute; the reason is in the cron log
        (/var/log/outage_watch).
      </b-alert>
      <b-alert v-if="!status.recipients.length" show variant="danger">
        Nobody gets the emails: enter recipients below, or under AI Alerts.
      </b-alert>

      <b-alert v-if="!status.sources.length" show variant="info">
        Nothing is watched yet. Add a source below.
      </b-alert>
      <div v-for="source in status.sources" :key="source._id" class="mb-4">
        <div class="d-flex flex-wrap align-items-center">
          <strong class="mr-2">{{
            (source.location ? source.location + ": " : "") + source.name
          }}</strong>
          <b-badge :variant="sourceState(source).variant" class="mr-2">{{
            sourceState(source).label
          }}</b-badge>
          <small class="text-muted mr-auto">
            <span v-if="source.since">since {{ time(source.since) }}</span>
            <span
              v-if="source.expires"
              :class="{ 'text-danger': ending(source) }"
            >
              · token ends {{ time(source.expires) }}</span
            >
            <span
              v-else-if="source.type == 'kremlin' && source.has_secret"
              class="text-danger"
            >
              · the token does not say when it ends</span
            >
          </small>
          <b-button size="sm" variant="link" @click="edit(source)"
            >Edit</b-button
          >
          <b-button
            size="sm"
            variant="link"
            class="text-danger"
            @click="remove(source)"
            >Delete</b-button
          >
        </div>
        <div v-if="!itemsOf(source).length" class="text-muted small">
          What it watches appears here within a minute of its first answer.
        </div>
        <table v-else class="table table-sm mb-0">
          <thead>
            <tr>
              <th>{{ source.type == "opnsense" ? "Line" : "Camera" }}</th>
              <th>Now</th>
              <th>Since</th>
              <th>A name of its own</th>
              <th>Watch</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in itemsOf(source)"
              :key="item.id"
              :class="{ 'text-muted': !item.watch }"
            >
              <td>
                {{ item.name }}
                <small
                  v-if="item.name != item.original_name"
                  class="text-muted"
                  >{{ item.original_name }}</small
                >
              </td>
              <td>
                <b-badge :variant="itemState(item).variant">{{
                  itemState(item).label
                }}</b-badge>
                <small v-if="item.told" class="ml-1">told</small>
                <div v-if="item.detail && item.watch" class="small">
                  {{ item.detail }}
                </div>
              </td>
              <td>{{ time(item.since) }}</td>
              <td>
                <b-input
                  v-model="item.own_name"
                  size="sm"
                  maxlength="80"
                  :placeholder="item.original_name"
                  @change="saveItem(item, { name: item.own_name })"
                />
              </td>
              <td>
                <b-form-checkbox
                  v-model="item.watch"
                  title="Untick what is not in use"
                  @change="(watch) => saveItem(item, { watch })"
                />
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <b-row>
        <b-col lg="6" class="mb-3">
          <b-card
            :title="form._id ? 'Edit ' + form.saved_name : 'Add a source'"
          >
            <b-form @submit.prevent="save()">
              <b-form-group label="What is it?">
                <b-select
                  v-model="form.type"
                  :options="types"
                  :disabled="!!form._id"
                />
              </b-form-group>
              <b-form-group label="Name">
                <b-input v-model="form.name" placeholder="South OPNsense" />
              </b-form-group>
              <b-form-group
                label="Location"
                description="Messages start with it. Sources of one location that all stop answering are one message."
              >
                <b-select v-model="form.location" :options="location_options" />
              </b-form-group>
              <b-form-group
                v-if="form.type == 'unifi'"
                label="UniFi controller"
                description="One whose Protect cameras are watched on the UniFi page. That page then stops alerting them itself."
              >
                <b-select
                  v-model="form.controller"
                  :options="controller_options"
                />
              </b-form-group>
              <template v-else>
                <b-form-group label="URL">
                  <b-input
                    v-model="form.url"
                    :placeholder="
                      form.type == 'opnsense'
                        ? 'https://192.168.1.1'
                        : 'https://kremlin.example.com/kremlin-mcp/mcp'
                    "
                  />
                </b-form-group>
                <template v-if="form.type == 'opnsense'">
                  <b-form-group label="API key" :description="keep_hint">
                    <b-input v-model="form.key" autocomplete="off" />
                  </b-form-group>
                  <b-form-group label="API secret" :description="keep_hint">
                    <b-input
                      v-model="form.secret"
                      type="password"
                      autocomplete="new-password"
                    />
                  </b-form-group>
                </template>
                <b-form-group v-else label="Token" :description="keep_hint">
                  <b-input
                    v-model="form.token"
                    type="password"
                    autocomplete="new-password"
                  />
                </b-form-group>
                <b-form-checkbox v-model="form.verify_ssl"
                  >Verify its TLS certificate</b-form-checkbox
                >
              </template>
              <div v-if="form_problem" class="text-danger mt-2">
                {{ form_problem }}
              </div>
              <div class="mt-3">
                <b-button
                  type="submit"
                  variant="primary"
                  :disabled="!!form_problem || saving"
                  >{{ form._id ? "Save" : "Add" }}</b-button
                >
                <b-button v-if="form._id" class="ml-2" @click="resetForm()"
                  >Cancel</b-button
                >
              </div>
            </b-form>
          </b-card>

          <b-card title="Who and when" class="mt-3">
            <b-form @submit.prevent="saveSettings()">
              <b-form-group
                label="Recipients"
                :description="
                  'Comma separated. Blank: whoever gets the hourly AI summary. Now: ' +
                  (status.recipients.join(', ') || 'nobody')
                "
              >
                <b-input v-model="settings.recipients" />
              </b-form-group>
              <b-form-group
                label="Tell an outage after (minutes)"
                description="Shorter ones are never told. The time starts again only after 2 good minutes."
              >
                <b-input
                  v-model="settings.down_minutes"
                  type="number"
                  number
                  min="1"
                  max="1440"
                />
              </b-form-group>
              <b-form-group
                label="Kremlin camera without a new picture (minutes)"
                description="Since its last picture."
              >
                <b-input
                  v-model="settings.picture_minutes"
                  type="number"
                  number
                  min="1"
                  max="1440"
                />
              </b-form-group>
              <div v-if="settings_problem" class="text-danger mb-2">
                {{ settings_problem }}
              </div>
              <b-button
                type="submit"
                variant="primary"
                :disabled="!!settings_problem || saving"
                >Save</b-button
              >
            </b-form>
          </b-card>
        </b-col>

        <b-col lg="6">
          <b-card title="Setting up" class="help">
            <p><strong>A key for an OPNsense router</strong></p>
            <ol>
              <li>System → Access → Users, the + button.</li>
              <li>
                Username <code>labyrinth</code>; tick "Scrambled Password" (it
                never signs in by hand). Leave "Group membership" empty.
              </li>
              <li>
                Privileges: exactly "System: Gateways" and "System: Deny config
                write". Save.
              </li>
              <li>
                In the user's row, the ticket button ("Create and download API
                key for this user") → Yes. The downloaded file has the
                <code>key=</code> and the <code>secret=</code>.
              </li>
              <li>
                Enter both here (without <code>key=</code> and
                <code>secret=</code>), with the router's address, and press
                "Check now".
              </li>
            </ol>
            <p>
              The second privilege is what makes the key read-only: "System:
              Gateways" alone could also change lines. What is left is reading
              the lines' settings, and making the router apply its unchanged
              routes once more.
            </p>
            <p>
              <strong>"Can't tell"</strong> at a line means the router does not
              test it. System → Gateways → Configuration, edit the line, untick
              "Disable Gateway Monitoring", enter a "Monitor IP" that always
              answers (each line its own, such as 1.1.1.1 or 8.8.8.8), Save,
              Apply.
            </p>
            <p>
              <strong>A token for Kremlin</strong>: on Kremlin's page
              <code>/admin/</code>, make one for the client
              <code>labyrinth</code> with only the permission
              <code>read:kremlin</code>. Labyrinth reads from it when it ends
              and says so a week before.
            </p>
            <p class="mb-0">
              <strong>Not in use?</strong> Untick "Watch" for a line or camera.
              IPv6 lines are left out unless ticked.
            </p>
          </b-card>
        </b-col>
      </b-row>
    </template>
  </div>
</template>
<script>
import Helper from "@/helper";

const emptyForm = () => ({
  _id: "",
  saved_name: "",
  saved_url: "",
  type: "opnsense",
  name: "",
  location: "",
  controller: "",
  url: "",
  key: "",
  secret: "",
  token: "",
  verify_ssl: false,
});

const states = {
  up: { label: "Works", variant: "success" },
  slow: { label: "Works poorly", variant: "warning" },
  down: { label: "Down", variant: "danger" },
  untested: { label: "Can't tell", variant: "warning" },
  quiet: { label: "No new picture", variant: "secondary" },
  waiting: { label: "Waiting", variant: "secondary" },
};

// Sources of internet lines and cameras, what each of them sees right now, and
// who is told about outages (backend/outage_watch.py)
export default {
  name: "LinesCameras",
  data() {
    return {
      status: null,
      settings: {},
      locations: [],
      controllers: [],
      form: emptyForm(),
      checking: false,
      checked: false,
      saving: false,
      types: [
        { value: "opnsense", text: "OPNsense router (internet lines)" },
        { value: "unifi", text: "UniFi Protect (cameras)" },
        { value: "kremlin", text: "Kremlin (cameras)" },
      ],
    };
  },
  computed: {
    location_options() {
      return [{ value: "", text: "No location" }].concat(
        this.locations.map((x) => x.name)
      );
    },
    controller_options() {
      return this.controllers
        .filter((x) => x.protect)
        .map((x) => ({ value: x._id, text: x.name }));
    },
    keeps_secrets() {
      // Saved ones are only reused at the address they were entered for
      let url = this.form.url.trim().replace(/\/$/, "");
      return !!this.form._id && url == this.form.saved_url;
    },
    keep_hint() {
      return this.keeps_secrets ? "Leave blank to keep the saved one." : "";
    },
    form_problem() {
      let form = this.form;
      if (!form.name.trim()) {
        return "Give it a name.";
      }
      if (form.type == "unifi") {
        return form.controller ? "" : "Choose the UniFi controller.";
      }
      let path = form.type == "kremlin" ? "(/[^\\s?#]*)?" : "/?";
      if (
        !new RegExp("^https?://[^/\\s@?#]+" + path + "$").test(form.url.trim())
      ) {
        return form.type == "kremlin"
          ? "Enter the address of Kremlin's MCP server."
          : "The URL is just the address, like https://192.168.1.1";
      }
      let needed = form.type == "kremlin" ? ["token"] : ["key", "secret"];
      if (!this.keeps_secrets && needed.some((x) => !form[x].trim())) {
        return (
          (form.type == "kremlin"
            ? "Enter the token"
            : "Enter the API key and secret") +
          (form._id ? " again for the new URL." : ".")
        );
      }
      return "";
    },
    settings_problem() {
      let minutes = [this.settings.down_minutes, this.settings.picture_minutes];
      if (!minutes.every((x) => x >= 1 && x <= 1440)) {
        return "Both times must be 1 to 1440 minutes.";
      }
      let people = (this.settings.recipients || "")
        .split(",")
        .map((x) => x.trim())
        .filter((x) => x);
      if (!people.every((x) => /^[^\s@]+@[^\s@]+$/.test(x))) {
        return "Recipients must be email addresses, comma separated.";
      }
      return "";
    },
  },
  watch: {
    "form.type"(type) {
      // A router's certificate is mostly self-signed, Kremlin's a real one
      if (!this.form._id) {
        this.form.verify_ssl = type == "kremlin";
      }
    },
  },
  methods: {
    time(epoch) {
      return epoch
        ? new Date(epoch * 1000).toLocaleString([], {
            dateStyle: "medium",
            timeStyle: "short",
          })
        : "";
    },
    ending(source) {
      return source.expires * 1000 - Date.now() < 7 * 86400 * 1000;
    },
    itemsOf(source) {
      return this.status.items.filter((x) => x.source == source._id);
    },
    itemState(item) {
      let state = states[item.status];
      if (!item.watch) {
        return { label: "Not watched", variant: "light" };
      }
      if (item.blind) {
        return {
          label: "Can't see it (last: " + state.label.toLowerCase() + ")",
          variant: "secondary",
        };
      }
      return state;
    },
    sourceState(source) {
      if (source.status == "up") {
        return { label: "Answers", variant: "success" };
      }
      if (source.status == "waiting") {
        return states.waiting;
      }
      return { label: source.error, variant: "danger" };
    },
    show(status) {
      this.status = status;
      this.settings = { ...status.settings };
    },
    resetForm() {
      this.form = emptyForm();
    },
    edit(source) {
      this.form = {
        ...emptyForm(),
        ...source,
        saved_name: source.name,
        saved_url: source.url,
      };
    },
    // Only what the source's type has: a blank secret means "keep the saved one"
    payload() {
      let fields = {
        opnsense: ["url", "key", "secret", "verify_ssl"],
        kremlin: ["url", "token", "verify_ssl"],
        unifi: ["controller"],
      }[this.form.type].concat(["type", "name", "location"]);
      if (this.form._id) {
        fields.push("_id");
      }
      return Object.fromEntries(fields.map((x) => [x, this.form[x]]));
    },
    post: /* istanbul ignore next */ function (data) {
      let formData = new FormData();
      formData.append("data", JSON.stringify(data));
      return Helper.apiPost(
        "outage-watch/source",
        "",
        "",
        this.$auth,
        formData
      );
    },
    save: /* istanbul ignore next */ async function () {
      this.saving = true;
      try {
        await this.post(this.payload());
        this.resetForm();
        await this.load();
      } catch (e) {
        this.$store.commit("updateError", e);
      }
      this.saving = false;
    },
    saveItem: async function (item, change) {
      try {
        await this.post({
          _id: item.source,
          items: [{ id: item.id, ...change }],
        });
      } catch (e) {
        this.$store.commit("updateError", e);
        await this.load();
      }
    },
    saveSettings: async function () {
      this.saving = true;
      try {
        await Helper.apiPost(
          "outage-watch",
          "",
          "settings",
          this.$auth,
          JSON.stringify(this.settings)
        );
        await this.load();
      } catch (e) {
        this.$store.commit("updateError", e);
      }
      this.saving = false;
    },
    remove: /* istanbul ignore next */ async function (source) {
      let ok = await this.$bvModal.msgBoxConfirm(
        "Delete " + source.name + "? Nobody is told about its outages any more."
      );
      if (!ok) {
        return;
      }
      try {
        await Helper.apiDelete("outage-watch/source", source._id, this.$auth);
        await this.load();
      } catch (e) {
        this.$store.commit("updateError", e);
      }
    },
    check: async function () {
      this.checking = true;
      try {
        let res = await Helper.apiPost(
          "outage-watch/check",
          "",
          "",
          this.$auth,
          ""
        );
        this.show(JSON.parse(res));
        this.checked = true;
      } catch (e) {
        this.$store.commit("updateError", e);
      }
      this.checking = false;
    },
    load: async function () {
      try {
        this.show(await Helper.apiCall("outage-watch", "", this.$auth));
        this.checked = false;
        this.locations = await Helper.apiCall("locations", "", this.$auth);
        this.controllers = await Helper.apiCall(
          "unifi/controllers",
          "",
          this.$auth
        );
      } catch (e) {
        this.$store.commit("updateError", e);
      }
    },
  },
  mounted: function () {
    this.load();
  },
};
</script>
<style scoped>
.help {
  font-size: 0.85rem;
}
</style>
