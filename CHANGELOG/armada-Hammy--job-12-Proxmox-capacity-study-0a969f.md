# Changelog: Hammy: job 12 Proxmox capacity study

- Armada session: `Hammy: job 12 Proxmox capacity study`
- Branch: `armada/Hammy--job-12-Proxmox-capacity-study-0a969f`
- Base branch: `master`
- Started: 2026-12-05 20:26 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-05 15:00 CST
Job 12 (read-only Proxmox capacity study for North and South). No code or infrastructure changed: data came from
one read-only playbook per site plus Labyrinth and Graylog queries. The report and raw numbers were delivered as
session assets (`job12-proxmox-capacity.html`, `job12-proxmox-capacity.csv`), which stay out of git. Findings: North
can carry any single node's guests (except kremlin-2's 10 TB disk); South cannot survive losing pve2 without
about 32 GB more RAM on pve and pve3; most guests have no copy off their own node; the 11 Linux dev VMs on North
pve3 would free 10-40 GB of RAM as containers.
