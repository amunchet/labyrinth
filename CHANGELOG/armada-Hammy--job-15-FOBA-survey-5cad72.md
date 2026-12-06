# Changelog: Hammy: job 15 FOBA survey

- Armada session: `Hammy: job 15 FOBA survey`
- Branch: `armada/Hammy--job-15-FOBA-survey-5cad72`
- Base branch: `master`
- Started: 2026-12-06 06:51 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-06 01:03 CST
Read-only FOBA survey for Hammy's job 15; no code or infrastructure changes.
FOBA is not installed on VM 136 (roboguide-3), and VM 130 is stopped, so it
was not inspected. Dropbox holds the FobaEMC 1.35 SR03 and Fobagraf 4.40 SR01
installers and the licence notes, but no FOBA MCP. The `foba` MCP answers 502.
Report sent to the IT - Hammy session.

## 2026-12-06 01:52 CST
Read-only check of VM 130 for Hammy, after Hammy started it with the owner's
approval. The Foba MCP tray app is green, and the server listens on
0.0.0.0:8768 and answers /health on 192.168.9.73 from inside the VM. Windows
Firewall is off on the active Private profile, and an allow rule for 8768
exists anyway. No outside request reached the server, so the block is
upstream of the guest (likely the Proxmox VM firewall), or the probe came
before the server started at logon. The unplugged net1 still has a static
10.1.2.2/24, which would collide with VM 133. No changes made.
