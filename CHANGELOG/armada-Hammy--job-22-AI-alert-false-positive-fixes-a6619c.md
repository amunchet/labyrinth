# Changelog: Hammy: job 22 AI alert false-positive fixes

- Armada session: `Hammy: job 22 AI alert false-positive fixes`
- Branch: `armada/Hammy--job-22-AI-alert-false-positive-fixes-a6619c`
- Base branch: `master`
- Started: 2026-12-08 08:10 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-08 02:29 CST
Cut false positives in the hourly AI alert email (job 22):
- `ai_pipeline.process_dashboard()` now keeps measured metric fields (`load5`, `used_percent`, `available_percent`, `modification_time`, `packets_received`, `size_bytes`, `exists`) so the model judges values, not just threshold names.
- It skips hosts the watcher skips: `monitor` must read as `"true"`, so a string `"false"` no longer counts as monitored.
- The dashboard cache is written together with `dashboard_time` (one `MSET`); the AI pipeline logs and tells the model when the dashboard is over 30 minutes old instead of judging stale data as current.
- A host service name with no service definition is now `-1` with `reason: "undefined service"` (shown as unknown in the UI, `undefined service` in the MCP dashboard) instead of a permanent failure sent to the AI. Its stray `latest_metric` from the previous loop iteration is cleared too.
- `/inventory/` Proxmox matching: hosts with an explicit `proxmox_node`/`proxmox_vmid` are no longer matched (or overwritten) by short hostname, and a host with no `proxmox_cluster` claims a node/vmid only in the one cluster that has it, not in every cluster.
