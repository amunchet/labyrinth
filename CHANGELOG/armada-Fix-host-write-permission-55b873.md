# Changelog: Fix host write permission

- Armada session: `Fix host write permission`
- Branch: `armada/Fix-host-write-permission-55b873`
- Base branch: `master`
- Started: 2026-12-22 23:23 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-22 17:40 CST
Tightened permissions and input validation on host routes.
- Saving a host (`POST /host/`) now requires the `write` permission, like the
  other routes that change data.
- A subnet is validated when it is saved, with a subnet or with a host, and
  again before it is scanned. Every format that scans today still does.
- `/settings/restart/<n>` answers a refused token with 401 instead of 500.
- New tests run the real permission check on every route and pin which ones
  `read` and `write` admit.
