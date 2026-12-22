#!/usr/bin/env python3
"""
Lines & cameras: tells people when an internet line or a camera goes down

Cron runs this module every minute (cron/outage_watch.sh):
    - fetch() asks each source (the `outage_sources` collection) what it sees:
      an OPNsense router its own line test, a UniFi console the snapshot
      unifi_helper.py keeps in Redis, Kremlin its cameras' newest pictures
    - decide() is a pure function: old state + readings + now -> new state +
      what people have not been told yet.  A thing that is down for over 5
      minutes is told once, and once more when it is back.  A source that does
      not answer is an item of its own ("I can't see the router"); what it
      watches stays as it was
    - All news of a run goes out in one email.  It counts as told only once
      that email is sent, so what fails to go out (Labyrinth sits behind a line
      it watches) is worked out afresh on the next run: a thing that is back by
      then gets one "was down from ... to ..." instead of two messages
    - The same outages are alerts in Alertmanager (Slack), never with reminders

State is one JSON blob in Redis; losing it only means that things which are
down are told once more.  serve.py reads it through view().
"""
import base64
import copy
import html
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import redis
import requests
import urllib3

import unifi_helper
import watcher
from ai import email_helper
from ai.ai_settings import get_ai_alert_settings

# Routers mostly have self-signed certificates; verification is per source
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

STATE_KEY = "outage-watch:state"
# Kremlin's camera names, and whether they were asked for within the hour
NAMES_KEY = "outage-watch:names:{}"
NAMES_ASKED_KEY = "outage-watch:names-asked:{}"
NAMES_SECONDS = 3600

SETTING = "outage_watch"
DEFAULTS = {"recipients": "", "down_minutes": 5, "picture_minutes": 10}

TIMEOUT = 10
GOOD_SECONDS = 120  # good this long before an outage is over
GAP_SECONDS = 180  # between two runs: Labyrinth itself was off
TOGETHER_SECONDS = 180  # outages that start this close together are one event
STRAGGLER_SECONDS = 300  # how long the last ones of a group may take to return
SNAPSHOT_SECONDS = 300  # a UniFi snapshot older than this says nothing
TOKEN_SECONDS = 7 * 86400  # warn this long before Kremlin's token ends

# What each type of source is called in messages, and what it watches
TYPES = {
    "opnsense": ("the router", "lines"),
    "unifi": ("the camera recorder", "cameras"),
    "kremlin": ("Kremlin", "cameras"),
}
SEVERITY = {"line": "error", "source": "error"}  # the rest are warnings


class SourceError(Exception):
    """A source did not say what it sees; the message is safe to show"""

    def __init__(self, message, refused=False):
        super().__init__(message)
        self.refused = refused


# Reading the sources


def token_end(token):
    """When a JWT ends (epoch), None if it does not say.  Not a check of the token"""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _request(source, method, path, refused, **kwargs):
    """One HTTP call to a source, answered with JSON"""
    try:
        res = requests.request(
            method,
            source["url"] + path,
            verify=bool(source.get("verify_ssl")),
            timeout=TIMEOUT,
            allow_redirects=False,
            **kwargs,
        )
    except requests.exceptions.SSLError:
        raise SourceError("Its certificate is not trusted")
    except requests.exceptions.RequestException:
        raise SourceError("It does not answer")
    if res.status_code in (401, 403):
        raise SourceError(refused, refused=True)
    if res.status_code != 200:
        raise SourceError("It answers with an error (HTTP {})".format(res.status_code))
    try:
        return res.json()
    except ValueError:
        raise SourceError("It gives an answer I don't understand")


def _kremlin_tool(source, tool):
    """Runs one tool of Kremlin's MCP server and returns the JSON it answers"""
    answer = _request(
        source,
        "POST",
        "",
        "It refuses our token",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {}},
        },
        headers={
            "Authorization": "Bearer " + source["token"],
            "Accept": "application/json, text/event-stream",
        },
    )
    if "result" not in answer or answer["result"].get("isError"):
        raise SourceError("It could not say what its cameras send")
    return json.loads(answer["result"]["content"][0]["text"])


def fetch(source, controllers, rc):
    """
    What one source sees right now: {source, error, refused, expires} plus
        - opnsense: `rows`, the router's gateways
        - unifi: `rows`, the cameras of the console's last snapshot
        - kremlin: `latest` {camera folder: newest picture} and `names`, its
          cameras.  Asking for those makes Kremlin write to its FTP server, so
          at most once an hour; only the names are kept, the rest may hold logins
    """
    reading = {"source": source, "error": "", "refused": False, "expires": None}
    try:
        if source["type"] == "opnsense":
            answer = _request(
                source,
                "GET",
                "/api/routes/gateway/status",
                "It refuses our key",
                auth=(source["key"], source["secret"]),
            )
            # Without its helper the router lists nothing, which is not "no lines"
            if answer.get("status") != "ok" or not answer.get("items"):
                raise SourceError("Its line test does not answer")
            reading["rows"] = [dict(x, name=x["name"]) for x in answer["items"]]
        elif source["type"] == "unifi":
            if source["controller"] not in controllers:
                raise SourceError("It is no longer set up on the UniFi page")
            snapshot = json.loads(
                rc.get(unifi_helper.CACHE_KEY.format(source["controller"])) or "{}"
            )
            protect = snapshot.get("protect") or {}
            error = snapshot.get("error") or protect.get("error")
            if error:
                refused = bool(re.search(r"refused|40[13]", error))
                raise SourceError(
                    "It refuses our key" if refused else "It does not answer", refused
                )
            if (
                snapshot.get("stale")
                or protect.get("stale")
                or time.time() - (snapshot.get("fetched_at") or 0) > SNAPSHOT_SECONDS
            ):
                raise SourceError("Labyrinth has not heard from it")
            if "cameras" not in protect:
                raise SourceError("Its cameras are not watched on the UniFi page")
            reading["rows"] = protect["cameras"]
        else:
            reading["expires"] = token_end(source["token"])
            reading["latest"] = dict(_kremlin_tool(source, "latest_uploads"))
            asked = NAMES_ASKED_KEY.format(source["_id"])
            if rc.set(asked, 1, nx=True, ex=NAMES_SECONDS):
                try:
                    names = [x["name"] for x in _kremlin_tool(source, "list_cameras")]
                    rc.set(NAMES_KEY.format(source["_id"]), json.dumps(names))
                except Exception as exc:
                    # Not its text: it could quote the answer
                    print("Kremlin's camera list failed:", type(exc).__name__)
            reading["names"] = json.loads(
                rc.get(NAMES_KEY.format(source["_id"])) or "[]"
            )
    except SourceError as exc:
        reading.update(error=str(exc), refused=exc.refused)
    except Exception:
        traceback.print_exc()
        reading["error"] = "It gives an answer I don't understand"
    return reading


def fetch_all(db, rc):
    """Asks every source at once, so that one hanging source delays the run only once"""
    sources = list(db["labyrinth"]["outage_sources"].find({}, sort=[("name", 1)]))
    controllers = {str(x["_id"]) for x in db["labyrinth"]["unifi_controllers"].find({})}
    if not sources:
        return []
    with ThreadPoolExecutor(len(sources)) as pool:
        return list(pool.map(lambda x: fetch(x, controllers, rc), sources))


# Deciding.  Everything down to the emails is pure: no clock, no network


def _number(value):
    """The number a gateway value such as "12.3 ms" starts with; None for "~" """
    found = re.match(r"\s*([\d.]+)", str(value or ""))
    return float(found.group(1)) if found else None


def _clean(name):
    """A name from outside, fit for an email subject: one line, not endless"""
    return " ".join(str(name or "").split())[:80]


def _see_lines(rows, old):
    """
    What a router's gateway rows say: a "line" item each, and a "test" item,
    which is bad while the router does not test the line
        - `status` alone can't be trusted: it is "none" (online) for a line
          without an address and for one that is not tested at all
    """
    seen = {}
    for row in rows:
        address = str(row.get("address") or "~")
        status, loss, delay = row.get("status"), row.get("loss"), row.get("delay")
        loss, delay = _number(loss), _number(delay)
        line = {"name": row["name"], "bad": True, "status": "down", "code": ""}
        test = {"name": row["name"], "bad": False}
        if address == "~":
            line.update(code="setup", detail="The router has no address on it.")
            test["bad"] = None
        elif status == "force_down":
            line.update(code="setup", detail="It is marked as down on the router.")
            test["bad"] = None
        elif status == "down" and delay is not None and loss is not None and loss < 50:
            # The router's limits can be low, so this line may well be alive
            line["code"] = "poor"
            line["detail"] = "The router has stopped using it because it {}.".format(
                "loses too much data ({:.0f} %)".format(loss)
                if loss >= 10
                else "is too slow ({:.0f} ms)".format(delay)
            )
        elif status == "down":
            line["detail"] = "It does not answer."
        elif delay is None or status not in ("none", "loss", "delay", "delay+loss"):
            # Without a test there is no saying whether it works.  Only what
            # was wrong with its setup is known to be over
            before = (old.get("line:" + row["name"]) or {}).get("cur") or {}
            line.update(
                bad=False if before.get("code") == "setup" else None,
                status="untested",
                detail="The router does not test this line.",
            )
            test.update(
                bad=True,
                detail="The router does not test this line, so I can't tell whether "
                "it works. Its monitoring can be switched on on the router.",
            )
        else:
            line.update(bad=False, status="up", detail="")
            if status != "none":
                line["status"] = "slow"
                line["detail"] = (
                    "It works, but poorly ({:.0f} ms, {:.0f} % lost).".format(
                        delay, loss or 0
                    )
                )
        line["ipv6"] = test["ipv6"] = ":" in address or bool(
            re.search(r"(DHCP6|SLAAC|V6)$", row["name"], re.I)
        )
        seen["line:" + row["name"]] = line
        seen["test:" + row["name"]] = test
    for key, item in old.items():
        if item["kind"] == "line" and key not in seen:
            seen[key] = {
                "name": item["name"],
                "bad": True,
                "status": "down",
                "code": "setup",
                "gone": True,
                "detail": "The router no longer lists it. If it is not in use any "
                'more, tick "don\'t watch" for it in Labyrinth.',
            }
    return seen


def _see_unifi(rows, old):
    """What a UniFi console says of its cameras, by hardware address: names repeat"""
    seen = {}
    for cam in rows:
        up = cam["state"] == "connected"
        lost = cam["state"] == "disconnected"
        seen["camera:" + (cam["mac"] or str(cam["id"]))] = {
            "name": cam["name"],
            "bad": not up,
            "status": "up" if up else "down",
            "since": cam.get("last_seen") if lost else None,
            "detail": (
                ""
                if up
                else (
                    "The camera recorder has lost its connection to it."
                    if lost
                    else 'It is stuck in "{}", so it does not record.'.format(
                        _clean(cam["state"])
                    )
                )
            ),
        }
    for key, item in old.items():
        if item["kind"] == "camera" and key not in seen:
            seen[key] = {
                "name": item["name"],
                "bad": True,
                "status": "down",
                "gone": True,
                "detail": "The camera recorder no longer lists it. If it was removed "
                'on purpose, tick "don\'t watch" for it in Labyrinth.',
            }
    return seen


def _see_kremlin(latest, names, old, now, gap):
    """
    What Kremlin's newest pictures say of its cameras
        - Any other name than last time is a new picture (the counter in the
          names can restart).  A camera missing from the answer just has none:
          every 10 minutes Kremlin moves the pictures away
        - A camera Kremlin once listed stays watched: saving one there takes
          it off the list for a moment
    """
    listed = {x.replace(" ", "_"): x for x in names}
    folders = {k.split(":", 1)[1]: x["name"] for k, x in old.items() if x.get("listed")}
    folders.update(listed)
    known = bool(folders)
    if not known:
        folders = {x: x.replace("_", " ") for x in latest}
    seen = {}
    for folder, name in folders.items():
        if folder[:1] in ("0", "1"):
            # Kremlin's own answer leaves these folders out
            detail = "Kremlin does not report cameras whose name starts with 0 or 1, "
            detail += "so I can't tell whether it works."
            seen["camera:" + folder] = {
                "name": name,
                "bad": None,
                "status": "untested",
                "detail": detail,
                "keep": {"listed": known},
            }
            seen["test:" + folder] = {"name": name, "bad": True, "detail": detail}
            continue
        item = old.get("camera:" + folder)
        file = latest.get(folder)
        if not item:
            keep = {"file": file, "seen": now, "clock": now, "never": True}
        else:
            keep = {k: item.get(k) for k in ("file", "seen", "clock", "never")}
            if gap and not (item["cur"] or {}).get("due"):
                keep.update(seen=now, clock=now)
        new = bool(item and file and file != item["file"])
        if new:
            keep = {"file": file, "seen": now, "clock": now, "never": False}
        seen["camera:" + folder] = {
            "name": name,
            "bad": not new,
            "status": "up" if new else "quiet",
            "since": keep["seen"],
            "clock": keep["clock"],
            "quick": True,
            "gone": bool(listed) and folder not in listed,
            "keep": dict(keep, listed=known),
            "detail": (
                ""
                if new
                else (
                    "It has sent no picture since I started watching it."
                    if keep["never"]
                    else "It sends no new pictures."
                )
            ),
        }
    return seen


def decide(state, readings, now, cfg):
    """
    One run: takes the last run's state, what the sources say (fetch()) and
    the time, and returns (new state, messages): everything people have not
    been told yet, one per outage or recovery.  settle() marks them as told
        - An outage (`cur`) starts at the first bad reading, is due once it has
          lasted `down_minutes` (Kremlin's cameras: `picture_minutes`), and is
          over after 2 minutes of good readings.  An outage that was due moves to
          `ended` until its end is told; a shorter one is forgotten
        - Items of a source that does not answer stay as they were, their
          clocks stopped
        - After a gap between runs (Labyrinth was off) the clocks that had not
          run out start again
        - Outages that start together become one group with one message: over
          half of a source's cameras (at least 5), or all sources of a location
    """
    state = copy.deepcopy(state)
    items, groups = state.setdefault("items", {}), state.setdefault("groups", {})
    elapsed = now - (state.get("ran_at") or now)
    gap = elapsed > GAP_SECONDS
    state["ran_at"] = now
    down = cfg["down_minutes"] * 60

    if gap:
        for item in items.values():
            if item["cur"] and not item["cur"]["due"]:
                item["cur"] = None

    current = set()
    for reading in readings:
        source = reading["source"]
        sid, kind = str(source["_id"]), source["type"]
        # Pointed at another device: what was known is about the old one
        address = source.get("controller") or source.get("url")
        old = {
            x["key"]: x
            for x in items.values()
            if x["source"] == sid and x["address"] == address
        }
        if reading["error"]:
            seen = {
                k: {"name": x["name"], "bad": None}
                for k, x in old.items()
                if x["kind"] not in ("source", "token")
            }
        elif kind == "opnsense":
            seen = _see_lines(reading["rows"], old)
        elif kind == "unifi":
            seen = _see_unifi(reading["rows"], old)
        else:
            pictured = {k: x for k, x in old.items() if x["kind"] == "camera"}
            seen = _see_kremlin(reading["latest"], reading["names"], pictured, now, gap)
        seen["source:"] = {
            "name": source["name"],
            "bad": bool(reading["error"]),
            "status": "down" if reading["error"] else "up",
            "detail": reading["error"],
            "code": "refused" if reading["refused"] else "",
        }
        if reading["expires"]:
            # A new token has another end, so it is a new item
            seen["token:{:.0f}".format(reading["expires"])] = {
                "name": source["name"],
                "bad": reading["expires"] - now < TOKEN_SECONDS,
                "status": "up",
                "detail": "",
                "keep": {"expires": reading["expires"]},
            }

        settings = {x["id"]: x for x in source.get("items") or []}
        for key, see in seen.items():
            uid = sid + ":" + key
            what, own = key.split(":", 1)
            item = old.get(key) or {
                "key": key,
                "kind": what,
                "source": sid,
                "address": address,
                "status": "",
                "status_since": now,
                "detail": "",
                "ipv6": False,
                "cur": None,
                "ended": [],
            }
            item.update(see.get("keep") or {})
            item["ipv6"] = item["ipv6"] or see.get("ipv6", False)
            wanted = settings.get(own, {}) if what not in ("source", "token") else {}
            watch = wanted.get("watch")
            item.update(
                type=kind,
                source_name=source["name"],
                place=source.get("location") or source["name"],
                location=source.get("location") or "",
                name=_clean(see["name"]),
                label=_clean(wanted.get("name") or see["name"]),
                watch=(not item["ipv6"]) if watch is None else watch,
                blind=bool(reading["error"]) and what not in ("source", "token"),
            )
            if not item["watch"]:
                if see.get("gone"):
                    continue
                item.update(cur=None, ended=[])

            cur, bad = item["cur"], see["bad"] if item["watch"] else False
            if bad is None:
                if item["blind"] and "clock" in item:
                    item["clock"] += elapsed
                if cur and not cur["due"]:
                    cur["clock"] += elapsed
            elif bad:
                if not cur:
                    cur = item["cur"] = {
                        "since": min(see.get("since") or now, now),
                        "clock": see.get("clock") or now,
                        "good": None,
                        "due": None,
                        "told": None,
                        "group": None,
                    }
                cur.update(good=None, detail=see["detail"], code=see.get("code") or "")
                pictures = kind == "kremlin" and what == "camera"
                after = cfg["picture_minutes"] * 60 if pictures else down
                if what == "token":
                    after = 0
                if not cur["due"] and now - cur["clock"] >= after:
                    cur["due"] = now
            elif cur and not cur["due"] and see.get("quick"):
                item["cur"] = None
            elif cur:
                cur["good"] = cur["good"] or now
                if now - cur["good"] >= GOOD_SECONDS:
                    if cur["due"] and (cur["told"] or what not in ("test", "token")):
                        item["ended"].append(dict(cur, until=cur["good"]))
                    item["cur"] = None

            if "status" in see:
                status = see["status"]
                if status == "quiet" and (item["cur"] or {}).get("due"):
                    status = "down"
                if status != item["status"]:
                    since = (item["cur"] or {}).get("since")
                    item["status_since"] = since if status == "down" and since else now
                item.update(status=status, detail=see["detail"])
            items[uid] = item
            current.add(uid)

    for uid in set(items) - current:
        del items[uid]

    # Cameras of one source can share a name: tell those apart by address
    for item in items.values():
        twins = [
            x
            for x in items.values()
            if (x["source"], x["kind"], x["label"])
            == (item["source"], item["kind"], item["label"])
        ]
        item["title"] = item["label"]
        if len(twins) > 1:
            own = item["key"].split(":", 1)[1]
            item["title"] += " (…{})".format(own[-5:] if ":" in own else own)

    held = _group(state, now)
    return state, _messages(state, now, held)


def _group(state, now):
    """
    Joins outages that started together into groups, and ends the groups whose
    members are back
        - While more of them may still be coming, those already due wait
          (`held`, returned) for at most TOGETHER_SECONDS
        - A group is over once all its members are back, or most of them and
          the rest take over 5 minutes longer.  When only a few return, those
          leave the group and are told one by one
    """
    items, groups = state["items"], state["groups"]
    pools = {}
    for uid, item in items.items():
        if item["watch"] and item["kind"] == "camera":
            pools.setdefault(("camera", item["source"]), []).append(uid)
        elif item["kind"] == "source" and item["location"]:
            pools.setdefault(("source", item["location"]), []).append(uid)

    held = set()
    for (kind, _), everyone in pools.items():

        def enough(uids):
            count = len(uids)
            if kind == "source":
                return count > 1 and count == len(everyone)
            return count >= 5 and count > len(everyone) / 2

        fresh = sorted(
            (
                x
                for x in everyone
                if items[x]["cur"]
                and not items[x]["cur"]["good"]
                and not items[x]["cur"]["told"]
                and not items[x]["cur"]["group"]
                and items[x]["cur"]["code"] != "refused"
            ),
            key=lambda x: items[x]["cur"]["clock"],
        )
        together = []
        for i, first in enumerate(fresh):
            limit = items[first]["cur"]["clock"] + TOGETHER_SECONDS
            near = [x for x in fresh[i:] if items[x]["cur"]["clock"] <= limit]
            if len(near) > len(together):
                together = near
        due = [x for x in together if items[x]["cur"]["due"]]
        if not due or not enough(together):
            continue
        waited = now - min(items[x]["cur"]["due"] for x in due)
        if len(due) < len(together) and waited < TOGETHER_SECONDS:
            held.update(due)
        elif enough(due):
            gid = "{}@{:.0f}".format(due[0], now)
            example = items[due[0]]
            groups[gid] = {
                "kind": kind,
                "type": example["type"],
                "source_name": example["source_name"],
                "place": example["place"],
                "members": due,
                "total": len(everyone),
                "since": min(items[x]["cur"]["clock"] for x in due),
                "told": None,
                "over": None,
            }
            for uid in due:
                items[uid]["cur"]["group"] = gid

    for gid, group in list(groups.items()):
        if group["over"]:
            continue
        back, still = {}, []
        for uid in group["members"]:
            item = items.get(uid) or {"cur": None, "ended": []}
            for ended in item["ended"]:
                if ended["group"] == gid:
                    back[uid] = ended
            if (item["cur"] or {}).get("group") == gid:
                still.append(uid)
        if not back:
            if not still:
                del groups[gid]  # none of them is watched any more
            continue
        until = [x["until"] for x in back.values()]
        if still and now - min(until) < STRAGGLER_SECONDS:
            continue
        if len(back) <= len(still):
            for ended in back.values():
                ended.update(group=None, told=group["told"])
            group["members"] = still
            continue
        for uid, ended in back.items():
            items[uid]["ended"].remove(ended)
        group["over"] = {"until": max(until), "back": len(back), "still": still}
    return held


# Wording.  For an owner who reads it at a glance: no jargon


def when(moment, now):
    """A time in Labyrinth's time zone: "14:20", with the date unless it is today"""
    at, today = time.localtime(moment), time.localtime(now)
    if at[:3] == today[:3]:
        return time.strftime("%H:%M", at)
    day = "%b {}".format(at.tm_mday) + ("" if at[0] == today[0] else ", %Y")
    return time.strftime(day + " %H:%M", at)


def duration(seconds):
    """ "11 minutes", "2 hours 5 minutes", "3 days 4 hours" """
    minutes = max(1, round(seconds / 60))
    parts = [
        (minutes // 1440, "day"),
        (minutes // 60 % 24, "hour"),
        (minutes % 60, "minute"),
    ]
    while not parts[0][0]:
        parts.pop(0)
    return " ".join(
        "{} {}{}".format(n, unit, "" if n == 1 else "s") for n, unit in parts[:2] if n
    )


def _names(items):
    """ "Volo", "Volo and Mediacom", "A, B and C" """
    names = [x["title"] for x in items]
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def _describe(kind, item, outage, state, now):
    """
    (title, lines) of a message about one item
        - `kind` is "down", "back", or "was": back before "down" could be sent
    """
    place, what = item["place"], item["kind"]
    noun, things = TYPES[item["type"]]
    span = ""
    if kind != "down":
        span = "from {} to {} ({})".format(
            when(outage["since"], now),
            when(outage["until"], now),
            duration(outage["until"] - outage["since"]),
        )

    if what == "token":
        ended = item["expires"] <= now
        return (
            "{}: the token for Kremlin {} on {}".format(
                place, "ended" if ended else "ends", when(item["expires"], now)
            ),
            [
                "Without it I can't see {}'s cameras.".format(place),
                "Make a new one on Kremlin's page /admin/ and enter it in "
                "Labyrinth under Settings, Lines & cameras.",
            ],
        )

    if what == "test":
        name = item["title"] + (" line" if item["type"] == "opnsense" else "")
        if kind == "down":
            return (
                "{}: I can't tell whether the {} works".format(
                    place, name if name.endswith("line") else "camera " + name
                ),
                [outage["detail"]],
            )
        return (
            "{}: the {} is tested again".format(place, name),
            ["From now on I can tell whether it works."],
        )

    if what == "source":
        name = "{}: I {} see {}".format(
            place,
            {"down": "can't", "back": "can", "was": "could not"}[kind],
            noun + (" again" if kind == "back" else ""),
        )
        if kind == "down":
            return name, [
                "Since {}. {} ({}).".format(
                    when(outage["since"], now), outage["detail"], item["source_name"]
                ),
                "Until that is over, I can't tell whether its {} work.".format(things),
            ]
        return name, ["I could not see it {}.".format(span)]

    name = "{} line".format(item["title"])
    if what == "camera":
        name = "camera {}".format(item["title"])
    title = "{}: {} {}".format(
        place, name, {"down": "is down", "back": "is back", "was": "was down"}[kind]
    )
    if kind == "back":
        return title, ["It was down {}.".format(span)]
    if kind == "was":
        return title, ["It was down {}. It works again.".format(span)]
    lines = ["Since {}. {}".format(when(outage["since"], now), outage["detail"])]
    if what == "line":
        others = [
            x
            for x in state["items"].values()
            if x["kind"] == "line"
            and x["source"] == item["source"]
            and x["watch"]
            and x is not item
            and not (x["cur"] or {}).get("due")
        ]
        good = [x for x in others if x["status"] in ("up", "slow")]
        unsure = [x for x in others if x["status"] == "untested"]
        if good:
            lines.append(
                "{} still work{}, so {} is online.".format(
                    _names(good), "" if len(good) > 1 else "s", place
                )
            )
        elif unsure:
            lines.append(
                "{} may still work, but the router does not test {}, so I can't tell "
                "whether {} is online.".format(
                    _names(unsure), "them" if len(unsure) > 1 else "it", place
                )
            )
        elif outage["code"] == "poor":
            lines.append("That was the last working line.")
        else:
            lines.append(
                "That was the last working line, so {} is offline.".format(place)
            )
    return title, lines


def _describe_group(group, state, now):
    """(kind, title, lines) of a message about a group of outages"""
    place, over = group["place"], group["over"]
    noun, _ = TYPES[group["type"]]
    count = over["back"] if over else len(group["members"])
    who = "{} cameras".format(
        "all {}".format(count)
        if count == group["total"]
        else "{} of the {}".format(count, group["total"])
    )
    if not over:
        since = when(group["since"], now)
        if group["kind"] == "source":
            names = _names(
                [{"title": state["items"][x]["name"]} for x in group["members"]]
            )
            return (
                "down",
                "{}: I can't see anything there".format(place),
                [
                    "{} stopped answering at {}, so most likely the connection to {} "
                    "is down.".format(names, since, place),
                    "I can't tell whether its lines and cameras work.",
                ],
            )
        cause = (
            "Kremlin itself" if group["type"] == "kremlin" else noun + ", or its power"
        )
        return (
            "down",
            "{}: {} stopped".format(place, who),
            ["They stopped at {}, so most likely it is {}.".format(since, cause)],
        )

    kind = "back" if group["told"] else "was"
    span = "from {} to {} ({})".format(
        when(group["since"], now),
        when(over["until"], now),
        duration(over["until"] - group["since"]),
    )
    still = [state["items"][x] for x in over["still"] if x in state["items"]]
    rest = ["Still down: {}.".format(_names(still))] if still else []
    if group["kind"] == "source":
        title = "{}: I {}".format(
            place, "can see it again" if kind == "back" else "could not see it"
        )
        return kind, title, ["I could not see anything there {}.".format(span)] + rest
    title = "{}: {} {}".format(
        place, who, "are back" if kind == "back" else "were down"
    )
    return kind, title, ["They were down {}.".format(span)] + rest


def _messages(state, now, held):
    """
    Everything not told yet.  An outage that is due but good again just now
    waits: it is about to become one "was down"
        - Each outage also gets the alert that stands for it in Alertmanager,
          named once: later changes of name must not make it another alert
    """
    items, groups = state["items"], state["groups"]
    messages = []

    def add(kind, title, lines, outage, severity, instance, **ref):
        alert = {
            "alert_name": title,
            "service": "Lines & cameras",
            "instance": instance,
            "severity": severity,
            "summary": " ".join(lines),
        }
        if kind == "down":
            outage["alert"] = alert
        messages.append(
            dict(
                ref,
                kind=kind,
                title=title,
                lines=lines,
                alert=alert,
                told=outage["told"],
                until=outage.get("until") or (outage.get("over") or {}).get("until"),
            )
        )

    for gid, group in groups.items():
        curs = [items[x]["cur"] for x in group["members"] if x in items]
        if group["over"] or (
            not group["told"] and any(x and not x["good"] for x in curs)
        ):
            kind, title, lines = _describe_group(group, state, now)
            severity = SEVERITY.get(group["kind"], "warning")
            name = group["source_name"]
            if group["kind"] == "source":
                name = group["place"]
            add(kind, title, lines, group, severity, name, group=gid)

    for uid, item in sorted(items.items(), key=lambda x: (x[1]["place"], x[0])):
        severity = SEVERITY.get(item["kind"], "warning")
        name = item["source_name"]
        if item["kind"] not in ("source", "token"):
            name += " / " + item["title"]
        for ended in item["ended"]:
            if not ended["group"]:
                kind = "back" if ended["told"] else "was"
                title, lines = _describe(kind, item, ended, state, now)
                add(kind, title, lines, ended, severity, name, item=uid)
        cur = item["cur"]
        if (
            cur
            and cur["due"]
            and not (cur["told"] or cur["good"] or cur["group"] or uid in held)
        ):
            title, lines = _describe("down", item, cur, state, now)
            add("down", title, lines, cur, severity, name, item=uid)
    return messages


def settle(state, messages, now):
    """Marks messages as told, once their email has gone out"""
    for message in messages:
        if "group" in message:
            group = state["groups"][message["group"]]
            group["told"] = now
            if not group["over"]:
                continue
            # The ones still down were named in this message
            for uid in group["over"]["still"]:
                item = state["items"].get(uid) or {"cur": None, "ended": []}
                for outage in item["ended"] + [item["cur"]]:
                    if outage and outage["group"] == message["group"]:
                        outage.update(group=None, told=now)
                        title, lines = _describe("down", item, outage, state, now)
                        outage["alert"] = dict(
                            message["alert"],
                            alert_name=title,
                            instance=item["source_name"] + " / " + item["title"],
                            summary=" ".join(lines),
                        )
            del state["groups"][message["group"]]
        elif message["kind"] == "down":
            state["items"][message["item"]]["cur"]["told"] = now
        else:
            item = state["items"][message["item"]]
            item["ended"] = [x for x in item["ended"] if x["group"]]


def email(messages, now, failed_since=None):
    """(subject, text, html) of the one email that tells `messages`"""
    titles = [x["title"] for x in messages]
    subject = titles[0]
    if len(titles) > 1:
        subject = "{} changes: {}".format(len(titles), "; ".join(titles))
        if len(subject) > 150:
            subject = subject[:149] + "…"
    notes = ["Times are Labyrinth's local time ({}).".format(time.strftime("%Z"))]
    if failed_since:
        notes.insert(
            0,
            "This comes late: Labyrinth could not send email since {}.".format(
                when(failed_since, now)
            ),
        )
    text = "\n\n".join(
        ["\n".join([x["title"]] + x["lines"]) for x in messages] + ["\n".join(notes)]
    )
    escape = html.escape
    body = "".join(
        "<p><strong>{}</strong><br>{}</p>".format(
            escape(x["title"]), "<br>".join(escape(line) for line in x["lines"])
        )
        for x in messages
    )
    body = '<div style="font-family: Arial, sans-serif; font-size: 16px">{}{}</div>'.format(
        body,
        '<p style="color: #666; font-size: 13px">{}</p>'.format(
            "<br>".join(escape(x) for x in notes)
        ),
    )
    return "[Labyrinth] " + subject, text + "\n", body


# Settings, state and the run


def get_settings(db):
    """The two times and the recipients' own field, over the defaults"""
    row = db["labyrinth"]["settings"].find_one({"name": SETTING})
    return {**DEFAULTS, **(row["value"] if row else {})}


def get_recipients(db, cfg):
    """Who gets the emails: the own field, else whoever gets the hourly AI summary"""
    own = [x.strip() for x in cfg["recipients"].split(",") if x.strip()]
    return own or get_ai_alert_settings(db)["recipients"]


def load(rc):
    """The last run's state"""
    return json.loads(rc.get(STATE_KEY) or "{}")


def view(state, sources):
    """
    The state for people: `sources` and `items` (lines and cameras), each with
    its present status, since when, and whether an outage of it was told
        - `blind` items show the last thing known: their source does not answer
    """
    items = state.get("items", {})
    retval = {
        "ran_at": state.get("ran_at"),
        "mail_failed_since": state.get("mail_failed"),
        "sources": [],
        "items": [],
    }
    for source in sources:
        sid = str(source["_id"])
        own = items.get(sid + ":source:") or {}
        entry = {k: source.get(k) or "" for k in ("name", "type", "location", "url")}
        entry.update(
            _id=sid,
            controller=source.get("controller") or "",
            verify_ssl=bool(source.get("verify_ssl")),
            has_secret=bool(source.get("secret") or source.get("token")),
            status=own.get("status") or "waiting",
            since=own.get("status_since"),
            error=own.get("detail") or "",
            expires=token_end(source.get("token") or ""),
        )
        retval["sources"].append(entry)
        # Ticks and names show at once, not from the next run on
        settings = {x["id"]: x for x in source.get("items") or []}
        for uid, item in items.items():
            if item["source"] != sid or item["kind"] not in ("line", "camera"):
                continue
            kind, own_id = item["key"].split(":", 1)
            test = items.get("{}:test:{}".format(sid, own_id)) or {}
            cur = item["cur"] or test.get("cur") or {}
            wanted = settings.get(own_id, {})
            watch = wanted.get("watch")
            retval["items"].append(
                {
                    "id": own_id,
                    "source": sid,
                    "source_name": item["source_name"],
                    "location": item["location"],
                    "kind": kind,
                    "name": item["title"],
                    "original_name": item["name"],
                    "own_name": wanted.get("name") or "",
                    "watch": item["watch"] if watch is None else watch,
                    "status": item["status"] or "waiting",
                    "since": item["status_since"],
                    "detail": item["detail"],
                    "blind": item["blind"],
                    "told": bool(cur.get("told") or cur.get("group")),
                }
            )
    retval["items"].sort(key=lambda x: (x["location"], x["kind"], x["name"].lower()))
    return retval


def main():
    """
    Cron entry: read every source, email what is new, and keep the alerts in
    Alertmanager in step.  Email and Alertmanager each work without the other
    """
    from db import shared_db
    from pid import PidFile

    with PidFile("labyrinth-outage-watch"):
        db = shared_db()
        rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
        cfg = get_settings(db)
        readings = fetch_all(db, rc)
        now = time.time()
        state, messages = decide(load(rc), readings, now, cfg)
        rc.set(STATE_KEY, json.dumps(state))

        recipients = get_recipients(db, cfg)
        sent = True
        if messages and recipients:
            subject, text, body = email(messages, now, state.get("mail_failed"))
            try:
                email_helper.email_helper(
                    recipients, subject, body, text=text, from_name="Labyrinth"
                )
            except Exception as exc:
                print("Could not send the email, trying again next run:", exc)
                state.setdefault("mail_failed", now)
                sent = False
        if sent:
            # Without recipients there is nobody to tell later either
            settle(state, messages, now)
            waiting = any(
                x["ended"] or (x["cur"] and x["cur"]["due"] and not x["cur"]["told"])
                for x in state["items"].values()
            )
            if messages or not waiting:
                state.pop("mail_failed", None)
            for message in messages:
                # What Alertmanager can't announce by itself: a problem that
                # was over before it got out, or one it no longer remembers
                if message["kind"] == "was" or (
                    message["kind"] == "back"
                    and watcher.outlives_memory(message["until"] - message["told"])
                ):
                    state.setdefault("announce", []).append(message["alert"])
        # When this run ended: a slow mail server is not "Labyrinth was off"
        state["ran_at"] = max(now, time.time())
        rc.set(STATE_KEY, json.dumps(state))

        try:
            outages = [x["cur"] for x in state["items"].values() if x["cur"]]
            outages += [x for x in state["groups"].values() if not x["over"]]
            # A group's alert stands for its members.  One that is not out yet
            # and good again is about to be told as "was down" instead
            outages = [
                x
                for x in outages
                if x.get("alert")
                and not x.get("group")
                and (x["told"] or not x.get("good"))
            ]
            # Runs every minute, so a 5 minute hold rides out a skipped run
            watcher.report_problems(
                rc,
                "outage-watch",
                [x["alert"] for x in outages],
                None,
                hold=300,
                undelivered=[x["alert"] for x in outages if not x["told"]],
            )
            while state.get("announce"):
                watcher.announce(state["announce"][0])
                state["announce"].pop(0)
        except Exception:
            traceback.print_exc()
        rc.set(STATE_KEY, json.dumps(state))
        print(
            json.dumps(
                {
                    "sources": len(readings),
                    "messages": [x["title"] for x in messages],
                    "sent": sent,
                }
            )
        )


if __name__ == "__main__":  # pragma: no cover
    main()
