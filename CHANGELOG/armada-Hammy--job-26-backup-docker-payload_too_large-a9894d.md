# Changelog: Hammy: job 26 backup-docker payload_too_large

- Armada session: `Hammy: job 26 backup-docker payload_too_large`
- Branch: `armada/Hammy--job-26-backup-docker-payload_too_large-a9894d`
- Base branch: `master`
- Started: 2026-12-08 22:01 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-08 16:13 CST
Fixed the Dropbox backup's `payload_too_large` failures in amunchet/backup-docker, PR #7 (https://github.com/amunchet/backup-docker/pull/7). No code in this repo changed, and nothing was deployed or restarted.
- **Cause:** `upload()` measured the file's size once and sent everything left in its final request. A dump still being written (medusa's `chetenri_ipn_backup.sql`, jupiter's `blsdata.sql`) had grown past Dropbox's 150 MiB per-request limit by then.
- **Fix:** every request carries at most 4 MiB, read to the end of the file. Files changed in the last `SETTLE_TIME` seconds (default 60), or while being hashed, wait for a later pass, logged at INFO. The checksum saved is of exactly what was uploaded.
- **Tests:** 40 setup, 57 backup-docker (97.5% coverage) and 78 dropbox-mcp tests pass, and each new test fails on the old code.
- **jupiter logging:** both copies log only errors. Setting `DEBUG_LEVEL=INFO` in each `.env` and running `docker compose up -d` turns pass logging on.
