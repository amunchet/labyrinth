# Changelog: Hammy: job 14 remote scan design

- Armada session: `Hammy: job 14 remote scan design`
- Branch: `armada/Hammy--job-14-remote-scan-design-53880d`
- Base branch: `master`
- Started: 2026-12-06 06:51 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-06 00:56 CST
Added `docs/remote-scan-design.md`, a design (no code) for a "remote scan" mode: a
slim scanner container at the South site runs the finder's own scan code against the
subnets assigned to it on the server and posts results to a new key-authenticated
`/api/remote_scan/` endpoint, which reconciles hosts and records `open_ports` exactly
as the finder does; the main finder skips subnets with `remote_scanner` set, and the
watcher alerts when a scanner stops reporting. Lists open questions for the owner.
