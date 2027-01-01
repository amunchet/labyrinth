# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Labyrinth is a network analyzer, mapper, and monitor built on NMap, Ansible, and Telegraf. It provides autodiscovery, port scanning, and metric collection for on-prem/hybrid networks, plus Proxmox cluster disk-space monitoring and UniFi (Network + Protect) integration.

## Architecture Overview

**Service boundaries:**
- `backend/` - Flask API server (port 7000 in dev) handling all business logic; nearly every route lives in `backend/serve.py` (~3000 lines)
- `metrics-go/` - Go Telegraf ingest service (port 9000, `metrics` compose service). Caddy routes `POST /api/metrics/` here; everything else under `/api/` still goes to Flask. Drop-in replacement for `serve.py`'s `insert_metric`: same `TELEGRAF_KEY` header check, same `METRIC-<json>` Redis keys with the same 120s TTL, but one pipelined Redis round trip per agent batch instead of a connection pool per metric. Also records the per-client ingest counters (see below). Full docs in `metrics-go/README.md`
- `frontend/labyrinth/` - Vue 2 SPA with Bootstrap-Vue for UI (location floor-plan maps are plain DOM/SVG with percentage positions)
- `alertmanager/` - Prometheus Alertmanager for alert routing
- `nginx/` - Reverse proxy with lego for SSL cert management
- `cron/` - Scheduled jobs (crontab in `cron/cron.d/crontab`) running finder, alive checks, watcher, Proxmox refresh/disk-check, UniFi refresh, EC2 unmatched-instance check, bulk metric writes, AI summaries, level expiry
- `backend/ai/` - hourly AI summary job (`ai.sh` -> `backend/ai/main.py`, built on `ai_pipeline.py`/`ai_settings.py`) that pulls hosts/services/recent metrics from the database, sends them to ChatGPT (`chatgpt_helper.py`) for a plain-English summary, and delivers it by email/Slack (`email_helper.py`, `slack_helper.py`)
- `backend/ai/mcp/` - standalone MCP server (own Dockerfile, runs as the `mcp` compose service on port 8765) exposing host/service/metric tools via `unwrap()`-wrapped Flask handlers, bypassing Auth0; guarded instead by an `MCP_KEY` pre-shared secret and reached externally through Caddy's `/mcp*` route
- `backend/db/` - database adapter ecosystem (see below) - PostgreSQL/TimescaleDB by default, MongoDB as an explicit fallback
- PostgreSQL + TimescaleDB - default data store (`DB_BACKEND=postgres`): JSONB tables for hosts/subnets/services/settings/proxmox_clusters/aws_accounts/unifi_controllers/outage_sources/themes/dashboards (= location maps)/locations/ansible_runs/ansible_requests/conversations, a TimescaleDB hypertable for `metrics`, a plain table for `metrics-latest`. See `MONGO_MIGRATION.md`.
- MongoDB - fallback data store (`DB_BACKEND=mongo`); prior default, still fully supported
- Redis - write cache for metrics + temporary storage (Telegraf configs, scan output, autosave, job status, Proxmox cluster/guest status caches, UniFi snapshots and sessions, `alive` hash of per-IP reachability)

**Data flow:**
1. Network scans via `backend/finder.py` (nmap) create/update hosts in the database
2. Telegraf agents collect metrics and POST to `/metrics` with a `TELEGRAF_KEY` header (checked via the `requires_header` decorator, not Auth0). In deployed stacks this is served by `metrics-go`; the Flask route remains as a fallback
3. Metrics are written to Redis first (short-lived, 120s TTL, overwritten in place), then bulk-moved to the database once a minute by `cron/bulk_write.sh` (`serve.py`'s `bulk_insert()`). Only one transfer runs at a time - a run that overruns the minute makes the next tick wait, via the Redis lock in `backend/common/single_run.py` (fencing token + heartbeat-extended TTL). See "Redis -> Postgres metrics transfer" in `MONGO_MIGRATION.md`
4. Frontend polls the backend API to display topology and metrics
5. `serve.py watcher` (cron, every 10 minutes) judges service health via `dashboard(report=True)` and hands the failing checks to `backend/watcher.py`, which sends them to Alertmanager (`http://alertmanager:9093/api/v2/alerts`, password read from `/alertmanager/pass`) with notification backoff (see below); frontend can list/resolve them via `/alertmanager/alerts`
6. Proxmox: `cron/proxmox_refresh.sh` refreshes the per-cluster Redis cache; `cron/disk_check.sh` runs `backend/proxmox_disk_check.py` hourly to email disk-space alerts
7. `backend/alive.py` (cron, every minute) pings - or TCP-checks hosts with a `check_alive_port` - every host with an IP in parallel, at the address its hostname resolves to (only if that is in the host's /24, else the stored IP; `resolve_names` caches answers - "not found" included - in Redis `alive-dns:<name>` for `ALIVE_DNS_CACHE_SECONDS`, and looks up uncached names once each, `ALIVE_DNS_WORKERS` at a time, within `ALIVE_DNS_TIMEOUT_SECONDS` for the whole batch), replaces the Redis `alive` hash with the results, and alerts (with notification backoff, keyed by hostname so an IP change doesn't re-announce) only for `monitor`ed hosts that are down
8. AWS: `cron/ec2_check.sh` runs `backend/ec2_unmatched_check.py` hourly to email a list of EC2 instances that don't match any known Labyrinth host (matching logic shared with `serve.py` via `aws_helper.py`)
9. Postgres backend only: `cron/compact_metrics.sh` daily rolls raw `metrics` rows older than `METRICS_RAW_RETENTION_DAYS` into `metrics_daily` aggregates; `cron/backup_db.sh` daily dumps the database to `/backups` for an external offsite system to pick up
10. UniFi: `cron/unifi_refresh.sh` (every minute) runs `backend/unifi_helper.py`, which polls each `unifi_controllers` console into Redis, adds its devices/cameras as hosts, and alerts on offline ones (see below)
11. Lines & cameras: `cron/outage_watch.sh` (every minute) runs `backend/outage_watch.py`, which emails and alerts once when an internet line or camera goes down and once when it is back (see below)

### Database adapter ecosystem (`backend/db/`)

- `backend/db/__init__.py` is the single entry point, selecting a backend via the `DB_BACKEND` env var (`postgres` default, `mongo` fallback). Every module that touches the database goes through it - there is no direct `pymongo`/`psycopg2` usage outside `backend/db/`.
- **Which entry point matters for connection count.** On Postgres a `Client` owns a connection pool and nothing reaps pools, so: `shared_db()` (lazy proxy onto the process-wide client) for module-level application code, `get_shared_client()` for helpers that need a `Client` immediately, and `get_db()` - which builds a **new** client every call - only for tests and one-shot tooling that will `close()` it. Calling `get_db()` per request/per job is how the backend ran Postgres out of connections; `serve.py`'s `db = shared_db()` is lazy specifically because `finder.py`/`alive.py`/`serve.py updater` import it just to reuse route handlers. Budget and history: "Connection budget" in `MONGO_MIGRATION.md`.
- `POSTGRES_POOL_MIN`/`POSTGRES_POOL_MAX` (1/2) bound each process's pool; the compose files pin `max_connections` explicitly because the `timescale/timescaledb` image's autotuner sets it to 50, not 100.
- `backend/db/base.py` defines the interface (`Client`/`Database`/`Collection`/`Cursor`, plus `InsertOne`/`ReplaceOne`/`UpdateOne`/`DeleteOne` bulk-op classes) - a deliberately narrow, pymongo-shaped surface covering only what this codebase actually uses (no aggregation pipelines, transactions, GridFS, or change streams anywhere in the app).
- `backend/db/mongo_adapter.py` is a thin passthrough onto real `pymongo` - full Mongo query language support, byte-identical behavior to the pre-migration code.
- `backend/db/postgres_adapter.py` translates that narrow operator set ($set/$or/$pull/$push/$in/$regex-as-prefix/$exists/$unset/upsert, plus $lt for TTL emulation) onto JSONB/typed-column Postgres tables, with schema bootstrap running eagerly at client construction (not lazily like Mongo, since Postgres tables must exist before first use - see `MONGO_MIGRATION.md`).
- Full design rationale, schema, and operational runbook: `MONGO_MIGRATION.md`. Adapter contract details: `backend/db/README.md`.

### Proxmox disk-space monitoring (`backend/proxmox_helper.py`, `backend/proxmox_disk_check.py`)

- Proxmox integration is cluster-based (see the `proxmox_clusters` collection/table): each cluster stores its own host/user/token credentials, and individual `hosts` reference a cluster via `proxmox_cluster` (by id or name). Legacy per-host/global API key settings still exist but are deprecated.
- `ProxmoxClient` wraps the Proxmox REST API to pull nodes, storage, VM/LXC status, and (via the QEMU guest agent, falling back to a `df -h` "escape valve" exec'd in-guest) real filesystem usage.
- Two layers of Redis caching exist, both namespaced separately:
  - Whole-cluster payload cache (`proxmox-disk:{cluster}`, `PROXMOX_CACHE_TTL_SECONDS`, default 7 days) - refreshed every 30s by `cron/proxmox_refresh.sh`; the web page (`get_proxmox_disk_data_cached`) only reads it, fetching live just when nothing is cached. When a cluster or single node fails to answer, `fetch_and_cache_proxmox_disk_data` keeps its previous results flagged `stale` (with `stale_error` and the original `fetched_at`) instead of overwriting them with an error, and the UI shows an "Unreachable - showing results from X ago" badge.
  - Per-VM/LXC guest status fallback cache (`proxmox-guest-status:{cluster}:{node}:{vm|lxc}:{vmid}`, `PROXMOX_GUEST_STATUS_CACHE_TTL_SECONDS`, default 2 hours) - when a live `get_vm_status`/`get_container_status` call fails, the last known-good status is reused instead of treating the guest as having zero disk usage. This exists specifically to avoid false-positive "missing QEMU guest agent" alerts caused by a single transient API failure.
- `collect_disk_issues` in `proxmox_disk_check.py` turns cluster payloads into threshold-based issues (datastore/vm/container) and always surfaces VMs whose QEMU guest agent is inferred missing, regardless of threshold - a running VM with `maxdisk > 0` and `disk == 0` is a real "we can't measure this" case, not a clean bill of health.
- Email alerts render via Jinja2 (`backend/templates/disk_space_alert.html`, autoescaped) through `email_helper`.
- Exceptional opt-out: the `proxmox_qemu_agent_ignore_vms` setting (Settings > Disk Space > "QEMU Guest Agent Exceptions") lists VMs by name/VMID (optionally `cluster/target`) whose missing-agent warning must be suppressed - `proxmox_helper.apply_qemu_agent_ignore_list` flags them with `qemu_guest_agent_ignored` at read time (never in the Redis cache), `collect_disk_issues` skips their `vm_qemu_missing` issue, and the UI shows a muted marker instead of the warning icon. Meant only for guests that cannot run the agent (e.g. macOS).

### Notification backoff (`backend/watcher.py`)

- Every alert source goes through it: `watcher.report_problems()` for the Alertmanager alerts (the watcher's service checks, `alive.py`, `unifi_helper.py`), `watcher.send_digest()` for the hourly Proxmox disk and EC2 digest emails. Settings live in the `alert_backoff` settings doc (`enabled`, `first_minutes`, `multiplier` 1-100, `max_hours` up to 8760 - bounded because a gap too large for a timestamp would break every run; `GET`/`POST /alert-backoff/settings`, Settings > Notifications - `frontend/labyrinth/src/views/Settings/Notifications.vue`). `watcher.backoff_settings()` fills in the defaults.
- Schedule: a new problem notifies at once, the first reminder follows after `first_minutes`, and each later gap is `multiplier` times longer, capped at `max_hours`. The current gap is stored, not recomputed from the count, so it can't overflow.
- `report_problems()` takes **every** failing problem from one run of a check (`source`) and posts each one with `endsAt = now + hold`, longer than the check's interval. That keeps alerts firing for as long as the problem lasts. Alerts used to fall back on Alertmanager's 5 minute `resolve_timeout` while the watcher only re-posted every 10 minutes, so they flapped FIRING/RESOLVED and flooded Slack. Problems missing from a run count as recovered: they are resolved explicitly (`endsAt = now`) and their backoff is forgotten, so they notify at once if they fail again. Never call it with only part of a source's problems. Failures the check is only holding back go in `held`: the watcher's flapping guard holds back a first failure, and also any failure after a gap of more than `flapping_delay` between runs. A held problem that is already reported stays reported, so a restart or missed cron ticks don't resolve and then re-announce every alert. Posts also carry `startsAt` (first seen), because without it Alertmanager sets `startsAt = endsAt`, a time in the future.
- Reminders are muted with an Alertmanager silence per alert (exact match on alertname/service/instance/severity, `createdBy: Labyrinth`) from `now + grace` until the next reminder. The grace is twice the slowest `group_interval` in `alertmanager.yml` (at least the slowest `group_wait`; Alertmanager's defaults apply where unset), plus a minute. Alertmanager sends a repeat only at a flush, and only once `repeat_interval` has *fully* passed since the last send. So the first flush after a reminder falls due can fall just short of it, and the window has to span two flushes. A shorter grace swallows reminders. Recovery or disabling backoff expires the silence. An expire that fails is only logged, because the user may already have expired the silence by hand.
- A severity change is a different alert (new labels): the old one is resolved and the new one notifies.
- State is one JSON blob per source at `alert-backoff:<source>` in Redis (`watcher`, `alive`, `unifi`, `proxmox-disk`, `ec2-unmatched`), rewritten every run. `report_problems()` saves it in a `finally`, so silences created before an Alertmanager call fails stay tracked. The `serve.py watcher` cron entry runs under the `labyrinth-watcher` `single_run` lock, so overlapping runs can't create duplicate silences. `send_digest()` saves only after `send()` returns, so a failed email is retried on the next run. Its known gap: issues from an AWS account (or a Proxmox cluster with nothing cached) that fails to answer drop out, and are emailed as new once it answers again. Digest reminders due within 5 minutes count as due, because hourly cron runs drift.

### UniFi (`backend/unifi_helper.py`, `frontend/labyrinth/src/views/UniFi.vue`)

- `unifi_controllers` docs (`/unifi/controller/` POST create/edit, `/unifi/controllers/`, `DELETE /unifi/controller/<id>`) are consoles or self-hosted Network applications: `url` (scheme://host[:port] only), `auth` (`api_key` | `login`), `api_key`/`username`/`password` (never returned - the list says `has_api_key`/`has_password`; a blank one on update keeps the saved one, unless the URL changes: secrets are never sent to a new address unless entered again), `network` (default on; off for a console that runs only Protect, such as a UNVR), `protect` (at least one of the two), `add_devices` (default on), `verify_ssl`, and `sites: [{site, location, monitor}]` mapping UniFi site names to Labyrinth locations (unlisted sites are monitored, without a location).
- Switch ports come from the Network application's own API (`/api/self/sites`, `/api/s/<site>/stat/device` for state, uplink and `port_table`, `stat/sta` for each wired client's `sw_mac`/`sw_port`), under `/proxy/network` on UniFi OS. Not the official Integration API (`/proxy/network/integration/v1`): as of Network 11 its clients carry only `uplinkDeviceId` and devices' uplinks no port, so it cannot place anything on a port. API keys (`X-API-KEY`) work there on recent UniFi OS only; the local account (`/api/auth/login` on UniFi OS, `/api/login` self-hosted - told apart by `GET /` answering 200 without a `/manage/` base) is the fallback. Protect cameras come from `/proxy/protect/integration/v1/cameras` with a key, else `/proxy/protect/api/cameras` with the session. UniFi OS answers a `/proxy/<app>/` path of an application it does not run with its web page (200, `text/html`, signed in or not), which `get()` reports as that application not running. The integration API's cameras carry `mac`, `name`, `type` and `state` but no IP, so `link()` takes a camera's IP, switch port and site from its client entry on its own console, else on any other controller's Network (an NVR's cameras are clients of the site's gateway or Network application).
- Logging in every minute trips UniFi OS's login rate limit, which every refused attempt extends: the session's cookies live in Redis `unifi-session:<id>` (re-login only on a 401), and a refused login sets `unifi-login-wait:<id>` for 5 minutes. Saving new credentials clears both; a new URL also drops the snapshot.
- `refresh()` caches a snapshot at `unifi:<id>` (7 days). A controller that fails keeps its last snapshot with `error` and `stale`; Protect failing alone keeps its cameras. Wired clients that drop off stay at their last switch port, `active: false`, for `UNIFI_CLIENT_MEMORY_DAYS` (30) - a powered-off server still shows where it is cabled; wireless ones are not remembered (they say nothing about cabling and pile up on guest Wi-Fi).
- `link()` is the read side (`/unifi/`, `/inventory/`, the cron): a UniFi device/client/camera is the host keyed by its MAC (normalised to `AA:BB:..`), else the host at its IP only if that host is not keyed by a MAC (devices claim before clients, connected clients before remembered ones). It fills each switch port's `connected` list, uplink names/keys/link types (SFP media = fiber), `clients`, `downstream`, `offline` and `behind_offline`.
- `/inventory/` adds `_live.unifi` (what UniFi knows of the host, ports included for switches) and the effective `_live.uplink`/`_live.link_type` (the host's own uplink, else its UniFi switch/AP - never written to the host). Location precedence: explicit, Proxmox node (VMs/LXCs), UniFi site, subnet (`location_source` `unifi`). UniFi decides reachability for what it covers: offline there is `down`, connected/active is `up` even when pings fail. Stale snapshots decide nothing.
- The cron run (`main()`, PidFile `labyrinth-unifi`) adds missing devices/cameras as hosts (unmonitored, vendor Ubiquiti, `device_type` from UniFi, no location - that is inherited) straight into `hosts`, not via `create_edit_host`, so it never creates subnet docs (which would set the finder scanning management VLANs); hosts keyed by their MAC follow their IP. It then reports `problems()` with `report_problems(source="unifi", hold=300)`: one *UniFi Device Offline* (error) per outage - a device behind another offline device is only counted in that one's summary - plus *UniFi Camera Offline* (warning), *UniFi Controller Unreachable* (error), *UniFi Protect Unreachable* (warning). A stale snapshot's device/camera alerts go in `held`. `/unifi/refresh/` polls on demand but neither adds hosts nor alerts (that is the cron's, under its lock).
- Racks: `Locations.vue`'s `rack_suggestions` offers unracked devices whose UniFi uplink is a racked switch at the nearest free U below the switch (above only once below is full), skipping wireless links, UniFi's own devices, types that live elsewhere (pc/laptop/phone/printer/camera/ap/iot/plc/bridge) and devices sharing their port unless they are rack equipment. `UnifiPorts.vue` draws a switch's ports (DeviceCard, UniFi page).

### Lines & cameras (`backend/outage_watch.py`, `frontend/labyrinth/src/views/Settings/LinesCameras.vue`)

- One message when a line or camera is down for `down_minutes` (5), one when it is back, never a reminder. `outage_sources` docs (`/outage-watch/source/`) are `{name, type, location, items: [{id, name, watch}]}` plus `url`/`key`/`secret`/`verify_ssl` (`opnsense`), `url`/`token`/`verify_ssl` (`kremlin`) or `controller` (`unifi`, the id of a `unifi_controllers` doc). Secrets follow the UniFi rules. Settings doc `outage_watch`: `recipients` (blank = `ai_alert_recipients`), `down_minutes`, `picture_minutes`.
- `fetch()` turns a source into plain readings, `decide(state, readings, now, cfg)` is pure and returns the new state and the messages, `settle()` marks them told once the email went out. State is `outage-watch:state` in Redis, without a TTL. Test new cases against `decide()` with a pretend clock (`World` in `test_33_outage_watch.py`).
- Rules worth keeping: a clock starts at the first bad reading and is cleared only by 2 good minutes, so a flapping line is told; it stands still while its source does not answer; a gap of more than 3 minutes between runs restarts every clock that had not run out yet; an outage that had, but whose email never got out, is told late ("was down from ... to ..."), never dropped. Unknown is never fine: an untested line, and a source that does not answer, are items of their own.
- Sources: OPNsense `GET /api/routes/gateway/status` (`none` = online; a line with delay `~` is not tested; `down` with little loss and a real delay means too slow for the router's limits; no `items` = can't see). UniFi reads `unifi_helper`'s snapshot, never the console, tells cameras apart by MAC, and `unifi_helper.problems(watched=...)` leaves out the camera/Protect/controller alerts of controllers a source covers. Kremlin's `latest_uploads` over MCP (any change of name = a new picture; folders starting with 0 or 1 are never reported); `list_cameras` at most once an hour, keeping only names, because the answer can hold camera logins.
- Five or more cameras of a source, and more than half of them, stopping together are one message; so are all sources of one location that stop answering together.
- Slack goes through `watcher.report_problems(cfg=None)`: no reminders, by day-long silences renewed until recovery. Alertmanager forgets what it sent after twice `repeat_interval` and then drops the resolved notification too, so a recovery after that (`outlives_memory`), and an outage told only once it was over, goes out as a one-off `watcher.announce()`. Each outage has its own `alertname` (its title): a second alert in a group can lose its recovery. Email and Alertmanager failing never stop each other.

### Telegraf ingest and per-client counters (`metrics-go/`, `backend/ingest_counters.py`)

- `metrics-go` reproduces the Flask ingest contract exactly, including the Redis key format. `metrics-go/pyjson.go` reimplements the subset of CPython's `json.dumps` that `serve.py` uses to build keys (`", "`/`": "` separators, insertion order, `ensure_ascii=True`), so both implementations write the *same* key for the same metric and can run side by side or be rolled back cleanly.
- While storing a batch it also counts it, in the same pipeline: `ingest:count:<client>` (hash of `requests`/`metrics`/`skipped`/`first_seen`/`last_seen`/`last_batch`/`mac`/`ip`/`host`, 30 day TTL) and `ingest:min:<client>:<minute>:r` / `:m` (per-minute buckets, 65 minute TTL so the last hour needs no pruning). `<client>` is the upper-cased `mac` tag, else the `ip` tag, else `remote:<address>`.
- The counter prefix must never be `METRIC-`: `bulk_insert` does `KEYS METRIC-*` and `GET`s every match, so a hash under that prefix would fail the bulk writer with `WRONGTYPE`.
- `backend/ingest_counters.py` is the read side (`GET`/`DELETE /metrics_counts/<host>` in `serve.py`, resolving a host by mac or ip), and the counters are displayed in the host settings modal (`CreateEditHost.vue`).

### Locations, inventory and maps (`/locations/`, `/inventory/`, `frontend/labyrinth/src/views/Locations.vue`)

- Hosts double as the device inventory. Optional `INVENTORY_FIELDS` on host docs (`serve.py`): `device_type` (one of `DEVICE_TYPES`), `location`, `rack`, `rack_unit` (lowest U), `rack_height`, `vendor`, `model`, `serial`, `uplink` (another host's key) + `link_type`, `proxmox_node`, `proxmox_vmid`. `_clean_inventory_fields` coerces/validates them on every host save and drops blank ones.
- The host key is `mac`. A blank MAC is keyed by IP (as the finder does); IP-less "label" devices (unmanaged switches, patch panels) get a generated `device-<hex>` key and have no subnet, so they never appear on the subnet dashboard.
- `locations` docs are `{name, name_key, address, notes, racks: [{name, units}]}`; hosts, subnets, maps and UniFi site mappings (`unifi_controllers.sites[].location`) refer to a location by name, so renames cascade (`create_edit_location`, `_move_unifi_sites`), a rack sent with `previous_name` keeps its hosts, and deleting a location only unassigns. On Postgres it is a JSONB table registered in `_JSONB_TABLE_INDEXES`, and `migrate_to_postgres.py` copies it.
- `POST /host/<key>/inventory` updates just the inventory fields (validating location/rack/uplink); the UI's drag-and-drop and the MCP use it.
- `GET /inventory/` returns all hosts, each with a computed `_live` block (effective type, effective location + `location_source` = explicit / proxmox / unifi / subnet, last `alive` record, service summary from the judged dashboard, rolled-up `status`: up/down/error/warning/unknown/none, UniFi details and effective uplink - see UniFi above), plus `locations` and the cached Proxmox node -> VM/LXC tree matched to hosts (explicit `proxmox_node`/`proxmox_vmid`, else short hostname). It only reads the Proxmox and UniFi Redis caches, never the live APIs. `_live` is never persisted (`create_edit_host` drops it).
- Maps are `dashboards` docs: `{name, location, background_image, default, placements: [{key, x, y}]}` with x/y as percentages of the image; images live in `/src/uploads/images` and are served only with the usual Authorization header (`GET /custom_dashboard_images/<file>`, read permission). Floor plans are not public, and an `<img src>` cannot send that header, so `LocationMap.vue` fetches each image with `Helper.apiBlob` and shows a blob URL; never put an access token in a URL (request logs keep it). `LocationMap.vue` renders/edits them (and converts maps from the old Konva editor, which stored `components` at pixel offsets by IP).

### AI summaries and MCP (`backend/ai/`)

- `cron/ai.sh` runs `backend/ai/main.py` hourly: `ai_pipeline.py`'s `process_dashboard()` pulls hosts/services and recent metrics from the database, slims them down, and `main()` sends the result to ChatGPT (`chatgpt_helper.py`) to produce a plain-English network summary, delivered via `email_helper.py`/`slack_helper.py`.
- The prompt, model, recipients, subject template, and from-name are configurable under Settings -> AI Alerts (`/ai/settings` routes, stored in the generic `settings` collection/table); `backend/ai/ai_settings.py` reads them with built-in defaults, so `initial_prompt.txt` (gitignored - see `initial_prompt.txt.example`) is now only a fallback. `/ai/test-email` sends either a simple deliverability check or a full dashboard -> ChatGPT -> email run on demand.
- `backend/ai/mcp/server.py` is a separate MCP (Model Context Protocol) server, run as its own Docker service (`mcp` in compose files) with its own `Dockerfile`/`requirements.txt`. It shares the backend's database/Redis (same `DB_BACKEND` selection, own `backend/ai/mcp/requirements.txt` needs the same driver pins kept in sync with `backend/requirements.txt`) and calls `serve.py` route handlers directly via `unwrap()`, so it exposes host/service/metric and location/inventory management tools (`mcp_list_hosts`, `mcp_create_or_update_host`, `mcp_add_service_to_host`, `mcp_list_services`, `mcp_read_metrics`, `mcp_get_inventory`, `mcp_set_device_inventory`, `mcp_save_location`, `mcp_check_device`, `mcp_get_unifi`, etc.) without Auth0. Nearly every route has a tool, including settings and the Proxmox/AWS/UniFi integrations (secrets write-only); file writes too (playbooks - only ones the agent wrote, marked by `AGENT_PLAYBOOK_MARKER` and checked by `agent_may_replace_playbook` - Telegraf configs, map images, SVG icons screened for script), so the container runs as root over writable mounts like the backend; what is deliberately left out (secrets that would leave the backend, the human's side of Ansible/conversations, scans) is listed in its README. Because `unwrap()` removes the only authorization the handlers have, every HTTP request must instead carry the `MCP_KEY` pre-shared secret (`X-MCP-Key`, `Authorization: Bearer <key>`, or the bare `Authorization: <key>` form); the check lives in `backend/ai/mcp/auth.py` as ASGI middleware wrapping the whole app, and the server refuses to start if the key is unset. The transport is MCP streamable HTTP mounted at `/mcp`, served by `create_http_app()` (FastMCP itself is not ASGI-callable) and proxied externally by Caddy's `/mcp*` route. `server.py` also passes `transport_security` explicitly: FastMCP auto-enables DNS-rebinding protection whenever its own `settings.host` is loopback (which it is - `MCP_HOST` is uvicorn's bind address, not FastMCP's), and that answers `421 Invalid Host header` to everything arriving under a real domain through Caddy. The check is off unless `MCP_ALLOWED_HOSTS` pins an allowlist. Full tool/schema docs in `backend/ai/mcp/README.md`.
- **Conversations** (`conversations` collection/table, `post_conversation_message` in `serve.py`, Conversations page `frontend/labyrinth/src/views/Conversations.vue`) are how the agent works with Ansible without production access: it stages deployments and asks questions, a human enters the vault password (or replies/declines), and the agent `mcp_wait_for_response`s for the human's turn. Every MCP-staged deployment belongs to a conversation, and runs launched from one post their result back into it from `run_ansible_background`. `pending` tracks what the human still owes and only ever changes through atomic `$push`/`$pull` (the agent's parallel tool calls, a forked run's result and the human's reply can land together - never `$set` it from a value you read); `needs_human` is derived on read and drives the nav badge. An agent `question`/`deploy` also raises one `Agent needs a response` Alertmanager alert per ask (best effort, 10s timeout). It calls `watcher.send_alert` directly, not `report_problems()`: an ask is a one-off event rather than a recurring check, so it gets no backoff and simply lapses after Alertmanager's `resolve_timeout`. The wait polls in `server.py` and holds a DB slot only per check - never wrap a long wait in `_blocking`. Inside an Armada session the agent's MCP requests carry `X-Armada-Callback` (a session-callback URL, validated by `serve.ARMADA_CALLBACK`); it is saved on the conversation (`armada_callback`) before the ask is posted, each ask also POSTs an Armada request (ids kept in `armada_requests`, each with the URL it went to), and the human's answer - or any `closed` - DELETEs them, which types "[Armada] Request completed" into the agent's session. A `launched` that leaves nothing `pending` PATCHes them `{"status": "in_progress"}` instead (read after the update) and keeps them: the human is done, so Armada drops its alert, but the agent waits on and the run's result DELETEs them (an Armada without the endpoint answers 405, which changes nothing). All three calls are best effort, `armada_requests` changes only through the compare-and-swap `swap_armada_requests` (the adapters have no `$addToSet`/`find_one_and_update`), and neither field may ever be logged or returned: the URL is the session's only credential.

## Development Workflows

**Start development environment:**
```bash
./start_dev.sh  # sets up Auth0, alertmanager, SSL certs, then starts docker-compose-development.yml
```
- Frontend dev server: port 8001 (hot reload) / port 8002 (live frontend) - see `devel` service in `docker-compose-development.yml`
- Backend API: port 7000
- NGINX/SSL: port 7210 (Caddy uses an internal dev CA - accept its cert in-browser)
- PostgreSQL/TimescaleDB (default backend): localhost:5432; MongoDB (fallback backend, still started in dev so `DB_BACKEND=mongo` stays testable): localhost:27017, Mongo Express: port 8071
- MCP server: port 8765 (internal to the `labyrinth` docker network)

**Backend tests:**
```bash
cd backend && ./run_tests.sh
# or, inside the backend container/venv directly:
PYTHONPATH=. pytest --cov=. --cov-config=.coveragerc --cov-report term-missing --cov-fail-under=95 test/
# single file / single test:
PYTHONPATH=. pytest test/test_13_proxmox_helper.py -q
PYTHONPATH=. pytest test/test_13_proxmox_helper.py::test_get_proxmox_disk_data_no_nodes -q
# run against the Mongo fallback instead of the Postgres default:
DB_BACKEND=mongo PYTHONPATH=. pytest test/
```
- Requires `GITHUB=1` or `TESTBED=1` env var so `serve.py`/`proxmox_disk_check.py` use plain `mongodb://` instead of `mongodb+srv://` when `DB_BACKEND=mongo` (SRV DNS lookup fails without a real Atlas host).
- 95% coverage is enforced (`--cov-fail-under=95`); `.coveragerc` excludes `templates/`, `uploads/`, `samples/`, `snippets/`.
- Fixtures are defined per test file, not centralized in `conftest.py`.
- Routes are wrapped in Auth0 decorators; tests call them via `common.test.unwrap(serve.some_route)()` to bypass auth and invoke the underlying function directly.
- The database is tested against real ephemeral containers (both `mongo` and `postgres` run in dev/CI), not mocks - matches the existing convention for Mongo, now extended to Postgres. Redis is a mix: some tests hit the real `redis` container, others mock via fixtures/monkeypatch (e.g. `Mock(spec=redis.Redis)`, hand-rolled `FakeRedis` classes).
- `backend/test/test_18_db_adapters.py` runs the same black-box scenarios against both `MongoClientAdapter` and `PostgresClientAdapter`; `test_19_compact_metrics.py`, `test_20_backup_db.py`, `test_21_migrate_to_postgres.py` cover the cron/migration tooling. Note the numeric test-file prefixes are not unique - `test_18_ec2_unmatched_check.py`, `test_19_ai_settings.py`, and `test_20_ai_pipeline.py` were added independently and collide by number only, not by name.

**Go ingest service tests (`metrics-go/`):**
```bash
cd metrics-go
# no Go toolchain in the stack's images - use the official one
docker run --rm -v "$PWD":/src -w /src golang:1.23-alpine \
  sh -c 'gofmt -l . && go vet ./... && go test ./... -cover'
```
- `pyjson_test.go` holds golden keys generated by CPython; a failure there means the Go and Flask ingest paths have drifted.
- Redis is faked with `miniredis`, so no services are needed.

**Frontend (`frontend/labyrinth/`):**
```bash
npm install
npm run serve       # dev server with hot reload
npm run build        # production build -> dist/, served by nginx
npm run test:unit
npm run test:e2e
npm run lint
```

**Production build:**
```bash
docker-compose -f docker-compose-production.yml up --build -d
```

**CI** (`.github/workflows/push.yml`): backend tests run inside docker-compose-development via `start_dev.sh` + `backend/run_tests.sh`; frontend tests/lint run separately with npm.

**Dependencies are locked:**
- The Python images install hash-locked `requirements.txt` files (`pip install --require-hashes --only-binary=:all:`). Edit the `requirements.in` beside each (`backend/` for the backend and cron images, `backend/ai/mcp/`, `alertmanager/`, and `.github/requirements-black.in` for CI's black) and regenerate with the `pip-compile` command at its top, under the Python that image runs (3.14 for the `ubuntu:latest` images, 3.11 for mcp, 3.12 for CI's black). A hand-edited `requirements.txt` without hashes fails the build. python-nmap ships only a source archive (`--no-binary=python-nmap`), and the toml fork is pinned as a commit archive because pip cannot hash a git checkout. The backend and cron installs need `--ignore-installed`: pip cannot replace Ubuntu's own python3-packaging.
- npm installs are `npm ci --ignore-scripts` (CI and the frontend container). Only canvas runs its install script (`npm rebuild canvas`), because jsdom loads its native binary in the unit tests; the build itself needs neither it nor node-sass. No global `@vue/cli` is needed: `npm run` uses the local `vue-cli-service`.

## Code Conventions

**Authentication:**
- Three permission levels: `PERM_READ`, `PERM_WRITE`, `PERM_ADMIN`, applied via `@requires_auth_read`/`@requires_auth_write`/`@requires_auth_admin` decorators (Auth0 JWT validation in `backend/common/auth.py`).
- Telegraf metrics ingestion instead uses header auth (`requires_header`, checks `TELEGRAF_KEY`).
- `backend/test/test_33_route_permissions.py` lists which routes admit `read` and `write` and runs the real check on every route, so a new route guarded by either must be added there. A route that changes anything never takes `read`.
- On an auth failure `_requires_auth` calls `error_func` with the failed route's URL arguments, so `error_func` must accept extra keyword arguments; otherwise every protected route with a URL parameter answers a missing/expired token with a 500 instead of 401/471. For the same reason no URL argument may be named `code` or `msg`.

**Error responses:**
- Never put a submitted value or a caught exception's text into a response. Flask sends a returned string as `text/html`, so echoing input is reflected XSS (CodeQL `py/reflective-xss`, Sonar S5131), and `str(e)` is flagged as stack-trace exposure. Return fixed text that says what is allowed instead; validators such as `_clean_inventory_fields` return a message rather than raising. CodeQL reads a returned `(body, status)` tuple as one body, so a status taken from the request is flagged too.

**Service/health-check model:**
- `services` collection/table stores check/port monitoring configs; two service types: `"check"` (command execution) and `"port"` (TCP/UDP checks).
- Judging logic lives in `backend/metrics.py` (`judge()`, `judge_check()`, `judge_port()`).

**Database access:**
- Always go through `db.get_db()` / the `Client`/`Database`/`Collection` interface in `backend/db/base.py` - never import `pymongo`/`psycopg2` directly outside `backend/db/`. Call sites look like pymongo (`db["labyrinth"]["hosts"].find_one({...})`) regardless of backend.
- Only the operators actually used anywhere in the app are supported by the Postgres translator: `$set`, `$or`, `$pull` (scalar = exact match, document = Mongo-style subset match on each array element), `$push`, `$in`, `$regex` (anchored prefix only), `$exists`, `$unset`, `upsert=True`, `$lt` (TTL emulation only). Don't reach for other Mongo query operators - they won't work on the Postgres backend. See `backend/db/README.md`.
- IDs are opaque strings shaped like `bson.ObjectId` hex (`str(bson.ObjectId())`), generated by the Postgres adapter without a real Mongo connection - `_validate_object_id()` and the frontend's `_id` handling work unchanged on both backends.

**Telegraf config management:**
- Master config at `/src/uploads/master.conf` (TOML), parsed by `backend/services.py` (handles duplicates, multiline arrays, preserves comments).
- Per-host configs are generated from the master template plus service definitions; the TOML structure is stored in Redis for UI editing.
- The structure is Redis `master.data`; its comments are the hash `master.comments`, by dotted name, and `get_comment` reads only that.

**Ansible integration:**
- Playbooks under `/src/uploads/ansible/`, vault files under `/src/uploads/become/`.
- `backend/ansible_helper.py` validates YAML before saving.
- Background execution via `run_ansible_background()`; job status and streamed results (`{job_id}_log`) live in Redis.
- A staged deployment (`ansible_requests`) runs once at a time, however many windows have its link open. `deploy_ansible_request` takes the Redis lock `ansible-request-run:<request_id>` (SET NX, value = the new job id) before it saves the staged playbook, and the run's own process adopts it (`RedisSingleRunLock(token=job_id)`, heartbeated) until Ansible finishes: a launch meanwhile gets 409, and a crashed run frees it within the lock TTL. `GET /ansible_request/<id>` reports the holder as `active_job` - read that, not the run records, which a backend restart can leave `running` - and the Deploy page follows that run instead of offering a fresh form.
- A run's `vault_format` (`ansible_helper.VAULT_FORMATS`: `standard`, the default, or `proxmox`) says where its become file keeps the logins. `proxmox` reuses the guest-deploy `proxmox_nodes` vault for ordinary playbooks on the hypervisors. `run_ansible` puts the vault and `proxmox_deploy/proxmox_login_vars.yml` in the run's `inventory/group_vars/clients`, so `localhost` plays never get the logins. It drops `/src/uploads/become/` entries from the run copy's `vars_files`, because play vars_files beat group vars, and it prepends `proxmox_login.yml`, which stops the run if any target has no complete entry and pins the host keys. That check is one assert, not a loop: a run's failure list stores each failed task's own `msg`, and a looped task's is only "One or more items failed".
- ansible-runner sets `ANSIBLE_HOST_KEY_CHECKING=False`, and the resulting `-o StrictHostKeyChecking=no` lands ahead of `ansible_ssh_common_args`. ssh takes the first value, so a play that pins host keys must also set `ansible_host_key_checking: true`. Without it, an unusable pin (a pasted fingerprint, a truncated key) lets the password go to any host.

**Network scanning:**
- A subnet is checked by `valid_subnet` (`common/hostnames.py`) both where it is saved (`create_edit_subnet`, `create_edit_host`) and in `finder.scan`, because it becomes an nmap argument. Any new path that stores a subnet needs the same check.
- `alive.ping` refuses text that can be neither an address nor a name (`valid_ping_target`, `common/hostnames.py`). `check_host` then logs that host and records it as down with the reason, and the run goes on.
- `backend/finder.py` runs an nmap ping sweep (`parse_ping_results`) followed by an all-ports scan of whatever answered, streams progress into Redis (`output-{subnet}`, appended, capped, TTL'd), and updates the `hosts` collection/table with discovered IPs/MACs. Triggered via `/scan/` or the cron job.
- Host identity (`reconcile_hosts`): a scanned host is matched on **hostname first** (within its /24, and only when the name answers at one IP in that scan), then real MAC, then IP. A DHCP host that moved keeps its record and key (`mac`, which is the IP for every host nmap couldn't see a MAC for - i.e. any routed subnet) and only its `ip` is updated; Telegraf metrics keep matching because they are tagged with that key. Same-name records in a /24, plus unnamed unmonitored records at the IP the name now answers on, are merged into the monitored/most-configured one; uplinks and map placements that pointed at a merged-away record are moved to the kept one. A new host whose IP key is still held by a moved host gets a generated `device-` key. Name comparison (`common/hostnames.py`) treats a bare name as matching the first label of an FQDN.
- `main()` is a resident process (`scan_subnets(loop=True)`): every subnet gets its own worker thread that rescans as soon as its previous scan finishes, so **each subnet's rescan interval is however long its own scan takes** - a five-minute subnet does not wait for a two-hour subnet. Cron still fires `finder.py` every minute, but the `labyrinth_finder_lock` Redis lock (`common/single_run.py`, heartbeat-extended) makes every tick a no-op while the resident finder is alive. The old "one pass per cron tick" design was there because a fixed 3600s lock TTL let a new resident finder start every hour; the heartbeat lock is what makes a single resident finder safe again - don't reintroduce a fixed `ex=` TTL.
- The resident finder re-reads the subnet list every `FINDER_SUBNET_REFRESH_SECONDS` (new subnets get a worker, removed ones retire after their current scan), and recycles itself after `FINDER_MAX_RUNTIME_SECONDS` (default 6h): it releases the global lock *first* so the next cron tick starts a fresh finder immediately, then gives in-flight scans `FINDER_SHUTDOWN_GRACE_SECONDS` to finish (the per-subnet locks keep the two processes off the same subnet). A recycle therefore never pauses scanning, at the cost of two finder processes (two Postgres pools) overlapping for at most the grace period.
- `FINDER_THREADS` caps how many subnets scan *concurrently* (FIFO-fair `ScanSlots`, `0` = unlimited); it is not a pass-wide worker pool any more. `/scan/` runs `main(loop=False)` - one scan of each subnet, then return - so it can't park forever in the backend's two-thread executor.
- A slow scan still degrades that subnet's own interval: however long a subnet's scan takes is how often its hosts' ports get rescanned.
- Per-subnet limits for subnets behind a slow link (a site-to-site VPN): the subnet doc's `scan_max_rate` adds `--max-rate N` and `scan_top_ports` replaces the port selection with `--top-ports N` (`port_scan_arguments`, Subnet editor "Scan Rate Limit"/"Ports to Scan"). At `-T4` nmap has no fixed rate - it speeds up until probes drop - so without a cap a full-port scan holds a tunnel at the point of loss for the whole scan. A subnet's results are written only when its whole scan finishes, so a scan longer than the finder's lifetime (`FINDER_MAX_RUNTIME_SECONDS` + grace) records nothing.
- `PORT_SCAN_ARGUMENTS` keeps `-p-` (needed to catch non-standard services) but must stay bounded by `-T4 --max-retries 2 --host-timeout`. Without those, one host that silently drops packets spends the full retry budget on each of 65535 ports and holds the whole pass open for hours.
- Both the global and per-subnet locks use `RedisSingleRunLock`, so their TTLs only have to outlive a crash. Don't go back to a plain `set(..., ex=N)`: a scan that outran the guessed TTL lost its lock mid-scan *and* deleted the next scan's lock on the way out.
- Tunables (env vars, defaults in `finder.py`): `FINDER_NMAP_ARGUMENTS`, `FINDER_HOST_TIMEOUT`, `FINDER_PING_TIMEOUT_SECONDS`, `FINDER_THREADS`, `FINDER_RESCAN_DELAY_SECONDS`, `FINDER_RETRY_DELAY_SECONDS`, `FINDER_SUBNET_REFRESH_SECONDS`, `FINDER_MAX_RUNTIME_SECONDS`, `FINDER_SHUTDOWN_GRACE_SECONDS`, `FINDER_OUTPUT_MAX_BYTES`, `FINDER_OUTPUT_TTL_SECONDS`.

**Metric write cache (`insert_metric`/`metrics-go` -> `bulk_insert`):**
- `bulk_insert` throttles writes **per metric series**, keyed on the Redis metric key (`last_metric_METRIC-...`), spaced by `METRICS_LATEST_MIN_INTERVAL` / `METRICS_HISTORY_MIN_INTERVAL`. Do not key the throttle on the host IP: that lets the first series drained for a host suppress every other series for that host in the same pass, which silently drops slow-moving metrics such as the finder's `open_ports` before their 120s Redis entry expires.
- The dashboard's `find_metric` matches a metric to a host by `mac` tag or `ip` tag, but never by IP when the metric's `mac` tag is another host's key: a Telegraf config's `global_tags` (built in `Services.vue`) bake in the IP the host had then, so a moved host's agent keeps reporting its old IP, and those metrics must not be credited to the new device at that IP.
- `metrics-latest` rows age out after 36000s (a Mongo TTL index; emulated by a sweep in `bulk_insert` on Postgres) and the dashboard judges `open_ports` with `stale_time=10000`, so a subnet has to be fully rescanned inside ~2.8 hours or its port services report stale.

## Key Files
- `backend/serve.py` - all API endpoints
- `backend/db/` - database adapter ecosystem (`base.py` interface, `mongo_adapter.py`, `postgres_adapter.py`, `__init__.py`'s `get_db()` factory)
- `metrics-go/` - Go Telegraf ingest service (`server.go` handler, `parse.go` batch parsing, `pyjson.go` Python-compatible key rendering, `counters.go` ingest counters)
- `backend/ingest_counters.py` - read/reset side of the per-client ingest counters
- `backend/finder.py` - network discovery
- `backend/metrics.py` - service health judging
- `backend/services.py` - Telegraf config parsing
- `backend/ansible_helper.py` - Ansible validation/execution
- `backend/proxmox_helper.py` / `backend/proxmox_disk_check.py` - Proxmox cluster querying, caching, and disk-space alert emails
- `backend/aws_helper.py` / `backend/ec2_unmatched_check.py` - EC2 inventory, EC2<->host matching, and unmatched-instance alert emails (see `cron/ec2_check.sh`)
- `backend/watcher.py` - Alertmanager alert dispatch and notification backoff (silences, digest email scheduling)
- `backend/unifi_helper.py` - UniFi controller polling, snapshot cache, host linking (switch ports), offline alerts, and the cron entry; `frontend/labyrinth/src/views/UniFi.vue`, `src/components/UnifiSettings.vue`, `src/components/UnifiPorts.vue`
- `backend/outage_watch.py` - internet lines and cameras: reading routers, UniFi Protect and Kremlin, deciding who is told what, email
- `backend/alive.py` - minute-by-minute ping/TCP reachability checks recorded in Redis
- `frontend/labyrinth/src/views/Locations.vue`, `src/components/LocationMap.vue` - locations, floor-plan maps, racks
- `backend/ai/main.py` / `backend/ai/ai_pipeline.py` / `backend/ai/ai_settings.py` - hourly AI dashboard summary job, its dashboard->ChatGPT->email pipeline, and the configurable prompt/model/recipient settings
- `backend/ai/mcp/server.py` - MCP server exposing host/service/metric tools
- `backend/migrate_to_postgres.py` - one-time Mongo-to-Postgres data migration tool (operator-run, not automatic)
- `backend/compact_metrics.py` / `backend/backup_db.py` - Postgres-only metrics compaction and database backup (see `cron/compact_metrics.sh`, `cron/backup_db.sh`)
- `cron/run.sh`, `cron/cron.d/crontab` - scheduled job definitions
- `start_dev.sh` - development environment bootstrap
- `MONGO_MIGRATION.md` - full design rationale, schema, and operational runbook for the Postgres migration

<!-- BEGIN ARMADA GLOBAL INSTRUCTIONS (managed by Flagship) -->
This session's Armada instructions are in `CLAUDE.local.md`, which is kept out of git.
Read it before starting if it has not been loaded already.
<!-- END ARMADA GLOBAL INSTRUCTIONS -->
