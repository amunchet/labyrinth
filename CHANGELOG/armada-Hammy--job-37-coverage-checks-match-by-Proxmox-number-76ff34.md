# Changelog: Hammy: job 37 coverage checks match by Proxmox number

- Armada session: `Hammy: job 37 coverage checks match by Proxmox number`
- Branch: `armada/Hammy--job-37-coverage-checks-match-by-Proxmox-number-76ff34`
- Base branch: `master`
- Started: 2026-12-23 06:17 UTC

Entries are appended newest last, each stamped with the Central Time (US/Chicago) date and time.

## 2026-12-23 00:32 CST
The Proxmox Telegraf and Graylog checks tie each VM/LXC to the right host.
- One helper, `proxmox_helper.link_guests`, now decides which host a Proxmox node or guest is, for both checks, guest deployments and `/inventory/`. A host with the guest's `proxmox_vmid` and `proxmox_cluster` is its only match. A blank cluster counts only when no other cluster has that number.
- The name is the fallback, and never reaches a record that is another guest, a node, or at the other site. A cluster's site is the location of the same name, else where most hosts tied to it are.
- `/inventory/` took a guest record with a `proxmox_node` for the node itself (tailscale-south was shown as South's pve2). A record with a `proxmox_vmid` is now always a guest.
- A metric counts for the host its `mac` tag names; its `ip` and `host` tags are used only when no host has that key. The finder's port scans no longer count as Telegraf in the check.
- Guests can be deferred in the Telegraf check too, on the list the Graylog check already had (`proxmox_graylog_deferrals`, format unchanged). The Defer button and dialog moved into the shared `ProxmoxGuestCheck.vue`.
- `proxmox_cluster` is an inventory field, so `POST /host/<key>/inventory` and `mcp_set_device_inventory` can link a guest without replacing the record. An unknown cluster is refused.

## 2026-12-23 00:47 CST
The port scan metric's name is one constant, `serve.SCAN_METRIC`. The finder writes with it and the Telegraf check skips it, so the two can't drift apart. A test feeds the finder's own output into the check.
