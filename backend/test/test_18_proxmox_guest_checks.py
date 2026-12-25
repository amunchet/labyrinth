#!/usr/bin/env python3

import datetime
import json

import finder
import pytest
import serve

from common.test import unwrap


def cleanup_test_data():
    """Clean up Telegraf check test data."""
    for collection in [
        "hosts",
        "proxmox_clusters",
        "metrics-latest",
        "settings",
        "locations",
        "subnets",
        "unifi_controllers",
    ]:
        serve.db["labyrinth"][collection].delete_many({})


@pytest.fixture
def setup():
    """Sets up tests."""
    cleanup_test_data()
    yield "Setting up..."
    cleanup_test_data()


def _host(ip, host, monitor="true", services=None):
    return {
        "ip": ip,
        "subnet": ip.rsplit(".", 1)[0],
        "mac": f"mac-{ip}",
        "host": host,
        "group": "Proxmox",
        "icon": "linux",
        "services": services or [],
        "class": "health",
        "monitor": monitor,
        "tags": "",
    }


def _guest(vmid, name, status="running"):
    return {"id": vmid, "name": name, "status": status}


def _run(monkeypatch, payload, query="", route="telegraf-check"):
    monkeypatch.setattr(
        serve.proxmox_helper,
        "get_proxmox_disk_data_cached",
        lambda cluster, redis_client=None: payload,
    )
    monkeypatch.setattr(serve.proxmox_helper, "get_redis_client", lambda: None)
    with serve.app.test_request_context(
        f"/disk-space/proxmox/{route}{query}", method="GET"
    ):
        handler = {
            "telegraf-check": serve.get_proxmox_telegraf_check,
            "graylog-check": serve.get_proxmox_graylog_check,
        }[route]
        response = unwrap(handler)()
    assert response[1] == 200
    payload = json.loads(response[0])
    return payload, {g["name"]: g for g in payload["guests"]}


def test_telegraf_check_classifies_every_guest(setup, monkeypatch):
    """Each VM/LXC is classified by Labyrinth host match, monitoring, and Telegraf freshness."""
    now = datetime.datetime.now()
    serve.db["labyrinth"]["proxmox_clusters"].insert_one(
        {"name": "home", "host": "10.0.0.1"}
    )
    serve.db["labyrinth"]["hosts"].insert_many(
        [
            _host("10.0.0.10", "web01"),
            _host("10.0.0.11", "db01.lan"),
            _host("10.0.0.12", "cache01", monitor="false"),
        ]
    )
    serve.db["labyrinth"]["metrics-latest"].insert_many(
        [
            {"name": "cpu", "tags": {"ip": "10.0.0.10"}, "timestamp": now},
            # Reporting, but long stale
            {
                "name": "cpu",
                "tags": {"ip": "10.0.0.11"},
                "timestamp": now - datetime.timedelta(hours=3),
            },
        ]
    )

    payload, guests = _run(
        monkeypatch,
        {
            "nodes": [
                {
                    "name": "pv3",
                    "vms": [_guest(100, "WEB01"), _guest(101, "db01")],
                    "containers": [_guest(200, "cache01"), _guest(201, "orphan")],
                },
                {
                    "name": "pv4",
                    "vms": [_guest(102, "template", status="stopped")],
                    "containers": [],
                },
            ]
        },
    )

    assert guests["WEB01"]["check_status"] == "ok"
    assert guests["WEB01"]["node"] == "pv3"
    assert guests["WEB01"]["type"] == "vm"
    assert guests["WEB01"]["labyrinth_matches"][0]["ip"] == "10.0.0.10"
    assert guests["db01"]["check_status"] == "no_telegraf"
    assert guests["db01"]["telegraf_last_seen"] is not None
    assert guests["cache01"]["check_status"] == "not_monitored"
    assert guests["cache01"]["type"] == "lxc"
    assert guests["orphan"]["check_status"] == "unmatched"
    assert guests["template"]["check_status"] == "stopped"

    summary = payload["summary"]
    assert summary["guest_count"] == 5
    assert summary["ok_count"] == 1
    assert summary["no_telegraf_count"] == 1
    assert summary["not_monitored_count"] == 1
    assert summary["unmatched_count"] == 1
    assert summary["stopped_count"] == 1


def test_telegraf_check_matches_metrics_by_hostname_and_honors_stale_window(
    setup, monkeypatch
):
    """Metrics tagged only by hostname still count, and stale_minutes widens the window."""
    serve.db["labyrinth"]["proxmox_clusters"].insert_one(
        {"name": "home", "host": "10.0.0.1"}
    )
    serve.db["labyrinth"]["hosts"].insert_one(_host("10.0.0.20", "app01"))
    serve.db["labyrinth"]["metrics-latest"].insert_one(
        {
            "name": "mem",
            "tags": {"host": "app01"},
            "timestamp": datetime.datetime.now() - datetime.timedelta(minutes=30),
        }
    )
    payload = {"nodes": [{"name": "pv5", "vms": [_guest(300, "app01")]}]}

    _, guests = _run(monkeypatch, payload)
    assert guests["app01"]["check_status"] == "no_telegraf"

    _, guests = _run(monkeypatch, payload, "?stale_minutes=60")
    assert guests["app01"]["check_status"] == "ok"


def test_telegraf_check_reports_cluster_errors(setup, monkeypatch):
    """A cluster that can't be queried is surfaced as an error, not silently empty."""
    serve.db["labyrinth"]["proxmox_clusters"].insert_one(
        {"name": "broken", "host": "10.0.0.2"}
    )

    payload, guests = _run(
        monkeypatch, {"error": "Failed to get Proxmox data", "host": "10.0.0.2"}
    )

    assert guests == {}
    assert payload["errors"] == [
        {"cluster_name": "broken", "error": "Failed to get Proxmox data"}
    ]


def _graylog_metric(ip, ok, age=datetime.timedelta(0), name="check_graylog"):
    return {
        "name": name,
        "tags": {"ip": ip, "target": "graylog.lan:1514"},
        "fields": {
            "ok": 1 if ok else 0,
            "status": "ok" if ok else "rsyslog not running",
        },
        "timestamp": datetime.datetime.now() - age,
    }


def test_graylog_check_classifies_and_honors_deferrals(setup, monkeypatch):
    """check_graylog results drive status; only failures are hard, deferrals hide issues until they expire."""
    serve.db["labyrinth"]["proxmox_clusters"].insert_one(
        {"name": "home", "host": "10.0.0.1"}
    )
    serve.db["labyrinth"]["hosts"].insert_many(
        [
            _host("10.0.0.10", "web01"),
            _host("10.0.0.11", "db01"),
            _host("10.0.0.12", "cache01"),
            _host("10.0.0.13", "old01"),
            _host("10.0.0.14", "app01"),
            _host("10.0.0.15", "lapsed01"),
        ]
    )
    serve.db["labyrinth"]["metrics-latest"].insert_many(
        [
            _graylog_metric("10.0.0.10", True),
            _graylog_metric("10.0.0.11", False),
            _graylog_metric("10.0.0.13", True, age=datetime.timedelta(days=3)),
            _graylog_metric("10.0.0.14", False),
            _graylog_metric("10.0.0.15", False),
            # Other metrics never count as a Graylog result
            {
                "name": "cpu",
                "tags": {"ip": "10.0.0.12"},
                "fields": {"ok": 1},
                "timestamp": datetime.datetime.now(),
            },
        ]
    )
    unwrap(serve.save_setting)(
        "proxmox_graylog_deferrals",
        json.dumps(
            [
                {
                    "cluster_name": "home",
                    "id": 104,
                    "until": None,
                    "reason": "appliance",
                },
                {"cluster_name": "home", "id": 105, "until": "2000-01-01"},
            ]
        ),
    )

    payload, guests = _run(
        monkeypatch,
        {
            "nodes": [
                {
                    "name": "pv3",
                    "vms": [
                        _guest(100, "web01"),
                        _guest(101, "db01"),
                        _guest(102, "cache01"),
                        _guest(103, "old01"),
                        _guest(104, "app01"),
                        _guest(105, "lapsed01"),
                    ],
                    "containers": [_guest(200, "orphan")],
                }
            ]
        },
        route="graylog-check",
    )

    assert guests["web01"]["check_status"] == "ok"
    assert guests["web01"]["graylog_target"] == "graylog.lan:1514"
    assert guests["db01"]["check_status"] == "failing"
    assert guests["db01"]["graylog_fields"]["status"] == "rsyslog not running"
    assert guests["cache01"]["check_status"] == "not_deployed"
    assert guests["old01"]["check_status"] == "stale"
    assert guests["app01"]["check_status"] == "deferred"
    assert guests["app01"]["result_status"] == "failing"
    assert guests["app01"]["deferral"]["reason"] == "appliance"
    assert guests["lapsed01"]["check_status"] == "failing"
    assert guests["orphan"]["check_status"] == "unmatched"

    summary = payload["summary"]
    assert summary["metric_name"] == "check_graylog"
    assert summary["stale_hours"] == 24
    assert summary["failing_count"] == 2
    assert summary["deferred_count"] == 1


def test_graylog_check_uses_configured_metric_name_and_window(setup, monkeypatch):
    """The check metric name and freshness window come from the settings."""
    serve.db["labyrinth"]["proxmox_clusters"].insert_one(
        {"name": "home", "host": "10.0.0.1"}
    )
    serve.db["labyrinth"]["hosts"].insert_one(_host("10.0.0.10", "web01"))
    serve.db["labyrinth"]["metrics-latest"].insert_one(
        _graylog_metric(
            "10.0.0.10", True, age=datetime.timedelta(hours=60), name="rsyslog_graylog"
        )
    )
    unwrap(serve.save_setting)(
        "proxmox_graylog_check",
        json.dumps({"metric_name": "rsyslog_graylog", "stale_hours": 72}),
    )

    payload, guests = _run(
        monkeypatch,
        {"nodes": [{"name": "pv3", "vms": [_guest(100, "web01")]}]},
        route="graylog-check",
    )

    assert payload["settings"] == {"metric_name": "rsyslog_graylog", "stale_hours": 72}
    assert guests["web01"]["check_status"] == "ok"


# Which host a guest is: by Proxmox number, else by name at its own site


def _two_sites(monkeypatch, north, south, hosts, locations=("North", "South")):
    """
    Two clusters, `north` and `south`, each with one node of (id, name[, status])
    guests; string ids are LXCs.  Returns a function that runs a check and gives
    its payload and the guests by (cluster, id as text).
    """
    db = serve.db["labyrinth"]
    ids = {}
    for name in ["north", "south"]:
        ids[name] = str(db["proxmox_clusters"].insert_one({"name": name}).inserted_id)
    for name in locations:
        db["locations"].insert_one({"name": name, "name_key": name.casefold()})
    db["hosts"].insert_many(
        [
            (
                {**x, "proxmox_cluster": ids.get(x.get("proxmox_cluster_id"))}
                if x.get("proxmox_cluster_id")
                else x
            )
            for x in hosts
        ]
    )
    payloads = {
        name: {
            "nodes": [
                {
                    "name": f"{name}-pve",
                    "vms": [_guest(*x) for x in guests if isinstance(x[0], int)],
                    "containers": [_guest(*x) for x in guests if isinstance(x[0], str)],
                }
            ]
        }
        for name, guests in [("north", north), ("south", south)]
    }
    monkeypatch.setattr(serve.proxmox_helper, "get_redis_client", lambda: None)
    monkeypatch.setattr(
        serve.proxmox_helper,
        "get_proxmox_disk_data_cached",
        lambda cluster, redis_client=None: payloads[cluster["name"]],
    )

    def run(route="telegraf-check"):
        handler = {
            "telegraf-check": serve.get_proxmox_telegraf_check,
            "graylog-check": serve.get_proxmox_graylog_check,
        }[route]
        with serve.app.test_request_context(f"/disk-space/proxmox/{route}"):
            body, status = unwrap(handler)()
        assert status == 200, body
        payload = json.loads(body)
        return payload, {
            (g["cluster_name"], str(g["id"])): g for g in payload["guests"]
        }

    return run


def _record(key, host, ip=None, **fields):
    """A host record by key; its IP is the key unless given"""
    return {**_host(key if ip is None else ip, host), "mac": key, **fields}


def _keys(guest):
    """The keys of the hosts a guest was matched to, and why"""
    matches = guest["labyrinth_matches"]
    return [m["mac"] for m in matches], {r for m in matches for r in m["match_reasons"]}


def _metric(name="cpu", age=0, fields=None, **tags):
    return {
        "name": name,
        "tags": tags,
        "fields": fields or {},
        "timestamp": datetime.datetime.now() - datetime.timedelta(minutes=age),
    }


BY_NUMBER = {"proxmox_vmid"}
BY_NAME = {"hostname"}


def test_guests_sharing_a_name_are_linked_by_proxmox_number(setup, monkeypatch):
    """
    Every guest name in use more than once (taxxon, unifi, graylog, the
    tunnels, the development copies) goes to the record with its number,
    whatever the record is called and whether Proxmox gave an int or a str
    """
    links = [
        # cluster, guest id, guest name, record key, record name
        ("north", 105, "taxxon", "192.168.10.121", "data.north.example.com"),
        ("north", 220, "taxxon", "north-vm-220", "dev-taxxon"),
        ("south", 103, "taxxon", "192.168.0.247", "data.south.example.com"),
        ("north", "109", "unifi", "192.168.10.182", "unifi-controller"),
        ("south", 117, "unifi", "192.168.0.95", "south-unifi"),
        ("north", 128, "graylog", "192.168.10.190", "graylog.north.example.com"),
        ("south", 107, "graylog", "192.168.0.218", "graylog.south.example.com"),
        ("north", "103", "cloudflare-tunnel", "192.168.9.25", "cloudflare-tunnel"),
        ("south", 101, "cloudflare-tunnel", "192.168.0.137", "cloudflare-tunnel"),
        ("south", "116", "cloudflare-tunnel", "192.168.0.79", "tunnel-ct116"),
        ("north", 215, "jupiter", "north-vm-215", "dev-jupiter"),
        ("south", 110, "jupiter", "192.168.0.206", "jupiter.south.example.com"),
        ("north", 219, "medusa", "north-vm-219", "dev-medusa"),
        ("south", 115, "medusa", "192.168.0.207", "medusa"),
        ("north", 235, "polaris", "north-vm-235", "dev-polaris"),
        ("north", 113, "polaris", "192.168.10.246", "polaris.north.example.com"),
        ("north", 217, "labyrinth", "north-vm-217", "dev-labyrinth"),
        ("north", 118, "labyrinth", "192.168.10.74", "labyrinth"),
        ("north", 210, "appdistribution", "north-vm-210", "dev-appdistribution"),
        ("north", 114, "appdistribution", "192.168.10.30", "appdistribution"),
        ("north", 226, "website", "north-vm-226", "dev-website"),
        # The same numbers at the other site
        ("north", 107, "zeus", "192.168.10.129", "zeus.north.example.com"),
        ("south", 109, "venus", "192.168.0.249", "venus"),
        ("north", 117, "alexandria", "192.168.10.242", "alexandria"),
        ("north", 115, "mars", "10.8.0.25", "mars"),
        ("south", 113, "truenas", "192.168.0.224", "truenas"),
    ]
    hosts = []
    for position, (cluster, vmid, _, key, name) in enumerate(links):
        development = key.startswith("north-vm")
        hosts.append(
            _record(
                key,
                name,
                ip="" if development else key,
                monitor=not development,
                # Stored as either type, and the cluster by name or _id
                proxmox_vmid=int(vmid) if position % 2 else str(vmid),
                **{"proxmox_cluster" + "_id" * (position % 3 == 0): cluster},
            )
        )
    run = _two_sites(
        monkeypatch,
        [x[1:3] for x in links if x[0] == "north"],
        [x[1:3] for x in links if x[0] == "south"],
        hosts,
    )
    serve.db["labyrinth"]["metrics-latest"].insert_many(
        [_metric(mac=h["mac"], ip=h["ip"]) for h in hosts if h["ip"]]
        + [
            _metric("check_graylog", fields={"ok": 1}, mac="192.168.10.190"),
            _metric("check_graylog", fields={"ok": 0}, mac="192.168.0.218"),
        ]
    )

    for route in ["telegraf-check", "graylog-check"]:
        payload, guests = run(route)
        for cluster, vmid, name, key, _ in links:
            guest = guests[(cluster, str(vmid))]
            assert _keys(guest) == ([key], BY_NUMBER), (route, cluster, vmid, name)

    # One site's failure is no longer hidden by the other's success
    assert guests[("north", "128")]["check_status"] == "ok"
    assert guests[("south", "107")]["check_status"] == "failing"
    # Nor does a development copy show production's status
    _, guests = run()
    for vmid in ["215", "219", "235", "217", "210", "226", "220"]:
        assert guests[("north", vmid)]["check_status"] == "not_monitored", vmid
    assert guests[("north", "118")]["check_status"] == "ok"
    assert guests[("south", "110")]["check_status"] == "ok"


def test_unlinked_guests_match_by_name_only_at_their_own_site(setup, monkeypatch):
    """
    Without a number the name decides, but never for a record that is another
    guest or at the other site; several left at the same site are all listed
    """
    db = serve.db["labyrinth"]
    # Which site a host is at: explicit, else by UniFi, else by its subnet
    db["subnets"].insert_one({"subnet": "192.168.0", "location": "South"})
    monkeypatch.setattr(
        serve.unifi_helper,
        "link",
        lambda *args: ([], {"U-NORTH": {"location": "North"}}),
    )
    run = _two_sites(
        monkeypatch,
        [
            (128, "graylog"),
            ("109", "unifi"),
            ("103", "cloudflare-tunnel"),
            (219, "medusa"),
            (300, "files"),
            (301, "roaming"),
            (302, "north-pve"),
            (303, "dns"),
        ],
        [(107, "graylog"), (117, "unifi"), (115, "medusa"), (304, "dns")],
        [
            _record(
                "G-NORTH", "graylog.north.example.com", "10.1.0.1", location="North"
            ),
            _record(
                "G-SOUTH", "graylog.south.example.com", "10.2.0.1", location="South"
            ),
            _record("U-NORTH", "unifi", "10.1.0.2"),
            _record("U-SOUTH", "unifi", "192.168.0.95"),
            _record("TUNNEL", "cloudflare-tunnel", "192.168.0.146"),
            _record(
                "MEDUSA",
                "medusa",
                "10.2.0.4",
                proxmox_vmid=115,
                proxmox_cluster="south",
            ),
            _record("FILES-1", "files", "10.1.0.5", location="North"),
            _record("FILES-2", "files.example.com", "10.1.0.6", location="North"),
            _record("FILES-3", "files", "10.2.0.6", location="South"),
            # Nobody knows where this one is
            _record("ROAMING", "roaming", "10.9.0.1"),
            # The hypervisor itself is not one of its guests
            _record("PVE", "north-pve", "10.1.0.9", location="North"),
            # A cluster without a number still says which site it is
            _record("DNS", "dns", "10.9.0.2", proxmox_cluster="SOUTH"),
        ],
    )

    _, guests = run()
    found = {k: _keys(v) for k, v in guests.items()}
    assert found == {
        ("north", "128"): (["G-NORTH"], BY_NAME),
        ("south", "107"): (["G-SOUTH"], BY_NAME),
        ("north", "109"): (["U-NORTH"], BY_NAME),
        ("south", "117"): (["U-SOUTH"], BY_NAME),
        ("north", "103"): ([], set()),
        ("north", "219"): ([], set()),
        ("south", "115"): (["MEDUSA"], BY_NUMBER),
        ("north", "300"): (["FILES-1", "FILES-2"], BY_NAME),
        ("north", "301"): (["ROAMING"], BY_NAME),
        ("north", "302"): ([], set()),
        ("north", "303"): ([], set()),
        ("south", "304"): (["DNS"], BY_NAME),
    }
    # A guest left without any host is a gap, not a borrowed OK
    assert guests[("north", "219")]["check_status"] == "unmatched"
    assert guests[("north", "219")]["matched"] is False


def test_cluster_site_from_its_linked_hosts(setup, monkeypatch):
    """
    When no location is named after a cluster, it is where most of its linked
    hosts are; with no majority every host of that name is still listed
    """
    run = _two_sites(
        monkeypatch,
        [(1, "a"), (2, "b"), (3, "c"), (50, "graylog")],
        [(4, "d"), (5, "e"), (60, "graylog")],
        [
            _record(
                "A", "a", location="Plant", proxmox_vmid=1, proxmox_cluster="north"
            ),
            _record(
                "B", "b", location="Plant", proxmox_vmid=2, proxmox_cluster="north"
            ),
            # Numbered without a cluster, and recorded at the wrong place
            _record("C", "c", location="Office", proxmox_vmid=3),
            _record(
                "D", "d", location="Office", proxmox_vmid=4, proxmox_cluster="south"
            ),
            _record(
                "E", "e", location="Plant", proxmox_vmid=5, proxmox_cluster="south"
            ),
            _record("G-PLANT", "graylog", location="Plant"),
            _record("G-OFFICE", "graylog", location="Office"),
        ],
        locations=["Plant", "Office"],
    )

    _, guests = run()
    assert _keys(guests[("north", "50")]) == (["G-PLANT"], BY_NAME)
    assert _keys(guests[("south", "60")]) == (["G-PLANT", "G-OFFICE"], BY_NAME)


def test_number_without_a_cluster_counts_only_when_unique(setup, monkeypatch):
    """
    A blank cluster is fine while one site has that number; when both do, even
    on a stopped guest, only the name can say which guest the record is
    """
    run = _two_sites(
        monkeypatch,
        [(107, "zeus"), ("113", "polaris"), (118, "solo"), (109, "unifi", "stopped")],
        [(107, "graylog"), (113, "truenas"), (109, "venus"), (200, "zeus")],
        [
            _record("ZEUS", "zeus", proxmox_vmid=107, proxmox_cluster=""),
            _record("POLARIS", "other-name", proxmox_vmid="113"),
            _record("SOLO", "renamed", proxmox_vmid="118", proxmox_cluster=None),
            _record("VENUS", "venus", proxmox_vmid=109),
            # Beaten by the record that names the cluster
            _record("COPY", "graylog", proxmox_vmid=107),
            _record("GRAYLOG", "gl", proxmox_vmid=107, proxmox_cluster="south"),
        ],
        locations=[],
    )

    _, guests = run()
    assert {k: _keys(v) for k, v in guests.items()} == {
        ("north", "107"): (["ZEUS"], BY_NAME),
        ("south", "107"): (["GRAYLOG"], BY_NUMBER),
        ("north", "113"): ([], set()),
        ("south", "113"): ([], set()),
        ("north", "118"): (["SOLO"], BY_NUMBER),
        ("north", "109"): ([], set()),
        ("south", "109"): (["VENUS"], BY_NAME),
        # Same name as ZEUS, but that record says it is a number 107
        ("south", "200"): ([], set()),
    }


def test_number_of_a_stopped_guest(setup, monkeypatch):
    """A record linked to a stopped guest is that guest, not its running namesake"""
    run = _two_sites(
        monkeypatch,
        [(119, "venus", "stopped"), (120, "venus")],
        [],
        [_record("OLD", "venus", proxmox_vmid=119, proxmox_cluster="north")],
    )
    serve.db["labyrinth"]["metrics-latest"].insert_one(_metric(mac="OLD"))

    _, guests = run()
    assert _keys(guests[("north", "119")]) == (["OLD"], BY_NUMBER)
    assert guests[("north", "119")]["check_status"] == "stopped"
    assert guests[("north", "120")]["check_status"] == "unmatched"


def test_metrics_belong_to_the_host_their_mac_tag_names(setup, monkeypatch):
    """
    South's tunnel agent still sends the IP that tailscale-south has today, and
    appdistribution's its own old one: the mac tag decides, and ip and host tags
    count only for metrics no host's key claims
    """
    run = _two_sites(
        monkeypatch,
        [(114, "appdistribution"), (1, "byip"), (2, "byname"), (3, "namesake")],
        [(101, "cloudflare-tunnel"), (111, "tailscale-south")],
        [
            _record("192.168.0.137", "cloudflare-tunnel", "192.168.0.146"),
            _record("192.168.0.194", "tailscale-south"),
            _record("192.168.10.30", "appdistribution", "192.168.10.237"),
            _record("BYIP", "byip", "10.0.0.1"),
            _record("BYNAME", "byname", "10.0.0.2"),
            _record("NAMESAKE", "namesake", "10.0.0.3"),
        ],
    )
    serve.db["labyrinth"]["metrics-latest"].insert_many(
        [
            _metric(ip="192.168.0.194", mac="192.168.0.137", host="cloudflare-tunnel"),
            # A port scan is Labyrinth looking at the host, not Telegraf on it
            _metric("open_ports", ip="192.168.0.194", mac="", host="tailscale-south"),
            _metric(ip="192.168.10.30", mac="192.168.10.30", host="appdist-vm"),
            _metric(ip="10.0.0.1", mac="02:00:00:00:00:01", host="x"),
            # The IP tag comes before the host tag, even when that is newer
            _metric(age=5, ip="10.0.0.2", host="y"),
            _metric(age=1, mac="02:00:00:00:00:02", host="byname"),
            # Another host's agent that merely calls itself the same
            _metric(ip="10.8.0.8", mac="BYIP", age=3, host="namesake"),
        ]
    )

    _, guests = run()
    status = {k: v["check_status"] for k, v in guests.items()}
    assert status == {
        ("south", "101"): "ok",
        ("south", "111"): "no_telegraf",
        ("north", "114"): "ok",
        ("north", "1"): "ok",
        ("north", "2"): "ok",
        ("north", "3"): "no_telegraf",
    }
    assert guests[("south", "111")]["telegraf_last_seen"] is None
    age = datetime.datetime.now() - datetime.datetime.fromisoformat(
        guests[("north", "2")]["telegraf_last_seen"]
    )
    assert age > datetime.timedelta(minutes=4)


@pytest.mark.parametrize("nic", [{}, {"mac": "BC:24:11:00:00:01"}])
def test_a_port_scan_is_not_telegraf(setup, monkeypatch, nic):
    """What the finder stores for a host it just scanned leaves it without Telegraf"""
    key = nic.get("mac", "192.168.0.153")
    run = _two_sites(
        monkeypatch,
        [],
        [(105, "taxxon-mongo-backup")],
        [_record(key, "taxxon-mongo-backup", "192.168.0.153")],
    )
    scan = finder.process_scan(
        {
            "addresses": {"ipv4": "192.168.0.153", **nic},
            "hostnames": [{"name": "taxxon-mongo-backup"}],
            "tcp": {22: {}},
        }
    )
    scan["timestamp"] = datetime.datetime.fromtimestamp(scan["timestamp"])
    serve.db["labyrinth"]["metrics-latest"].insert_one(scan)

    _, guests = run()
    guest = guests[("south", "105")]
    assert guest["check_status"] == "no_telegraf"
    assert guest["telegraf_last_seen"] is None


def test_telegraf_check_honors_the_shared_deferrals(setup, monkeypatch):
    """
    A guest deferred in the existing Graylog setting is no gap in the Telegraf
    check either, until it expires; passing and stopped guests stay as they are
    """
    run = _two_sites(
        monkeypatch,
        [
            ("123", "haos"),
            (130, "roboguide"),
            (133, "lapsed"),
            (134, "passing"),
            (135, "off", "stopped"),
        ],
        # The same number at the other site is not deferred
        [(130, "gap")],
        [_record("HAOS", "haos"), _record("PASSING", "passing")],
    )
    serve.db["labyrinth"]["metrics-latest"].insert_one(_metric(mac="PASSING"))
    today = datetime.date.today().isoformat()
    deferrals = [
        {
            "cluster_name": "north",
            "id": 123,
            "name": "haos",
            "until": None,
            "reason": "on purpose",
        },
        {"cluster_name": "north", "id": "130", "until": today},
        {"cluster_name": "north", "id": 133, "until": "2000-01-01"},
        {"cluster_name": "north", "id": 134, "until": None},
        {"cluster_name": "north", "id": 135, "until": None},
    ]
    unwrap(serve.save_setting)("proxmox_graylog_deferrals", json.dumps(deferrals))

    payload, guests = run()
    assert {k: v["check_status"] for k, v in guests.items()} == {
        ("north", "123"): "deferred",
        ("north", "130"): "deferred",
        ("north", "133"): "unmatched",
        ("north", "134"): "ok",
        ("north", "135"): "stopped",
        ("south", "130"): "unmatched",
    }
    assert guests[("north", "123")]["result_status"] == "no_telegraf"
    assert guests[("north", "123")]["deferral"]["reason"] == "on purpose"
    assert guests[("north", "133")]["deferral"] is None
    assert payload["deferrals"] == deferrals
    assert payload["summary"]["deferred_count"] == 2
    assert payload["summary"]["unmatched_count"] == 2
    assert payload["summary"]["no_telegraf_count"] == 0
