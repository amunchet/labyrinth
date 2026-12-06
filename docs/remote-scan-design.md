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

A small `remote-scanner` container on a South LXC runs **the finder's own scan
code** against the subnets assigned to it, over the local LAN, and POSTs each
subnet's raw results to the main server. The server then does exactly what the
finder does today with them: it reconciles the host records and records the
`open_ports` metric. The main finder skips every subnet that has a remote
scanner assigned. Only a few KB per scan cross the tunnel, not millions of
probes.

```
South LXC                                        North (main Labyrinth)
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
- **"Lighthouse"** is not in this repo, its history, or the owner's GitHub
  repos. This design assumes it means "an agent at a remote site pushes to the
  main server over HTTPS with a pre-shared key", which is the Telegraf pattern
  (see open question 1).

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
  images. The backend image carries Ansible, Telegraf, database drivers and the
  whole API, and the South box should hold nothing that can reach the
  database. Both images build from the same repo and the same `scanner.py`,
  so the two scanners can't drift apart.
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

### 6. Packaging and deployment at South

- `docker-compose-remote-scanner.yml` at the repo root defines one service:
  `network_mode: host` (so nmap sees the LAN directly and gets real MAC
  addresses on the LXC's own VLAN), `cap_add: [NET_RAW, NET_ADMIN]` for the
  ICMP sweep, `restart: always`, a small volume for the cached config and
  pending results, and the `.env` above.
- The LXC: Debian or Ubuntu with Docker (`nesting=1`, plus `keyctl=1` if
  unprivileged); 1 vCPU and 512 MB are plenty. It must reach both South /24s
  and reach the main server over HTTPS. Going through the tunnel is fine,
  because uploads are KB, not probes.
- Install: clone the repo, fill in `.env`, then
  `docker compose -f docker-compose-remote-scanner.yml up -d --build`. To
  update: `git pull` and rebuild, or later an Ansible playbook through
  Conversations.
- Rollout:
  1. Ship the server side. It does nothing until a subnet is assigned.
  2. Set `REMOTE_SCAN_KEYS` on the backend and start the scanner.
  3. Assign only `192.168.1` and compare its hosts and ports with the finder's
     last results for a day.
  4. Assign `192.168.0`.
  5. Decide whether to lift the 10 pps / top-1000 limits (question 4).

### 7. Tests

- **Backend** (pytest, 95% coverage gate, real Redis and Postgres like the
  existing tests):
  - the `scanner.py` move leaves the finder tests green
  - auth: no key, wrong key, another scanner's key, env unset (404)
  - rejected without echoing input: unassigned subnet (403), IP outside the
    subnet, oversized or malformed payload
  - happy path: hosts are created or updated, and `open_ports` is queued with
    the scan's timestamp
  - a superseded result is dropped
  - config returns only assigned, non-`do_not_scan` subnets and records the
    heartbeat
  - the finder skips assigned subnets
  - `problems()` covers offline, overdue and none
  - **the first remote scan over today's South records creates no
    duplicates.** Those hosts are keyed by IP, because nmap saw no MACs through
    the tunnel, but the local scan will see real MACs. `reconcile_hosts` should
    fall through to the IP match and keep the existing keys; a test must prove
    it.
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
| Finder skip and watcher hook | ~30 |
| Frontend | ~80 |
| Dockerfile, lock file, compose | ~60 |
| README and CLAUDE.md | short |

That is one PR and roughly 1-2 days of agent work, plus setting up the South
LXC.

## Alternatives considered

- **The scanner posts `open_ports` straight to `/api/metrics/` with
  `TELEGRAF_KEY`.** No new endpoint, but new hosts and IP changes would never
  be recorded, so discovery at South would stop.
- **A full Labyrinth stack at South, synced to North.** Much heavier, and it
  creates two sources of truth.
- **The scanner writes to North's Postgres over the tunnel.** That puts
  database credentials at South, skips validation, and spends the connection
  budget.

## Open questions for the owner

1. What is "lighthouse"? If it has a protocol or token scheme worth copying,
   the design can follow it. This design assumes a Telegraf-style push.
2. Which LXC at South, and on which VLAN(s)? A leg on both /24s gives real MACs
   for both; otherwise one subnet is routed and keyed by IP as now.
3. Which URL should the scanner use: the tunnel (internal name, Caddy internal
   CA) or the public domain?
4. Once the scan runs locally, should South's 10 pps / top-1000 caps go, so
   South gets full `-p-` scans like North? Recommended after a day of trial.
5. Are the alert thresholds right (offline after 15 min as an error, overdue
   after 3 h as a warning)? Should per-host stale-port alerts be held while
   Remote Scanner Offline is firing?
6. Only South for now, or other remote sites later? Multiple scanners already
   work through the `name=key` pairs.
