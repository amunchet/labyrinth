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

## 2026-12-06 02:25 CST
Hammy asked for a change, and the owner confirmed it in this session. On VM 130
I moved the unplugged "MCP Private" adapter (BC:24:11:3C:E6:2A) from static
10.1.2.2/24 to 10.1.2.4/24, so it no longer collides with the Corel PC (VM 133)
when it is plugged back in. UAC asked for consent only. The persistent store
now holds 10.1.2.4/24 alone, still with no gateway or DNS. The adapter stays
disconnected, and the LAN adapter (192.168.9.73) is unchanged.

## 2026-12-06 02:27 CST
Read-only check of the `foba` MCP after Hammy pointed the foba-mcp route at
VM 130 (10.1.2.4:8768). It connects and offers 67 tools. get_version reports
foba-mcp 0.1.0, commit 8dee836, built 2026-11-18, and kb_list returns 6
knowledge documents. Nothing was launched or changed.
