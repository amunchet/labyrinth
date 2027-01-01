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

## 2026-12-22 23:35 CST
Follow-up to the review of this pull request.
- The Telegraf comment reader returns only the master config's comments, which
  now have their own Redis hash. The first visit to the Services page after an
  upgrade rebuilds the cached structure, so that load is slower once.
- An address is checked before it is pinged. A host whose address is unusable is
  logged and shown as down with the reason, and the other hosts are still checked.
- The development server runs without debug mode and still reloads on a change.
- Static analysis findings: explicit methods on the restart route, a simpler
  host save, and one assertion per check in the permission test.
