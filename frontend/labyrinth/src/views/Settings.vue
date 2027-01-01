<template>
  <b-container class="mt-4">
    <b-card no-body>
      <b-tabs card pills>
        <b-tab title="Visuals" lazy>
          <div class="main">
            <Icons :time="set_time" @reload="() => (set_time = Date.now())" />
          </div>
        </b-tab>
        <b-tab title="Telegraf" lazy>
          <div class="main">
            <Telegraf />
          </div>
        </b-tab>
        <b-tab title="Monitoring" lazy>
          <div class="main">
            <Monitoring />
          </div>
        </b-tab>
        <b-tab title="Notifications" lazy>
          <div class="main">
            <Notifications />
          </div>
        </b-tab>
        <b-tab title="Lines &amp; cameras" lazy>
          <div class="main">
            <LinesCameras />
          </div>
        </b-tab>
        <b-tab title="AI Alerts" lazy>
          <div class="main">
            <AiAlerts />
          </div>
        </b-tab>
        <b-tab title="Maintenance" lazy>
          <div class="main">
            <Maintenance />
          </div>
        </b-tab>
      </b-tabs>
    </b-card>
  </b-container>
</template>
<script>
import Icons from "@/views/Settings/Icons";
import Telegraf from "@/views/Settings/Telegraf";
import Monitoring from "@/views/Settings/Monitoring";
import Maintenance from "@/views/Settings/Maintenance";
import Notifications from "@/views/Settings/Notifications";
import LinesCameras from "@/views/Settings/LinesCameras";
import AiAlerts from "@/views/Settings/AiAlerts";
export default {
  name: "Settings",
  data() {
    return {
      set_time: Date.now(),
    };
  },
  components: {
    Icons,
    Telegraf,
    Monitoring,
    Maintenance,
    Notifications,
    LinesCameras,
    AiAlerts,
  },
};
</script>
<style lang="scss" scoped>
.main {
  min-height: 400px;
  text-align: center;
}
</style>
