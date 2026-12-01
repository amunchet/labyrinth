# Changelog: Scanner load on South tunnel

- Armada session: `Scanner load on South tunnel`
- Branch: `armada/Scanner-load-on-South-tunnel-f81d45`
- Base branch: `master`
- Started: 2026-12-01 05:43 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-30 23:54 CST
Per-subnet scan limits for subnets behind a slow link. The finder's port scan
(`nmap -sT -Pn -p- -T4`) has no fixed rate: it speeds up until probes drop, so
on the Tailscale tunnel to the South site it held the link at the point of loss
for 20 minutes per host. A subnet can now set `scan_max_rate` (adds
`--max-rate N`) and `scan_top_ports` (scans nmap's N most common ports instead
of all 65535), in the Subnet editor as "Scan Rate Limit" and "Ports to Scan".
Blank keeps today's behaviour, so nothing changes until a subnet is edited. The
scan log now shows the nmap arguments each subnet ran with.
