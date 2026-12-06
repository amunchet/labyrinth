# Remote scan mode: design

Status: **design for the owner's decision, no code yet** (Hammy job 14).

## Problem

The finder on the main server (North) port-scans every subnet with nmap,
including South's `192.168.0` and `192.168.1` over the Tailscale site-to-site
tunnel. Those probes fill the South end's netstack in-flight cap and dropped
the link on 1 Dec. South is now capped at `scan_max_rate 10` and
`scan_top_ports 1000`, so a South pass takes about 3.5 minutes per host and
still sees only the 1000 most common ports.

## Proposal in one paragraph

A small `remote-scanner` container on CT 106 at South runs **the finder's own
scan code** against the subnets assigned to it, over the local LAN, and POSTs each
subnet's raw results to the main server. The server then does exactly what the
finder does today with them: it reconciles the host records and records the
`open_ports` metric. The main finder skips every subnet that has a remote
scanner assigned. Only a few KB per scan cross the tunnel, not millions of
probes.

```
South, CT 106                                    North (main Labyrinth)
remote-scanner --GET  /api/remote_scan/config--> backend: "south"'s subnets + limits (also the heartbeat)
  nmap on LAN  --POST /api/remote_scan/result--> backend: validate -> reconcile_hosts -> open_ports -> Redis -> bulk_insert
                                                 finder:  skips subnets with remote_scanner set
                                                 watcher: Remote Scanner Offline / Remote Scan Overdue
```

## How it works today (what the design reuses)

- **Scan** (`backend/finder.py`): every subnet has its own resident worker. It
  runs a ping sweep (`nmap -PE -sn -T5`), then port-scans the hosts that
  answered with `-sT -PU0 -Pn -p- -T4 --max-retries 2 --host-timeout 20m`.
  `port_scan_arguments()` applies the subnet doc's `scan_max_rate` /
  `scan_top_ports`. `do_not_scan` skips a subnet.
- **Results**: `reconcile_hosts()` matches each scanned host by hostname, then
  MAC, then IP, and creates, updates or merges host records. `process_scan()`
  then turns each host into an `open_ports` metric (tags `host`/`mac`/`ip`),
  which goes through `insert_metric` to a Redis `METRIC-` key (120s TTL);
  `bulk_insert` moves it to `metrics-latest` once a minute. Progress is
  appended to Redis `output-<subnet>` for the UI.
- **Judgement**: `judge_port()` compares the latest `open_ports` metric with
  the host's expected `open_ports`. `open_ports` passes if any expected port is
  open, `closed_ports` only if the sets match exactly. A metric older than
  `port_stale_hours` (unset in production, so 12 h) is "No metric received".
  `metrics-latest` rows are swept after 10 h, though, so once scans stop, a
  monitored host's port checks start *failing* after about 10 h before they
  could ever show as stale. That quirk already exists today.
- **Push auth today**: Telegraf agents POST `/api/metrics/` (metrics-go) with
  `Authorization: <TELEGRAF_KEY>`; the MCP server has its own `MCP_KEY`.

## Prior art: lighthouse

"Lighthouse" is Labyrinth's 2022 headless-agent mode, `docker-compose-agent.yml`
(fb67c2a and 3682e7e, 18 Oct 2022): a backend and Redis at the remote site,
with no database of its own. Its `bulk_insert` wrote straight into the
**main** database (Mongo at the time) and tagged every metric
`agent_name = socket.gethostname()`, so the main server could tell which site
a metric came from.

One still runs at South: CT 106 `labyrinth-lighthouse` (192.168.0.155), a
whole stack from 1c95ea3 (28 Oct 2024). It is broken: its Redis is in a
restart loop, and the main server has since moved to Postgres.

This design is the modern version of the same idea. The remote site still
does the work locally and sends the results home, but over HTTPS to an
endpoint that holds a key scoped to its own subnets, instead of with database
credentials. It keeps lighthouse's `agent_name` idea: remote results are
tagged with the scanner's name (section 3). The new scanner replaces the old
stack on CT 106 (section 6).

## Design

### 1. The remote scanner: same code, its own slim image

- Move the database-free half of `finder.py` (`scan()`,
  `parse_ping_results`, `port_scan_arguments`, `process_scan`, `ScanSlots`,
  `scan_subnets`) into `backend/scanner.py`, and have `finder.py` import them
  back. This changes no behaviour, and the finder's tests keep passing. It is
  needed because `finder.py` imports `serve.py` (Flask, Auth0, the database),
  which cannot run at South.
- Add `backend/remote_scanner.py` (about 200 lines). It runs the same
  per-subnet resident loop (`scan_subnets`), refreshes its subnet list from the
  server every minute, builds its nmap arguments locally with
  `port_scan_arguments()` from the two numbers the server sends, and uploads
  each finished subnet. The server never sends raw nmap arguments.
- Give it **its own image** rather than the backend image with a mode flag.
  `remote-scanner/Dockerfile` holds Python, nmap, `python-nmap`, `xmltodict`
  and `requests`, with a hash-locked `requirements.in`/`.txt` like the other
  images, built on a `-slim` Python base. The backend image carries Ansible,
  Telegraf, database drivers and the whole API; the South box should hold
  nothing that can reach the database, and its Proxmox node is short on
  memory. Both images build from the same repo and the same `scanner.py`, so
  the two scanners can't drift apart.
- If the server can't be reached, the scanner keeps scanning with its last
  config (cached on a volume). It keeps only the newest result per subnet on
  disk and retries with backoff. A newer scan supersedes an older one, so there
  is no queue to grow.

### 2. Configuration

The scanner reads a `.env` file beside its compose file:

| Variable | Example | |
|---|---|---|
| `LABYRINTH_URL` | `https://<north>/api` | main server, via Caddy |
| `REMOTE_SCAN_NAME` | `south` | which subnets are ours |
| `REMOTE_SCAN_KEY` | (secret) | see 3 |
| `LABYRINTH_CA_BUNDLE` | path, optional | if the URL uses Caddy's internal CA |
| `FINDER_THREADS`, `FINDER_HOST_TIMEOUT` | optional | same meaning as the finder's |

The server, not the box, decides **which subnets** are scanned. A subnet doc
gets `remote_scanner: "south"`. `GET /api/remote_scan/config` returns
`[{subnet, scan_max_rate, scan_top_ports}]` for that scanner, leaving out
`do_not_scan` subnets. Changing the assignment in the UI needs no redeploy.

### 3. Upload endpoint and auth

- Add `GET /api/remote_scan/config` and `POST /api/remote_scan/result` on
  Flask; Caddy's `/api/*` already routes there. The logic goes in a new
  `backend/remote_scan.py`, with thin routes in `serve.py`.
- **Auth**: a new backend env var, `REMOTE_SCAN_KEYS="south=<secret>"`, holds
  `name=key` pairs compared with `hmac.compare_digest`; the key also identifies
  the scanner. While it is unset, both routes answer 404. It is deliberately
  not `TELEGRAF_KEY`: that key sits in every host's `telegraf.conf`, and this
  endpoint creates, renames and merges host records.
- **Scope**: a scanner may post only for subnets assigned to it, and every IP
  in a result must lie in that /24. `reconcile_hosts` only merges records in
  the scanned /24 or at a scanned IP, so a stolen South key can touch nothing
  outside the South subnets.
- **Payload**: one subnet per POST, a few KB. `hosts` holds the per-host dicts
  python-nmap returns today, trimmed to the fields the finder reads:

  ```json
  {"subnet": "192.168.1", "started_at": 1765000000, "finished_at": 1765000900,
   "arguments": "-sT -PU0 -Pn -p- -T4 ...", "log": "<last 20 KB of progress>",
   "hosts": [{"addresses": {"ipv4": "192.168.1.20", "mac": "BC:24:11:00:00:01"},
              "hostnames": [{"name": "nas01"}],
              "tcp": {"22": {"state": "open"}, "443": {"state": "open"}}}]}
  ```

  The server keeps only whitelisted fields and caps sizes (at most 256 hosts,
  ports 1-65535, names up to 253 characters). Per the repo convention, error
  responses never echo a submitted value.
- **Processing** is the finder's own tail. The server takes
  `scan_lock_<subnet>`, runs `reconcile_hosts()`, then `process_scan()` and
  `insert_metric` for each host, appends the log to `output-<subnet>` (so the
  existing scan-output view works), and records `remote-scan:subnet:<subnet>`
  (scanner, `finished_at`, host count). The metric's timestamp is the scan's
  `finished_at`, clamped to now, so a late retry can't make old data look
  fresh. A result older than the last one accepted is dropped with 200
  "superseded".
- **Origin tag**, following lighthouse: the server sets
  `tags.agent_name = "<scanner name>"` (e.g. `south`) on the `open_ports`
  metric. `bulk_insert` currently overwrites `agent_name` with its own
  hostname for every metric; it changes to keep a value that is already set.
  The tag changes a South host's series, but the dashboard picks the newest
  metric by timestamp, and the finder's last row simply ages out of
  `metrics-latest`, so there is no gap.

### 4. The per-subnet flag and the finder skip

- Add a `remote_scanner` field to the subnet doc. Subnets are JSONB, so there
  is no schema change. Blank means the main finder scans it, as now.
- `finder.scan_subnet()` skips such a subnet the same way it skips
  `do_not_scan`: it returns False and checks again every
  `FINDER_RETRY_DELAY_SECONDS`. This covers `/scan/` too.
- Subnet editor (`CreateEditSubnet.vue`): add a "Scanned by" field (blank
  means this server; otherwise a scanner name), and show "Last remote scan
  14 min ago (south, 23 hosts)" on the subnet.
- **Rollback**: clear the field. The main finder takes the subnet back within
  a minute, with the tunnel limits still on the doc.

### 5. If the remote scanner stops

With nothing new added, monitored South hosts' port checks would fail one by
one about 10 h later: one alert per host, with no hint of the cause. So:

- The scanner's `GET /config` every minute is its heartbeat
  (`remote-scan:scanner:<name>` = last seen).
- The watcher run (every 10 min) calls `remote_scan.problems()` and passes the
  result to `watcher.report_problems(source="remote-scan", hold=1800)`, which
  gives backoff and automatic resolve:
  - **Remote Scanner Offline** (error): a scanner that has subnets assigned and
    hasn't been seen for 15 minutes.
  - **Remote Scan Overdue** (warning): an assigned subnet with no result for
    `remote_scan_overdue_hours` (default 3 h). A local South /24 should take
    minutes.
- Nothing is deleted. Hosts keep their last known ports. `alive.py` keeps
  pinging South from North every minute, which is ICMP only and unchanged by
  this work.

### 6. Packaging and deployment on CT 106

**The box.** CT 106 `labyrinth-lighthouse` on South's `pve` node:
unprivileged Ubuntu 20.04 with `nesting=1` and Docker installed, 2 cores,
4 GB RAM, 5 GB disk free, starts on boot. It sits on `vmbr0` as
192.168.0.155/22, so 192.168.0.0-192.168.3.255 are on-link and **both South
/24s are local layer 2**. The scanner therefore gets real MAC addresses for
every host. Running as root on a local segment, nmap's discovery sweep uses
ARP, so it also finds hosts that drop ping. The box needs HTTPS out to the
main server; the tunnel is fine for that, because uploads are KB, not probes.

**The compose file.** `docker-compose-remote-scanner.yml` at the repo root
defines one service:

- `network_mode: host`, so nmap sees the LAN rather than a Docker bridge
- `cap_add: [NET_RAW, NET_ADMIN]` for raw-socket discovery
- `restart: always`
- `mem_limit: 256m`, as a guard on a node that is short on memory
- a small volume for the cached config and pending results
- the `.env` from section 2

It listens on no port, so it can run beside the old stack during the
switch-over.

**Steps.**

1. Merge and deploy the server side at North. It does nothing until a subnet
   is assigned. Add `REMOTE_SCAN_KEYS=south=<secret>` to the backend's
   environment and restart the backend.
2. On CT 106, clone the current repo into a **new** directory, such as
   `/opt/labyrinth-scanner` (with a read-only deploy key if the repo is
   private). The old stack's 2024 checkout stays untouched until it is
   removed.
3. Write `.env` (`chmod 600`) with `LABYRINTH_URL`, `REMOTE_SCAN_NAME=south`
   and `REMOTE_SCAN_KEY`. Then run
   `docker compose -f docker-compose-remote-scanner.yml up -d --build`, or
   `docker-compose` if that is what the box's Docker provides.
4. Check the scanner's log for a successful config fetch, which is its
   heartbeat.
5. Assign `192.168.1` to `south`. Its first result should land within
   minutes. Compare its hosts and ports with the finder's last results, and
   confirm that no duplicate hosts appeared.
6. After a day without trouble, assign `192.168.0`.
7. The scanner counts as **verified** once both subnets have reported on
   schedule for a day, with no duplicate hosts, no Remote Scan alerts, and no
   tunnel drops. Then decide whether to lift the 10 pps / top-1000 limits
   (open question 4).
8. **Retire the old stack.**
   1. Check its proxy log for Telegraf agents that still post to
      192.168.0.155, and repoint them at North. With its Redis down they are
      probably losing data already.
   2. In its checkout directory, run
      `docker compose -f docker-compose-agent.yml down`, or the same command
      with whichever file it was started from.
   3. Remove its images and volumes. `docker image prune -a` keeps the
      scanner's image, because it is in use.
   4. Delete the old checkout a week later.
   5. Optionally lower CT 106 to 1 GB of RAM to give memory back to `pve`.
9. In a follow-up PR, remove `docker-compose-agent.yml` from the repo: nothing
   else uses it, and it cannot work against Postgres.

Rollback at any step: clear the subnet's `remote_scanner` field, and the main
finder takes the subnet back with the tunnel limits still set.

### 7. Tests

- **Backend** (pytest, 95% coverage gate, real Redis and Postgres like the
  existing tests):
  - the `scanner.py` move leaves the finder tests green
  - auth: no key, wrong key, another scanner's key, env unset (404)
  - rejected without echoing input: unassigned subnet (403), IP outside the
    subnet, oversized or malformed payload
  - happy path: hosts are created or updated, and `open_ports` is queued with
    the scan's timestamp and `agent_name` set to the scanner's name
  - `bulk_insert` keeps an `agent_name` that is already set, and still fills
    it in when it is missing
  - a superseded result is dropped
  - config returns only assigned, non-`do_not_scan` subnets and records the
    heartbeat
  - the finder skips assigned subnets
  - `problems()` covers offline, overdue and none
  - **the first remote scan over today's South records creates no
    duplicates.** Those hosts are keyed by IP, because nmap saw no MACs through
    the tunnel, but CT 106 is on both /24s at layer 2 and will see every real
    MAC. `reconcile_hosts` should fall through to the IP match and keep the
    existing keys, and a test must prove it. Re-keying South hosts to their
    MACs would be a separate decision, because Telegraf configs carry the key.
- **`remote_scanner.py`** (nmap and HTTP mocked): it uploads, retries, keeps
  only the newest pending result, and keeps running on its cached config while
  the server is down.
- **Frontend**: lint, plus a unit test for the new field. Manual: the dev stack
  with a scanner container pointed at it.

### 8. Size

About 1,000-1,200 lines including about 450 lines of tests:

| Part | Lines |
|---|---|
| `scanner.py` (moved from `finder.py`) | ~150 |
| `remote_scan.py` and its routes | ~250 |
| `remote_scanner.py` | ~200 |
| Finder skip, watcher hook, `bulk_insert` tag | ~35 |
| Frontend | ~80 |
| Dockerfile, lock file, compose | ~60 |
| README and CLAUDE.md | short |

That is one PR and roughly 1-2 days of agent work, plus the switch-over on
CT 106. Removing `docker-compose-agent.yml` is a separate small follow-up.

## Alternatives considered

- **The scanner posts `open_ports` straight to `/api/metrics/` with
  `TELEGRAF_KEY`.** No new endpoint, but new hosts and IP changes would never
  be recorded, so discovery at South would stop.
- **A full Labyrinth stack at South, synced to North.** Much heavier, and it
  creates two sources of truth.
- **The scanner writes to North's Postgres over the tunnel**, as lighthouse
  did with Mongo. That puts database credentials at South, skips validation,
  and spends the connection budget.

## Open questions for the owner

1. ~~What is "lighthouse"?~~ **Answered**: the 2022 headless-agent mode; see
   "Prior art: lighthouse".
2. ~~Which LXC at South, and on which VLAN(s)?~~ **Answered**: CT 106, on
   192.168.0.155/22, so both /24s are local layer 2; see section 6.
3. Which URL should the scanner use: the tunnel (internal name, Caddy internal
   CA) or the public domain?
4. Once the scan runs locally, should South's 10 pps / top-1000 caps go, so
   South gets full `-p-` scans like North? Recommended after a day of trial.
5. Are the alert thresholds right (offline after 15 min as an error, overdue
   after 3 h as a warning)? Should per-host stale-port alerts be held while
   Remote Scanner Offline is firing?
6. Only South for now, or other remote sites later? Multiple scanners already
   work through the `name=key` pairs.
