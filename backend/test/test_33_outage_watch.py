#!/usr/bin/env python3
"""
Lines & cameras (outage_watch.py): who is told what, and when
    - Deciding, with a pretend clock: every way a line, a camera or a source
      can go down, come back, or not be known
    - Sending: one email per run, told once, never lost while mail is down
    - Reading the sources, and the cron entry, against pretend servers
    - The routes and MCP tools, on whichever database is selected
"""
import base64
import http.server
import json
import os
import socketserver
import subprocess
import sys
import threading
import time

import pytest
import redis

import outage_watch
import serve
import unifi_helper
import watcher
from ai.mcp.client import LabyrinthClient
from common.test import unwrap

rc = redis.Redis(host=os.environ.get("REDIS_HOST"))

# 14:20 local time, whatever the time zone
START = time.mktime((2026, 12, 22, 14, 20, 0, 0, 0, -1))
SOUTH = {"_id": "s", "name": "South OPNsense", "type": "opnsense", "location": "South"}
SOUTH = {**SOUTH, "url": "https://192.168.0.3", "items": []}
NVR = {"_id": "n", "name": "South NVR", "type": "unifi", "location": "South"}
NVR = {**NVR, "controller": "c", "items": []}
KREMLIN = {"_id": "k", "name": "Kremlin", "type": "kremlin", "location": "North"}
KREMLIN = {**KREMLIN, "url": "https://kremlin.test/mcp", "items": []}


def gateway(name, status="none", address="76.1.1.1", loss="0.0 %", delay="12.3 ms"):
    """One line as OPNsense's gateway_status.php reports it"""
    return {
        "name": name,
        "address": address,
        "status": status,
        "status_translated": "Online",
        "loss": loss,
        "delay": delay,
        "stddev": "1.0 ms",
        "monitor": "1.1.1.1",
    }


DEAD = {"status": "down", "loss": "100.0 %", "delay": "0.0 ms"}
UNTESTED = {"loss": "~", "delay": "~"}


def camera(mac, name, state="connected", last_seen=None):
    return {"mac": mac, "id": mac, "name": name, "state": state, "last_seen": last_seen}


class World:
    """
    Runs decide() once a pretend minute against what the sources say, sending
    an email whenever there is news and `mail` works
    """

    def __init__(self, **sources):
        self.now = START
        self.state = {}
        self.cfg = dict(outage_watch.DEFAULTS)
        self.mail = True
        self.emails = []
        self.readings = {}
        for name, (source, seen) in sources.items():
            self.readings[name] = {
                "source": source,
                "error": "",
                "refused": False,
                "expires": None,
                **seen,
            }

    def lines(self, **lines):
        """Sets the lines of the router `south`: gateway() arguments by name"""
        self.readings["south"]["rows"] = [gateway(k, **v) for k, v in lines.items()]

    def run(self, minutes=1, each=None):
        """Runs once a minute; returns the titles of what was emailed meanwhile"""
        sent = len(self.emails)
        for minute in range(minutes):
            if each:
                each(minute)
            readings = json.loads(json.dumps(list(self.readings.values())))
            # As the cron run does, the state goes through JSON
            self.state, messages = outage_watch.decide(
                json.loads(json.dumps(self.state)), readings, self.now, self.cfg
            )
            if messages and self.mail:
                self.emails.append(messages)
                outage_watch.settle(self.state, messages, self.now)
            self.now += 60
        return [x["title"] for email in self.emails[sent:] for x in email]

    def text(self):
        """The last email's text"""
        return outage_watch.email(self.emails[-1], self.now)[1]

    def item(self, name):
        sources = [x["source"] for x in self.readings.values()]
        [found] = [
            x
            for x in outage_watch.view(self.state, sources)["items"]
            if name in (x["name"], x["original_name"])
        ]
        return found


@pytest.fixture
def south():
    world = World(south=(SOUTH, {"rows": []}))
    world.lines(Volo={}, Mediacom={})
    assert world.run(5) == []
    return world


# Lines


def test_line_down_is_told_once_and_once_more_when_it_is_back(south):
    south.lines(Volo=DEAD, Mediacom={})
    assert south.run(5) == []
    assert south.run(1) == ["South: Volo line is down"]
    assert "Since 14:25. It does not answer." in south.text()
    assert "Mediacom still works, so South is online." in south.text()
    assert south.item("Volo")["told"]
    assert south.run(3 * 24 * 60) == []  # no reminders

    south.lines(Volo={}, Mediacom={})
    assert south.run(2) == []
    assert south.run(1) == ["South: Volo line is back"]
    assert "from Dec 22 14:25 to 14:31 (3 days)" in south.text()
    assert south.run(60) == []


def test_blip_is_never_told(south):
    south.lines(Volo=DEAD, Mediacom={})
    south.run(1)
    south.lines(Volo={}, Mediacom={})
    assert south.run(30) == []

    # Nor one that ends just before the 5 minutes are up
    south.lines(Volo=DEAD, Mediacom={})
    south.run(5)
    south.lines(Volo={}, Mediacom={})
    assert south.run(30) == []


def test_line_that_flaps_every_minute_is_told_once(south):
    def flap(minute):
        south.lines(Volo={} if minute % 2 else DEAD, Mediacom={})

    assert south.run(60, flap) == ["South: Volo line is down"]
    south.lines(Volo={}, Mediacom={})
    assert south.run(5) == ["South: Volo line is back"]


def test_main_and_backup_down_are_one_email(south):
    south.lines(Volo=DEAD, Mediacom=DEAD)
    assert south.run(10) == ["South: Mediacom line is down", "South: Volo line is down"]
    assert len(south.emails) == 1
    subject, text, html = outage_watch.email(south.emails[0], south.now)
    assert subject.startswith("[Labyrinth] 2 changes: South: Mediacom line is down; ")
    assert text.count("That was the last working line, so South is offline.") == 2
    assert "<strong>South: Volo line is down</strong>" in html


def test_line_without_an_address_is_down_although_it_reports_online(south):
    for address in ("~", ""):
        south.lines(Volo={**UNTESTED, "address": address}, Mediacom={})
        assert south.run(6) == ["South: Volo line is down"]
        assert "no address" in south.text()
        # Not tested, but the address it lacked is there again
        south.lines(Volo={}, Mediacom={})
        assert south.run(3) == ["South: Volo line is back"]


def test_untested_line_is_told_as_unknown_and_never_as_fine(south):
    south.lines(Volo=UNTESTED, Mediacom={})
    assert south.run(60) == ["South: I can't tell whether the Volo line works"]
    assert "does not test this line" in south.text()
    assert south.item("Volo")["status"] == "untested"

    # The other line's message does not count on it
    south.lines(Volo=UNTESTED, Mediacom=DEAD)
    assert south.run(6) == ["South: Mediacom line is down"]
    assert "Volo may still work, but the router does not test it" in south.text()

    south.lines(Volo={}, Mediacom=DEAD)
    assert south.run(3) == ["South: the Volo line is tested again"]


def test_line_whose_test_is_switched_off_while_down_is_not_told_as_back(south):
    south.lines(Volo=DEAD, Mediacom={})
    assert south.run(6) == ["South: Volo line is down"]
    south.lines(Volo=UNTESTED, Mediacom={})
    assert south.run(30) == ["South: I can't tell whether the Volo line works"]


def test_line_too_slow_for_the_routers_limits_is_not_called_dead(south):
    """South's backup: "down" at 0 % loss, 100.9 ms (its limits are 50/100 ms)"""
    slow = {"status": "down", "loss": "0.0 %", "delay": "100.9 ms"}
    south.lines(Volo={}, Mediacom=slow)
    assert south.run(6) == ["South: Mediacom line is down"]
    assert "stopped using it because it is too slow (101 ms)" in south.text()

    south.lines(Volo=DEAD, Mediacom=slow)
    assert south.run(6) == ["South: Volo line is down"]
    assert "It does not answer." in south.text()

    south.lines(Volo={}, Mediacom={**slow, "loss": "30.0 %"})
    south.run(5)
    assert "loses too much data (30 %)" in south.item("Mediacom")["detail"]
    for silent in ({"loss": "90.0 %", "delay": "100.9 ms"}, UNTESTED):
        south.lines(Volo={}, Mediacom={"status": "down", **silent})
        south.run(1)
        assert south.item("Mediacom")["detail"] == "It does not answer."


def test_poor_line_shows_on_the_page_but_is_not_told(south):
    for status in ("loss", "delay", "delay+loss"):
        south.lines(Volo={"status": status, "delay": "300.0 ms"}, Mediacom={})
        assert south.run(10) == []
        assert south.item("Volo")["status"] == "slow"


def test_line_forced_down(south):
    south.lines(Volo={"status": "force_down", **UNTESTED}, Mediacom={})
    assert south.run(6) == ["South: Volo line is down"]
    assert "marked as down" in south.text()


def test_vanished_line_is_down_until_ticked_as_not_in_use(south):
    south.lines(Mediacom={})
    assert south.run(6) == ["South: Volo line is down"]
    assert "no longer lists it" in south.text()
    south.readings["south"]["source"] = {
        **SOUTH,
        "items": [{"id": "Volo", "watch": False}],
    }
    assert south.run(6) == []
    assert [x["name"] for x in outage_watch.view(south.state, [SOUTH])["items"]] == [
        "Mediacom"
    ]


def test_ipv6_lines_are_left_out_unless_ticked(south):
    six = {"OPT2_DHCP6": {**UNTESTED, "address": "~"}, "TUNNEL": {"address": "fe80::1"}}
    south.lines(Volo={}, Mediacom={}, **six)
    south.run(1)
    south.lines(Volo={}, Mediacom={}, **{k: DEAD | {"address": "~"} for k in six})
    assert south.run(30) == []
    south.readings["south"]["source"] = {
        **SOUTH,
        "items": [{"id": "OPT2_DHCP6", "watch": True}],
    }
    assert south.run(30) == ["South: OPT2_DHCP6 line is down"]


def test_own_names_and_lines_not_in_use(south):
    south.readings["south"]["source"] = {
        **SOUTH,
        "items": [
            {"id": "Volo", "name": "Fiber", "watch": True},
            {"id": "Mediacom", "watch": False},
        ],
    }
    south.lines(Volo=DEAD, Mediacom=DEAD)
    assert south.run(30) == ["South: Fiber line is down"]
    assert "the last working line" in south.text()


# Sources that do not answer


def test_source_that_does_not_answer_is_its_own_message(south):
    south.lines(Volo=DEAD, Mediacom={})
    south.run(6)
    south.readings["south"]["error"] = "It does not answer."
    assert south.run(30) == ["South: I can't see the router"]
    assert "Since 14:31. It does not answer. (South OPNsense)" in south.text()
    item = south.item("Mediacom")
    assert (item["blind"], item["status"]) == (True, "up")

    # What it watched is neither told nor cleared meanwhile
    south.readings["south"]["error"] = ""
    assert south.run(5) == ["South: I can see the router again"]
    south.lines(Volo={}, Mediacom={})
    assert south.run(3) == ["South: Volo line is back"]


def test_router_that_refuses_the_key(south):
    south.readings["south"].update(error="It refuses our key.", refused=True)
    assert south.run(6) == ["South: I can't see the router"]
    assert "It refuses our key." in south.text()


def test_time_without_answers_does_not_count(south):
    """A line seen down for 2 minutes is not told on the word of a router that then went quiet"""
    south.lines(Volo=DEAD, Mediacom={})
    south.run(3)
    south.readings["south"]["error"] = "It does not answer."
    south.run(4)
    south.readings["south"]["error"] = ""
    assert south.run(2) == []
    assert south.run(2) == ["South: Volo line is down"]


def test_all_sources_of_a_place_stop_together():
    world = World(
        south=(SOUTH, {"rows": [gateway("Volo")]}),
        nvr=(NVR, {"rows": [camera("AA:BB:CC:00:00:01", "Dock")]}),
        kremlin=(KREMLIN, {"latest": {"Gate": "1.jpg"}, "names": ["Gate"]}),
    )
    world.run(2)

    def outage(minute):
        world.readings["kremlin"]["latest"] = {"Gate": "{}.jpg".format(world.now)}
        # The recorder is noticed two minutes after the router
        world.readings["south"]["error"] = "It does not answer."
        world.readings["nvr"]["error"] = "It does not answer." if minute > 1 else ""

    assert world.run(20, outage) == ["South: I can't see anything there"]
    assert "South OPNsense and South NVR stopped answering at 14:22" in world.text()

    def back(minute):
        world.readings["kremlin"]["latest"] = {"Gate": "{}.jpg".format(world.now)}
        world.readings["south"]["error"] = ""
        world.readings["nvr"]["error"] = "It does not answer." if minute < 2 else ""

    assert world.run(10, back) == ["South: I can see it again"]


def test_source_pointed_at_another_device_or_deleted_forgets_what_it_watched(south):
    south.lines(Volo=DEAD, Mediacom={})
    south.run(6)
    south.readings["south"]["source"] = {**SOUTH, "url": "https://192.168.0.4"}
    south.lines(WAN={})
    assert south.run(10) == []
    south.readings.clear()
    assert south.run(1) == []
    assert south.state["items"] == {}


# Cameras of the UniFi recorder

AXIS = "AXIS M2035-LE"
OLD, WORKING = "B8:A4:4F:C5:7A:87", "B8:A4:4F:C5:81:24"


def test_same_named_cameras_are_told_apart():
    october = time.mktime((2025, 10, 21, 9, 48, 0, 0, 0, -1))
    dead = camera(OLD, AXIS, "disconnected", october)
    world = World(nvr=(NVR, {"rows": [dead, camera(WORKING, AXIS)]}))
    assert world.run(30) == ["South: camera AXIS M2035-LE (…7A:87) is down"]
    assert "Since Oct 21, 2025 09:48." in world.text()

    # The second one fails later: unseen when cameras went by their name
    world.readings["nvr"]["rows"][1] = camera(WORKING, AXIS, "disconnected")
    assert world.run(30) == ["South: camera AXIS M2035-LE (…81:24) is down"]
    world.readings["nvr"]["rows"][1] = camera(WORKING, AXIS)
    assert world.run(3) == ["South: camera AXIS M2035-LE (…81:24) is back"]


def test_camera_that_only_keeps_connecting_or_is_gone_is_down():
    world = World(nvr=(NVR, {"rows": [camera(OLD, "Dock"), camera(WORKING, "Gate")]}))
    world.run(1)
    world.readings["nvr"]["rows"] = [camera(OLD, "Dock", "connecting", START)]
    assert world.run(10) == [
        "South: camera Dock is down",
        "South: camera Gate is down",
    ]
    assert 'stuck in "connecting"' in world.text()
    assert "no longer lists it" in world.text()


def test_stale_recorder_is_not_all_fine_nor_all_down():
    world = World(nvr=(NVR, {"rows": [camera(OLD, "Dock")]}))
    world.run(1)
    world.readings["nvr"]["error"] = "Labyrinth has not heard from it."
    assert world.run(30) == ["South: I can't see the camera recorder"]
    assert "whether its cameras work" in world.text()


# Kremlin


class Kremlin(World):
    """Kremlin with `count` cameras that each send a picture a second"""

    def __init__(self, count, **reading):
        self.names = ["Cam {}".format(chr(65 + i)) for i in range(count)]
        self.sending = set(self.names)
        self.counter = 20000
        seen = {"latest": {}, "names": self.names, **reading}
        super().__init__(kremlin=(KREMLIN, seen))
        assert self.play(3) == []

    def play(self, minutes, each=None):
        def tick(minute):
            self.counter += 60
            latest = self.readings["kremlin"]["latest"]
            for name in self.sending:
                latest[name.replace(" ", "_")] = "image{}.jpg".format(self.counter)
            if each:
                each(minute)

        return self.run(minutes, tick)


def test_kremlin_camera_without_new_pictures():
    world = Kremlin(8)
    world.sending.remove("Cam B")
    assert world.play(9) == []
    assert world.play(1) == ["North: camera Cam B is down"]
    assert "Since 14:22. It sends no new pictures." in world.text()
    world.sending.add("Cam B")
    assert world.play(3) == ["North: camera Cam B is back"]


def test_kremlin_moving_its_pictures_away_and_counter_restarts_are_normal():
    world = Kremlin(8)

    def move(minute):
        if minute % 10 == 9:
            world.readings["kremlin"]["latest"].clear()
        if minute == 25:
            world.counter = 0

    assert world.play(60, move) == []
    # A dead camera stays missing after the move
    world.sending.remove("Cam B")
    assert world.play(30, move) == ["North: camera Cam B is down"]


def test_kremlin_camera_that_sends_now_and_then_is_not_down():
    """Any new picture starts the 10 minutes again, also a single one"""
    world = Kremlin(8)
    world.sending.remove("Cam B")

    def now_and_then(minute):
        latest = world.readings["kremlin"]["latest"]
        if minute % 8 == 0:
            latest["Cam_B"] = "image{}.jpg".format(minute)

    assert world.play(60, now_and_then) == []


def test_listed_kremlin_cameras_that_send_nothing_are_one_email_until_unticked():
    world = Kremlin(8, names=["Cam {}".format(x) for x in "ABCDEFGHXYZ"])
    assert world.play(60) == ["North: camera Cam {} is down".format(x) for x in "XYZ"]
    assert len(world.emails) == 1
    assert "no picture since I started watching" in world.text()
    ticks = [{"id": "Cam_" + x, "watch": False} for x in "XYZ"]
    world.readings["kremlin"]["source"] = {**KREMLIN, "items": ticks}
    assert world.play(30) == []
    assert not world.item("Cam X")["watch"]


def test_all_kremlin_cameras_stop_together():
    world = Kremlin(28)
    world.sending.clear()
    assert world.play(30) == ["North: all 28 cameras stopped"]
    assert "stopped at 14:22, so most likely it is Kremlin itself" in world.text()
    assert world.item("Cam A")["told"]

    world.sending = set(world.names)
    assert world.play(30) == ["North: all 28 cameras are back"]
    assert "from 14:22 to 14:53 (31 minutes)" in world.text()


def test_most_cameras_stop_and_some_stay_away():
    world = Kremlin(10)
    world.sending = {"Cam A", "Cam B"}
    assert world.play(15) == ["North: 8 of the 10 cameras stopped"]

    # One returns early: told by itself.  Then the rest, but for one
    world.sending.add("Cam C")
    assert world.play(10) == ["North: camera Cam C is back"]
    world.sending = set(world.names) - {"Cam D"}
    assert world.play(10) == ["North: 6 of the 10 cameras are back"]
    assert "Still down: Cam D." in world.text()
    world.sending.add("Cam D")
    assert world.play(10) == ["North: camera Cam D is back"]


def test_four_cameras_are_told_one_by_one():
    world = Kremlin(6)
    world.sending = {"Cam A", "Cam B"}
    assert len(world.play(15)) == 4
    assert len(world.emails) == 1


def test_kremlin_silence_does_not_make_its_cameras_look_dead():
    world = Kremlin(8)
    world.readings["kremlin"]["error"] = "It does not answer."
    assert world.play(20) == ["North: I can't see Kremlin"]
    world.readings["kremlin"].update(error="", latest={})
    # The first answer comes just as the pictures were moved away
    assert world.play(1, lambda _: world.readings["kremlin"]["latest"].clear()) == []
    assert world.play(20) == ["North: I can see Kremlin again"]


def test_kremlin_camera_list_changes():
    """Without a list the folders do; saving a camera takes it off the list for a moment"""
    world = Kremlin(6, names=[])
    assert world.item("Cam A")["status"] == "up"
    world.readings["kremlin"]["names"] = ["Cam A", "Cam B", "1st Gate"]
    assert world.play(6) == ["North: I can't tell whether the camera 1st Gate works"]
    names = [x["name"] for x in outage_watch.view(world.state, [KREMLIN])["items"]]
    assert names == ["1st Gate", "Cam A", "Cam B"]
    world.readings["kremlin"]["names"] = ["Cam A", "1st Gate"]
    world.sending.remove("Cam B")
    assert world.play(11) == ["North: camera Cam B is down"]


def test_kremlin_token_is_announced_a_week_before_it_ends():
    world = Kremlin(6, expires=START + 7 * 86400 + 3600)
    assert world.play(56) == []
    assert world.play(120) == ["North: the token for Kremlin ends on Dec 29 15:20"]
    assert "/admin/" in world.text()
    world.readings["kremlin"]["expires"] = START + 90 * 86400
    assert world.play(30) == []


def test_token_end():
    def jwt(claims):
        part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        return "x.{}.y".format(part.rstrip("="))

    assert outage_watch.token_end(jwt({"exp": 1800000000})) == 1800000000
    for bad in (jwt({}), jwt([]), "secret", "", "a.b.c"):
        assert outage_watch.token_end(bad) is None


# When Labyrinth itself is in trouble


def test_down_is_told_late_when_mail_fails(south):
    south.mail = False
    south.lines(Volo=DEAD, Mediacom={})
    assert south.run(16) == []
    south.mail = True
    assert south.run(1) == ["South: Volo line is down"]
    assert "Since 14:25." in south.text()
    assert south.run(10) == []
    late = outage_watch.email(south.emails[-1], south.now, south.now - 600)[1]
    assert "This comes late" in late


def test_back_before_it_could_be_told_is_one_message(south):
    """North's only line: no mail gets out until the line itself is back"""
    south.mail = False
    south.lines(Volo=DEAD, Mediacom=DEAD)
    assert south.run(11) == []
    south.mail = True
    south.lines(Volo={}, Mediacom={})
    assert south.run(10) == [
        "South: Mediacom line was down",
        "South: Volo line was down",
    ]
    assert len(south.emails) == 1
    assert "It was down from 14:25 to 14:36 (11 minutes)." in south.text()


def test_two_outages_while_mail_fails_are_both_told(south):
    south.mail = False
    for state in (DEAD, {}, DEAD):
        south.lines(Volo=state, Mediacom={})
        south.run(10)
    south.mail = True
    assert south.run(1) == ["South: Volo line was down", "South: Volo line is down"]


def test_group_back_before_it_could_be_told():
    world = Kremlin(10)
    world.mail = False
    world.sending = {"Cam A"}
    world.play(15)
    world.sending = set(world.names) - {"Cam D"}
    world.play(15)
    world.sending = set(world.names)
    world.play(5)
    world.mail = True
    assert world.play(2) == [
        "North: 8 of the 10 cameras were down",
        "North: camera Cam D is back",
    ]


def test_lost_state_tells_what_is_down_once_more(south):
    south.lines(Volo=DEAD, Mediacom={})
    south.run(10)
    south.state = {}
    assert south.run(30) == ["South: Volo line is down"]


def test_labyrinth_off_for_an_hour_starts_the_clocks_again(south):
    south.lines(Volo=DEAD, Mediacom={})
    south.run(3)
    south.now += 3600
    assert south.run(5) == []
    assert south.run(1) == ["South: Volo line is down"]
    assert "Since 15:28." in south.text()

    # What was told stays told, and what had run out but not got out is not lost
    south.now += 3600
    assert south.run(10) == []
    south.mail = False
    south.lines(Volo=DEAD, Mediacom=DEAD)
    south.run(7)
    south.now += 3600
    south.mail = True
    south.lines(Volo=DEAD, Mediacom={})
    assert south.run(10) == ["South: Mediacom line was down"]

    world = Kremlin(8)
    world.now += 3600
    assert (
        world.play(20, lambda m: m or world.readings["kremlin"]["latest"].clear()) == []
    )


def test_unwatching_everything_that_is_down_leaves_nothing_behind():
    world = Kremlin(6)
    world.sending.clear()
    world.play(15)
    ticks = [{"id": x.replace(" ", "_"), "watch": False} for x in world.names]
    world.readings["kremlin"]["source"] = {**KREMLIN, "items": ticks}
    assert world.play(5) == []
    assert world.state["groups"] == {}


def test_names_from_outside_stay_harmless(south):
    south.lines(**{"<b>Volo</b>\r\nBcc: x@y.z": DEAD, "Mediacom": {}})
    south.run(6)
    subject, _, html = outage_watch.email(south.emails[-1], south.now)
    assert "\n" not in subject and "\r" not in subject
    assert "&lt;b&gt;Volo&lt;/b&gt;" in html


def test_durations():
    texts = [outage_watch.duration(x) for x in (20, 660, 7500, 86400, 280000)]
    assert texts == [
        "1 minute",
        "11 minutes",
        "2 hours 5 minutes",
        "1 day",
        "3 days 5 hours",
    ]


# The cron run, against pretend servers


class Pretend(http.server.BaseHTTPRequestHandler):
    """A router (/api/routes/...) and Kremlin (/mcp) in one"""

    gateways = {"items": [], "status": "ok"}
    pictures = {}
    calls = []
    status = 200

    def answer(self, body, status=None):
        self.send_response(status or self.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        login = "Basic " + base64.b64encode(b"KEY:SECRET").decode()
        ok = self.headers["Authorization"] == login
        if self.path != "/api/routes/gateway/status" or not ok:
            return self.answer({"status": 401}, 401)
        self.answer(self.gateways)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers["Authorization"] != "Bearer TOKEN":
            return self.answer({}, 403)
        tool = body["params"]["name"]
        self.calls.append(tool)
        if tool == "latest_uploads":
            result = self.pictures
        else:
            result = [{"name": "Front Door", "ip_and_port": "root:pass@10.0.0.9"}]
        failed = result is None
        content = [{"type": "text", "text": json.dumps(result)}]
        self.answer(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": content, "isError": failed},
            }
        )

    def log_message(self, *args):
        pass


class Mail(socketserver.StreamRequestHandler):
    """Just enough SMTP to take an email"""

    inbox = []
    up = True

    def handle(self):
        def say(text):
            self.wfile.write((text + "\r\n").encode())

        if not self.up:
            return say("421 closed")
        say("220 pretend")
        for line in self.rfile:
            word = line.strip().upper()
            if word == b"DATA":
                say("354 go on")
                body = b""
                while not body.endswith(b"\r\n.\r\n"):
                    body += self.rfile.readline()
                self.inbox.append(body.decode())
                say("250 taken")
            elif word == b"QUIT":
                return say("221 bye")
            else:
                say("250 ok")


COLLECTIONS = ["outage_sources", "unifi_controllers", "locations", "settings"]


@pytest.fixture
def clean():
    def wipe():
        for name in COLLECTIONS:
            serve.db["labyrinth"][name].delete_many({})
        for pattern in ("outage-watch:*", "unifi:*", "alert-backoff:outage-watch"):
            for key in rc.keys(pattern):
                rc.delete(key)

    wipe()
    yield
    wipe()


@pytest.fixture
def servers(clean, monkeypatch):
    """The pretend servers, on real ports; returns the web server's address"""
    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Pretend)
    mail = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Mail)
    for server in (web, mail):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    Pretend.gateways = {"items": [gateway("Volo"), gateway("Mediacom")], "status": "ok"}
    Pretend.pictures = {"Front_Door": "image1.jpg"}
    Pretend.status = 200
    Pretend.calls.clear()
    Mail.inbox.clear()
    Mail.up = True
    for name, value in {
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(mail.server_address[1]),
        "SMTP_FROM": "labyrinth@example.com",
        "SMTP_USER": "",
        "SMTP_PASS": "",
        "SMTP_STARTTLS": "false",
        "SMTP_SSL": "false",
    }.items():
        monkeypatch.setenv(name, value)
    serve.db["labyrinth"]["settings"].insert_one(
        {"name": "ai_alert_recipients", "value": "owner@example.com"}
    )
    yield "http://127.0.0.1:{}".format(web.server_address[1])
    for server in (web, mail):
        server.shutdown()
        server.server_close()


def save(**data):
    return unwrap(serve.create_edit_outage_source)(data)


def add(**data):
    raw, status = save(**data)
    assert status == 200, raw
    return json.loads(raw)["_id"]


def add_router(url, **fields):
    unwrap(serve.create_edit_location)({"name": "South"})
    router = {"name": "South OPNsense", "type": "opnsense", "location": "South"}
    return add(**{**router, "url": url, "key": "KEY", "secret": "SECRET", **fields})


@pytest.fixture
def alerts(monkeypatch):
    """Records Alertmanager calls as (method, path, alert name); `fail` breaks it"""
    calls = []

    class Answer:
        ok = True
        text = ""

        def raise_for_status(self):
            pass

        def json(self):
            return {"silenceID": "s{}".format(len(calls))}

    def fake(method, path, **kwargs):
        if fake.fail:
            raise ConnectionError("Alertmanager is down")
        body = json.loads(kwargs.get("data") or "null")
        name = path
        if path == "/alerts":
            firing = body[0]["endsAt"] > watcher._iso(time.time())
            name = body[0]["labels"]["alertname"] + ("" if firing else " (resolved)")
        elif path == "/silences":
            name = "muted: " + body["matchers"][0]["value"]
        calls.append(name)
        return Answer()

    fake.fail = False
    fake.calls = calls
    monkeypatch.setattr(watcher, "_alertmanager", fake)
    return fake


@pytest.fixture
def clock(monkeypatch):
    """Runs main() once a pretend minute"""
    now = {"t": START}
    monkeypatch.setattr(time, "time", lambda: now["t"])

    def run(minutes):
        for _ in range(minutes):
            outage_watch.main()
            now["t"] += 60

    return run


def subjects():
    """Subjects of the emails so far, without the mail format's line folding"""
    found = []
    for mail in Mail.inbox:
        [subject] = [
            x
            for x in mail.replace("\r\n ", " ").split("\r\n")
            if x.startswith("Subject: ")
        ]
        found.append(subject[len("Subject: ") :])
    return found


def test_cron_run_emails_and_alerts_once(servers, alerts, clock):
    add_router(servers)
    clock(3)
    assert (Mail.inbox, alerts.calls) == ([], [])

    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    clock(30)
    assert subjects() == ["[Labyrinth] South: Volo line is down"]
    assert "To: owner@example.com" in Mail.inbox[0]
    down = "South: Volo line is down"
    assert set(alerts.calls) == {down, "muted: " + down}
    assert alerts.calls.count("muted: " + down) == 1

    alerts.calls.clear()
    Pretend.gateways["items"][0] = gateway("Volo")
    clock(10)
    assert subjects()[1:] == ["[Labyrinth] South: Volo line is back"]
    # Alertmanager says "resolved" itself, once the silence is lifted
    unmuted, resolved = alerts.calls[-2:]
    assert unmuted.startswith("/silence/")
    assert resolved == down + " (resolved)"


def test_recovery_alertmanager_no_longer_remembers_is_announced(servers, alerts, clock):
    """After twice its repeat_interval it would not say "resolved" at all"""
    add_router(servers)
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    clock(6)
    state = json.loads(rc.get(outage_watch.STATE_KEY))
    [cur] = [x["cur"] for x in state["items"].values() if x["cur"]]
    cur["told"] -= 9 * 3600
    rc.set(outage_watch.STATE_KEY, json.dumps(state))
    Pretend.gateways["items"][0] = gateway("Volo")
    clock(5)
    assert alerts.calls.count("South: Volo line is back") == 1
    assert alerts.calls[-1] == "muted: South: Volo line is back"


def test_mail_failure_does_not_stop_alerts_nor_lose_the_message(servers, alerts, clock):
    add_router(servers)
    Mail.up = False
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    clock(16)
    down, was = "South: Volo line is down", "South: Volo line was down"
    # Not muted: this may well not have got out either
    assert set(alerts.calls) == {down}
    assert json.loads(unwrap(serve.outage_status)()[0])["mail_failed_since"]

    Pretend.gateways["items"][0] = gateway("Volo")
    Mail.up = True
    clock(10)
    assert subjects() == ["[Labyrinth] " + was]
    assert "This comes late" in Mail.inbox[0]
    assert alerts.calls[-2:] == [was, "muted: " + was]
    assert not json.loads(unwrap(serve.outage_status)()[0])["mail_failed_since"]


def test_alertmanager_failure_does_not_stop_mail_nor_lose_the_announcement(
    servers, alerts, clock
):
    add_router(servers)
    alerts.fail = True
    Mail.up = False
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    clock(10)
    Mail.up = True
    Pretend.gateways["items"][0] = gateway("Volo")
    clock(5)
    assert subjects() == ["[Labyrinth] South: Volo line was down"]
    alerts.fail = False
    clock(5)
    assert alerts.calls == [
        "South: Volo line was down",
        "muted: South: Volo line was down",
    ]


def test_without_recipients_nothing_piles_up(servers, alerts, clock, monkeypatch):
    monkeypatch.delenv("EMAIL_TO", raising=False)
    serve.db["labyrinth"]["settings"].delete_many({})
    add_router(servers)
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    clock(6)
    assert Mail.inbox == []
    assert "muted: South: Volo line is down" in alerts.calls


def test_real_cron_entry_as_its_own_process(servers):
    """What cron/outage_watch.sh starts, with 5 minutes passing between two runs"""
    add_router(servers)
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    folder = os.path.dirname(outage_watch.__file__)

    def run():
        done = subprocess.run(
            [sys.executable, "outage_watch.py"],
            cwd=folder,
            env={**os.environ, "PYTHONPATH": "."},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout.strip().split("\n")[-1])

    assert run() == {"sources": 1, "messages": [], "sent": True}
    state = json.loads(rc.get(outage_watch.STATE_KEY))
    for item in state["items"].values():
        if item["cur"]:
            item["cur"]["clock"] -= 300
            item["cur"]["since"] -= 300
    rc.set(outage_watch.STATE_KEY, json.dumps(state))
    assert run()["messages"] == ["South: Volo line is down"]
    assert run()["messages"] == []
    assert subjects() == ["[Labyrinth] South: Volo line is down"]
    # This one went to the real Alertmanager: leave no alert behind
    watcher.report_problems(rc, "outage-watch", [], None, hold=300)


# Reading the sources


def read(source):
    controllers = {source.get("controller")}
    return outage_watch.fetch({"_id": "x", **source}, controllers, rc)


def test_reading_a_router(servers):
    router = {"type": "opnsense", "url": servers, "key": "KEY", "secret": "SECRET"}
    assert [x["name"] for x in read(router)["rows"]] == ["Volo", "Mediacom"]

    refused = read({**router, "secret": "wrong"})
    assert (refused["error"], refused["refused"]) == ("It refuses our key", True)
    for answer in (
        {"items": [], "status": "failed"},
        {"items": [], "status": "ok"},
        {"items": [gateway("Volo")], "status": "failed"},
    ):
        Pretend.gateways = answer
        assert read(router)["error"] == "Its line test does not answer"
    for answer in ([], {"status": "ok", "items": [{"address": "~"}]}):
        Pretend.gateways = answer
        assert "don't understand" in read(router)["error"]
    Pretend.status = 500
    assert "HTTP 500" in read(router)["error"]
    assert (
        read({**router, "url": "http://127.0.0.1:1"})["error"] == "It does not answer"
    )
    assert read({**router, "url": "https" + servers[4:]})["error"]


def test_reading_kremlin_asks_for_the_camera_list_once_an_hour(servers, capsys):
    kremlin = {"type": "kremlin", "url": servers + "/mcp", "token": "TOKEN"}
    for _ in range(3):
        reading = read(kremlin)
        assert reading["latest"] == {"Front_Door": "image1.jpg"}
        assert reading["names"] == ["Front Door"]
    assert Pretend.calls.count("list_cameras") == 1
    # Only the names are kept: the answer may hold logins
    assert rc.get(outage_watch.NAMES_KEY.format("x")) == b'["Front Door"]'
    assert 0 < rc.ttl(outage_watch.NAMES_ASKED_KEY.format("x")) <= 3600

    Pretend.pictures = None
    assert "could not say" in read(kremlin)["error"]
    refused = read({**kremlin, "token": "old"})
    assert (refused["error"], refused["refused"]) == ("It refuses our token", True)


def test_failing_camera_list_is_survived(servers, monkeypatch, capsys):
    kremlin = {"type": "kremlin", "url": servers + "/mcp", "token": "TOKEN"}
    real = outage_watch._kremlin_tool

    def broken(source, tool):
        if tool == "list_cameras":
            raise ValueError("root:pass@10.0.0.9")
        return real(source, tool)

    monkeypatch.setattr(outage_watch, "_kremlin_tool", broken)
    reading = read(kremlin)
    assert (reading["error"], reading["names"]) == ("", [])
    assert "root:pass" not in capsys.readouterr().out


def test_reading_the_unifi_snapshot(clean):
    source = {"type": "unifi", "controller": "c"}
    good = {
        "fetched_at": time.time(),
        "error": "",
        "stale": False,
        "protect": {"error": "", "stale": False, "cameras": [camera(OLD, AXIS)]},
    }

    def snapshot(**changes):
        rc.set(unifi_helper.CACHE_KEY.format("c"), json.dumps({**good, **changes}))
        reading = read(source)
        return reading["error"] or reading["rows"]

    assert snapshot() == [camera(OLD, AXIS)]
    assert snapshot(error="Timed out", stale=True) == "It does not answer"
    assert snapshot(error="Login refused (HTTP 403)") == "It refuses our key"
    protect = {**good["protect"], "error": "HTTP 502"}
    assert snapshot(protect=protect) == "It does not answer"
    assert snapshot(protect={**good["protect"], "stale": True}).startswith("Labyrinth")
    assert "not heard" in snapshot(fetched_at=time.time() - 301)
    assert "not watched" in snapshot(protect=None)
    rc.delete(unifi_helper.CACHE_KEY.format("c"))
    assert "not heard" in read(source)["error"]
    assert "no longer set up" in outage_watch.fetch(source, set(), rc)["error"]


def test_unifi_keeps_showing_cameras_but_no_longer_alerts_them():
    snapshot = {
        "_id": "c",
        "name": "NVR",
        "error": "",
        "sites": [],
        "protect": {
            "error": "",
            "cameras": [{**camera(OLD, AXIS, "disconnected"), "location": "South"}],
        },
    }
    [alert] = unifi_helper.problems([snapshot])[0]
    assert alert["alert_name"] == "UniFi Camera Offline"
    assert unifi_helper.problems([snapshot], {"c"}) == ([], [])
    assert len(unifi_helper.problems([snapshot], {"other"})[0]) == 1
    snapshot["error"] = "Timed out"
    assert unifi_helper.problems([snapshot], {"c"}) == ([], [])


# Routes and MCP tools


def test_source_routes_keep_secrets(clean):
    source_id = add_router("https://192.168.0.3/")
    find = lambda: serve.db["labyrinth"]["outage_sources"].find_one({})  # noqa: E731
    assert find()["url"] == "https://192.168.0.3"
    raw = unwrap(serve.outage_status)()[0]
    assert "SECRET" not in raw and '"KEY"' not in raw
    [listed] = json.loads(raw)["sources"]
    assert (listed["has_secret"], listed["status"]) == (True, "waiting")

    # Blank keeps the saved ones, but only at the address they were entered for
    add(_id=source_id, name="Router", key="", secret="")
    assert (find()["name"], find()["secret"]) == ("Router", "SECRET")
    message, status = save(_id=source_id, url="https://10.0.0.66")
    assert status == 407 and "again for the new URL" in message
    assert find()["url"] == "https://192.168.0.3"
    add(_id=source_id, url="https://10.0.0.66", key="K2", secret="S2")
    assert find()["secret"] == "S2"

    # Ticks and names change only what they list
    add(
        _id=source_id,
        items=[{"id": "A", "name": " Volo\n"}, {"id": "B", "watch": False}],
    )
    add(_id=source_id, items=[{"id": "A", "watch": True}])
    assert find()["items"] == [
        {"id": "A", "name": "Volo", "watch": True},
        {"id": "B", "watch": False},
    ]

    assert unwrap(serve.delete_outage_source)(source_id)[1] == 200
    assert unwrap(serve.delete_outage_source)(source_id)[1] == 404
    assert unwrap(serve.delete_outage_source)("nope")[1] == 400


def test_source_routes_refuse_what_makes_no_sense(clean):
    source_id = add_router("https://192.168.0.3")
    router = {"name": "R", "type": "opnsense", "key": "k", "secret": "s"}
    evil = "<script>x</script>"
    for data, code in [
        ({**router, "name": " "}, 407),
        ({**router, "type": evil}, 407),
        ({**router, "url": evil}, 407),
        ({**router, "url": "https://192.168.0.3/api"}, 407),
        ({**router, "url": "https://user:pass@192.168.0.3"}, 407),
        ({**router, "url": "https://[192.168.0.3"}, 407),
        ({**router, "url": "https://192.168.0.3:port"}, 407),
        ({**router, "url": "https://192.168.0.3 x"}, 407),
        ({**router, "url": "https://192.168.0.4", "location": evil}, 404),
        ({**router, "url": "https://192.168.0.4", "secret": ""}, 407),
        ({**router, "url": "https://192.168.0.4", "secret": "a\r\nb"}, 407),
        ({**router, "url": "https://192.168.0.4", "name": "south opnSENSE"}, 409),
        ({"name": "N", "type": "unifi", "controller": "nope"}, 407),
        ({"name": "N", "type": "unifi", "controller": source_id}, 407),
        ({"_id": "nope"}, 400),
        ({"_id": "6566a1b2c3d4e5f6a7b8c9d0"}, 404),
        ({"_id": source_id, "items": "x"}, 407),
        ({"_id": source_id, "items": ["x"]}, 407),
        ({"_id": source_id, "items": [{"id": "A", "watch": "x"}]}, 407),
    ]:
        message, status = save(**data)
        assert status == code, (data, message)
        assert evil not in message


def test_kremlin_and_unifi_sources(clean):
    controller, _ = unwrap(serve.create_edit_unifi_controller)(
        {
            "name": "NVR",
            "url": "https://192.168.0.5",
            "api_key": "k",
            "network": False,
            "protect": True,
        }
    )
    add(name="NVR", type="unifi", controller=json.loads(controller)["_id"])
    url = "https://kremlin.test/kremlin-mcp/mcp"
    kremlin = add(name="Kremlin", type="kremlin", url=url, token="T1")
    saved = serve.db["labyrinth"]["outage_sources"].find_one({"type": "kremlin"})
    assert (saved["url"], saved["verify_ssl"]) == (url, True)

    # A new token asks for the camera list at once; a new address forgets it
    names = outage_watch.NAMES_KEY.format(kremlin)
    asked = outage_watch.NAMES_ASKED_KEY.format(kremlin)
    rc.mset({names: "[]", asked: 1})
    add(_id=kremlin, token="T2")
    assert (rc.exists(names), rc.exists(asked)) == (1, 0)
    add(_id=kremlin, url="https://other.test/mcp", token="T2")
    assert rc.exists(names) == 0


def test_location_rename_and_delete_carry_over(clean):
    add_router("https://192.168.0.3")
    south = serve.db["labyrinth"]["locations"].find_one({})
    unwrap(serve.create_edit_location)({"_id": str(south["_id"]), "name": "Thomasboro"})
    find = lambda: serve.db["labyrinth"]["outage_sources"].find_one({})  # noqa: E731
    assert find()["location"] == "Thomasboro"
    unwrap(serve.delete_location)(str(south["_id"]))
    assert find()["location"] == ""


def settings(data):
    with serve.app.test_request_context(method="POST", data=json.dumps(data)):
        raw, status = unwrap(serve.save_outage_settings)()
    return json.loads(raw), status


def test_settings(clean, monkeypatch):
    monkeypatch.delenv("EMAIL_TO", raising=False)
    shown = lambda: json.loads(unwrap(serve.outage_status)()[0])  # noqa: E731
    assert shown()["settings"] == outage_watch.DEFAULTS
    assert shown()["recipients"] == []
    serve.db["labyrinth"]["settings"].insert_one(
        {"name": "ai_alert_recipients", "value": "ai@example.com"}
    )
    assert shown()["recipients"] == ["ai@example.com"]
    assert settings({"recipients": "a@b.c, d@e.f", "down_minutes": 3})[1] == 200
    assert shown()["recipients"] == ["a@b.c", "d@e.f"]
    assert shown()["settings"]["picture_minutes"] == 10
    for bad in (
        {"down_minutes": 0},
        {"down_minutes": True},
        {"picture_minutes": "10"},
        {"recipients": "nobody"},
        {"recipients": "a@b.c\nBcc: x@y.z"},
        {"recipients": ["a@b.c"]},
        [],
    ):
        assert settings(bad)[1] == 400
    assert shown()["settings"]["down_minutes"] == 3


def test_check_now_and_the_mcp_tools_send_and_change_nothing(servers, alerts):
    client = LabyrinthClient()
    source = {"name": "R", "type": "opnsense", "url": servers}
    source_id = client.save_outage_source({**source, "key": "KEY", "secret": "SECRET"})
    assert client.get_outage_watch()["items"] == []
    Pretend.gateways["items"][0] = gateway("Volo", **DEAD)
    seen = client.get_outage_watch(check=True)
    assert [(x["name"], x["status"]) for x in seen["items"]] == [
        ("Mediacom", "up"),
        ("Volo", "down"),
    ]
    assert seen["items"][0]["since"][10] == "T"  # readable, with its UTC offset
    assert (Mail.inbox, alerts.calls) == ([], [])
    assert rc.get(outage_watch.STATE_KEY) is None

    assert client.save_outage_settings({"down_minutes": 7})["down_minutes"] == 7
    with pytest.raises(ValueError, match="its own tool"):
        client.save_setting(outage_watch.SETTING, "x")
    assert client.delete_outage_source(source_id["_id"]) == "Success"
