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

## 2026-12-06 01:12 CST
Revised the remote scan design with Hammy's answers. Added a "Prior art: lighthouse"
section: the 2022 headless-agent mode (`docker-compose-agent.yml`) wrote straight into
the main database and tagged metrics `agent_name`; this design is its modern version
and tags remote results with the scanner's name the same way (`bulk_insert` would keep
an existing `agent_name`). Section 6 is now a deployment plan for CT 106 at South,
on both South /24s at layer 2, ending with retiring the broken old lighthouse stack
once the scanner is verified. Open questions 1 and 2 are marked answered.
