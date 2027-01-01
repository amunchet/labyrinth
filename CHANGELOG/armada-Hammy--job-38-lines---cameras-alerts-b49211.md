# Changelog: Hammy: job 38 lines + cameras alerts

- Armada session: `Hammy: job 38 lines + cameras alerts`
- Branch: `armada/Hammy--job-38-lines---cameras-alerts-b49211`
- Base branch: `master`
- Started: 2026-12-22 22:51 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-22 17:30 CST
Added **Settings -> Lines & cameras**: one message when an internet line or a camera is down for 5 minutes, one when it is back, no reminders, as a short email of its own and through Alertmanager (Slack). `backend/outage_watch.py` (cron, every minute) reads the OPNsense routers' own line test, the UniFi recorder's existing snapshot and Kremlin's newest pictures from a new `outage_sources` collection/table. A source that does not answer, and a line the router does not test, are told as "can't see" / "can't tell" instead of passing for fine. Mail that fails is retried until it gets out. New `/outage-watch/` routes and four MCP tools; `watcher.report_problems(cfg=None)` is the never-remind mode it uses. Cameras of a UniFi controller that such a source covers are no longer alerted by the UniFi cron as well; the UniFi page still shows them.

## 2027-01-01 17:23 CST
Merged master and added `outage_status` (read) and `check_outages` (write) to the list of routes and their permissions. A router or Kremlin URL with an unclosed bracket, a port that is no number or a space in its address is refused with the usual message when it is saved; the first of these used to answer with an error 500.
