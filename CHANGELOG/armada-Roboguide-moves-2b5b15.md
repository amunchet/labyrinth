# Changelog: Roboguide moves

- Armada session: `Roboguide moves`
- Branch: `armada/Roboguide-moves-2b5b15`
- Base branch: `master`
- Started: 2026-12-01 05:47 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-30 23:58 CST
Started the roboguide moves on the north Proxmox cluster: roboguide-2 (VM 133) goes from pve3 to pve5, and windows-roboguide-template (VM 127) from pve5 to pve3, where it is cloned into a new VM with roboguide-2's settings. No code changes. Staged a read-only survey (`roboguide-moves-survey`, request 55fe3606) in Labyrinth conversation 4985065e. It reads both VMs' configs, Proxmox's migration prechecks, node CPU, RAM, storage and bridges, and roboguide-2's address on pve3's vmbr1. Noted that pve5's vmbr1 ("Roboguide Emu Network") is a different isolated bridge from pve3's vmbr1 ("Caddy Private Network"), so the move changes roboguide-2's network.
