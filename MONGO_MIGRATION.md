# Migrating off MongoDB - PostgreSQL/TimescaleDB Adapter

## Overview

Labyrinth's database layer is now a pluggable adapter ecosystem
(`backend/db/`) instead of hardcoded `pymongo` calls. **PostgreSQL 16 with
the TimescaleDB extension is the new default backend** (`DB_BACKEND=postgres`).
MongoDB remains fully supported as an explicit fallback (`DB_BACKEND=mongo`)
- nothing was ripped out, and existing Mongo deployments keep working
unchanged until you choose to cut over.

**Why Postgres + TimescaleDB:** the app is a hybrid workload - nine
low-volume, flexible-schema config collections (hosts, subnets, services,
settings, proxmox_clusters, aws_accounts, themes, dashboards, locations) plus one
high-frequency time-series stream (metrics). Postgres covers both in a
single engine (JSONB tables for the former, a TimescaleDB hypertable for
the latter), which matters for "docker friendly": one container, one
connection pool, one `pg_dump` backup story, instead of running two
different databases side by side. Pure time-series stores (InfluxDB,
VictoriaMetrics) were considered and rejected for exactly that reason - they
have no sensible way to hold the config collections. SQLite was rejected as
unsafe under `gunicorn --workers 8` plus several concurrent cron writers.
MySQL was rejected in favor of Postgres's stronger JSONB/GIN indexing story.

## Configuration

New env vars (see `backend/.env.sample` for the full annotated list):

| Var | Default | Notes |
|---|---|---|
| `DB_BACKEND` | `postgres` | `postgres` or `mongo` |
| `POSTGRES_HOST` | `postgres` | |
| `POSTGRES_PORT` | `5432` | |
| `POSTGRES_USER` | `labyrinth` | |
| `POSTGRES_PASSWORD` | *(required)* | |
| `POSTGRES_DB` | `labyrinth` | |
| `METRICS_RAW_RETENTION_DAYS` | `30` | Postgres only - see Compaction below |
| `METRICS_DAILY_RETENTION_DAYS` | unset (unlimited) | Postgres only |
| `BACKUP_RETENTION_DAYS` | `14` | local `/backups` retention, separate from whatever your offsite system does |
| `POSTGRES_POOL_MIN` | `1` | Postgres only - per-process pool floor |
| `POSTGRES_POOL_MAX` | `2` | Postgres only - per-process pool ceiling; see Connection budget below |
| `POSTGRES_STATEMENT_TIMEOUT_MS` | unset (no limit) | Postgres only - per-statement limit; production sets 110000 on `backend`/`mcp` (under gunicorn's 120s timeout) and leaves cron unlimited |
| `POSTGRES_MAX_CONNECTIONS` | `100` | compose-level; the server's `max_connections` |
| `BULK_INSERT_LOCK_WAIT_SECONDS` | `240` | how long a queued metrics transfer waits for the running one |
| `BULK_INSERT_LOCK_TTL_SECONDS` | `120` | how long after a crash the transfer lock frees itself |

`MONGO_USERNAME`/`MONGO_PASSWORD`/`MONGO_HOST` are unchanged and still used
when `DB_BACKEND=mongo`.

In **dev** (`docker-compose-development.yml`), both `postgres` and `mongo`
services run side by side so either backend is testable at any time.
In **production** (`docker-compose-production.yml`), this is genuinely new
infrastructure - prod never ran a self-hosted Mongo (its `mongo:` block was
always commented out, pointing at an external `mongodb+srv://` cluster via
`backend/.env` instead). The `postgres` service is real and uncommented
there; `POSTGRES_PASSWORD` etc. come from a root-level `.env` file (see
`.env.sample`) via docker-compose variable substitution, the same pattern
already used for `TZ`.

## Architecture

See `backend/db/README.md` for the adapter contract (what's supported, what
isn't) and `CLAUDE.md`'s "Database adapter ecosystem" section for a quick
orientation. In short: `db.get_db()` returns a `Client` implementing
`backend/db/base.py`'s interface; every route/module goes through it
(`serve.py`'s `db = get_db()`, `proxmox_disk_check.py`, `proxmox_refresh.py`,
`ec2_unmatched_check.py`, `utils.py`, `backend/ai/ai_settings.py`,
`backend/ai/mcp/server.py`). The Postgres adapter translates a
deliberately narrow set of pymongo operators - exactly what this codebase
was found to actually use after an exhaustive audit, not a general Mongo
query language emulator.

### Schema

Eight collections become `(id TEXT PRIMARY KEY, seq BIGSERIAL, data JSONB)`
tables with expression indexes matching the fields Mongo had indexed
(`ip`/`mac`/`subnet` on hosts, `name`/`display_name` on services, etc.).
`metrics` is a TimescaleDB hypertable with typed columns
(`ts, name, tags, fields`) - note its primary key is `(id, ts)`, not `id`
alone, because TimescaleDB requires any unique constraint on a hypertable to
include the partitioning column. `metrics-latest` uses the same typed shape
but stays a plain table (small, constantly-upserted, doesn't benefit from
hypertable partitioning) with a unique index on `(name, tags)` and a
`metrics_daily` table for compacted aggregates (see below). Full DDL lives
in `backend/db/postgres_adapter.py`'s `_bootstrap_schema()`, which runs
eagerly at client construction - **not** lazily like Mongo's
`index_helper()`, which only ever ran from the cron container (never from
gunicorn workers) and would leave a fresh Postgres install 500ing on the
first request if schema setup were similarly lazy.

Once every table and index it creates already exists - checked with lock-free
`to_regclass()` catalog lookups - client construction skips the DDL entirely.
Running it on every process start (each per-minute cron job) took SHARE locks
via `CREATE INDEX IF NOT EXISTS`, queueing metric writes behind them and making
autovacuum log `skipping analyze ... lock not available`. A table or index
added to the bootstrap later is missing on existing installs, so the full DDL
runs again there.

### IDs

Every id is a string shaped like a Mongo `ObjectId` hex
(`str(bson.ObjectId())`), generated without an actual Mongo connection -
`bson` is kept purely as an ID scheme. `_validate_object_id()` in `serve.py`
and the frontend's `_id` handling (always treated as an opaque string
token) work unchanged on both backends.

## Migrating an existing deployment

`backend/migrate_to_postgres.py` is a one-time, idempotent, operator-run
script - it is never invoked automatically by the app or by cron.

```bash
# from inside the backend container/venv, with both MONGO_* and POSTGRES_*
# env vars set (it needs to reach both databases regardless of DB_BACKEND):

python3 migrate_to_postgres.py --dry-run       # counts only, writes nothing
python3 migrate_to_postgres.py                 # copies everything, then verifies counts
python3 migrate_to_postgres.py --verify-only   # re-check counts without copying
```

It copies all ten collections (small ones first, `metrics`/`metrics-latest`
batched last), preserving original Mongo `_id`s as the new string ids, and
is safe to re-run (upsert-by-id) if a prior run was interrupted or you want
to pick up new documents written since. A real run ends by printing a
count-comparison table and exits non-zero if source/destination counts
don't match.

**Cutover steps for an existing deployment:**
1. Run the migration script against your live Mongo (as above).
2. Confirm the verification table matches.
3. Set `DB_BACKEND=postgres` in `backend/.env` and restart the backend/cron/mcp services.
4. If your MongoDB is Atlas and has the scheduled Trigger described below, disable it.
5. Once you're confident, `DB_BACKEND=mongo` remains available as an instant rollback - no data migration needed to go back, since Mongo itself hasn't been touched.

The script does **not** touch any MongoDB Atlas Trigger - see the
decommissioning note below.

## Backups

`cron/backup_db.sh` (daily, `cron/cron.d/crontab`) runs
`backend/backup_db.py`, which shells out to `pg_dump --format=custom` and
writes timestamped files to `/backups` (bind-mounted in both compose
files). An external system - out of scope here, already exists per the
original ask - is expected to pick files up from `/backups` for offsite
storage; this repo only keeps `BACKUP_RETENTION_DAYS` of local history so
the directory itself doesn't grow unboundedly. The script verifies the dump
is non-empty and passes a `pg_restore --list` sanity check before declaring
success, and prints an unambiguous `BACKUP OK: ...` / `BACKUP FAILED: ...`
final line so failures are greppable. No-ops cleanly under `DB_BACKEND=mongo`.

To restore: `pg_restore --clean --if-exists -d <database> <dumpfile>`.

## Metrics retention and compaction

Raw `metrics` rows keep full per-sample fidelity for
`METRICS_RAW_RETENTION_DAYS` (default 30). Once a row crosses that age,
`cron/compact_metrics.sh` (daily, before the backup job) rolls it into
`metrics_daily` - one row per `(day, name, tags)` storing `min`/`max`/`avg`/
`count` for each **numeric** field found under `fields` - and deletes the
compacted raw row. Non-numeric fields are intentionally dropped at
compaction time (that's what "summarize" means here, not a bug). Compacted
daily aggregates are kept indefinitely by default
(`METRICS_DAILY_RETENTION_DAYS` unset); set it if you also want to cap
those.

This is a genuinely new capability - Mongo never had retention for the raw
`metrics` collection (its indexes were commented out in code; unbounded
growth was the actual shipped behavior). The default (30 days raw, then
compacted) was a deliberate choice: existing behavior is preserved by
default in the sense that nothing is silently deleted - old data is
compacted, not discarded. If you want the pre-migration "keep everything at
full fidelity forever" behavior, set `METRICS_RAW_RETENTION_DAYS` to a very
large number.

This is Postgres/TimescaleDB-only tooling - there's no Mongo-mode
equivalent, and `compact_metrics.sh` no-ops cleanly under `DB_BACKEND=mongo`.
Blending `metrics` and `metrics_daily` into the dashboard/graphing UI for
queries spanning older data is **not** implemented - this migration ships
the storage/compaction mechanism only; no existing route currently queries
metrics far enough back for this to matter, and wiring it into the frontend
would be a separate feature.

## Per-host metric reads (identity-tag indexes)

`read_metrics` (host pages, every service history graph, `mcp_read_metrics`)
asks for a host's newest N metrics: `$or` over `tags.host`/`tags.ip`/`tags.mac`,
optionally a service tag, sorted by `_id`, limited. No single index serves an
`$or` in id order, so the planner walked the whole id index, checking every row
- past the statement timeout for a host with no metrics.

- `ensure_metric_tag_indexes()` (`backend/db/postgres_adapter.py`) builds a
  btree on `((tags->>'host'|'ip'|'mac'), id)`, and for one service's history
  `metrics_tag_<key>_service_idx` on `((tags->>key), (tags->>'labyrinth_name'), id)`.
- With a limit, the adapter runs each `$or` branch as its own ordered index scan
  that stops at the limit, and merges them with `UNION`. `UNION` rather than
  `UNION ALL` because `ip` and `mac` often hold the same value. For those
  statements only, it turns off bitmap and parallel scans: the planner misjudges
  the service filter and picks plans that read and sort every row of the host.
- The service filter goes on each branch in the service index's text form, so a
  service the host rarely or never logs under one identity tag is a seek. Before
  that, a Telegraf host's port check history walked every row of the host on the
  `mac` branch, because the finder's `open_ports` rows carry an empty `mac`.
- A service's own tag (`tag_name`/`tag_value`: one docker container, one file)
  is in no btree. It goes on each branch as one `tags @>` containment with the
  identity and service, and bitmap scans stay on for that statement, because
  the GIN index is read only through a bitmap. A container the host no longer
  runs is then a GIN lookup that finds nothing, where the walk read every row of
  the service. The cost: a tag that matches many of the host's series reads all
  of them (10 series, 144k rows: ~10 s locally) instead of stopping at the limit.
  The production tags select one series per host.
- Measured on 3.5M local rows (one host with 1.7M): a 1000-row history 0.1-0.2 s
  for untagged services and 0.5-2.5 s for tagged ones, a missing service or tag
  1-10 ms. Before: 80 s for the port check, a timeout for a removed container.

**The indexes are not built at startup.** On a populated table each one takes
many minutes, and `_bootstrap_schema` holds an advisory lock that every starting
process waits on. The nightly `compact_metrics.py` builds them, one chunk per
transaction so writes are only held up for the chunk being indexed. It also
rebuilds any index an interrupted build left invalid.

Locally (4 cores, 128MB `maintenance_work_mem`, 1.9GB of rows) each index
took 22-30 s, and inserts into the newest chunk waited 7 s of that while it
was indexed. Reads never wait. Size per row: `metrics_tag_<key>_idx` 50-59 B,
`metrics_tag_<key>_service_idx` 64-75 B (about 1.25x), so the three service
indexes need about 1.25x the disk the three `metrics_tag_<key>_idx` use now
(`SELECT hypertable_index_size('metrics_tag_ip_idx')`). Check free space first.

Until they exist, the per-branch reads have no btree to walk and are as slow as
before. **Build them right after deploying**, without waiting for the 02:00 run.
Compaction is safe to re-run, so the same script does it:

```bash
docker compose -f docker-compose-production.yml exec -d samplecron bash -c \
  '/cron/compact_metrics.sh > /var/log/compact_metrics_manual 2>&1'
# progress: "Building metrics_tag_<key>[_service]_idx..." lines in that log, or
docker compose -f docker-compose-production.yml exec samplecron \
  tail -f /var/log/compact_metrics_manual
```

## Connection budget

Postgres refuses new sessions with `FATAL: sorry, too many clients already`
once `max_connections` is reached, and the ceiling is lower than it looks:
the `timescale/timescaledb` image runs `timescaledb-tune` on first start,
which sets **`max_connections = 50`** rather than Postgres' usual 100. Both
compose files now pin it explicitly (`POSTGRES_MAX_CONNECTIONS`, default
100) so the limit is a decision in the compose file instead of a side
effect of the image and the host's RAM.

Demand is `POSTGRES_POOL_MAX` per *process*, not per container:

| Source | Processes |
|---|---|
| `backend` | 8 gunicorn workers |
| `mcp` | 1 (production sets `POSTGRES_POOL_MAX: 4` - tools run on threads, one per connection) |
| `cron` | up to ~5 overlapping on the same minute (finder, bulk_write, proxmox_refresh x2, unifi_refresh - which keeps its pool while it polls the UniFi controllers); the finder is resident, and briefly two of them while one recycles (see `FINDER_MAX_RUNTIME_SECONDS`) |

At the previous hardcoded pool max of 5 that is `13 x 5 = 65` against an
effective ~47 (50 minus `superuser_reserved_connections`) - i.e. the stack
could exhaust the server with no leak involved at all. The default is now
`POSTGRES_POOL_MAX=2` (`14 x 2 = 28` with the UniFi refresh), which leaves
real headroom. Sync gunicorn workers serve one request at a time and need
exactly one connection; the headroom above 1 covers any background threads.

If you raise `--workers`, raise `POSTGRES_MAX_CONNECTIONS` to match, or
lower `POSTGRES_POOL_MAX`.

### Things that used to leak connections

Fixed, but worth knowing when reading this code or adding to it:

- **A client per call.** `get_db()` builds a *new* `Client`, and on Postgres
  a new pool. Helpers like `ai_settings.get_db_client()` called it on every
  invocation, so each AI-alert/disk/EC2 test-email click from the UI added
  another never-closed pool to a long-lived gunicorn worker. Application
  code now goes through `get_shared_client()` / `shared_db()`; see
  `backend/db/README.md`.
- **A client per import.** `serve.py`'s module-level client was eager, so
  every cron entrypoint that imports `serve` for a helper function
  (`finder.py`, `alive.py`, `serve.py updater`) opened a pool and ran the
  bootstrap DDL's advisory-lock transaction just to import - several times a
  minute, including on ticks that exit immediately on a contended lock. It
  is now a lazy proxy.
- **A stranded connection per dead socket.** `_PoolCursor.__enter__` set
  `autocommit` *before* the try/finally that returns the connection. On a
  dead pooled connection - which is every pooled connection after Postgres
  restarts, gets OOM-killed, or fails over - that raises `InterfaceError`
  and the pool slot was lost for good. `POSTGRES_POOL_MAX` of those and the
  process could never reach Postgres again without a restart. Setup failures
  now discard the connection with `putconn(close=True)`.

To see current usage:

```sql
SELECT count(*), state FROM pg_stat_activity
WHERE datname = 'labyrinth' GROUP BY state;
```

## Redis -> Postgres metrics transfer

Metrics land in Redis first (`METRIC-<json>` keys, 120s TTL, overwritten in
place by repeat samples) and are moved to Postgres for permanent retention
by `cron/bulk_write.sh` -> `serve.py updater` -> `bulk_insert()`, once a
minute.

Only one transfer runs at a time. A run that spills past the minute mark
makes the next tick **wait** for it rather than run concurrently over the
same Redis keys, via the Redis lock in `backend/common/single_run.py`:

- `SET NX PX` with a per-run fencing token, so a run that overruns its TTL
  can never delete the next run's lock on the way out.
- A heartbeat thread extends the TTL while the holder is alive, so a genuinely
  long transfer keeps its lock instead of losing it mid-run.
- The TTL still bounds a hard crash: a holder that is SIGKILLed frees the
  lock within `BULK_INSERT_LOCK_TTL_SECONDS` (120s) instead of wedging the
  transfer forever.
- Waiting is capped at `BULK_INSERT_LOCK_WAIT_SECONDS` (240s). Giving up is
  not data loss - the metrics are still in Redis and the next tick retries -
  and the cap is what stops a permanently stuck holder from accumulating an
  unbounded pile of blocked cron processes.

This replaced `pid.PidFile`, which was wrong on both counts: it is
per-container (two cron containers would each run their own "single"
transfer against the same Redis and double-write), and it *aborts* on
contention rather than waiting, dropping that window's transfer.

A waiting process holds no Postgres connections - `serve.db` is lazy and
`index_helper()` runs inside the lock - so queued ticks are cheap.

## Known behavior notes carried forward unchanged

- **Metrics throttle bug** (`serve.py`'s `bulk_insert()`): the per-host
  throttle key `last_metric_{ip}` is keyed by IP only, not `(ip, metric
  name)`. Within one cron tick, whichever metric type for a host is
  processed first refreshes the shared key, causing every other metric type
  for that same host processed later in the same tick to look
  "recently written" and get skipped. In practice, a host reporting N
  distinct measurement types typically gets only ~1 persisted per cron
  tick. This is pre-existing, unrelated to the database backend, and
  intentionally preserved as-is (fixing it wasn't in scope for a migration
  meant to be behavior-neutral) - both adapters see identical `bulk_insert()`
  Python logic, only the final `bulk_write()` call is backend-specific.
- **`last_metrics()`'s sort key** (`serve.py`) sorts by the literal string
  `"metrics-latest.timestamp"`, which doesn't exist as a field on any
  document/row - a pre-existing bug carried forward as-is. Both adapters
  handle this gracefully (no crash, order is simply not meaningfully
  affected by that sort key) rather than either backend erroring on it.
- **`last_metrics()`'s `count` path parameter is accepted but never applied
  as a limit** - it returns the entire `metrics-latest` collection
  regardless of the value passed. Also pre-existing, also unrelated to the
  database backend.

## MongoDB Atlas Trigger (decommissioning checklist)

`README.md` documents a MongoDB Atlas scheduled Trigger (a `$merge` from
`metrics-latest` into `metrics`, configured to run every 15 minutes) as part
of an earlier iteration of the metrics design. This trigger lives entirely
in Atlas's control plane - it is not represented anywhere in this repo, and
neither the migration script nor any code change here can see or touch it.
If your deployment has one configured:

- It's already redundant with `bulk_insert()`'s own direct writes to both
  collections (confirmed via `README.md`'s "Attempt 2" notes, which match
  current `serve.py` behavior).
- After cutting over to `DB_BACKEND=postgres`, it will keep firing forever
  against an abandoned Mongo cluster, doing nothing useful, unless you
  disable it yourself in the Atlas console.
- Nothing in this codebase will ever remind you of this again - it's a
  purely manual, one-time cleanup step.

## Testing

`backend/test/test_18_db_adapters.py` runs identical black-box scenarios
against both `MongoClientAdapter` and `PostgresClientAdapter` (real
ephemeral containers, matching this repo's existing "don't mock the
database" convention). `test_19_compact_metrics.py`, `test_20_backup_db.py`,
and `test_21_migrate_to_postgres.py` cover the new cron/migration tooling.
The pre-existing suite's `setup`/`tearDown` fixtures were mechanically
updated from `serve.mongo_client[...]` to `serve.db[...]` across the 11
files that touch the database directly - see `CLAUDE.md` for how to run
everything, including against the `DB_BACKEND=mongo` fallback explicitly.

One existing test fixture (`test_04_metrics.py`) previously inserted bare
integer placeholders (`{"timestamp": 1}`) that can't round-trip through a
typed `TIMESTAMPTZ` column the way they could through a schemaless Mongo
field; it was updated to use realistic epoch timestamps and assert on
`name` instead of the placeholder value - a real writes-path document never
looked like the old fixture anyway (`bulk_insert()` always overwrites
`timestamp` with `datetime.now()`).
