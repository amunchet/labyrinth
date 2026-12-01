# Changelog: Metric history timeout (PR #94)

- Armada session: `Metric history timeout (PR #94)`
- Branch: `armada/metric-history-timeout`
- Base branch: `master`
- Started: 2026-12-01 16:40 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-01 11:13 CST
Took over PR #94 and checked it against a 3.5M-row TimescaleDB 2.17.2 / PG16
copy shaped like production (medusa: 120 Telegraf series plus the finder's
open_ports rows with an empty mac). The new `metrics_tag_*_service_idx` is
used on every branch and chunk: medusa's open_ports history fell from 80 s to
0.13 s, and from 54 s to 1 ms for 5 rows.

That check found one more timeout: a service with `tag_name`/`tag_value` (212
of the 251 production services, mostly one docker container) still walked
every row of the host's service when the tag value was rare or gone. A removed
container hit the 110 s statement timeout. The merged read now adds the
service's own tag to each branch as a `tags @>` containment with the identity
and service, and leaves bitmap scans on for that statement so the GIN index can
answer it. A missing container now takes 6 ms, and a present one 0.5-2.5 s
(about the same as before). New black-box test on both backends.

MONGO_MIGRATION.md's index runbook now covers the service indexes and the
measured build cost: 22-30 s per index locally, about 1.25x the disk of the
existing `metrics_tag_*_idx`, and inserts into the newest chunk wait while it
is indexed.
