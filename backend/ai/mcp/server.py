"""
Labyrinth MCP server

Exposes tools to manage hosts and services via the existing Flask backend
functions (accessed through unwrap to bypass auth decorators for internal use).
Intended to run as a separate process/container alongside the backend.
"""

import asyncio
import json
import os
import sys
import inspect
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import dotenv_values

# Make backend modules importable when running from backend/ai/mcp
BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.append(str(BACKEND_ROOT))

# common/auth.py's bare load_dotenv() reads the working directory, which is
# /app in this container rather than /app/backend, so backend/.env never gets
# loaded here.  Pull it in explicitly, before anything downstream reads the
# environment.  A plain load_dotenv() would not be enough: it leaves any
# variable that is already set, and compose substitutes an unset ${MCP_KEY} as
# an empty string rather than omitting it, so blank is treated as absent.
for _name, _value in (dotenv_values(BACKEND_ROOT / ".env") or {}).items():
    if _value and not (os.environ.get(_name) or "").strip():
        os.environ[_name] = _value

from ai.mcp.client import LabyrinthClient  # type: ignore

from ai.mcp.auth import (  # type: ignore
    PreSharedKeyMiddleware,
    get_host_allowlists,
    get_mcp_key,
)

try:
    from mcp.server.fastmcp import Context, FastMCP as _FastMCP, Image as MCPImage
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "Unable to import FastMCP from `mcp.server.fastmcp` "
        f"({exc}). Install the official SDK with `pip install 'mcp<2'` - "
        "mcp 2.x renamed FastMCP to MCPServer and moved the module."
    ) from exc


def transport_security():
    """
    Decide the SDK's DNS-rebinding policy instead of inheriting its default.

    FastMCP turns that protection on by itself whenever its own settings.host
    is a loopback address, and ours is: the bind address in MCP_HOST goes to
    uvicorn, which FastMCP knows nothing about, so its host stays at the
    "127.0.0.1" default.  Left alone it answers 421 "Invalid Host header" to
    every request whose Host is not 127.0.0.1 or localhost - which is every
    request arriving through Caddy under a real domain.

    That check guards unauthenticated servers bound to loopback against
    malicious pages in the user's browser.  This one is reachable on purpose
    and guarded by MCP_KEY, so the check is off unless an operator pins an
    allowlist through MCP_ALLOWED_HOSTS (entries may use `host:*` for any
    port).  Passing settings explicitly also suppresses the auto-enable, so
    the policy no longer depends on what MCP_HOST happens to be.
    """
    hosts, origins = get_host_allowlists()
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


client = LabyrinthClient()
app = _FastMCP("labyrinth-mcp", transport_security=transport_security())

# Every client call blocks on Postgres/Redis.  Awaited inline, one slow call
# (an unindexed metrics read ran for minutes) froze the event loop and every
# other request with it.  Run them on threads, capped at the per-process DB
# pool size: ThreadedConnectionPool raises rather than waits when exhausted.
_db_slots = asyncio.Semaphore(int(os.environ.get("POSTGRES_POOL_MAX") or 2))


async def _blocking(fn, *args, **kwargs):
    """Run a blocking client call off the event loop."""
    async with _db_slots:
        return await asyncio.to_thread(fn, *args, **kwargs)


def _armada_callback(ctx: Context) -> str:
    """This Armada session's callback URL, or blank outside Armada (validated where it is saved)."""
    request = ctx.request_context.request
    return request.headers.get("x-armada-callback", "").strip() if request else ""


@app.tool()
async def mcp_list_hosts() -> List[Dict[str, Any]]:
    """List all hosts in Labyrinth."""
    return await _blocking(client.list_hosts)


@app.tool()
async def mcp_get_host(host_key: str) -> Dict[str, Any]:
    """Fetch a single host by MAC, IP or (unambiguous) hostname."""
    host = await _blocking(client.get_host, host_key)
    if not host:
        raise ValueError("Host not found")
    return host


@app.tool()
async def mcp_create_or_update_host(host_json: str) -> str:
    """
    Create or update a host/device (replaces the whole record; use
    mcp_set_device_inventory to change only location/rack/type fields).
    Provide a JSON object string. `mac` is the key: omit it to key the device
    by IP, or for IP-less devices (e.g. an unmanaged switch) to generate one.
    Optional inventory fields: device_type, location, rack, rack_unit,
    rack_height, vendor, model, serial, uplink (another device's key),
    link_type, proxmox_node, proxmox_vmid.
    """
    host = json.loads(host_json)
    return await _blocking(client.create_or_update_host, host)


@app.tool()
async def mcp_delete_host(host_key: str) -> str:
    """Delete a host/device by key/MAC or IP; uplinks to it and its map placements are dropped."""
    return await _blocking(client.delete_host, host_key)


@app.tool()
async def mcp_list_tags() -> List[str]:
    """List every tag in use across hosts."""
    return await _blocking(client.list_tags)


@app.tool()
async def mcp_list_hosts_by_tag(tag: str) -> List[Dict[str, Any]]:
    """Hosts carrying a tag, or a service of that name (case-insensitive)."""
    return await _blocking(client.list_hosts_by_tag, tag)


@app.tool()
async def mcp_set_host_tags(host_key: str, tags: str) -> Dict[str, Any]:
    """Replace a host's tags with a comma-separated list (blank clears them)."""
    return await _blocking(client.set_host_tags, host_key, tags)


@app.tool()
async def mcp_set_service_level(
    host_key: str, service: str, level: str = ""
) -> Dict[str, Any]:
    """
    Override how a failing service on one host is reported: "warning" or
    "error"; blank clears the override.
    """
    return await _blocking(client.set_service_level, host_key, service, level)


@app.tool()
async def mcp_add_service_to_host(host_key: str, service_name: str) -> Dict[str, Any]:
    """Attach a service (display_name) to a host."""
    return await _blocking(client.add_service_to_host, host_key, service_name)


@app.tool()
async def mcp_remove_service_from_host(
    host_key: str, service_name: str
) -> Dict[str, Any]:
    """Remove a service from a host."""
    return await _blocking(client.remove_service_from_host, host_key, service_name)


@app.tool()
async def mcp_replace_host_services(
    host_key: str, services_json: str
) -> Dict[str, Any]:
    """Replace the full services list for a host. Provide a JSON array string."""
    services = json.loads(services_json)
    if not isinstance(services, list):
        raise ValueError("services_json must decode to a list")
    return await _blocking(client.update_host_services, host_key, services)


@app.tool()
async def mcp_list_services(include_full: bool = False) -> List[Any]:
    """List services. Set include_full=true for full records."""
    return await _blocking(client.list_services, include_full=include_full)


@app.tool()
async def mcp_create_or_update_service(service_json: str) -> str:
    """Create or update a service definition. Provide a JSON object string."""
    service = json.loads(service_json)
    return await _blocking(client.create_or_update_service, service)


@app.tool()
async def mcp_get_service(name: str) -> Dict[str, Any]:
    """Full definition of one service by display name."""
    return await _blocking(client.get_service, name)


@app.tool()
async def mcp_get_metric_counts(host_key: str) -> Dict[str, Any]:
    """Telegraf ingest counters for a host: requests and metrics sent, plus the last hour per minute."""
    return await _blocking(client.get_metric_counts, host_key)


@app.tool()
async def mcp_list_subnets() -> List[str]:
    """List subnet prefixes (e.g. 192.168.1)."""
    return await _blocking(client.list_subnets)


@app.tool()
async def mcp_get_subnet(subnet: str) -> Dict[str, Any]:
    """One subnet's settings (origin, links, location, colors, ...)."""
    return await _blocking(client.get_subnet, subnet)


@app.tool()
async def mcp_save_subnet(subnet_json: str) -> Dict[str, Any]:
    """
    Create or update a subnet. JSON with "subnet" (prefix, e.g. 192.168.1) plus
    any fields to set, e.g. "location"; fields left out keep their values.
    """
    return await _blocking(client.save_subnet, json.loads(subnet_json))


@app.tool()
async def mcp_delete_subnet(subnet: str) -> str:
    """Delete a subnet record. Its hosts are not deleted."""
    return await _blocking(client.delete_subnet, subnet)


@app.tool()
async def mcp_list_groups(subnet: str) -> List[Dict[str, Any]]:
    """A subnet's host groups, each with its members' IPs."""
    return await _blocking(client.list_groups, subnet)


@app.tool()
async def mcp_update_group(
    subnet: str,
    group: str,
    new_name: str = "",
    monitor: Optional[bool] = None,
    icon: str = "",
    add_service: str = "",
    remove_service: str = "",
) -> Dict[str, Any]:
    """
    Change every host in a subnet's group at once: rename the group, turn
    monitoring on/off, set the icon, or add/remove a service.
    """
    return await _blocking(
        client.update_group,
        subnet,
        group,
        new_name,
        monitor,
        icon,
        add_service,
        remove_service,
    )


@app.tool()
async def mcp_read_metrics(
    host_key: str, service: str = "", count: int = 50
) -> List[Dict[str, Any]]:
    """
    Read latest metrics for a host (optionally filtered by service).

    serve.read_metrics returns a JSON array, and FastMCP builds this tool's
    output schema from the return annotation and validates against it - so
    declaring a dict here failed every call, empty result included, with
    "Input should be a valid dictionary".
    """
    return await _blocking(client.get_metrics, host_key, service, count)


@app.tool()
async def mcp_list_locations() -> List[Dict[str, Any]]:
    """List locations (sites/buildings), each with its racks."""
    return await _blocking(client.list_locations)


@app.tool()
async def mcp_save_location(location_json: str) -> Dict[str, Any]:
    """
    Create or update a location. JSON: {"name", "address", "notes",
    "racks": [{"name", "units"}]}. To update or rename, include its "_id"
    (from mcp_list_locations) and send the full rack list; a rack sent with
    "previous_name" was renamed and keeps its devices, and devices in racks
    left out are un-racked.
    """
    return await _blocking(client.save_location, json.loads(location_json))


@app.tool()
async def mcp_delete_location(name: str) -> str:
    """Delete a location by name. Its devices, subnets and maps become unassigned, not deleted."""
    return await _blocking(client.delete_location, name)


@app.tool()
async def mcp_get_inventory(
    location: str = "", device_type: str = "", status: str = ""
) -> Dict[str, Any]:
    """
    Devices with live status, plus locations and the Proxmox node -> VM/LXC tree.
    Filters (optional): location (effective location name), device_type (server,
    vm, lxc, pc, laptop, switch, router, firewall, ap, bridge, plc, iot, camera,
    printer, phone, ups, storage, patch-panel, other) and status (up, down,
    error, warning, unknown, none = no IP/label only). A device's location is
    explicit, else inherited from its Proxmox node, else from the UniFi site it
    is seen at, else from its subnet. `unifi` is what UniFi knows of it (state,
    the switch and port it is plugged into); `effective_uplink` is its own
    uplink, else that switch or access point.
    """
    return await _blocking(client.get_inventory, location, device_type, status)


@app.tool()
async def mcp_set_device_inventory(host_key: str, fields_json: str) -> Dict[str, Any]:
    """
    Update only the inventory fields of a device (by key/MAC or IP), e.g.
    {"location": "Plant", "rack": "Rack A", "rack_unit": 10, "rack_height": 2,
    "device_type": "server", "uplink": "<switch key>", "link_type": "fiber"}.
    Blank values clear a field; the location, rack and uplink must exist.
    """
    return await _blocking(
        client.set_device_inventory, host_key, json.loads(fields_json)
    )


@app.tool()
async def mcp_check_device(host_key: str) -> Dict[str, Any]:
    """Ping (or TCP-check, if the device has a check port) a device now and record the result."""
    return await _blocking(client.check_device, host_key)


@app.tool()
async def mcp_list_maps(location: str = "") -> List[Dict[str, Any]]:
    """
    List location maps (floor plans with placed devices), optionally for one
    location. "legacy" maps come from the old editor and have no placements yet.
    """
    return await _blocking(client.list_maps, location)


@app.tool()
async def mcp_get_map(name: str) -> Dict[str, Any]:
    """
    One map with its placements: {key, x, y, device}, x/y being percent of
    the image's width/height from its top-left corner.
    """
    return await _blocking(client.get_map, name)


@app.tool()
async def mcp_save_map(map_json: str) -> Dict[str, Any]:
    """
    Create or update a map. JSON: {"name", "location", "background_image"
    (from mcp_list_map_images), "default" (show on Home; only one map is),
    "placements": [{"key", "x", "y"}]}. Fields left out of an update keep
    their values; placements given replace them all (use mcp_place_devices to
    change a few). Include "previous_name" to rename.
    """
    return await _blocking(client.save_map, json.loads(map_json))


@app.tool()
async def mcp_place_devices(
    map_name: str, placements_json: str = "[]", remove: str = ""
) -> Dict[str, Any]:
    """
    Place or move devices on a map without touching the others.
    placements_json: [{"key": "<device key, MAC or IP>", "x": 0-100,
    "y": 0-100}], percent of the image from its top-left corner.  remove:
    comma-separated device keys/IPs to take off the map.
    """
    return await _blocking(
        client.place_devices,
        map_name,
        json.loads(placements_json),
        [x.strip() for x in remove.split(",") if x.strip()],
    )


@app.tool()
async def mcp_delete_map(name: str) -> str:
    """Delete a map. Its devices and image file are not affected."""
    return await _blocking(client.delete_map, name)


@app.tool()
async def mcp_list_map_images() -> List[str]:
    """List uploaded map/floor plan image files."""
    return await _blocking(client.list_map_images)


@app.tool()
async def mcp_get_map_image(name: str, max_size: int = 1600) -> MCPImage:
    """
    View an uploaded map image (JPEG, scaled to fit max_size pixels). Read it
    to work out where rooms and areas are before placing devices.
    """
    return MCPImage(
        data=await _blocking(client.get_map_image, name, max_size), format="jpeg"
    )


@app.tool()
async def mcp_list_alerts() -> List[Dict[str, Any]]:
    """Active Alertmanager alerts (labels, annotations, fingerprint, times)."""
    return await _blocking(client.list_alerts)


@app.tool()
async def mcp_resolve_alert(fingerprint: str) -> str:
    """Resolve an active alert by its fingerprint (from mcp_list_alerts)."""
    return await _blocking(client.resolve_alert, fingerprint)


@app.tool()
async def mcp_get_proxmox_disk_space(refresh: bool = False) -> Dict[str, Any]:
    """
    Disk, VM and LXC usage for every Proxmox cluster, from the cache unless
    refresh=true (a live query, which can take a while).
    """
    return await _blocking(client.get_proxmox_disk_space, refresh)


@app.tool()
async def mcp_get_proxmox_telegraf_check(stale_minutes: int = 15) -> Dict[str, Any]:
    """Which Proxmox VMs/LXCs map to a Labyrinth host that is reporting Telegraf metrics."""
    return await _blocking(client.get_proxmox_telegraf_check, stale_minutes)


@app.tool()
async def mcp_get_proxmox_graylog_check() -> Dict[str, Any]:
    """Which Proxmox VMs/LXCs are forwarding logs to Graylog (check_graylog)."""
    return await _blocking(client.get_proxmox_graylog_check)


@app.tool()
async def mcp_list_proxmox_clusters() -> List[Dict[str, Any]]:
    """Configured Proxmox clusters (without token secrets)."""
    return await _blocking(client.list_proxmox_clusters)


@app.tool()
async def mcp_get_ec2_instances() -> Dict[str, Any]:
    """EC2 instances across configured AWS accounts, with Labyrinth host matches."""
    return await _blocking(client.get_ec2_instances)


@app.tool()
async def mcp_get_unifi(
    refresh: bool = False, include_ports: bool = False
) -> Dict[str, Any]:
    """
    UniFi controllers with their sites' devices (state, IP, what each is
    plugged into, its clients and how much connects through it), Protect
    cameras, and current problems (offline devices/cameras, controllers not
    answering). Cached from the last minute unless refresh=true (a live poll).
    include_ports=true adds each switch's ports with what is plugged into them;
    `key` fields are the matching Labyrinth device keys.
    """
    return await _blocking(client.get_unifi, refresh, include_ports)


@app.tool()
async def mcp_list_playbooks() -> List[str]:
    """List saved Ansible playbooks (filenames) available on the Deploy page."""
    return await _blocking(client.list_files, "ansible")


@app.tool()
async def mcp_get_playbook(name: str) -> str:
    """Read the YAML contents of a saved Ansible playbook."""
    return await _blocking(client.get_playbook, name)


@app.tool()
async def mcp_list_become_files() -> List[str]:
    """List the vault-encrypted become/credential files a deployment can use."""
    return await _blocking(client.list_files, "become")


@app.tool()
async def mcp_prepare_deployment(
    hosts: str,
    playbook: str,
    ctx: Context,
    become_file: str = "",
    playbook_content: str = "",
    ssh_key: str = "",
    notes: str = "",
    conversation_id: str = "",
    vault_format: str = "standard",
) -> Dict[str, Any]:
    """
    Stage an Ansible deployment for a human and return a deep link to it.

    hosts: comma-separated IPs or MACs.  playbook: playbook name (without .yml).
    become_file: one of mcp_list_become_files, or blank to let the human pick.
    playbook_content: optional new playbook YAML, saved under `playbook` only
    when the human deploys.  It must use `hosts: all` (targets come from
    `hosts`, never the YAML), must not set vars_files or any password, and may
    not reuse the name of a playbook a human wrote (an earlier generated one is
    fine).  notes: what this does and why, shown to the human.
    conversation_id: the conversation this belongs to (from
    mcp_start_conversation); blank starts a new one.  vault_format: where
    become_file keeps its logins, `standard` (top-level ansible_user and
    ansible_ssh_pass) or `proxmox` (the proxmox_nodes file such as proxmox-root,
    for logging in to the hypervisors themselves: every host must be a node's
    ansible_host in it).  The human is alerted; nothing runs until they open
    deploy_url and enter the vault password.

    If armada_request is true, end your turn: Armada alerts the human and
    will type "[Armada] Request completed" into your session when they have
    answered, declined, closed the conversation, or a run they launched has
    finished.  Then call mcp_wait_for_response(conversation_id,
    timeout_seconds=0) to read what happened.  If it shows nothing new (the
    human pressed Done in Armada without acting in Labyrinth), tell the user
    and stop.  If armada_request is false, call mcp_wait_for_response as
    before.
    """
    return await _blocking(
        client.prepare_deployment,
        {
            "hosts": [x.strip() for x in hosts.split(",") if x.strip()],
            "playbook": playbook,
            "become_file": become_file,
            "playbook_content": playbook_content,
            "ssh_key": ssh_key,
            "notes": notes,
            "conversation_id": conversation_id,
            "vault_format": vault_format,
            "armada_callback": _armada_callback(ctx),
        },
    )


@app.tool()
async def mcp_get_deployment_request(request_id: str) -> Dict[str, Any]:
    """A staged deployment plus summaries (status, outcome, stats, failures) of runs launched from it."""
    return await _blocking(client.get_deployment_request, request_id)


@app.tool()
async def mcp_list_deployments(limit: int = 25) -> List[Dict[str, Any]]:
    """Recent Ansible runs, newest first, without logs."""
    return await _blocking(client.list_deployments, limit)


@app.tool()
async def mcp_get_deployment(job_id: str, log_tail: int = 200) -> Dict[str, Any]:
    """
    Full result of one Ansible run: status, outcome, per-host stats, failed tasks,
    and the last `log_tail` log lines (0 for all).  Running jobs include live logs.
    """
    return await _blocking(client.get_deployment, job_id, log_tail)


@app.tool()
async def mcp_start_conversation(
    title: str, ctx: Context, message: str = "", needs_response: bool = False
) -> Dict[str, Any]:
    """
    Open a conversation with the human: the recorded thread for one piece of
    work, shown under Conversations in Labyrinth.  Stage deployments into it
    (mcp_prepare_deployment with its conversation_id), talk with
    mcp_send_message, and take turns with mcp_wait_for_response.  An optional
    first message is posted at once; needs_response=true makes it a question
    that alerts the human.

    If armada_request is true, end your turn: Armada alerts the human and
    will type "[Armada] Request completed" into your session when they have
    answered, declined, closed the conversation, or a run they launched has
    finished.  Then call mcp_wait_for_response(conversation_id,
    timeout_seconds=0) to read what happened.  If it shows nothing new (the
    human pressed Done in Armada without acting in Labyrinth), tell the user
    and stop.  If armada_request is false, call mcp_wait_for_response as
    before.
    """
    return await _blocking(
        client.start_conversation,
        title,
        message,
        needs_response,
        _armada_callback(ctx),
    )


@app.tool()
async def mcp_send_message(
    conversation_id: str, text: str, ctx: Context, needs_response: bool = False
) -> Dict[str, Any]:
    """
    Post a message to a conversation.  needs_response=true makes it a question:
    the conversation is flagged as waiting on the human and they are alerted.

    If armada_request is true, end your turn: Armada alerts the human and
    will type "[Armada] Request completed" into your session when they have
    answered, declined, closed the conversation, or a run they launched has
    finished.  Then call mcp_wait_for_response(conversation_id,
    timeout_seconds=0) to read what happened.  If it shows nothing new (the
    human pressed Done in Armada without acting in Labyrinth), tell the user
    and stop.  If armada_request is false, call mcp_wait_for_response as
    before.
    """
    return await _blocking(
        client.send_message,
        conversation_id,
        text,
        needs_response,
        _armada_callback(ctx),
    )


# Seconds between checks while mcp_wait_for_response waits
WAIT_POLL_SECONDS = 5


@app.tool()
async def mcp_wait_for_response(
    conversation_id: str, ctx: Context, since: int = -1, timeout_seconds: int = 300
) -> Dict[str, Any]:
    """
    Wait for the human's turn in a conversation: a reply, a declined
    deployment, the result of a run they launched, or closing it.  Returns as
    soon as one arrives, or after timeout_seconds (max 1800) with
    answered=false - call again to keep waiting.  since: a message_count from
    an earlier result, to wait for anything newer; by default it waits for
    whatever follows your own last message.  new_messages holds everything
    after `since`; a "run" message carries the outcome, stats and failed
    tasks, and mcp_get_deployment(job_id) the logs.

    If the ask returned armada_request=true, don't wait here: end your turn
    and, once "[Armada] Request completed" arrives, call this with
    timeout_seconds=0.  If that shows nothing new (the human pressed Done in
    Armada without acting in Labyrinth), tell the user and stop.
    """
    timeout = min(max(timeout_seconds, 0), 1800)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        # Only each check holds a database slot, never the whole wait
        state = await _blocking(client.check_response, conversation_id, since)
        remaining = deadline - loop.time()
        if state["answered"] or state["status"] == "closed" or remaining <= 0:
            return {**state, "timed_out": remaining <= 0 and not state["answered"]}
        await ctx.report_progress(timeout - remaining, timeout)
        await asyncio.sleep(min(WAIT_POLL_SECONDS, remaining))


@app.tool()
async def mcp_get_conversation(conversation_id: str) -> Dict[str, Any]:
    """
    A conversation's full history - messages, what it still waits on
    (`pending`), and each deployment it staged with the runs launched from it.
    """
    return await _blocking(client.get_conversation, conversation_id)


@app.tool()
async def mcp_list_conversations(waiting_only: bool = False) -> List[Dict[str, Any]]:
    """Conversations, most recently active first; waiting_only keeps those waiting on the human."""
    return await _blocking(client.list_conversations, waiting_only)


@app.tool()
async def mcp_close_conversation(conversation_id: str, summary: str = "") -> str:
    """Close a finished conversation with a short summary; anything it still waited on is dropped."""
    return await _blocking(client.close_conversation, conversation_id, summary)


# Service health and scanning


@app.tool()
async def mcp_get_dashboard(
    subnet: str = "", problems_only: bool = False
) -> List[Dict[str, Any]]:
    """
    Every subnet's groups and hosts with each service's judged state: ok,
    failing, or stale (no metric in the window expected) - what the Home
    dashboard and the watcher's alerts go by.  problems_only keeps just the
    hosts with a service that is not ok.
    """
    return await _blocking(client.get_dashboard, subnet, problems_only)


@app.tool()
async def mcp_get_scan_output() -> Dict[str, str]:
    """The finder's latest nmap output per subnet (it rescans each subnet continuously)."""
    return await _blocking(client.get_scan_output)


@app.tool()
async def mcp_set_host_group(host_key: str, group: str) -> Dict[str, Any]:
    """Move one host into a group of its subnet (blank removes it from the dashboard's groups)."""
    return await _blocking(client.set_host_group, host_key, group)


@app.tool()
async def mcp_change_host_address(
    host_key: str, new_ip: str = "", new_mac: str = ""
) -> Dict[str, Any]:
    """
    Change a host's IP and/or its key (MAC).  Uplinks and map placements follow
    a new key; metrics already recorded, and a Telegraf agent whose config still
    tags the old key, do not - save the host's Telegraf config again after.
    """
    return await _blocking(client.change_host_address, host_key, new_ip, new_mac)


@app.tool()
async def mcp_delete_service(name: str) -> str:
    """Delete a service definition and remove it from every host that has it."""
    return await _blocking(client.delete_service, name)


@app.tool()
async def mcp_list_latest_metrics(
    count: int = 100, name: str = ""
) -> List[Dict[str, Any]]:
    """
    The latest stored value of each metric series across all hosts (last
    `count`, 0 for all), optionally only one metric name such as `cpu`.
    """
    return await _blocking(client.list_latest_metrics, count, name)


@app.tool()
async def mcp_delete_metric(metric_id: str) -> str:
    """Delete one latest-metric row by its _id (e.g. a stale series that keeps failing a check)."""
    return await _blocking(client.delete_metric, metric_id)


@app.tool()
async def mcp_reset_metric_counts(host_key: str) -> Dict[str, Any]:
    """Zero a host's Telegraf ingest counters, to measure a config change from a clean slate."""
    return await _blocking(client.reset_metric_counts, host_key)


@app.tool()
async def mcp_get_telegraf_config(host: str, raw: bool = True) -> Any:
    """A host's saved Telegraf config (from mcp_list_uploads("telegraf"), without .conf): TOML text, or parsed if raw=false."""
    return await _blocking(client.get_telegraf_config, host, raw)


@app.tool()
async def mcp_list_uploads(file_type: str) -> List[str]:
    """Uploaded files of one type: ssh, totp, become, telegraf, ansible or other (names only)."""
    return await _blocking(client.list_uploads, file_type)


# Alerting


@app.tool()
async def mcp_send_test_alert() -> str:
    """Send a test alert through Alertmanager, to check notifications are delivered."""
    return await _blocking(client.send_test_alert)


@app.tool()
async def mcp_reload_alertmanager() -> str:
    """Make Alertmanager reload its configuration file."""
    return await _blocking(client.reload_alertmanager)


@app.tool()
async def mcp_get_alert_backoff() -> Dict[str, Any]:
    """Notification backoff: enabled, first_minutes, multiplier, max_hours."""
    return await _blocking(client.get_alert_backoff)


@app.tool()
async def mcp_save_alert_backoff(settings_json: str) -> Dict[str, Any]:
    """
    Change notification backoff.  JSON with any of enabled (bool),
    first_minutes (first reminder), multiplier (1-100, growth of each later
    gap) and max_hours (longest gap, up to 8760); others keep their values.
    """
    return await _blocking(client.save_alert_backoff, json.loads(settings_json))


# Settings, themes and utilities


@app.tool()
async def mcp_get_settings(name: str = "") -> Dict[str, Any]:
    """
    Generic settings as {name: value}, all or one.  Among them: port_stale_hours,
    proxmox_tag, disk_space_alert_threshold, disk_space_alert_recipients,
    proxmox_qemu_agent_ignore_vms, ec2_alert_recipients, check_graylog.
    """
    return await _blocking(client.get_settings, name)


@app.tool()
async def mcp_save_setting(name: str, value: str) -> str:
    """
    Set a generic setting (a string; JSON-encode structured values the way
    mcp_get_settings shows them).  Backoff and manual disk hosts have their
    own tools.
    """
    return await _blocking(client.save_setting, name, value)


@app.tool()
async def mcp_delete_setting(name: str) -> str:
    """Delete a generic setting, so its default applies again."""
    return await _blocking(client.delete_setting, name)


@app.tool()
async def mcp_list_themes() -> List[Dict[str, Any]]:
    """Color themes for subnets/groups on the dashboard."""
    return await _blocking(client.list_themes)


@app.tool()
async def mcp_save_theme(theme_json: str) -> str:
    """Create or replace a theme by its "name" (same shape as mcp_list_themes)."""
    return await _blocking(client.save_theme, json.loads(theme_json))


@app.tool()
async def mcp_delete_theme(name: str) -> str:
    """Delete a theme."""
    return await _blocking(client.delete_theme, name)


@app.tool()
async def mcp_list_icons() -> List[str]:
    """Icon names usable for hosts and groups (e.g. with mcp_update_group)."""
    return await _blocking(client.list_icons)


@app.tool()
async def mcp_resolve_name(name: str) -> str:
    """Resolve a DNS name to an IP from inside the Labyrinth network."""
    return await _blocking(client.resolve_name, name)


# Disk space, AI summary and EC2 emails


@app.tool()
async def mcp_get_disk_space_settings() -> Dict[str, Any]:
    """
    Disk space alerting: threshold, recipients, Proxmox tag, QEMU agent
    exceptions, clusters, Proxmox-tagged hosts with no cluster, and the
    manually monitored hosts.  Change the first four with mcp_save_setting
    (disk_space_alert_threshold, disk_space_alert_recipients, proxmox_tag,
    proxmox_qemu_agent_ignore_vms).
    """
    return await _blocking(client.get_disk_space_settings)


@app.tool()
async def mcp_add_manual_disk_host(
    name: str, ip: str, type: str, description: str = "", service: str = ""
) -> Dict[str, Any]:
    """Add a host to disk space monitoring by hand; type is ec2, oraclevbox or generic."""
    return await _blocking(
        client.add_manual_disk_host,
        {
            "name": name,
            "ip": ip,
            "type": type,
            "description": description,
            "service": service,
        },
    )


@app.tool()
async def mcp_delete_manual_disk_host(host_id: str) -> str:
    """Remove a manually monitored disk space host by its id."""
    return await _blocking(client.delete_manual_disk_host, host_id)


@app.tool()
async def mcp_send_test_email(
    kind: str, mode: str = "simple", recipients: str = ""
) -> Dict[str, Any]:
    """
    Send a test of an alert email.  kind: disk-space, ec2 or ai.  mode:
    simple (checks delivery only) or full (the real report, sent even when
    there is nothing to report; for ai this calls ChatGPT).  recipients:
    comma-separated, blank for the saved ones.
    """
    return await _blocking(client.send_test_email, kind, mode, recipients)


@app.tool()
async def mcp_get_ai_settings() -> Dict[str, Any]:
    """The hourly AI summary's prompt, model, recipients, subject template and from name."""
    return await _blocking(client.get_ai_settings)


@app.tool()
async def mcp_save_ai_settings(settings_json: str) -> Dict[str, Any]:
    """
    Change the AI summary settings.  JSON with any of prompt, model,
    recipients (comma-separated), subject_template ({time} is filled in),
    from_name; others keep their values.
    """
    return await _blocking(client.save_ai_settings, json.loads(settings_json))


# Integrations.  Secrets are write-only: no tool returns them.


@app.tool()
async def mcp_save_proxmox_cluster(cluster_json: str) -> Dict[str, Any]:
    """
    Add a Proxmox cluster: {"name", "host", "user" (e.g. root@pam),
    "token_id", "token_secret", "verify_ssl"}.  Include "_id" (from
    mcp_list_proxmox_clusters) to update one; a blank or missing token_secret
    keeps the saved one, and the name cannot change.
    """
    return await _blocking(client.save_proxmox_cluster, json.loads(cluster_json))


@app.tool()
async def mcp_delete_proxmox_cluster(cluster_id: str) -> str:
    """Delete a Proxmox cluster configuration and its cached data."""
    return await _blocking(client.delete_proxmox_cluster, cluster_id)


@app.tool()
async def mcp_get_aws_settings() -> Dict[str, Any]:
    """Configured AWS accounts (without secrets) and the EC2 alert recipients."""
    return await _blocking(client.get_aws_settings)


@app.tool()
async def mcp_save_aws_account(account_json: str) -> Dict[str, Any]:
    """
    Add an AWS account: {"name", "region", "access_key_id",
    "secret_access_key", "session_token" (optional)}.  Include "_id" to
    update one; blank secrets keep the saved ones.
    """
    return await _blocking(client.save_aws_account, json.loads(account_json))


@app.tool()
async def mcp_delete_aws_account(account_id: str) -> str:
    """Delete an AWS account configuration."""
    return await _blocking(client.delete_aws_account, account_id)


@app.tool()
async def mcp_list_unifi_controllers() -> List[Dict[str, Any]]:
    """UniFi controllers' settings (has_api_key/has_password instead of the secrets)."""
    return await _blocking(client.list_unifi_controllers)


@app.tool()
async def mcp_save_unifi_controller(controller_json: str) -> Dict[str, Any]:
    """
    Add or update (with "_id") a UniFi console or Network application:
    {"name", "url" (scheme://host[:port]), "auth": "api_key" | "login",
    "api_key" or "username" + "password", "network" (default true; false for
    a console that runs only Protect, such as an NVR), "protect",
    "add_devices", "verify_ssl", "sites": [{"site", "location", "monitor"}]}.
    At least one of network/protect must be on.  On an update,
    fields left out keep their values and a blank secret keeps the saved one,
    unless the URL changes.
    """
    return await _blocking(client.save_unifi_controller, json.loads(controller_json))


@app.tool()
async def mcp_delete_unifi_controller(controller_id: str) -> str:
    """Delete a UniFi controller and its cached data; hosts it added stay."""
    return await _blocking(client.delete_unifi_controller, controller_id)


# Lines & cameras


@app.tool()
async def mcp_get_outage_watch(check: bool = False) -> Dict[str, Any]:
    """
    Internet lines and cameras, as watched for outages every minute.  `items`:
    each line and camera with its status (up, slow, down, untested = nobody can
    tell whether it works, quiet = no new picture for a moment, waiting = just
    added), since when, detail, watch (false = left alone) and told (people
    were told of its outage).  `blind` items show the last thing known, because
    their source does not answer; `sources` says which those are and why, and
    when Kremlin's token ends.  Also the settings and email recipients, and
    mail_failed_since while emails can't be sent.  check=true asks every source
    now instead of showing the last minute's run; it sends nobody anything.
    """
    return await _blocking(client.get_outage_watch, check)


@app.tool()
async def mcp_save_outage_source(source_json: str) -> Dict[str, Any]:
    """
    Add or update (with "_id") a source of lines or cameras: {"name", "type",
    "location"} plus, by type: "opnsense" {"url", "key", "secret"} (a router),
    "unifi" {"controller": id of a UniFi controller with Protect}, "kremlin"
    {"url" of its MCP server, "token"}; "verify_ssl" for the ones with a URL.
    On an update, fields left out keep their values and a blank secret keeps
    the saved one, unless the URL changes.  "items": [{"id", "name", "watch"}]
    changes only the lines/cameras listed: a name of their own, and watch
    false for one that is not in use.
    """
    return await _blocking(client.save_outage_source, json.loads(source_json))


@app.tool()
async def mcp_delete_outage_source(source_id: str) -> str:
    """Delete a source; its lines or cameras are no longer watched."""
    return await _blocking(client.delete_outage_source, source_id)


@app.tool()
async def mcp_save_outage_settings(settings_json: str) -> Dict[str, Any]:
    """
    Change how outages of lines and cameras are told.  JSON with any of
    recipients (comma-separated emails; blank = whoever gets the hourly AI
    summary), down_minutes (how long before an outage is told) and
    picture_minutes (how long a Kremlin camera may send no new picture).
    """
    return await _blocking(client.save_outage_settings, json.loads(settings_json))


# File writes


@app.tool()
async def mcp_save_playbook(name: str, content: str) -> str:
    """
    Save an Ansible playbook for the Deploy page.  Held to the same rules as
    mcp_prepare_deployment's playbook_content: `hosts: all` or `clients`, no
    vars_files, no passwords.  It may replace only a playbook you wrote, never
    one a human wrote (the file's first line marks it as yours; a human
    deleting that line takes it over).  To run it with a become file, stage it
    with mcp_prepare_deployment and the same playbook_content, which attaches
    the credentials when the human deploys.
    """
    return await _blocking(client.save_playbook, name, content)


@app.tool()
async def mcp_save_telegraf_config(host: str, config_toml: str) -> str:
    """
    Write a host's Telegraf config (TOML, checked to parse), replacing the
    saved one; read it back with mcp_get_telegraf_config.
    """
    return await _blocking(client.save_telegraf_config, host, config_toml)


@app.tool()
async def mcp_upload_map_image(name: str, data_base64: str) -> str:
    """
    Upload a floor plan image for maps (base64 of a png, jpg, gif, bmp or
    webp; the name needs that extension).  Replaces an image of the same name.
    """
    return await _blocking(client.upload_map_image, name, data_base64)


@app.tool()
async def mcp_delete_map_image(name: str) -> str:
    """Delete an uploaded map image; refused while a map uses it as its background."""
    return await _blocking(client.delete_map_image, name)


@app.tool()
async def mcp_upload_icon(name: str, svg: str) -> str:
    """
    Add or replace a host/group icon from SVG markup.  Scripts, event
    handlers, foreignObject and javascript: links are refused (icons are
    served publicly).
    """
    return await _blocking(client.upload_icon, name, svg)


@app.tool()
async def mcp_delete_icon(name: str) -> str:
    """Delete an icon (hosts and groups using it fall back to the default)."""
    return await _blocking(client.delete_icon, name)


def create_http_app():
    """
    Build the ASGI application uvicorn serves.

    FastMCP is not itself an ASGI app - it has no __call__ - so the streamable
    HTTP transport has to be materialised with streamable_http_app(), which
    mounts the MCP endpoint at /mcp.  Everything is then wrapped in the
    pre-shared secret check, so no tool can be reached without the key.
    """
    return PreSharedKeyMiddleware(app.streamable_http_app(), get_mcp_key())


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    port = int(os.environ.get("MCP_PORT", "8765"))
    host = os.environ.get("MCP_HOST", "0.0.0.0")
    print(f"Starting Labyrinth MCP server on {host}:{port}/mcp")
    uvicorn.run(create_http_app(), host=host, port=port, log_level="info")
