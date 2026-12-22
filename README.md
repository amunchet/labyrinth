[![Labyrinth Tests](https://github.com/amunchet/labyrinth/actions/workflows/push.yml/badge.svg)](https://github.com/amunchet/labyrinth/actions/workflows/push.yml)

<img src="frontend/labyrinth/public/logo.png" height="100" alt="Labyrinth Logo" />

# Labyrinth
The beautiful network analyzer, mapper, and monitor.

<img src="frontend/labyrinth/public/img/screenshot.png"  alt="Labyrinth Screenshot" />


## Install
1. `sudo bash install.sh` - this will walk you through the setup needed for Auth0 plus the Caddy/Cloudflare DNS certificate configuration.
2.  Have your public domain name and a Cloudflare API token ready for the Caddy ACME DNS challenge setup.
    - Your domain must already be added to Cloudflare and using Cloudflare DNS.
    - In Cloudflare, open **My Profile** -> **API Tokens**.
    - Click **Create Token**.
    - Start from the **Edit zone DNS** template, or create a custom token with:
      - **Zone** -> **DNS** -> **Edit**
      - **Zone** -> **Zone** -> **Read**
    - Under **Zone Resources**, limit the token to your specific domain if possible.
    - Continue through the summary and click **Create Token**.
    - Copy the token immediately; Cloudflare only shows the full value once.
    - Paste that token when `install.sh` asks for the Cloudflare API token for the DNS challenge.
3.  If you are running docker as non-root, then remove the top section from `install.sh` and re-run.

## Locations, Maps and Racks
The **Locations** page tracks where everything physically is, across buildings and sites:
- **Locations** are buildings or sites, each with optional racks (name and height in U).
- **Devices** are hosts with optional inventory fields: type (server, VM/LXC, PC, switch, AP, wireless bridge, PLC, camera, ...), location, rack position, vendor/model/serial and an *uplink* to the device they connect up to (with a link type such as fiber or wireless). Devices without an IP, like unmanaged switches or patch panels, can be added too - they are labelled, not monitored.
- A device's location is its own, else that of the Proxmox node it runs on (VMs/LXCs), else that of the UniFi site it is seen at, else that of its subnet - so giving a subnet a location (click the subnet on the Dashboard) places all of its hosts at once.
- **Maps** are floor plans: upload an image, then drag devices onto it. Each marker shows live status, and uplinks between placed devices are drawn, so building-to-building bridges and fiber show up on a site map. A location without a floor plan automatically shows a board of all its devices. The default map is shown on the Home page.
- **Racks** show each rack's devices by U position (drag to rack/move them), and the Proxmox VMs and containers running on each server.

Anything with an IP is pinged every minute (or TCP-checked, if the host has a *Check TCP Port*, e.g. `80` for a web-controlled PLC), so its status shows on maps right away; only hosts set to *Monitor* raise alerts. The same inventory is available to AI agents through the MCP server (see `backend/ai/mcp/README.md`).

## UniFi
The **UniFi** page connects Labyrinth to UniFi consoles (Dream Machine, Cloud Gateway, Cloud Key, NVR) and self-hosted Network applications. Every minute each one is asked for its sites' devices, what is plugged into every switch port, and its Protect cameras:
- **Sites -> locations.** Each UniFi site maps to a Labyrinth location (renaming the location carries over; deleting it unmaps the site). UniFi's switches, gateways, access points and cameras are added to the inventory (turn off *Add its devices and cameras to the inventory* to manage them by hand), and every device seen at a site takes its location unless it has its own.
- **Switch ports and racks.** A device's card shows the switch and port it is plugged into, and a switch's card shows all its ports and what is on each. On the **Racks** tab, devices plugged into a racked switch are suggested for that rack, at the nearest free slot below the switch (above it once below is full), one click (or *Place all*) to accept. Devices that share a port (a hypervisor's VMs, a desk switch), ones that live elsewhere by type (PCs, phones, cameras, APs) and UniFi's own switches (downstream ones are mostly in other closets) are not suggested - rack those by hand. Maps draw a device's UniFi uplink when it has none of its own.
- **Offline devices** raise a *UniFi Device Offline* alert (error) - one per outage: a device behind another offline device is counted in that one's alert ("14 device(s) connect through it") instead of raising its own. A controller that stops answering raises *UniFi Controller Unreachable* and keeps showing its last results.
- **Protect cameras** (light monitoring): each camera's connection state, IP and switch port; a disconnected camera raises a *UniFi Camera Offline* warning.

Sign in with an **API key** (UniFi Network -> Settings -> Control Plane -> Integrations) or a **local account** with the View Only role (Admins & Users; also the only option for a self-hosted Network application). Switch ports come from the Network application's own API - its official Integration API says which switch a client is on but not the port - and not every UniFi OS version accepts API keys there; if the device list answers *HTTP 401* to a key, use a local account. Its session is kept between runs, and a refused login pauses retries for five minutes, as UniFi OS rate-limits logins. Wired clients that disconnect are remembered at their last switch port for `UNIFI_CLIENT_MEMORY_DAYS` (default 30), so a powered-off server still shows where it is cabled. Saved API keys and passwords are only reused at the address they were entered for: changing a controller's URL asks for them again.

## Alerts and notification backoff
Failing service checks on monitored hosts, monitored hosts that stop answering, and offline UniFi devices and cameras are sent to Alertmanager, which delivers them through the receivers in `alertmanager.yml` (Slack, email, ...). The Proxmox disk space and EC2 unmatched-instance checks email their own hourly digests.

So a long-running problem doesn't bury everything else, repeat notifications back off exponentially (**Settings -> Notifications**):
- A new problem notifies right away. The first reminder follows after *First reminder after* (default 60 minutes), and each gap after that is *Multiplier* times longer (default 2), up to *Longest gap* (default 24 hours) - so reminders 1h, 3h, 7h, 15h and 31h after the first notification, then daily.
- A problem that clears and later comes back counts as new again.
- Between reminders, Labyrinth mutes the alert with an Alertmanager silence (created by *Labyrinth*, visible and expirable in the Alertmanager UI). The alert itself stays active, so the Alerts page still lists it (as *suppressed*).
- The digest emails go out whenever any issue in them is new or due a reminder, and always list every current issue.
- Alertmanager's `repeat_interval` is still the shortest gap between repeats, so keep it at or below *First reminder after*.

## Lines and cameras
**Settings -> Lines & cameras** tells people, within minutes, that an internet line or a camera is down: one message when it has been down for 5 minutes, one more when it is back, and no reminders. Messages go out as a short email of their own (to the hourly AI summary's recipients, unless others are entered) and through Alertmanager (Slack), whatever else is alerting. Three kinds of source are read every minute:
- **OPNsense router**: its own line test. A line is down when the router says so or it has no address; one the router does not test is reported as *can't tell*, never as fine. IPv6 lines are left out unless ticked.
- **UniFi Protect**: the cameras of a controller from the UniFi page, which then leaves alerting them, and that controller not answering, to this page.
- **Kremlin**: a camera without a new picture for 10 minutes. When most cameras stop together it is one message, and its token's end is announced a week ahead.

A source that does not answer is a message of its own ("I can't see the router"), and what it watches stays as last known. Everything found in one run is one email. Mail that can't be sent is retried every minute; an outage that ended meanwhile is then told as "was down from ... to ...". Give lines and cameras names of their own there, and untick the ones not in use. *Check now* asks every source and sends nothing. The page also explains how to make a read-only router key and a Kremlin token; both are only reused at the address they were entered for.

## Deploying to Proxmox guests
**Deploy → Deploy to Proxmox Guests** runs an action inside any running VM or LXC without SSH access to the guests themselves: Ansible connects only to the Proxmox hypervisors, then reaches LXCs through `pct exec` and VMs through the QEMU guest agent (`qm guest exec`, so the agent must be installed and allow `guest-exec`). Actions are *install and configure Telegraf* (installs Telegraf from the fingerprint-verified InfluxData repo, pushes the guest's own saved config - the one for its matching Labyrinth host's IP - and schedules `telegraf --once` from cron, as the SSH deploy does), *apt update and upgrade*, or a custom shell script. Debian/Ubuntu guests only. The work lives in `backend/proxmox_deploy/` and the `/proxmox_deploy/` route.

The hypervisor logins are root access to every guest, so they only ever live in an Ansible Vault file, encrypted offline (`ansible-vault create proxmox-root.yml`) and uploaded like any other become file. It is decrypted by Ansible only for the run, with the vault password typed on the Deploy page:

```yaml
proxmox_nodes:
  north:                # cluster name, as configured in Labyrinth
    pve3:               # node name, as Proxmox reports it
      ansible_host: 192.168.9.103
      ansible_user: root          # optional, default root; others use sudo
      ansible_password: "..."
      ssh_host_key: "ssh-ed25519 AAAA..."   # /etc/ssh/ssh_host_ed25519_key.pub on the node
```

`ssh_host_key` is required: connections use strict host key checking against it, so the root password is never sent to a host that isn't the real hypervisor (a wrong or unusable key fails with Ansible's "Host Key checking is enabled" error). A run fails before touching any guest if a targeted node is missing from the file. The Telegraf config and passwords are kept out of the run log; one guest failing doesn't stop the others, and the run ends listing every failed guest. This route is deliberately not exposed through the MCP server.

### Running ordinary playbooks on the hypervisors
The same file logs in to the Proxmox nodes themselves for any other playbook, so there is only one set of hypervisor credentials to keep. Pick it as the become file and set **Vault format** to *Proxmox* - on the Deploy page, on a Prepared Deployment, or with `vault_format: proxmox` when an agent stages one (deploy links carry it as `&vault_format=proxmox`). The default *Standard* format is the usual one, with `ansible_user`/`ansible_ssh_pass` at the top of the file.

In the Proxmox format each target host logs in with the `proxmox_nodes` entry whose `ansible_host` is that host's address: its `ansible_user` (default root), `ansible_password`, and `ansible_become_password` if it has one, with the same strict `ssh_host_key` check. Root logins escalate with `su`, since Proxmox ships without sudo. The run checks every target first and connects to nothing if any has no complete entry. The vault a playbook was last saved with (its `vars_files`) is ignored for the run, so the chosen file always wins. A run can read every login in the vault, not just its targets', so review an agent's playbook before deploying it this way.

## Upgrading an existing install

`install.sh` copies `caddy/Caddyfile.sample` to `caddy/Caddyfile` only if that file does not already exist, so an existing deployment keeps its own Caddyfile.  To pick up the Go metrics ingest service, add the nested `handle` blocks from `caddy/Caddyfile.sample` to your `caddy/Caddyfile`:

```
handle_path /api/* {
	@telegraf_ingest {
		method POST
		path /metrics /metrics/
	}
	handle @telegraf_ingest {
		reverse_proxy metrics:9000
	}

	handle {
		reverse_proxy backend:7000
	}
}
```

Then `docker-compose -f docker-compose-production.yml up --build -d`.  Until that edit is made, Telegraf ingest keeps going to the Flask backend and nothing breaks - it is just still slow.

## Redis notes
Redis is also going to be used a write cache for incoming metrics.  This way, the load on the metric database server will be greatly reduced.  We can tune the time to write the metrics as well.

Telegraf ingest itself is served by `metrics-go`, a small Go service that turns a whole agent batch into a single pipelined Redis write.  It also keeps per-client request/metric counters, shown in each host's settings modal, so a host that is sending far more than its share is easy to spot.  See `metrics-go/README.md`.

## Database Notes

**These are historical dev notes about the original MongoDB implementation.**
PostgreSQL/TimescaleDB is now the default database backend (MongoDB remains
available as a fallback) - see `MONGO_MIGRATION.md` for the current
architecture. The notes below are kept because they document the "Attempt 1"
Atlas Trigger, which lives entirely in MongoDB Atlas's control plane and
needs to be manually disabled by anyone cutting an existing deployment over
- see `MONGO_MIGRATION.md`'s decommissioning checklist.

### Attempt 2
I'm converting the Mongo databsae to a timeseries.  This involved the following Python code:

```
db.create_collection(collection, timeseries={ 'timeField': 'timestamp', "metaField" : "metadata"})
```

I will also resume sending metrics directly to the second table.  I'll have to set up TTL at a later date (through the Mongo Shell NOT python):
```
use labyrinth

db.runCommand({
   collMod: "metrics",
   expireAfterSeconds: 2419201
})
```

### Indexes
I did a compound index of `tags.labyrinth_name`, `tags.host`, `tags.ip`, `tags.mac` - seemed to work very well.

I also added a `timestamp`, -1 index to help with the graphs.  NOTE: This didn't end up doing anything.


### Attempt 1
Labyrinth is depending on a Mongo Database trigger to move metrics from `metrics-latest` to `metrics` collection.  

Here is the trigger's javascript code (I'm personally running it at 15 minute intervals):
```
exports = async function() {
  /*
    A Scheduled Trigger will always call a function without arguments.
    Documentation on Triggers: https://www.mongodb.com/docs/atlas/app-services/triggers/overview/

    Functions run by Triggers are run as System users and have full access to Services, Functions, and MongoDB Data.

    Access a mongodb service:
    const collection = context.services.get(<SERVICE_NAME>).db("db_name").collection("coll_name");
    const doc = collection.findOne({ name: "mongodb" });

    Note: In Atlas Triggers, the service name is defaulted to the cluster name.

    Call other named functions if they are defined in your application:
    const result = context.functions.execute("function_name", arg1, arg2);

    Access the default http client and execute a GET request:
    const response = context.http.get({ url: <URL> })

    Learn more about http client here: https://www.mongodb.com/docs/atlas/app-services/functions/context/#std-label-context-http
  */
  const mongodb = context.services.get("XXXXXX"); // Company name
  const metrics_current  = mongodb.db("labyrinth").collection("metrics-latest");
  
  
  return await metrics_current.aggregate([{"$project" : { "_id" : 0 }}, {"$merge" : "metrics"}]).toArray()
};


```





## FAQ
### 1.  Aren't you reinventing the wheel?
Sure - to some extent.  Labyrinth is built upon very solid projects: NMap, Ansible, and Telegraf.  

However, Labyrinth does some things better than other popular projects: 
- Labyrinth looks good.  Yes, you can use Grafana to make pretty good dashboards, but I want something that's naturally nice looking and simple.  Grafana dashboards are endlessly customizable, and by that virtue - never completed.  Grafana also struggles a little with multi-host displays - I wasn't able to make it look *quite* like I wanted.

- Labyrinth has better autodiscovery: port scanning.  Projects like Prometheus have auto discovery, but they are very cloud-centric.  Labyrinth fits best in a on-prem or hybrid situation, with many different kinds of clients joining and leaving.  TCP/UDP are some of the fundamental protocols: if you can't communicate over them, something's probably wrong.  Furthermore, Labyrinth wants to know if something unexpected has happened: a port being openend or closed, a new client that wasn't supposed to be in that subnet, etc.

- Labyrinth has simple management.  By using Ansible and Telegraf, it's very easy to provision from the web interface.  Don't want to do that?  No problem - the ports based nature of Labyrinth can give a good idea of network status without an agent.

- Labyrinth is easy.  Start it up as a docker, use the web interface, done - up and running in minutes.  If you want to get into Telegraf configuration files, you're able to do that.

### 2.  What does Labyrinth NOT do well?
Labyrinth is meant for hybrid, dynamic, check based network management.  For homogenous services or full cloud offerings, there are tons of better projects: Prometheus, ELK stack, Sensu Go, etc.  

Labyrinth also isn't built with metric analysis or time-series in mind - you can do them, but there are tons of better tools out there: Graylog, ELK, etc.

Labyrinth is built for smaller to midsize networks - I simply don't know how it works on large networks, since I'm building to solve my problem.

### 3.  Who is Labyrinth made for?
Labyrinth is for whatever poor sysadmin has a small to midsize network they can't keep up with - and they just want something easy and pretty to occasionally look at.  Whether that's a homelab admin or a one-man devops band, Labyrinth is here to help.

### 4.  Can you use it with Kubernetes?
You probably can use Labyrinth for K8, but there are plenty of better, specialized tools that you should probably use instead.

## Development
Start a development docker-compose stack with the following commands:
- `docker-compose -f docker-compose-development.yml up --build -d`
- Port `8100` will be the Vue frontend server.  Go there to start up the development server.
- Once the Vue frontend server has been started, navigate to `:8101` to see the live frontend.
- Certificates: Caddy uses an internal development CA on `https://localhost:7210`. Your browser may prompt you to accept the local certificate before the frontend can talk to the backend cleanly.

# TODO
- Documentation on setting up Auth0 for the system.  Also notes on how to disable using auth (can just have it as an ENV variable in the docker compose)

# Other Wonderful Projects
- https://github.com/SabyasachiRana/WebMap - although this project is pretty quiet currently, this had lots of good ideas.  I just wish it was more of a network management tool than just scanning.
- Prometheus
- Sensu Go
- etc.
