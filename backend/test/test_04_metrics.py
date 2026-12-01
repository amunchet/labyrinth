#!/usr/bin/env python3
"""
Tests for services and metrics
"""

import time
import json

import pytest

import metrics
import serve
from common.test import unwrap


@pytest.fixture
def setup():
    """
    Sets up the Watcher
    """
    serve.db["labyrinth"]["metrics"].delete_many({})
    serve.db["labyrinth"]["metrics-latest"].delete_many({})
    serve.db["labyrinth"]["services"].delete_many({"display_name": "test"})

    # Bare small-int placeholders replaced with real epoch timestamps: a
    # typed TIMESTAMPTZ column (Postgres backend) can't round-trip an
    # arbitrary bare integer the way a schemaless Mongo field can, and real
    # writes (bulk_insert()) never produce a timestamp shaped like that
    # anyway - see MONGO_MIGRATION.md.
    serve.db["labyrinth"]["metrics"].insert_one({"timestamp": time.time() - 100})
    serve.db["labyrinth"]["metrics"].insert_one(
        {
            "timestamp": time.time(),
            "name": "test",
            "tags": {
                "host": 1234,
                "ip": 1234,
                "mac": "test",
            },
        }
    )
    serve.db["labyrinth"]["metrics-latest"].insert_one({"timestamp": time.time() - 100})
    serve.db["labyrinth"]["metrics-latest"].insert_one(
        {
            "timestamp": time.time(),
            "name": "test",
            "tags": {
                "host": 1234,
                "ip": 1234,
                "mac": "test",
            },
        }
    )

    serve.db["labyrinth"]["services"].insert_one(
        {"display_name": "test", "name": "test"}
    )

    yield "Setting up..."
    return "Finished"


def test_get_latest_metrics(setup):
    """
    Pull latest metrics from REDIS?

    May just do Mongo for the time being
    """
    a = unwrap(serve.last_metrics)(1)
    assert a[1] == 200
    b = json.loads(a[0])
    print(b)
    # last_metrics() returns the whole metrics-latest collection (the
    # `count` path param is accepted but never applied as a limit -
    # pre-existing behavior, unrelated to this migration) sorted by a field
    # name that doesn't actually exist on any document (a pre-existing bug
    # in serve.py's sort key - see MONGO_MIGRATION.md), so row order isn't
    # meaningful to assert on. Assert on content instead.
    assert len(b) == 2
    names = [item.get("name") for item in b]
    assert "test" in names
    assert None in names  # the untagged/nameless doc


def test_read_metrics(setup):
    """
    Tests reading in the metrics
    """
    a = unwrap(serve.read_metrics)("test")
    assert a[1] == 200
    b = json.loads(a[0])
    print(b)
    assert b[0]["name"] == "test"

    a = unwrap(serve.read_metrics)("test", "test")
    assert a[1] == 200
    b = json.loads(a[0])
    print(b)
    if b:  # There's an empty metric
        assert b[0]["name"] == "test"


def test_read_metrics_history_ignores_staleness(setup):
    """
    History rows must be judged on whether they passed/failed at the time
    they were recorded, not on how old they are relative to "now" - a
    History graph intentionally spans well beyond the 600s staleness window
    used for live/current status.
    """
    serve.db["labyrinth"]["services"].delete_many({"display_name": "old-check"})
    serve.db["labyrinth"]["services"].insert_one(
        {
            "display_name": "old-check",
            "name": "old-check",
            "type": "check",
            "metric": "value",
            "comparison": "equals",
            "value": "ok",
        }
    )

    old_timestamp = time.time() - 7200  # 2 hours old, well past stale_time=600
    serve.db["labyrinth"]["metrics"].insert_one(
        {
            "timestamp": old_timestamp,
            "name": "old-check",
            "fields": {"value": "ok"},
            "tags": {
                "host": "history-host",
                "ip": "history-host",
                "mac": "history-host",
                "labyrinth_name": "old-check",
            },
        }
    )

    a = unwrap(serve.read_metrics)("history-host", "old-check")
    assert a[1] == 200
    b = json.loads(a[0])
    assert len(b) == 1
    assert b[0]["judgement"] is True


def test_read_metrics_latest_still_applies_staleness(setup):
    """
    The dedicated "latest" fetch reflects current live status, so an old
    latest-value record should still be judged stale ("-1").
    """
    serve.db["labyrinth"]["services"].delete_many({"display_name": "old-check"})
    serve.db["labyrinth"]["services"].insert_one(
        {
            "display_name": "old-check",
            "name": "old-check",
            "type": "check",
            "metric": "value",
            "comparison": "equals",
            "value": "ok",
        }
    )

    old_timestamp = time.time() - 7200
    serve.db["labyrinth"]["metrics-latest"].insert_one(
        {
            "timestamp": old_timestamp,
            "name": "old-check",
            "fields": {"value": "ok"},
            "tags": {
                "host": "history-host-2",
                "ip": "history-host-2",
                "mac": "history-host-2",
                "labyrinth_name": "old-check",
            },
        }
    )

    a = unwrap(serve.read_metrics)("history-host-2", "old-check", 100, "latest")
    assert a[1] == 200
    b = json.loads(a[0])
    assert len(b) == 1
    assert b[0]["judgement"] == -1


def test_read_metrics_orders_by_metric_timestamp(setup):
    """
    Mongo insertion order (_id) can diverge from a metric's own timestamp
    (e.g. bulk-write sweep jitter). read_metrics must order its response by
    each point's own timestamp, not by insertion order, or a History graph's
    x-axis ends up out of order.
    """
    now = time.time()

    # Insert the newer point first (smaller _id) and the older point second
    # (larger _id) - deliberately the opposite of chronological order.
    serve.db["labyrinth"]["metrics"].insert_one(
        {
            "timestamp": now,
            "name": "order-check",
            "tags": {
                "host": "order-host",
                "ip": "order-host",
                "mac": "order-host",
            },
        }
    )
    serve.db["labyrinth"]["metrics"].insert_one(
        {
            "timestamp": now - 500,
            "name": "order-check",
            "tags": {
                "host": "order-host",
                "ip": "order-host",
                "mac": "order-host",
            },
        }
    )

    a = unwrap(serve.read_metrics)("order-host")
    assert a[1] == 200
    b = json.loads(a[0])
    assert len(b) == 2
    assert b[0]["timestamp"] < b[1]["timestamp"]


def test_time_judge(setup):
    """
    Tests time judgement
    """

    metric = {
        "fields": {"old": time.time_ns() - (1e9 * 100)},
        "name": "check_hd",
        "tags": {"host": "aacd4239ee68"},
        "timestamp": time.time(),
    }
    check_service = {
        "display_name": "test-1",
        "name": "check_hd",
        "metric": "old",
        "field": "old",
        "comparison": "time",
        "value": 200,
    }

    assert metrics.judge_check(metric, check_service)

    check_service["value"] = 1

    assert not metrics.judge_check(metric, check_service)


def test_metric_judge(setup):
    """
    Tests Judging a metric against a service
    """
    check_service = {
        "name": "check_hd",
        "type": "check",
        "metric": "diskio",
        "field": "read_time",
        "comparison": "greater",
        "value": 1000,
    }
    odd_service = {
        "name": "check_hd",
        "type": "check",
        "metric": "diskio",
        "field": "random_field",
        "comparison": "greater",
        "value": 5,
    }

    host = {"open_ports": [22, 23]}

    port_scan = {
        "fields": {"ports": [22, 23], "ip": "192.168.0.6"},
        "name": "open_ports",
        "tags": {
            "host": "02:42:C0:A8:00:02",
        },
        "timestamp": time.time(),
    }
    telegraf = {
        "fields": {
            "boot_time": 1625587759,
            "context_switches": 4143261228,
            "entropy_avail": 3760,
            "interrupts": 1578002983,
            "processes_forked": 884284,
            "random_field": "AAAA",
        },
        "name": "check_hd",
        "tags": {"host": "aacd4239ee68"},
        "timestamp": time.time(),
    }

    # Check metrics against service definition

    # No metric found
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    # Check if names don't match
    telegraf["name"] = "notright"
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    del telegraf["name"]
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    telegraf["name"] = "check_hd"
    temp = telegraf["fields"]
    del telegraf["fields"]

    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output
    telegraf["fields"] = temp

    telegraf["name"] = "check_hd"

    # Check Odd Service
    telegraf["fields"] = {"diskio": "AAAAAA"}
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert output

    odd_service["comparison"] = "equals"
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert not output

    odd_service["comparison"] = "less"
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert not output

    telegraf["fields"] = {"diskio": "5.32"}
    odd_service["comparison"] = "greater"
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert output

    odd_service["comparison"] = "equals"
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert not output

    odd_service["comparison"] = "less"
    output = metrics.judge(metric=telegraf, service=odd_service)
    assert not output

    # Check simple metric
    telegraf["fields"] = {"diskio": 5000}

    output = metrics.judge(metric=telegraf, service=check_service)
    assert output

    # Check changing comparison
    check_service["comparison"] = "INVALID"
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    check_service["comparison"] = "less"
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    telegraf["fields"] = {"diskio": 5}

    output = metrics.judge(metric=telegraf, service=check_service)
    assert output

    check_service["comparison"] = "equals"
    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    telegraf["fields"] = {"diskio": 1000}

    output = metrics.judge(metric=telegraf, service=check_service)
    assert output

    # Compound metrics (deep meterics)
    telegraf["fields"] = {"diskio": {"second": 1000}}
    check_service["metric"] = "diskio.second"
    output = metrics.judge(metric=telegraf, service=check_service)
    assert output

    telegraf["fields"] = {"diskio": {"second": 5000}}

    output = metrics.judge(metric=telegraf, service=check_service)
    assert not output

    ## Port scan checks

    # Open Ports - Passing
    output = metrics.judge_port(metric=port_scan, service="open_ports", host=host)
    assert output

    # Closed Ports - Passing

    output = metrics.judge_port(metric=port_scan, service="closed_ports", host=host)
    assert output

    # Open Ports - Failing
    port_scan["fields"]["ports"] = []

    output = metrics.judge_port(metric=port_scan, service="open_ports", host=host)
    assert not output

    # Closed Ports - Failing
    host["open_ports"] = [22, 23, 27, 28]
    output = metrics.judge_port(metric=port_scan, service="open_ports", host=host)
    assert not output


def test_read_metrics_closed_ports_history_reads_open_ports(setup):
    """
    closed_ports is judged from the finder's open_ports scans and nothing is
    stored under its own name, so its history must read the open_ports rows.
    """
    serve.db["labyrinth"]["metrics"].insert_one(
        {
            "timestamp": time.time(),
            "name": "open_ports",
            "fields": {"ip": "10.9.9.7", "ports": [22]},
            "tags": {
                "host": "",
                "ip": "10.9.9.7",
                "mac": "",
                "name": "open_ports",
                "labyrinth_name": "open_ports",
            },
        }
    )
    hosts = serve.db["labyrinth"]["hosts"]
    hosts.delete_many({"mac": "10.9.9.7"})
    hosts.insert_one(
        {"ip": "10.9.9.7", "mac": "10.9.9.7", "host": "ports-host", "open_ports": [22]}
    )
    try:
        for service in ("open_ports", "closed_ports"):
            a = unwrap(serve.read_metrics)("10.9.9.7", service, 10)
            assert a[1] == 200
            b = json.loads(a[0])
            assert [x["name"] for x in b] == ["open_ports"]
    finally:
        hosts.delete_many({"mac": "10.9.9.7"})
