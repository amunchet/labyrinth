<template>
  <ProxmoxGuestCheck
    ref="check"
    title="Graylog Check"
    route="graylog-check"
    :statuses="statuses"
    :issue-statuses="issueStatuses"
    :fields="fields"
    @loaded="onLoaded"
  >
    <template #description>
      Every Proxmox VM and LXC should report a passing
      <code>{{ settings.metric_name }}</code> Telegraf check (rsyslog installed,
      running, and forwarding to Graylog) within the last
      {{ settings.stale_hours }} hours. Guests can be deferred.
    </template>

    <template #actions>
      <b-button
        variant="outline-secondary"
        class="mr-2"
        v-b-toggle.graylog-settings
      >
        Settings
      </b-button>
    </template>

    <b-collapse id="graylog-settings" class="mb-3">
      <b-card class="text-left">
        <b-form @submit.prevent="saveSettings">
          <b-form-row>
            <b-col md="4">
              <b-form-group
                label="Check metric name"
                label-for="graylog-metric-name"
                description="Telegraf measurement that carries the result (ok=1 passes)."
              >
                <b-form-input
                  id="graylog-metric-name"
                  v-model="settingsForm.metric_name"
                  placeholder="check_graylog"
                />
              </b-form-group>
            </b-col>
            <b-col md="4">
              <b-form-group
                label="Stale after (hours)"
                label-for="graylog-stale-hours"
              >
                <b-form-input
                  id="graylog-stale-hours"
                  v-model.number="settingsForm.stale_hours"
                  type="number"
                  min="1"
                />
              </b-form-group>
            </b-col>
          </b-form-row>
          <b-button type="submit" variant="primary" size="sm">
            Save settings
          </b-button>
        </b-form>
        <hr />
        <div class="small">
          <strong>Setup:</strong> copy
          <code>backend/samples/telegraf/check_graylog.sh</code> to each guest
          as <code>/usr/local/bin/check_graylog.sh</code> (the
          <code>install_check_graylog.yml</code> sample playbook does this),
          then add to the host's Telegraf config:
          <pre class="mt-2 mb-0">
[[inputs.exec]]
  commands = ["/usr/local/bin/check_graylog.sh"]
  timeout = "15s"
  data_format = "influx"</pre
          >
          Append <code>graylog.lan:1514</code> to the command to require a
          specific target; otherwise any rsyslog forwarding target counts.
        </div>
      </b-card>
    </b-collapse>

    <template #cell(result)="row">
      <div class="text-left small">
        <div v-if="row.item.graylog_last_seen">
          {{ row.item.graylog_fields.status || "—" }}
          <span v-if="row.item.graylog_target" class="text-muted">
            → {{ row.item.graylog_target }}
          </span>
        </div>
        <div class="text-muted">
          {{ row.item.graylog_last_seen || "No check reported" }}
        </div>
      </div>
    </template>
  </ProxmoxGuestCheck>
</template>

<script>
import ProxmoxGuestCheck from "@/components/DiskSpace/ProxmoxGuestCheck";

export default {
  name: "GraylogCheckView",
  components: { ProxmoxGuestCheck },
  data() {
    return {
      statuses: {
        ok: { label: "OK", variant: "success" },
        failing: { label: "Failing", variant: "danger" },
        stale: { label: "Stale", variant: "warning" },
        not_deployed: { label: "Check not deployed", variant: "warning" },
        unmatched: { label: "No Labyrinth host", variant: "warning" },
        deferred: { label: "Deferred", variant: "info" },
        stopped: { label: "Stopped", variant: "secondary" },
      },
      issueStatuses: ["failing", "stale", "not_deployed", "unmatched"],
      fields: [
        { key: "name", label: "Guest", sortable: true },
        { key: "node", label: "Node", sortable: true },
        { key: "result", label: "Graylog Check Result" },
        { key: "check_status", label: "Status", sortable: true },
      ],
      settings: { metric_name: "check_graylog", stale_hours: 24 },
      settingsForm: { metric_name: "check_graylog", stale_hours: 24 },
    };
  },
  methods: {
    onLoaded(payload) {
      this.settings = payload.settings || this.settings;
      this.settingsForm = { ...this.settings };
    },
    saveSettings() {
      return this.$refs.check.saveSetting("proxmox_graylog_check", {
        metric_name: this.settingsForm.metric_name.trim() || "check_graylog",
        stale_hours: Number(this.settingsForm.stale_hours) || 24,
      });
    },
  },
};
</script>
