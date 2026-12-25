#!/usr/bin/env python3

import os
import json

import requests
import pytest
import serve

import redis


from common.test import unwrap, delete_keys_recursive


# Labyrinth main functions


def tearDown():
    """Tears down tests"""
    serve.db["labyrinth"]["subnets"].delete_many({})
    serve.db["labyrinth"]["hosts"].delete_many({})
    serve.db["labyrinth"]["services"].delete_many({})
    serve.db["labyrinth"]["settings"].delete_many({})
    serve.db["labyrinth"]["metrics"].delete_many({})

    a = redis.Redis(host=os.environ.get("REDIS_HOST"))
    for key in a.keys(pattern="METRIC-*"):
        a.delete(key)


@pytest.fixture
def setup():
    """Sets up tests"""
    tearDown()
    yield "Setting up..."
    tearDown()
    return "Done"


def test_list_subnets(setup):
    """Lists all subnets"""
    sample_subnet = {
        "subnet": "192.168.0",
        "origin": {"ip": "127.0.0.1", "icon": "VMWare"},
        "links": {"ref": "start_1", "ip": ".175", "icon": "Router", "color": "orange"},
    }
    sample_subnet_two = {
        "subnet": "192.168.1",
        "origin": {"ip": "127.0.0.1", "icon": "VMWare"},
        "links": {"ref": "start_1", "ip": ".175", "icon": "Router", "color": "orange"},
    }

    # Create it
    a = unwrap(serve.create_edit_subnet)(sample_subnet)
    assert a[1] == 200

    a = unwrap(serve.create_edit_subnet)(sample_subnet)
    assert a[1] == 200

    a = unwrap(serve.create_edit_subnet)(sample_subnet_two)
    assert a[1] == 200

    a = unwrap(serve.list_subnets)()
    assert a[1] == 200
    assert json.loads(a[0]) == ["192.168.0", "192.168.1"]


def test_list_subnet(setup):
    """
    Lists all entries for a given subnet
    """
    sample_subnet = {
        "subnet": "192.168.0",
        "origin": {"ip": "127.0.0.1", "icon": "VMWare"},
        "links": {"ref": "start_1", "ip": ".175", "icon": "Router", "color": "orange"},
    }

    # Create it
    a = unwrap(serve.create_edit_subnet)(sample_subnet)
    assert a[1] == 200

    a = unwrap(serve.list_subnet)("192.168.88")
    assert a[1] == 404

    a = unwrap(serve.list_subnet)("192.168.0")
    assert a[1] == 200

    b = json.loads(a[0])
    for item in [x for x in sample_subnet.keys() if x != "_id"]:
        assert b[item] == sample_subnet[item]


def test_create_edit_subnet(setup):
    """
    Creates/Edits a subnet in the database
        - (_id)
        - Entry point (can be 127.0.0.1)
        - Link to other subnet
    """
    sample_subnet = {
        "subnet": "192.168.0",
        "origin": {"ip": "127.0.0.1", "icon": "VMWare"},
        "links": {"ref": "start_1", "ip": ".175", "icon": "Router", "color": "orange"},
    }

    # Create it
    a = unwrap(serve.create_edit_subnet)(sample_subnet)
    assert a[1] == 200

    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 1

    assert c[0]["subnet"] == "192.168.0"
    assert c[0]["links"] == sample_subnet["links"]

    # Edit it

    sample_subnet["links"]["ref"] = "start_2"
    a = unwrap(serve.create_edit_subnet)(sample_subnet)
    assert a[1] == 200

    b = serve.db["labyrinth"]["subnets"].find({})
    d = [x for x in b]
    assert len(d) == 1

    assert d[0]["subnet"] == "192.168.0"
    assert d[0]["links"]["ref"] == "start_2"


def test_create_edit_host(setup):
    """
    Creates/Edits a host for the given subnet
        - (_id)
        - IP address
        - Subnet
        - MAC Address
        - Icon
        - Services
        - Class: this determines if we are monitoring standard vitals (PC) or not (phone)

    """
    sample_host = {
        "ip": "192.168.0.172",
        "subnet": "192.168.0",
        "mac": "00-00-00-00-01",
        "host": "test",
        "group": "Linux Servers",
        "icon": "linux",
        "services": ["open_ports", "closed_ports", "check_hd-1"],
        "class": "health",
        "monitor": "false",
    }

    # Create Host - what are the implications for the group and subnet?
    a = unwrap(serve.create_edit_host)(sample_host)
    assert a[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    print("Hosts: ", c)
    assert len(c) == 1

    for key in sample_host.keys():
        assert sample_host[key] == c[0][key]

    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 1

    assert c[0]["subnet"] == "192.168.0"

    # Edit Host - what are the implications for the group and subnet?
    sample_host["ip"] = "192.168.10.176"
    sample_host["group"] = "Windows Servers"
    sample_host["subnet"] = "192.168.10"

    a = unwrap(serve.create_edit_host)(sample_host)
    assert a[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1

    for key in sample_host.keys():
        assert sample_host[key] == c[0][key]

    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 2

    assert c[1]["subnet"] == "192.168.10"


@pytest.mark.parametrize(
    "subnet", ["-sn", "--version", "10.0.0 -sn", "10.0.0\n", 5, {}]
)
def test_invalid_subnet_is_not_saved(setup, subnet):
    """A subnet nmap could not take as a plain target is refused, changing nothing"""
    host = {"ip": "10.0.0.5", "mac": "AA", "host": "before", "services": []}
    assert unwrap(serve.create_edit_host)(dict(host))[1] == 200

    assert unwrap(serve.create_edit_subnet)({"subnet": subnet})[1] == 407
    if subnet:
        # A blank one is filled in from the IP
        changed = dict(host, host="after", subnet=subnet)
        assert unwrap(serve.create_edit_host)(changed)[1] == 407
    # The subnet derived from an IP is held to the same rule
    assert unwrap(serve.create_edit_host)({"ip": "-sn", "mac": "BB"})[1] == 407

    assert json.loads(unwrap(serve.list_subnets)()[0]) == ["10.0.0"]
    assert [x["host"] for x in json.loads(unwrap(serve.list_hosts)()[0])] == ["before"]


def test_list_hosts(setup):
    """Lists hosts"""
    test_create_edit_host(setup)
    a = unwrap(serve.list_hosts)()
    assert a[1] == 200
    b = json.loads(a[0])

    assert b
    assert b[0]["class"] == "health"
    assert b[0]["ip"] == "192.168.10.176"

    # Listing a single host
    a = unwrap(serve.list_host)()


def test_list_hosts_by_tag(setup):
    """Lists hosts that match a tag or service."""
    test_create_edit_host(setup)

    # Match by tag
    with serve.app.test_request_context("/hosts/disk-check", method="GET"):
        tag_resp = unwrap(serve.list_hosts_by_tag)("disk-check")

    assert tag_resp[1] == 200
    tagged_hosts = json.loads(tag_resp[0])
    assert isinstance(tagged_hosts, list)

    # Match by service name when present
    serve.db["labyrinth"]["hosts"].update_one(
        {"ip": "192.168.10.176"}, {"$set": {"services": ["disk-check"]}}
    )
    with serve.app.test_request_context("/hosts/disk-check", method="GET"):
        service_resp = unwrap(serve.list_hosts_by_tag)("disk-check")

    assert service_resp[1] == 200
    service_hosts = json.loads(service_resp[0])
    assert any(host["ip"] == "192.168.10.176" for host in service_hosts)


def test_create_edit_link(setup):
    """Creates/Edits a link between two subnets"""
    test_create_edit_subnet(setup)
    data = {"ref": "start_76", "ip": ".178", "icon": "Router", "color": "orange"}
    a = unwrap(serve.create_edit_link)(link=data, subnet="192.168.0")

    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 1

    print(c[0])

    assert c[0]["links"] == data


def test_delete_subnet(setup):
    """Deletes a subnet"""
    test_create_edit_subnet(setup)
    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 1

    a = unwrap(serve.delete_subnet)("192.168.0")
    assert a[1] == 200

    b = serve.db["labyrinth"]["subnets"].find({})
    c = [x for x in b]
    assert len(c) == 0

    a = unwrap(serve.delete_subnet)("192.168.0")
    assert a[1] == 407


def test_host_group_rename(setup):
    """
    Tests group renaming
    """
    test_create_edit_host(setup)

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1
    print("This:", c[0])
    assert c[0]["group"] == "Windows Servers"

    a = unwrap(serve.host_group_rename)("192.168.10.176", "test")
    assert a[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1
    print(c[0])
    assert c[0]["group"] == "test"


def test_delete_host(setup):
    """
    Deletes a Host
    """
    test_create_edit_host(setup)
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1

    a = unwrap(serve.delete_host)("00-00-00-00-01")
    assert a[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 0

    a = unwrap(serve.delete_host)("00-00-00-00-01")
    assert a[1] == 407


# Groups


def test_list_subnets_groups(setup):
    test_create_edit_subnet(setup)
    test_create_edit_host(setup)
    b = unwrap(serve.list_subnets_groups)("192.168.10")
    assert b[1] == 200
    c = json.loads(b[0])
    assert c[0] == "Windows Servers"


def test_list_subnets_group_members(setup):
    test_create_edit_subnet(setup)
    test_create_edit_host(setup)
    b = unwrap(serve.list_subnets_group_members)("192.168.10", "Windows Servers")
    assert b[1] == 200
    c = json.loads(b[0])
    assert c[0] == "192.168.10.176"


def test_group_monitor(setup):
    """
    Tests group monitor
    """
    test_create_edit_host(setup)

    b = serve.db["labyrinth"]["hosts"].find({})

    z = [x for x in b]
    print(z)
    c = [str(x["monitor"]).lower() for x in z]
    assert "false" in c

    x = unwrap(serve.group_monitor)("192.168.10", "Windows Servers", True)
    assert x[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [str(x["monitor"]).lower() for x in b]
    assert "true" in c


def test_group_rename(setup):
    """
    Tests group rename
    """
    test_create_edit_host(setup)

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["group"] for x in b]
    assert "Windows Servers" in c

    x = unwrap(serve.group_rename)("192.168.10", "Windows Servers", "Meowmix Servers")
    assert x[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [str(x["group"]).lower() for x in b]
    assert "meowmix servers" in c


def test_group_icon(setup):
    """
    Tests group icon
    """
    test_create_edit_host(setup)
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["icon"] for x in b]
    assert "linux" in c

    x = unwrap(serve.group_icon)("192.168.10", "Windows Servers", "windows")
    assert x[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [str(x["icon"]).lower() for x in b]
    assert "windows" in c


def test_group_add_service(setup):
    """
    Tests group add service
    """
    test_create_edit_host(setup)
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["services"] for x in b]
    assert ["open_ports", "closed_ports", "check_hd-1"] in c

    x = unwrap(serve.group_add_service)("192.168.10", "Windows Servers", "check_meow")
    assert x[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["services"] for x in b]
    assert ["open_ports", "closed_ports", "check_hd-1", "check_meow"] in c

    # Don't duplicate
    x = unwrap(serve.group_add_service)("192.168.10", "Windows Servers", "check_meow")
    assert x[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["services"] for x in b]
    assert ["open_ports", "closed_ports", "check_hd-1", "check_meow"] in c

    z = unwrap(serve.group_delete_service)(
        "192.168.10", "Windows Servers", "check_meow"
    )
    assert z[1] == 200

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x["services"] for x in b]
    assert ["open_ports", "closed_ports", "check_hd-1"] in c


def test_list_tags(setup):
    """Tests listing all unique tags across all hosts"""
    test_create_edit_host(setup)

    # No tags yet
    b = unwrap(serve.list_tags)()
    assert b[1] == 200
    assert json.loads(b[0]) == []

    # Add tags to host
    serve.db["labyrinth"]["hosts"].update_many(
        {"ip": "192.168.10.176"}, {"$set": {"tags": "proxmox, linux"}}
    )

    b = unwrap(serve.list_tags)()
    assert b[1] == 200
    c = json.loads(b[0])
    assert "proxmox" in c
    assert "linux" in c


def test_list_tag_members(setup):
    """Tests listing hosts by tag (cross-subnet)"""
    test_create_edit_host(setup)

    serve.db["labyrinth"]["hosts"].update_many(
        {"ip": "192.168.10.176"}, {"$set": {"tags": "proxmox, linux"}}
    )

    b = unwrap(serve.list_tag_members)("proxmox")
    assert b[1] == 200
    c = json.loads(b[0])
    assert "192.168.10.176" in c

    b = unwrap(serve.list_tag_members)("linux")
    assert b[1] == 200
    c = json.loads(b[0])
    assert "192.168.10.176" in c

    b = unwrap(serve.list_tag_members)("windows")
    assert b[1] == 200
    c = json.loads(b[0])
    assert c == []


def test_update_host_tags(setup):
    """Tests updating tags on a host"""
    test_create_edit_host(setup)

    # Update tags
    b = unwrap(serve.update_host_tags)("192.168.10.176", "proxmox,linux")
    assert b[1] == 200

    found = serve.db["labyrinth"]["hosts"].find_one({"ip": "192.168.10.176"})
    assert found["tags"] == "proxmox,linux"

    # Clear tags
    b = unwrap(serve.update_host_tags)("192.168.10.176")
    assert b[1] == 200

    found = serve.db["labyrinth"]["hosts"].find_one({"ip": "192.168.10.176"})
    assert found["tags"] == ""

    # Not found
    b = unwrap(serve.update_host_tags)("192.168.99.99", "proxmox")
    assert b[1] == 498


def test_update_host_service_level(setup):
    """Tests setting/clearing the per-service reporting level override on a host"""
    test_create_edit_host(setup)

    # Set a service to warning
    b = unwrap(serve.update_host_service_level)(
        "192.168.10.176", "check_hd-1", "warning"
    )
    assert b[1] == 200

    found = serve.db["labyrinth"]["hosts"].find_one({"ip": "192.168.10.176"})
    assert found["service_levels"] == [{"service": "check_hd-1", "level": "warning"}]

    # Changing the level replaces the existing entry rather than duplicating it
    b = unwrap(serve.update_host_service_level)("192.168.10.176", "check_hd-1", "error")
    assert b[1] == 200

    found = serve.db["labyrinth"]["hosts"].find_one({"ip": "192.168.10.176"})
    assert found["service_levels"] == [{"service": "check_hd-1", "level": "error"}]

    # Clear it
    b = unwrap(serve.update_host_service_level)("192.168.10.176", "check_hd-1")
    assert b[1] == 200

    found = serve.db["labyrinth"]["hosts"].find_one({"ip": "192.168.10.176"})
    assert found["service_levels"] == []

    # Not found
    b = unwrap(serve.update_host_service_level)(
        "192.168.99.99", "check_hd-1", "warning"
    )
    assert b[1] == 498


def test_read_service(setup):
    """Reads a given service"""
    port_service = {
        "display_name": "port_ssh",
        "name": "port_ssh",
        "type": "port",
        "port": 22,
        "state": "open",
        "tag_name": "cpu",
        "tag_value": "cpu-all",
    }

    # Create Service
    a = unwrap(serve.create_edit_service)(port_service)
    assert a[1] == 200

    # Read service
    a = unwrap(serve.read_service)("port_ssh")
    assert a[1] == 200

    b = json.loads(a[0])[0]
    for item in [x for x in port_service.keys() if x != "_id"]:
        assert b[item] == port_service[item]


def test_read_services(setup):
    """Lists all available services"""
    port_service = {
        "display_name": "port_ssh-1",
        "name": "port_ssh",
        "type": "port",
        "port": 22,
        "state": "open",
    }
    check_service = {
        "display_name": "check_hd-1",
        "name": "check_hd",
        "type": "check",
        "metric": "diskio",
        "field": "read_time",
        "comparison": "greater",
        "value": 1000,
        "tag_name": "cpu",
        "tag_value": "cpus-all",
    }

    # Create Service
    a = unwrap(serve.create_edit_service)(port_service)
    assert a[1] == 200

    a = unwrap(serve.create_edit_service)(check_service)
    assert a[1] == 200

    a = unwrap(serve.list_services)()
    assert a[1] == 200
    b = json.loads(a[0])

    assert b == ["port_ssh-1", "check_hd-1"]

    # List all services
    a = unwrap(serve.list_services)("all")
    assert a[1] == 200
    b = json.loads(a[0])

    assert [x["display_name"] for x in b] == ["port_ssh-1", "check_hd-1"]


def test_create_edit_service(setup):
    """
    Services are definitions of how to interpret the received metrics
        - For example, a service could be reading the metric of "mem" for a
        host and seeing if "free" was greater than 1000

    Creating services is difficult.
        - Need to have the JSON definiton
        - Type: service can be a port scan, a telegraf input, or data to be pulled
        - Need to have the boolean comparison operations - and, not, or, contains, etc.
        - THESE INVOLVE SNIPPETS
    """
    port_service = {"name": "port_ssh", "type": "port", "port": 22, "state": "open"}
    check_service = {
        "display_name": "check_hd-1",
        "name": "check_hd",
        "type": "check",
        "metric": "diskio",
        "field": "read_time",
        "comparison": "greater",
        "value": 1000,
        "tag_name": "cpu",
        "tag_value": "cpu-all",
    }

    # Create Service
    a = unwrap(serve.create_edit_service)(port_service)
    assert a[1] == 200

    a = unwrap(serve.create_edit_service)(check_service)
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 2

    for item in port_service.keys():
        assert c[0][item] == port_service[item]

    for item in check_service.keys():
        assert c[1][item] == check_service[item]

    # Edit Service
    port_service["port"] = 23
    check_service["value"] = 300

    a = unwrap(serve.create_edit_service)(port_service)
    assert a[1] == 200

    a = unwrap(serve.create_edit_service)(check_service)
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 2

    for item in port_service.keys():
        assert c[0][item] == port_service[item]

    for item in check_service.keys():
        assert c[1][item] == check_service[item]


def test_delete_service(setup):
    """
    Deletes a Service
        - THIS NOW HAS IMPLICATIONS FOR SNIPPETS
        - Implications for hosts that have this service enabled
    """
    test_create_edit_host(setup)
    test_create_edit_service(setup)

    # Create snippet if not exists
    filename = "/src/snippets/check_hd-1"
    if not os.path.exists(filename):
        with open(filename, "w") as f:
            f.write(".")

    assert os.path.exists(filename)

    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1
    assert c[0]["services"] == ["open_ports", "closed_ports", "check_hd-1"]

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 2

    a = unwrap(serve.delete_service)("open_ports")
    assert a[1] == 200

    a = unwrap(serve.delete_service)("check_hd-1")
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 1

    # Check that snippet is gone
    assert not os.path.exists(filename)

    # Check that all hosts have the service deleted
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    assert len(c) == 1
    assert c[0]["services"] == ["closed_ports"]


def test_delete_service_duplicate_names(setup):
    """
    Bug: Can't delete a service when multiple display names share the same service name.
    Deleting by display_name should only affect the targeted service.
    """
    # Two services with the same 'name' but different 'display_names'
    service_a = {
        "display_name": "labyrinth-lego-ssl",
        "name": "labyrinth-lego",
        "type": "check",
        "metric": "ssl",
        "field": "expiry",
        "comparison": "greater",
        "value": 30,
    }
    service_b = {
        "display_name": "labyrinth-lego-cert",
        "name": "labyrinth-lego",
        "type": "check",
        "metric": "cert",
        "field": "valid",
        "comparison": "equals",
        "value": 1,
    }

    a = unwrap(serve.create_edit_service)(service_a)
    assert a[1] == 200

    a = unwrap(serve.create_edit_service)(service_b)
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 2

    # Delete only service_a by its display_name
    a = unwrap(serve.delete_service)("labyrinth-lego-ssl")
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 1
    assert c[0]["display_name"] == "labyrinth-lego-cert"

    # Delete service_b
    a = unwrap(serve.delete_service)("labyrinth-lego-cert")
    assert a[1] == 200

    b = serve.db["labyrinth"]["services"].find({})
    c = [x for x in b]
    assert len(c) == 0


def test_update_mac_address(setup):
    """
    There may be an odd case where a hardware failure (or VMWare reconfiguration)
    causes a MAC change.

    In that case, we would need to update the other entries in the database
    with the new MAC
    """
    test_create_edit_host(setup)
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    print("Hosts: ", c)
    assert len(c) == 1

    a = unwrap(serve.update_mac)(old_mac=c[0]["mac"], new_mac="000000")
    assert a[1] == 200
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    print("Hosts: ", c)
    assert len(c) == 1

    assert c[0]["mac"] == "000000"


def test_update_ip_address(setup):
    """Updates an IP address for the given MAC address"""
    test_create_edit_host(setup)
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    print("Hosts: ", c)
    assert len(c) == 1

    a = unwrap(serve.update_ip)(mac=c[0]["mac"], new_ip="000000")
    assert a[1] == 200
    b = serve.db["labyrinth"]["hosts"].find({})
    c = [x for x in b]
    print("Hosts: ", c)
    assert len(c) == 1

    assert c[0]["ip"] == "000000"


def test_insert_metric(setup):
    sample_data = {
        "metrics": [
            {
                "fields": {
                    "boot_time": 1625587759,
                    "context_switches": 4143261228,
                    "entropy_avail": 3760,
                    "interrupts": 1578002983,
                    "diskio": 884284,
                },
                "name": "check_hd",
                "tags": {"host": "00-00-00-00-01", "ip": "172.19.0.6"},
                "timestamp": 1625683390,
            },
        ]
    }
    """Tests inserting into database"""
    try:
        serve.db["labyrinth"]["metrics"].drop_index("metrics.timestamp_1")
    except Exception:
        print("No index found.  Continuing.")

    a = unwrap(serve.insert_metric)(sample_data)
    assert a[1] == 200

    # NOTE: We are changing to redis write cache layer

    """
    b = serve.db["labyrinth"]["metrics-latest"].find({})
    c = [x for x in b]
    assert len(c) == 1
    for item in sample_data["metrics"][0]:
        print(item)
        if item == "_id":
            pass
        elif item == "timestamp":
            assert c[0][item].replace(microsecond=0, second=0) == sample_data[
                "metrics"
            ][0][item].replace(microsecond=0, second=0)
        else:
            assert c[0][item] == sample_data["metrics"][0][item]
    """
    a = redis.Redis(host=os.environ.get("REDIS_HOST"))
    b = json.dumps(
        {
            "name": sample_data["metrics"][0]["name"],
            "tags": sample_data["metrics"][0]["tags"],
        },
        default=str,
    )
    print("test key:", b)
    c = json.loads(a.get(f"METRIC-{b}"))
    print(c)
    del c["timestamp"]
    del sample_data["metrics"][0]["timestamp"]
    assert c == sample_data["metrics"][0]
    return sample_data


def test_redis_bulk_insert(setup):
    """
    Test for Redis bulk insert of metrics
        - NOTE: I specifically do not use the dashboard to read from the Redis server directly, since we may need remote agents as well (who would not have access to this Redis instance)
    """
    key_names = []
    sample_data = {
        "metrics": [
            {
                "fields": {
                    "boot_time": 1625587759,
                    "context_switches": 4143261228,
                    "entropy_avail": 3760,
                    "interrupts": 1578002983,
                    "diskio": 884284,
                },
                "name": "check_hd",
                "tags": {"host": "00-00-00-00-01", "ip": "172.19.0.6"},
                "timestamp": 1625683390,
            },
        ]
    }
    a = unwrap(serve.insert_metric)(sample_data)
    assert a[1] == 200

    item = sample_data["metrics"][0]
    key_name = json.dumps({"name": item["name"], "tags": item["tags"]}, default=str)
    key_names.append(key_name)

    sample_data["metrics"][0]["tags"]["new_tag"] = 7
    a = unwrap(serve.insert_metric)(sample_data)
    assert a[1] == 200

    key_name = json.dumps({"name": item["name"], "tags": item["tags"]}, default=str)
    key_names.append(key_name)

    sample_data["metrics"][0]["tags"]["new_tag"] = 234
    a = unwrap(serve.insert_metric)(sample_data)
    assert a[1] == 200

    key_name = json.dumps({"name": item["name"], "tags": item["tags"]}, default=str)
    key_names.append(key_name)

    # We need to check Redis

    a = redis.Redis(host=os.environ.get("REDIS_HOST"))
    print(key_names)
    for key in a.keys(pattern="METRIC-*"):
        print(key)
        if f"METRIC-{key}" in key_names:
            print("---------")
            print("Redis key:")
            print(key)
            print(a.get(key))

    # Check the state of the metrics-latest beforehand
    b = serve.db["labyrinth"]["metrics-latest"].find({})
    current_length = len(list(b))

    a = unwrap(serve.bulk_insert)()
    assert a[1] == 200
    assert a[0] == 3

    # b = serve.db["labyrinth"]["metrics-latest"].find({})
    # c = [True for x in b if "tags" in x and x["tags"]["host"] == "00-00-00-00-01"]
    # assert len(c) == 3


def test_list_dashboard(setup):
    """
    Lists all items for the dashboard
        - Subnets
        - Hosts
        - Services
        - Links

    - This will be interesting, as localhost (whatever the scanner is) will be the top
    - Graph traversal for the given links
    """
    test_create_edit_subnet("")
    test_list_subnet("")
    test_create_edit_host("")
    test_create_edit_service("")
    test_insert_metric("")
    expected = [
        {
            "subnet": "192.168.0",
            "origin": {"ip": "127.0.0.1", "icon": "VMWare"},
            "links": {
                "ref": "start_1",
                "ip": ".175",
                "icon": "Router",
                "color": "orange",
            },
        },
        {
            "subnet": "192.168.10",
            "origin": {},
            "links": {},
            "groups": [
                {
                    "name": "Windows Servers",
                    "hosts": [
                        {
                            "ip": "192.168.10.176",
                            "subnet": "192.168.10",
                            "mac": "00-00-00-00-01",
                            "monitor": "false",
                            "group": "Windows Servers",
                            "host": "test",
                            "icon": "linux",
                            "services": [
                                {
                                    "found_service": "open_ports",
                                    "name": "open_ports",
                                    "state": False,
                                    "latest_metric": None,
                                },
                                {
                                    "name": "closed_ports",
                                    "state": False,
                                    "found_service": "closed_ports",
                                    "latest_metric": None,
                                },
                                {
                                    "name": "check_hd-1",
                                    "state": False,
                                    "latest_metric": None,
                                    "found_service": {
                                        "comparison": "greater",
                                        "display_name": "check_hd-1",
                                        "field": "read_time",
                                        "metric": "diskio",
                                        "name": "check_hd",
                                        "tag_name": "cpu",
                                        "tag_value": "cpu-all",
                                        "type": "check",
                                        "value": 300,
                                    },
                                },
                            ],
                            "class": "health",
                        }
                    ],
                }
            ],
        },
    ]

    # Time to list every area
    categories = ["subnets", "hosts", "services", "metrics"]

    for category in categories:
        print("---")
        print(
            category.upper(),
            ":",
            [x for x in serve.db["labyrinth"][category].find({})],
        )
        print("---")

    a = unwrap(serve.dashboard)(True)
    assert a[1] == 200

    b = json.loads(a[0])

    delete_keys_recursive(b)
    assert b == expected
