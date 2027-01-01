#!/usr/bin/env python3
"""
Tests for the TOML work
"""
import os
import copy
import json
import shutil

import redis
import pytest

import services
import serve
import toml

from common.test import unwrap


@pytest.fixture
def mkdir():
    """
    Ensures upload directory exists.
    """
    PATH = "/src/uploads/telegraf"
    if not os.path.exists(PATH):
        os.mkdir(PATH)
    yield "Started"
    return "Done"


# Parsed configs by text.  The comment-preserving TOML decoder takes seconds on
# the 8,600-line sample, and every test here parses the same text
PARSED = {}
real_loads = toml.loads


def cached_loads(s, decoder=None):
    """toml.loads, parsing each distinct text only once"""
    if s not in PARSED:
        PARSED[s] = real_loads(s, decoder=decoder)
    return copy.deepcopy(PARSED[s])


@pytest.fixture(scope="module")
def parsed():
    """Parses the sample config once, checking its comments survived"""
    lines = services.prepare("/src/test/sample_telegraf.conf")
    decoder = toml.TomlPreserveCommentDecoder(beforeComments=True)

    x = cached_loads("\n".join(lines), decoder=decoder)

    assert x["agent"]["interval"].val.val == "10s"
    assert [x for x in decoder.before_tags if "interval" in x["name"]][0][
        "comments"
    ] == ["Default data collection interval for all inputs"]

    # TODO: Test duplicate sections

    # TODO: Test Duplicate keys

    # TODO: Multiline Arrays
    return (x, decoder)


@pytest.fixture
def setup(parsed, monkeypatch):
    # Clear redis
    rc = redis.Redis(host="redis")
    for key in rc.keys("*"):
        rc.delete(key)

    monkeypatch.setattr(serve.toml, "loads", cached_loads)
    yield parsed


def test_output(mkdir):
    """Tests writing to TOML file"""
    a = unwrap(serve.save_conf)("TESTING", raw="# Test comment\n[Test]\n")
    assert a[1] == 200

    assert os.path.exists("/src/uploads/telegraf/TESTING.conf")

    if os.path.exists("/src/uploads/telegraf/TESTING.conf"):
        os.remove("/src/uploads/telegraf/TESTING.conf")

    assert not os.path.exists("/src/uploads/telegraf/TESTING.conf")


def test_load(mkdir):
    """
    Reads in a TOML file from disk
    """
    with open("/src/uploads/telegraf/TESTING.conf", "w") as f:
        f.write("# Test Comment\n[Test]\n")

    a = unwrap(serve.load_service)("TESTING", "json")
    assert a[1] == 200

    assert json.loads(a[0]) == {"Test": {}}

    if os.path.exists("/src/uploads/telegraf/TESTING.conf"):
        os.remove("/src/uploads/telegraf/TESTING.conf")

    assert not os.path.exists("/src/uploads/telegraf/TESTING.conf")


def test_run(mkdir):
    """
    Test runs telegraf
    """
    shutil.copy("/src/test/sample_telegraf.conf", "/src/uploads/telegraf/TESTING.conf")
    a = unwrap(serve.run_telegraf)("TESTING", 1)
    assert a[1] == 200

    assert "Telegraf" in a[0]

    if os.path.exists("/src/uploads/telegraf/TESTING.conf"):
        os.remove("/src/uploads/telegraf/TESTING.conf")

    assert not os.path.exists("/src/uploads/telegraf/TESTING.conf")


def test_generate(setup):
    """
    Tests generating an object from the TOML
    """
    lines, decoder = setup
    x = services.parse(lines["inputs"]["postgresql_extensible"][0])

    assert x["address"] == "host=localhost user=postgres sslmode=disable"
    assert x["query"] == [
        {
            "measurement": "",
            "sqlquery": "SELECT * FROM pg_stat_bgwriter",
            "version": 901,
            "withdbname": False,
            "tagvalue": "postgresql.stats",
        }
    ]


# Redis


def test_redis_structure(setup):
    """
    Push JSON of the actual structure to Redis
        - Called "master.data"

    """

    b = unwrap(serve.put_structure)()
    assert b[1] == 200

    c = unwrap(serve.get_structure)()
    assert c[1] == 200
    lines = json.loads(c[0])
    x = lines["inputs"]["postgresql_extensible"][0]
    print(x)

    assert x["address"] == "host=localhost user=postgres sslmode=disable"
    assert x["query"] == [
        {
            "measurement": "",
            "sqlquery": "SELECT * FROM pg_stat_bgwriter",
            "version": 901,
            "withdbname": False,
            "tagvalue": "postgresql.stats",
        }
    ]

    # Try with clearing redis data
    a = redis.Redis(host="redis")
    a.set("master.data", "")

    c = unwrap(serve.get_structure)()
    assert c[1] == 200
    lines = json.loads(c[0])
    x = lines["inputs"]["postgresql_extensible"][0]
    print(x)

    assert x["address"] == "host=localhost user=postgres sslmode=disable"
    assert x["query"] == [
        {
            "measurement": "",
            "sqlquery": "SELECT * FROM pg_stat_bgwriter",
            "version": 901,
            "withdbname": False,
            "tagvalue": "postgresql.stats",
        }
    ]


def test_redis_comments(setup):
    """
    Store all comments into Redis
        - Renamed - put the parent + . + name split before = and stripped
        - Call these by their keys in `decoder.before_tags`

    """
    a = unwrap(serve.put_structure)()
    assert a[1] == 200

    name = "inputs.sysstat.device_tags.sda"
    b = unwrap(serve.get_comment)(name)
    assert b[1] == 200

    assert json.loads(b[0])["comments"] == [
        "#   ## Device tags can be used to add additional tags for devices.",
        "#   ## For example the configuration below adds a tag vg with value rootvg for",
        "#   ## all metrics with sda devices.",
    ]
    assert json.loads(b[0])["multiple"] == True

    name = "inputs.execd.command"
    b = unwrap(serve.get_comment)(name)
    assert b[1] == 200

    assert json.loads(b[0])["comments"] == ["#   ## Program to run as daemon"]

    # Test the last entry too to check for comment drift
    expected = {
        "name": "[[inputs.zipkin]].port",
        "comments": [" Port on which Telegraf listens"],
        "parent": "[[inputs.zipkin]]",
        "value": "9411            # Port on which Telegraf listens",
    }
    name = "inputs.zipkin.port"
    b = unwrap(serve.get_comment)(name)
    assert b[1] == 200

    assert json.loads(b[0]) == expected


def test_every_comment_is_readable(setup):
    """Each kind of name the config has (table, array of tables, their keys) reads back"""
    unwrap(serve.put_structure)()
    names = {
        x["name"].replace("]", "").replace("[", "").strip()
        for x in services.find_comments(services.prepare())
    }
    assert {"agent", "agent.interval", "inputs.cpu", "inputs.cpu.percpu"} <= names
    rc = redis.Redis(host="redis")
    assert {x.decode() for x in rc.hkeys(serve.COMMENTS_KEY)} == names
    for name in ("agent", "agent.interval", "inputs.cpu", "inputs.cpu.percpu"):
        assert unwrap(serve.get_comment)(name)[1] == 200


def test_comments_come_from_the_config_only(setup):
    """The comment reader answers for the config's names and nothing else in Redis"""
    unwrap(serve.put_structure)()
    rc = redis.Redis(host="redis")
    rc.set("something-else", "value")
    for name in ("something-else", "master.data", serve.COMMENTS_KEY):
        assert unwrap(serve.get_comment)(name) == ("Not found", 425)


def test_structure_without_comments_is_reloaded(setup):
    """A structure cached before comments had their own hash gets them on the next read"""
    redis.Redis(host="redis").set("master.data", "{}")
    a = unwrap(serve.get_structure)()
    assert a[1] == 200
    assert "agent" in json.loads(a[0])
    assert unwrap(serve.get_comment)("agent.interval")[1] == 200
