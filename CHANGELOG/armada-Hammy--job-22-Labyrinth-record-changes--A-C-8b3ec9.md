# Changelog: Hammy: job 22 Labyrinth record changes (A-C)

- Armada session: `Hammy: job 22 Labyrinth record changes (A-C)`
- Branch: `armada/Hammy--job-22-Labyrinth-record-changes--A-C-8b3ec9`
- Base branch: `master`
- Started: 2026-12-10 09:36 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-10 03:41 CST
Labyrinth data changes for Hammy's job 22 (A-C), approved by Chester on 10 Dec 2026 and made through the Labyrinth MCP. No code changed. The full original records are in the session report.
- A: Retired four host records that did not answer `mcp_check_device`: 2013_Sayre (192.168.11.97), 2024_Patrick (192.168.11.26), west-bay-north-end (192.168.0.13) and south-bay-west-wall (192.168.0.14). The same APs are kept at .30/.70. No uplinks or map placements pointed at them.
- A: Kept the AXIS M2035-LE record (B8:A4:4F:C5:7A:87). Its "UniFi Camera Offline" alert comes only from Protect's camera list, and the UniFi cron (`add_hosts`) would recreate the record within a minute. Deleting it would change nothing; the camera has to be removed in Protect on the South NVR. The host at 192.168.0.44 is the USW Pro 24 PoE switch, not the camera.
- B: Changed the `apt` service (nagios_state_apt) from `service_output < "1"`, a text comparison, to `state < 1`, the same shape as `nagios-apt`. `create_edit_service` replaces a service record on every save, so its `_id` changed from 634d91062ad13ce44680dbc6 to 6b1a735f8878902d6812f919. Hosts refer to services by display name, so nothing that uses it is affected.
- C: Made no change for venus. Its Telegraf Docker metrics, about 22 hours of them, show only the mars-* containers and no Dropbox or backup container, so the `venus-dropbox-backup` service was not created.

## 2026-12-10 03:54 CST
Alertmanager after the 03:50 CST watcher run: 63 active alerts before, 50 after.
- 15 resolved by this job: the 12 ping, open_ports and closed_ports alerts of the four retired hosts, plus the `apt` failures on judi, data.south and venus.
- 1 new alert from the `apt` change: Engraving Mailserver Larger (10.8.0.75) has a nagios_state_apt metric with no `state` field, only an empty `service_output`. It passed before only because `"" < "1"` is true as text. Its check_apt plugin is not reporting, so this alert is a real problem that was hidden before.
- Unrelated changes in the same window: internal-backup started answering ping again; membrane cpu-2 and caddy.north cpu-4 began failing on load. A one-minute burst of South ping failures at 03:50 CST cleared on its own.
