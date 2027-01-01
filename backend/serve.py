#!/usr/bin/env python3
"""
Labyrinth Web backend
"""

# Permissions scope names
import functools
import os
import re
import sys
import json
import socket
import datetime
import time
import urllib.parse
import bson

import pymongo

import redis
import toml
import requests
import yaml

import metrics as mc
import watcher
import alive
import ingest_counters

import io
import shutil
import tempfile
import services as svcs
import proxmox_helper
import proxmox_disk_check
import aws_helper
import ec2_unmatched_check
import unifi_helper
import outage_watch

from ai.ai_settings import get_ai_alert_settings
from ai.ai_pipeline import send_simple_test_email, send_full_test_email

from db import shared_db
from db import base as db_base

from common import auth
from common.hostnames import valid_subnet
from common.test import unwrap
from common.single_run import (
    DEFAULT_TTL_SECONDS,
    LockNotAcquired,
    RedisSingleRunLock,
    single_run,
)
from flask import Flask, request, Response, send_file
from markupsafe import escape
from werkzeug.utils import secure_filename
from flask_cors import CORS
from PIL import Image

import uuid
from multiprocessing import Process


import ansible_runner
import ansible_helper

from concurrent.futures import ThreadPoolExecutor

# DOCS https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.ThreadPoolExecutor
executor = ThreadPoolExecutor(2)


TELEGRAF_KEY = os.environ.get("TELEGRAF_KEY") or "TEST"


def _int_from_env(name, default):
    """Reads an integer setting from the environment, falling back to `default`"""
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


# Minimum spacing between writes of the *same* metric series (name + tags) in
# `bulk_insert`.  Per-series, not per-host: keyed on the host alone, the first
# series drained for a host suppressed every *other* series for that host in
# the same pass, so a host reporting many series only ever persisted one of
# them per window - which is how the finder's `open_ports` metric kept expiring
# out of Redis unwritten.
METRICS_LATEST_MIN_INTERVAL = _int_from_env("METRICS_LATEST_MIN_INTERVAL", 15)
METRICS_HISTORY_MIN_INTERVAL = _int_from_env("METRICS_HISTORY_MIN_INTERVAL", 120)

# Error message constants
ERROR_INVALID_JSON_BODY = "Invalid JSON body"
ERROR_INVALID_CLUSTER_ID = "Invalid cluster ID"
ERROR_INVALID_SUBNET = "A subnet must look like 192.168.0 or 192.168.0.0/24"
ERROR_INVALID_ACCOUNT_ID = "Invalid account ID"
ERROR_CLUSTER_NOT_FOUND = "Cluster not found"
ERROR_AWS_ACCOUNT_NOT_FOUND = "AWS account not found"


def _sanitize_string_value(value):
    """
    Validate and sanitize a string value for use in MongoDB queries.
    - Must be a non-empty string.
    - Rejects MongoDB special/path characters often abused in injections.
    - Restricts characters to a conservative allowlist for account names.
    """
    # Explicit type validation to break taint tracking
    if not isinstance(value, str):
        raise ValueError(f"Expected string value, got {type(value).__name__}")

    # Create new string to break taint chain
    safe_value = str(value)

    sanitized = safe_value.strip()
    if not sanitized:
        raise ValueError("String value cannot be empty")

    if "$" in sanitized or "." in sanitized:
        raise ValueError("String contains disallowed MongoDB special characters")

    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_ "
    if any(ch not in allowed for ch in sanitized):
        raise ValueError("String contains invalid characters")

    # Return new string object to ensure clean taint chain
    return str(sanitized)


def _sanitize_mongo_value(value):
    """
    Recursively sanitize values used in MongoDB queries/documents.
    Removes dangerous key patterns used for operator/path injection.
    """
    if isinstance(value, dict):
        safe_obj = {}
        for k, v in value.items():
            if isinstance(k, str) and (k.startswith("$") or "." in k):
                continue
            safe_obj[k] = _sanitize_mongo_value(v)
        return safe_obj
    if isinstance(value, list):
        return [_sanitize_mongo_value(v) for v in value]
    return value


def _sanitize_db_value(value):
    """
    Sanitize any value for use in MongoDB to prevent NoSQL injection.
    Rejects dictionaries that could contain MongoDB operators.
    Allows strings, booleans, numbers, and None.
    """
    if isinstance(value, dict):
        raise ValueError("Dictionary values are not allowed in database operations")
    if isinstance(value, (str, bool, int, float, type(None))):
        return value
    raise ValueError(f"Unsupported type in database operation: {type(value).__name__}")


def _sanitize_error_message(error_msg):
    """
    Sanitize error messages to prevent XSS attacks.
    Escapes HTML special characters in error messages from external APIs.
    """
    if error_msg is None:
        return None
    # Convert to string to ensure we handle all types
    msg_str = str(error_msg).strip()
    # Escape HTML special characters to prevent XSS
    return escape(msg_str)


def _sanitize_dict_recursive(obj):
    """
    Recursively sanitize all string values in a dictionary to prevent XSS.
    Used for sanitizing API responses that may contain untrusted data.
    """
    if isinstance(obj, dict):
        return {k: _sanitize_dict_recursive(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_sanitize_dict_recursive(v) for v in obj]
    elif isinstance(obj, str):
        # Escape HTML special characters in strings
        return escape(obj)
    else:
        return obj


def _validate_object_id(id_string):
    """
    Validate and convert a string to a valid MongoDB ObjectId.
    Raises ValueError with a safe message if the ID is invalid.
    Does not reflect the invalid ID in the error message.
    """
    try:
        return bson.ObjectId(id_string)
    except (bson.errors.InvalidId, TypeError, ValueError):
        # Don't reflect the invalid ID in the error - just return a generic message
        raise ValueError("Invalid resource ID format")


def _requires_header(f, permission):  # pragma: no cover
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if request.headers.get("Authorization") != permission:
            print("Invalid header!")
            raise Exception("Invalid Header")
        return f(*args, **kwargs)

    return decorated


app = Flask(__name__)
CORS(app)

PERM_READ = "read"
PERM_WRITE = "write"
PERM_ADMIN = "admin"


def error_func(code=401, msg="", **route_args):  # pragma: no cover
    """Answers a failed auth check for the requires_auth_* decorators (not a route)"""
    # _requires_auth passes along the failed route's URL arguments (e.g. a
    # host or file name); without accepting them, any parameterised route
    # answered a missing or expired token with a 500 instead of 401/471
    if isinstance(code, int):
        return "Auth Error {} - {}".format(code, msg), code
    return "Auth Error", 500


requires_auth_read = functools.partial(
    auth._requires_auth, permission=PERM_READ, error_func=error_func
)
requires_auth_write = functools.partial(
    auth._requires_auth, permission=PERM_WRITE, error_func=error_func
)
requires_auth_admin = functools.partial(
    auth._requires_auth, permission=PERM_ADMIN, error_func=error_func
)

requires_header = functools.partial(_requires_header, permission=TELEGRAF_KEY)


# Database Access - pluggable adapter ecosystem, defaults to Postgres/
# TimescaleDB, DB_BACKEND=mongo keeps the original MongoDB path available.
# See backend/db/ and MONGO_MIGRATION.md.
#
# Lazy on purpose. finder.py, alive.py and `serve.py updater` all `import
# serve` purely to reuse route handlers, and several of them then exit
# immediately on a contended lock. An eager client made every one of those
# imports open a Postgres pool and run the bootstrap DDL first.
db = shared_db()

# Route definitions


@app.route("/insecure")
@app.route("/insecure/")
def insecure():
    return "Insecure route.", 200


@app.route("/secure/")
@app.route("/secure")
@requires_auth_read
def secure():
    return "Secure route.", 200


# File uploads


valid_type = ["ssh", "totp", "become", "telegraf", "ansible", "other"]

BECOME_DIR = "/src/uploads/become"


def become_file_exists(name):
    """Whether an encrypted become (vault) file by this name has been uploaded"""
    return name + ".yml" in os.listdir(BECOME_DIR)


@app.route("/upload/<file_type>/<override_token>", methods=["POST"])
@requires_auth_admin
def upload(file_type, override_token):  # pragma: no cover
    """
    Handles file upload
        - Two file_types: straight upload and form data upload
        - Form data upload comes from manual additions of vault files
    """
    if file_type not in valid_type:
        return "Invalid type", 412

    if "file" not in request.files and "file" not in request.form:
        return "No file included", 407

    file = ""
    data = ""
    filename = ""

    if "file" in request.files:
        file = request.files["file"]
    else:
        data = request.form["file"]
        filename = request.form["filename"]

    file_type = secure_filename(file_type)
    filename = secure_filename(filename)

    if file != "" and file.filename == "":
        return "No file selected", 409

    if not os.path.exists("/src/uploads"):
        os.makedirs("/src/uploads")

    if not os.path.exists("/src/uploads/{}".format(file_type)):
        os.mkdir("/src/uploads/{}".format(file_type))

    if file == "":
        # A vault entered by hand.  Checked under a scratch name, so a file
        # already saved under this name is replaced only by a valid one
        if file_type != "become":
            return "Only become files can be entered by hand", 412
        if not data.strip():
            return "No vault contents included", 407
        if not filename.replace(".yml", ""):
            return "A filename is required", 409

        # mkstemp creates the scratch file 0600 beside its destination, never
        # in a world-writable directory, and the rename into place is atomic
        saved = "/src/uploads/become/{}.yml".format(filename.replace(".yml", ""))
        fd, scratch = tempfile.mkstemp(prefix="upload-", dir=os.path.dirname(saved))
        with os.fdopen(fd, "w") as f:
            f.write(data.replace("\r\n", "\n"))

        if not ansible_helper.check_file(os.path.basename(scratch), "become"):
            os.remove(scratch)
            return "File check failed", 522

        os.replace(scratch, saved)
        return escape(filename), 200

    # An uploaded file is checked the same way, under a scratch name beside
    # its destination, so the check sees exactly what was sent
    filename = secure_filename(file.filename)
    saved = "/src/uploads/{}/{}".format(file_type, filename)
    fd, scratch = tempfile.mkstemp(prefix="upload-", dir=os.path.dirname(saved))
    with os.fdopen(fd, "w") as f:
        f.write(file.read().decode("utf-8").replace("\r\n", "\n"))

    check_results = ansible_helper.check_file(filename, file_type, path=scratch)
    if not check_results:
        os.remove(scratch)
        return f"File check failed: {check_results}", 521
    os.replace(scratch, saved)

    # Chmod
    chmod_filename = "/src/uploads/{}/{}".format(file_type, filename)
    os.chmod(chmod_filename, 0o600)
    return escape(filename), 200


@app.route("/uploads/<file_type>", methods=["GET"])
@requires_auth_admin
def list_uploads(file_type):
    """
    Lists all entries in an upload folder
    """
    file_type = secure_filename(file_type)
    if file_type in valid_type:
        fname = "/src/uploads/{}".format(file_type)
        if not os.path.exists(fname):
            os.mkdir(fname)
        return json.dumps(os.listdir(fname), default=str), 200
    return "Not found", 409


# Scan handler


@app.route("/scan/")
@requires_auth_write
def scan():  # pragma: no cover
    """Runs NMAP Scan"""

    from finder import main

    # One pass only: the resident cron finder is the thing that scans
    # continuously, and a loop here would occupy an executor thread forever.
    executor.submit(main, False)
    return "Scan Started.", 200


# CRUD for network structure


@app.route("/subnets/")
@requires_auth_read
def list_subnets():
    """
    Lists all the subnets
    """
    return (
        json.dumps(
            [x["subnet"] for x in db["labyrinth"]["subnets"].find({})],
            default=str,
        ),
        200,
    )


@app.route("/subnet/<subnet>")
@requires_auth_read
def list_subnet(subnet=""):
    """List contents of a given subnet"""
    x = [x for x in db["labyrinth"]["subnets"].find({"subnet": subnet})]
    if not x:
        return "No subnet found", 404
    if len(x) > 1:  # pragma: no cover
        return "Too many subnets found", 405

    return json.dumps(x[0], default=str), 200


@app.route("/subnet/", methods=["POST"])
@requires_auth_write
def create_edit_subnet(inp=""):
    """Creates/Edits a Subnet"""
    if inp != "":
        subnet = inp
    elif request.method == "POST":  # pragma: no cover
        subnet = json.loads(request.form.get("data"))
    else:  # pragma: no cover
        return "Invalid request", 443

    if "subnet" not in subnet or subnet["subnet"] == "":  # pragma: no cover
        return "Invalid data", 407

    if not valid_subnet(subnet["subnet"]):
        return ERROR_INVALID_SUBNET, 407

    if db["labyrinth"]["subnets"].find_one({"subnet": subnet["subnet"]}):
        db["labyrinth"]["subnets"].delete_one({"subnet": subnet["subnet"]})

    db["labyrinth"]["subnets"].insert_one(subnet)
    return "Success", 200


@app.route("/subnet/<subnet>", methods=["DELETE"])
@requires_auth_write
def delete_subnet(subnet):
    """Deletes a subnet"""
    result = db["labyrinth"]["subnets"].delete_one({"subnet": subnet})
    if not result.deleted_count:
        return "Not found", 407
    return "Success", 200


# Links


@app.route("/link/<subnet>", methods=["POST"])
@requires_auth_write
def create_edit_link(subnet="", link=""):
    data = {}
    if subnet != "" and link != "":
        data["subnet"] = subnet
        data["link"] = link
    elif request.method == "POST":  # pragma: no cover
        data["subnet"] = subnet
        data["link"] = request.form.get("link")
    else:  # pragma: no cover
        return "Invalid", 417

    db["labyrinth"]["subnets"].update_one(
        {"subnet": data["subnet"]}, {"$set": {"links": data["link"]}}
    )
    return "Success", 200


# Hosts


@app.route("/host/<host>", methods=["GET"])
@requires_auth_read
def list_host(host=""):
    return (
        json.dumps(db["labyrinth"]["hosts"].find_one({"mac": host}), default=str),
        200,
    )


@app.route("/host/", methods=["POST"])
@requires_auth_write
def create_edit_host(inp=""):
    """Creates/Edits a host"""
    if inp != "":
        host = inp
    elif request.method == "POST":  # pragma: no cover
        host = json.loads(request.form.get("data"))
    else:  # pragma: no cover
        return "Invalid data", 443

    problem = _clean_inventory_fields(host)
    if problem:
        return problem, 407

    # Computed by /inventory/; a client saving a device back must not persist it
    host.pop("_live", None)

    hosts = db["labyrinth"]["hosts"]
    host["ip"] = str(host.get("ip") or "").strip()

    # A device without an IP belongs to no subnet: the dashboard orders a
    # subnet's hosts by their last octet, which an empty IP would crash
    if not host["ip"]:
        host["subnet"] = ""
    elif not host.get("subnet"):
        host["subnet"] = ".".join(host["ip"].split(".")[:3])
    subnet = host["subnet"]
    if subnet and not valid_subnet(subnet):
        return ERROR_INVALID_SUBNET, 407

    # The MAC is the host key.  Like the finder, fall back to the IP when it
    # is unknown; IP-less devices (e.g. unmanaged switches) get a generated
    # key.  A blank key would make every blank-MAC host overwrite the last.
    if not host.get("mac"):
        if host["ip"]:
            # Re-key a legacy blank-MAC copy of this host rather than duplicate it
            hosts.delete_many({"mac": "", "ip": host["ip"]})
        host["mac"] = host["ip"] or "device-" + uuid.uuid4().hex[:12]

    hosts.delete_one({"mac": host["mac"]})

    if subnet and not db["labyrinth"]["subnets"].find_one({"subnet": subnet}):
        db["labyrinth"]["subnets"].insert_one(
            {"subnet": subnet, "origin": {}, "links": {}}
        )

    hosts.insert_one(host)
    return "Success", 200


@app.route("/hosts/", methods=["GET"])
@requires_auth_read
def list_hosts():
    """Lists all hosts"""
    return (
        json.dumps([x for x in db["labyrinth"]["hosts"].find({})], default=str),
        200,
    )


@app.route("/hosts/<tag>", methods=["GET"])
@requires_auth_read
def list_hosts_by_tag(tag):
    """Lists hosts that match a given tag or service name."""
    normalized_tag = str(tag).strip().lower()
    matching_hosts = []

    for host in db["labyrinth"]["hosts"].find({}):
        if _host_matches_tag(host, normalized_tag):
            matching_hosts.append(host)

    return json.dumps(matching_hosts, default=str), 200


def _host_matches_tag(host, normalized_tag):
    """Check if a host matches the given tag or service name."""
    raw_tags = host.get("tags", "") or ""
    host_tags = [item.strip().lower() for item in raw_tags.split(",") if item.strip()]

    if normalized_tag in host_tags:
        return True

    host_services = []
    for service in host.get("services", []) or []:
        if isinstance(service, dict):
            service_name = service.get("name") or service.get("display_name") or ""
        else:
            service_name = str(service)
        if service_name:
            host_services.append(service_name.strip().lower())

    return normalized_tag in host_services


@app.route("/host/<host>", methods=["DELETE"])
@requires_auth_write
def delete_host(host):
    """Deletes a host, dropping uplinks and map placements that pointed at it"""
    found = db["labyrinth"]["hosts"].find_one({"$or": [{"mac": host}, {"ip": host}]})
    if not found:
        return "Not found", 407
    db["labyrinth"]["hosts"].delete_one({"_id": found["_id"]})
    db["labyrinth"]["hosts"].update_many(
        {"uplink": found["mac"]}, {"$unset": {"uplink": "", "link_type": ""}}
    )
    # Only maps that have placements: $pull would give the old editor's maps
    # (which have `components`) an empty `placements` list
    db["labyrinth"]["dashboards"].update_many(
        {"placements": {"$exists": True}},
        {"$pull": {"placements": {"key": found["mac"]}}},
    )
    return "Success", 200


@app.route("/host_group_rename/<ip>")
@app.route("/host_group_rename/<ip>/<group>/")
@requires_auth_write
def host_group_rename(ip, group=""):
    """
    Changes the specific host's group name
    """
    found = db["labyrinth"]["hosts"].find_one({"ip": ip})
    if not found:
        return "Not found", 498
    db["labyrinth"]["hosts"].update_many({"ip": ip}, {"$set": {"group": group}})
    return "Success", 200


# Group (Mass actions)


@app.route("/group/<subnet>")
@requires_auth_read
def list_subnets_groups(subnet):
    """
    Lists groups present in a subnet
    """
    z = [
        y
        for y in set(
            [
                x["group"]
                for x in db["labyrinth"]["hosts"].find({"subnet": subnet})
                if "group" in x
            ]
        )
    ]
    return json.dumps(z, default=str), 200


@app.route("/group/<subnet>/<group>")
@requires_auth_read
def list_subnets_group_members(subnet, group):
    """
    Lists group members present in a subnet
    """
    z = [
        y
        for y in set(
            [
                x["ip"]
                for x in db["labyrinth"]["hosts"].find(
                    {"subnet": subnet, "group": group}
                )
                if "group" in x
            ]
        )
    ]
    return json.dumps(z, default=str), 200


@app.route("/group/monitor/<subnet>/<name>/<status>")
@requires_auth_write
def group_monitor(subnet, name, status):
    """
    Changes the monitoring option for all memebers of the group
    """

    db["labyrinth"]["hosts"].update_many(
        {"subnet": subnet, "group": name},
        {"$set": {"monitor": str(status).lower() == "true"}},
    )
    return "Updated Monitoring to " + str(str(status).lower() == "true"), 200


@app.route("/group/name/<subnet>/<name>/<new_name>")
@requires_auth_write
def group_rename(subnet, name, new_name):
    """
    Changes name for all members of the group
    """
    db["labyrinth"]["hosts"].update_many(
        {"subnet": subnet, "group": name}, {"$set": {"group": new_name}}
    )
    return "Success", 200


@app.route("/group/icons/<subnet>/<name>/<new_icon>")
@requires_auth_write
def group_icon(subnet, name, new_icon):
    """
    Change icons
    """

    db["labyrinth"]["hosts"].update_many(
        {"subnet": subnet, "group": name}, {"$set": {"icon": new_icon}}
    )
    return "Success", 200


@app.route("/group/add_service/<subnet>/<name>/<new_service>")
@requires_auth_write
def group_add_service(subnet, name, new_service):
    """
    Add Service to all members (check if already have it)
    """
    a = db["labyrinth"]["hosts"].find({"subnet": subnet, "group": name})
    for x in [x for x in a]:
        if new_service not in x["services"]:
            temp = x["services"] + [new_service]
            db["labyrinth"]["hosts"].update_one(
                {"subnet": subnet, "group": name, "ip": x["ip"]},
                {"$set": {"services": temp}},
            )
    return "Success", 200


@app.route("/group/delete_service/<subnet>/<name>/<new_service>")
@requires_auth_write
def group_delete_service(subnet, name, new_service):
    """
    Deletes Service to all members (check if already have it)
    """
    a = db["labyrinth"]["hosts"].find({"subnet": subnet, "group": name})
    for x in [x for x in a]:
        if new_service in x["services"]:
            temp = [y for y in x["services"] if y != new_service]
            db["labyrinth"]["hosts"].update_one(
                {"subnet": subnet, "group": name, "ip": x["ip"]},
                {"$set": {"services": temp}},
            )
    return "Success", 200


# Tags (cross-subnet)


@app.route("/tags/")
@requires_auth_read
def list_tags():
    """
    Lists all unique tags across all hosts (cross-subnet)
    """
    all_tags = set()
    for host in db["labyrinth"]["hosts"].find({}):
        raw = host.get("tags", "")
        if raw:
            for tag in raw.split(","):
                tag = tag.strip()
                if tag:
                    all_tags.add(tag)
    return json.dumps(sorted(all_tags), default=str), 200


@app.route("/tags/<tag>")
@requires_auth_read
def list_tag_members(tag):
    """
    Lists IPs of all hosts that have a given tag (cross-subnet)
        - IP-less inventory devices are skipped: these are deploy targets
    """
    ips = []
    for host in db["labyrinth"]["hosts"].find({}):
        raw = host.get("tags", "")
        if raw and host.get("ip"):
            host_tags = [t.strip() for t in raw.split(",")]
            if tag in host_tags:
                ips.append(host["ip"])
    return json.dumps(ips, default=str), 200


@app.route("/host_tags/<ip>/")
@app.route("/host_tags/<ip>/<tags>/")
@requires_auth_write
def update_host_tags(ip, tags=""):
    """
    Updates the tags for a given host (by IP). Tags is a comma-delimited string.
    """
    found = db["labyrinth"]["hosts"].find_one({"ip": ip})
    if not found:
        return "Not found", 498
    db["labyrinth"]["hosts"].update_many({"ip": ip}, {"$set": {"tags": tags}})
    return "Success", 200


@app.route("/host_service_level/<ip>/<service>/")
@app.route("/host_service_level/<ip>/<service>/<level>/")
@requires_auth_write
def update_host_service_level(ip, service, level=""):
    """
    Sets (or clears, if level isn't "warning"/"error") the reporting level
    override for a single service on a host, without touching the rest of
    the host document.
    """
    found = db["labyrinth"]["hosts"].find_one({"ip": ip})
    if not found:
        return "Not found", 498
    db["labyrinth"]["hosts"].update_many(
        {"ip": ip}, {"$pull": {"service_levels": {"service": service}}}
    )
    if level in ("warning", "error"):
        db["labyrinth"]["hosts"].update_many(
            {"ip": ip},
            {"$push": {"service_levels": {"service": service, "level": level}}},
        )
    return "Success", 200


# Services


@app.route("/services/")
@app.route("/services/<all>")
@requires_auth_read
def list_services(all=""):
    """Lists all services"""
    if all == "":
        return (
            json.dumps(
                [
                    x["display_name"]
                    for x in db["labyrinth"]["services"].find({})
                    if "display_name" in x
                ],
                default=str,
            ),
            200,
        )
    else:
        return (
            json.dumps([x for x in db["labyrinth"]["services"].find({})], default=str),
            200,
        )


@app.route("/service/<name>")
@requires_auth_read
def read_service(name):
    """Reads a given service"""
    return (
        json.dumps(
            [x for x in db["labyrinth"]["services"].find({"display_name": name})],
            default=str,
        ),
        200,
    )


@app.route("/service/", methods=["POST"])
@requires_auth_write
def create_edit_service(service=""):
    """Creates/Edits a Service"""
    if service != "":
        data = service
    elif request.method == "POST":  # pragma: no cover
        data = json.loads(request.form.get("data"))
    else:  # pragma: no cover
        return "Invalid", 427

    if "name" not in data:  # pragma: no cover
        return "Invalid data", 439

    if "_id" in data:
        del data["_id"]

    if "display_name" not in data or not data["display_name"]:
        data["display_name"] = data.get("name", "")

    if data["display_name"] and [
        x
        for x in db["labyrinth"]["services"].find(
            {"display_name": data["display_name"]}
        )
    ]:
        db["labyrinth"]["services"].delete_one({"display_name": data["display_name"]})

    db["labyrinth"]["services"].insert_one(data)

    return "Success", 200


@app.route("/service/<name>", methods=["DELETE"])
@requires_auth_write
def delete_service(name):
    """
    Deletes a service
        - Also deletes a snippet if it exists
        - Removes service from all hosts if they have it
    """
    name = secure_filename(name)
    # Delete Service
    db["labyrinth"]["services"].delete_one({"display_name": name})

    # Check for hosts that had the service
    db["labyrinth"]["hosts"].update_many(
        {"services": {"$in": [name]}}, {"$pull": {"services": name}}
    )
    # Check if snippet exists (the MCP container has no snippets directory)
    if os.path.isdir("/src/snippets") and name in os.listdir("/src/snippets/"):
        os.remove("/src/snippets/{}".format(name))

    return "Success", 200


# Redis
@app.route("/redis/")
@requires_auth_read
def read_redis():
    """Returns the output of the redis run"""
    a = redis.Redis(host=os.environ.get("REDIS_HOST"))

    # List all the redis keys of the output_[subnet name]
    keys = a.keys(pattern="output-*")

    # Get each one, then send it out properly
    retval = {}
    for key in keys:
        value = a.get(key)
        if value is None:
            # Expired between the KEYS and the GET
            continue
        retval[key.decode("utf-8").split("-")[1]] = value.decode("utf-8")

    return json.dumps(retval, default=str), 200


# Redis - TOML

# Hash of the master config's comments, by dotted name (inputs.cpu.percpu)
COMMENTS_KEY = "master.comments"


@app.route("/redis/put_structure")
@requires_auth_write
def put_structure():
    """
    Run services generate and store in Redis
    """
    lines = svcs.prepare()
    decoder = toml.TomlPreserveCommentDecoder(beforeComments=True)
    parsed = toml.loads("\n".join(lines), decoder=decoder)
    output = json.dumps(svcs.parse(parsed), default=str)
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    rc.set("master.data", output)

    # Add in the comments - in one round trip, there are thousands
    comments = {
        item["name"]
        .replace("]", "")
        .replace("[", "")
        .strip(): json.dumps(item, default=str)
        for item in svcs.find_comments(lines)
    }
    if comments:
        rc.hset(COMMENTS_KEY, mapping=comments)

    return "Success", 200


@app.route("/redis/get_structure")
@requires_auth_read
def get_structure():
    """
    Retrieves structure from Redis
    """
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    a = rc.get("master.data")
    if a and rc.exists(COMMENTS_KEY):
        return a.decode("utf-8"), 200

    # If no structure (or none of its comments) is loaded, load a structure
    unwrap(put_structure)()
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    a = rc.get("master.data")
    if a:
        return a.decode("utf-8"), 200

    return "Not found", 424  # pragma: no cover


@app.route("/redis/get_comments/<comment>")
@requires_auth_read
def get_comment(comment):
    """
    Gets a comment of the master config, by its dotted name
    """
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    a = rc.hget(COMMENTS_KEY, comment)
    if a:
        return a.decode("utf-8"), 200
    return "Not found", 425  # pragma: no cover


@app.route("/redis/autosave", methods=["GET"])
@requires_auth_admin
def get_autosave(auth_client_id):
    """
    Gets the autosaved content from redis
    """
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    a = rc.get(auth_client_id)
    if a:
        return a.decode("utf-8"), 200
    return "Not found", 426  # pragma: no cover


@app.route("/redis/autosave", methods=["POST"])
@requires_auth_admin
def autosave(auth_client_id, data=""):
    """
    Autosaves current content
    """
    if data != "":
        parsed_data = data
    elif request.method == "POST":  # pragma: no cover
        parsed_data = request.form.get("data")
    else:  # pragma: no cover
        return "Invalid", 496
    rc = redis.Redis(host=os.environ.get("REDIS_HOST"))
    a = rc.set(auth_client_id, parsed_data)
    return "Success", 200


# Write host telegraf config file
@app.route("/save_conf/<host>", methods=["POST"])
@requires_auth_admin
def save_conf(host, data="", raw=""):
    """
    Saves the Telegraf config file to the given host location
    """
    host = secure_filename(host)
    if data != "" or raw != "":
        parsed_data = data
        parsed_raw = raw
    elif request.method == "POST":  # pragma: no cover
        parsed_data = json.loads(request.form.get("data"))
        parsed_raw = request.form.get("raw")
    else:  # pragma: no cover
        return "Invalid", 498

    svcs.output(host, parsed_data, parsed_raw)
    return "Success", 200


# Run Telegraf configuration test
@app.route("/run_conf/<fname>/<int:testing>")
@requires_auth_admin
def run_telegraf(fname, testing):
    """
    Runs specified telegraf file
    """
    fname = secure_filename(fname)
    return svcs.run(fname, testing == 1), 200


# Load TOML file
@app.route("/load_service/<name>")
@app.route("/load_service/<name>/<file_format>")
@requires_auth_admin
def load_service(name, file_format="json"):
    """
    Loads in a TOML service file
    """
    name = secure_filename(name)
    return svcs.load(name, file_format), 200


# Alertmanager


@app.route("/alertmanager/pass")
@requires_auth_admin
def alertmanager_pass():
    """Returns contents of the password file"""
    return open("/alertmanager/pass").read(), 200


@app.route("/alertmanager/", methods=["GET"])
@app.route("/alertmanager/<fname>", methods=["GET"])
@requires_auth_admin
def alertmanager_load(fname=""):
    """Return contents of configuration file"""
    url = "/alertmanager/alertmanager.yml"
    if fname != "":
        url = "/alertmanager/{}.yml".format(fname.replace(".yml", ""))
    if not os.path.exists(url):
        return "", 200
    return open(url).read(), 200


@app.route("/alertmanager/", methods=["POST"])
@requires_auth_admin
def alertmanager_save(data=""):
    """Saves alertmanager file"""
    if data != "":
        parsed_data = data
    elif request.method == "POST":  # pragma: no cover
        parsed_data = request.form.get("data")
    else:  # pragma: no cover
        return "Invalid", 483

    with open("/alertmanager/alertmanager.yml", "w") as f:
        f.write(parsed_data)

    return "Success", 200


@app.route("/alertmanager/alerts")
@requires_auth_admin
def list_alerts():
    """
    List all active alerts
    """
    url = "http://alertmanager:9093/api/v2/alerts"
    password = open("/alertmanager/pass").read()
    headers = {"Content-Type": "application/json"}

    return (
        json.dumps(requests.get(url, auth=("admin", password), headers=headers).json()),
        200,
    )


@app.route("/alertmanager/alert", methods=["POST"])
@requires_auth_admin
def resolve_alert(data=""):
    """
    Resolves a given alert
    """
    if data != "":
        parsed_data = data
    elif request.method == "POST":  # pragma: no cover
        parsed_data = json.loads(request.form.get("data"))
    else:  # pragma: no cover
        return "Invalid data", 419

    url = "http://alertmanager:9093/api/v2/alerts"
    password = open("/alertmanager/pass").read()

    del parsed_data["startsAt"]
    parsed_data["status"] = "resolved"
    parsed_data["endsAt"] = "2021-08-03T14:34:41-05:00"

    headers = {"Content-Type": "application/json"}

    retval = requests.post(
        url, data=json.dumps([parsed_data]), auth=("admin", password), headers=headers
    )

    return retval.text, retval.status_code


@app.route("/alertmanager/restart", methods=["GET"])
@requires_auth_admin
def restart_alertmanager():
    """
    Restarts the alertmanager
    """
    url = "http://alertmanager:9093/-/reload"
    password = open("/alertmanager/pass").read()

    headers = {"Content-Type": "application/json"}

    retval = requests.post(url, auth=("admin", password), headers=headers)
    return retval.text, retval.status_code


@app.route("/alertmanager/test")
@requires_auth_admin
def alertmanager_test():  # pragma: no cover
    """
    Sends out a test email from alertmanager
    """
    a = watcher.send_alert(
        "Test Email - {}".format(time.time()), "Service", "Something", summary="Summary"
    )
    return a.text, a.status_code


# Settings
@app.route("/telegraf_key/")
@requires_auth_admin
def telegraf_key():  # pragma: no cover
    """
    Returns Telegraf Key
    """
    return str(TELEGRAF_KEY), 200


@app.route("/settings")
@app.route("/settings/<setting>", methods=["GET"])
@requires_auth_read
def get_setting(setting=""):
    """
    Returns given settings
    """
    if setting == "":
        z = [{x["name"]: x["value"]} for x in db["labyrinth"]["settings"].find({})]
        return json.dumps(z, default=str), 200
    else:
        a = db["labyrinth"]["settings"].find_one({"name": setting})

        if a:
            return a["value"], 200
        return "No results", 481


@app.route("/settings", methods=["POST"])
@app.route("/settings/", methods=["POST"])
@requires_auth_admin
def save_setting(name="", value=""):
    if name != "" and value != "":
        parsed_name, parsed_value = name, value
    elif request.method == "POST":  # pragma: no cover
        parsed_name = request.form.get("name")
        parsed_value = request.form.get("value")
    else:  # pragma: no cover
        return "Invalid", 497

    if db["labyrinth"]["settings"].find_one({"name": parsed_name}):
        db["labyrinth"]["settings"].delete_one({"name": parsed_name})

    db["labyrinth"]["settings"].insert_one({"name": parsed_name, "value": parsed_value})

    return "Success", 200


@app.route("/settings/<setting>", methods=["DELETE"])
@requires_auth_admin
def delete_setting(setting):
    """
    Deletes a setting
    """
    if db["labyrinth"]["settings"].find_one({"name": setting}):
        db["labyrinth"]["settings"].delete_one({"name": setting})

    return "Success", 200


@app.route("/alert-backoff/settings", methods=["GET"])
@requires_auth_read
def get_alert_backoff():
    """
    Notification backoff settings (see watcher.py), with defaults filled in
    """
    return json.dumps(watcher.backoff_settings(db)), 200


@app.route("/alert-backoff/settings", methods=["POST"])
@requires_auth_admin
def save_alert_backoff():
    """
    Saves notification backoff settings
        - JSON with any of `enabled`, `first_minutes`, `multiplier`,
          `max_hours`; omitted fields keep their current value
        - Parsed whatever the Content-Type: Helper.apiPost sends none
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

    cfg = watcher.backoff_settings(db)
    cfg.update({k: data[k] for k in watcher.BACKOFF_DEFAULTS if k in data})
    first, multiplier, max_hours = (
        cfg[k] for k in ("first_minutes", "multiplier", "max_hours")
    )
    # Written as ranges so NaN, infinity and huge numbers all fail: a gap
    # too large for a timestamp would break every watcher run
    if not (
        isinstance(cfg["enabled"], bool)
        and all(
            isinstance(x, (int, float)) and not isinstance(x, bool)
            for x in (first, multiplier, max_hours)
        )
        and 0 < max_hours <= 8760
        and 0 < first <= max_hours * 60
        and 1 <= multiplier <= 100
    ):
        return (
            json.dumps(
                {
                    "error": "enabled must be true or false, the multiplier "
                    "between 1 and 100, the longest gap more than 0 and at most "
                    "8760 hours (a year), and the first reminder more than 0 "
                    "minutes and no longer than the longest gap"
                }
            ),
            400,
        )

    db["labyrinth"]["settings"].delete_one({"name": watcher.BACKOFF_SETTING})
    db["labyrinth"]["settings"].insert_one(
        {"name": watcher.BACKOFF_SETTING, "value": cfg}
    )
    return json.dumps(cfg), 200


@app.route("/settings/restart", methods=["GET"])
@app.route("/settings/restart/<int:exit_code>", methods=["GET"])
@requires_auth_admin
def restart(exit_code=0):  # pragma: no cover
    """
    Restarts either the process or the docker
    """
    if int(exit_code) == 0:
        print("Exiting 0")
        sys.exit(0)
    elif int(exit_code) == 4:
        print("Exiting 4")
        sys.exit(4)
    else:
        return "Invalid exit code", 400


# Icons
def check_extension(fname):
    """
    Checks icon extensions
    """
    extensions = [".svg", ".png", ".bmp", ".jpg", ".jpeg"]
    for ext in extensions:
        if ext in fname:
            return True
    return False


@app.route("/icons/")
@requires_auth_admin
def list_icons():
    """Lists Icons"""
    return (
        json.dumps(
            [
                x.replace(".svg", "")
                for x in os.listdir("/public/icons")
                if check_extension(x)
            ],
            default=str,
        ),
        200,
    )


@app.route("/icon/<name>", methods=["DELETE"])
@requires_auth_admin
def delete_icon(name):
    """
    Deletes an icon
    """
    del_files = [
        x
        for x in os.listdir("/public/icons")
        if x.split("/")[-1].split(".")[0] == name and check_extension(x)
    ]
    for fname in del_files:
        os.remove(os.path.join("/public/icons", fname.split("/")[-1]))
    return "Success", 200


@app.route("/icon/", methods=["POST"])
@requires_auth_admin
def upload_icon(override=""):  # pragma: no cover
    """
    Upload an icon
    """
    if override == "":  # pragma: no cover
        file = request.files["file"]
        filename = secure_filename(file.filename)
        file.save("/public/icons/{}".format(filename))
    else:
        shutil.move(override, "/public/icons/{}".format(override.split("/")[-1]))

    return "Success", 200


# Theme
@app.route("/themes/")
@requires_auth_read
def list_themes():
    """
    Lists themes
    """
    defaults_file = "/src/common/default_colors.json"
    # Check if the defaults exist - create if not

    themes = list(db["labyrinth"]["themes"].find({}))
    if len(themes) < 3:
        with open(defaults_file) as f:
            defaults = json.load(f)
            for item in defaults:
                db["labyrinth"]["themes"].insert_one(item)

    #  Return all of them
    return (
        json.dumps(
            sorted(
                list(db["labyrinth"]["themes"].find({})),
                key=lambda x: x["name"],
            ),
            default=str,
        ),
        200,
    )


@app.route("/themes/", methods=["POST"])
@requires_auth_admin
def create_edit_theme(data=""):
    """
    Creates/edits a theme
    """
    if data == "":
        data = json.loads(request.form.get("data"))

    # Delete any with the same name
    if "name" not in data:
        return "Invalid data", 485

    db["labyrinth"]["themes"].delete_one({"name": data["name"]})

    db["labyrinth"]["themes"].insert_one(data)
    return "Success", 200


@app.route("/themes/<theme_name>", methods=["DELETE"])
@requires_auth_admin
def delete_theme(theme_name):
    """
    Deletes a theme
    """
    db["labyrinth"]["themes"].delete_one({"name": theme_name})
    return "Success", 200


# Utilities


@app.route("/find_ip/")
@app.route("/find_ip/<name>")
@requires_auth_admin
def find_ip(name=""):
    """
    Returns the IP for the docker container
    """
    if os.environ.get("PRODUCTION") == 1 and name == "sampleclient":
        return ""
    if name is None or name == "":
        return socket.gethostbyname(socket.gethostname()), 200
    else:
        return socket.gethostbyname(name), 200


@app.route("/list_directory/<file_type>")
@requires_auth_admin
def list_directory(file_type):
    """
    Lists directory
    """
    file_type = secure_filename(file_type)

    if file_type not in valid_type:  # pragma: no cover
        return "Invalid type", 446

    if not os.path.exists("/src/uploads/{}".format(file_type)):  # pragma: no cover
        return "No folder", 447

    return json.dumps(os.listdir("/src/uploads/{}".format(file_type))), 200


@app.route("/new_ansible_file/<fname>")
@requires_auth_admin
def new_ansible_file(fname):
    """
    Creates a new ansible file
    """
    fname = secure_filename(fname)
    filename = "/src/uploads/ansible/{}.yml".format(fname.replace(".yml", ""))
    if os.path.exists(filename):
        return "File already exists", 407
    with open(filename, "w") as f:
        f.write("")
    return escape(filename), 200


@app.route("/get_ansible_file/<fname>")
@requires_auth_admin
def get_ansible_file(fname):
    """
    Returns the given ansible file
    """
    fname = secure_filename(fname)
    parsed = fname.replace(".yml", "")
    with open("/src/uploads/ansible/{}.yml".format(parsed)) as f:
        return f.read(), 200


@app.route("/save_ansible_file/<fname>/<vars_file>", methods=["POST"])
@requires_auth_admin
def save_ansible_file(fname, inp_data="", vars_file=""):
    """
    Save Ansible File
        - Have to check if it's a valid ansible file (from `ansible_helper`)
        - Handle `vars_files` in hosts
    """
    if inp_data != "":
        data = inp_data
    elif request.method == "POST":  # pragma: no cover
        data = request.form.get("data")
    else:  # pragma: no cover
        return "Invalid request", 417

    filename = "/src/uploads/ansible/{}.yml".format(fname.replace(".yml", ""))

    # Check YAML file
    if vars_file != "":
        try:
            parsed = next(yaml.safe_load_all(data))
        except yaml.YAMLError:
            return "YAML Read Error: the playbook is not valid YAML", 471
        for item in parsed:
            item["vars_files"] = ["/src/uploads/become/{}.yml".format(vars_file)]

        try:
            data = yaml.safe_dump(parsed, sort_keys=False)
        except yaml.YAMLError:
            return "YAML Dump Error: the playbook could not be written as YAML", 471

    x = ansible_helper.check_file(filename=fname, raw=data, file_type="ansible")
    if type(x) == type([]) and x[0]:
        return "Success", 200
    elif type(x) == type(True) and x:
        return "Success", 200
    else:
        if type(x) == type([]):
            return json.dumps(x, default=str), 471
        else:
            return "Invalid ansible file", 471


# Ansible runner

# Cap on stored log characters per run, keeping the tail (the play recap lives there)
ANSIBLE_LOG_LIMIT = 1_000_000

INVALID_VAULT_FORMAT = "vault_format must be standard or proxmox"


def utc_now():
    """Current UTC time as an ISO string, the format stored on ansible runs/requests."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def labyrinth_url(path):
    """Absolute UI link for a path, from LABYRINTH_URL (relative when it is unset)."""
    return os.environ.get("LABYRINTH_URL", "").rstrip("/") + path


def run_ansible_background(job_id, data):
    """Run Ansible in the background, streaming logs to Redis and recording the outcome in `ansible_runs`."""
    redis_client = redis.Redis(host=os.environ.get("REDIS_HOST"))
    # A staged deployment's launch took this lock under the job id; the run
    # holds it until Ansible is done, so no other launch can overlap it
    lock = (
        RedisSingleRunLock(redis_client, data["lock"], wait=0, token=job_id)
        if data.get("lock")
        else None
    )
    RUN_DIR = None
    results = []
    failures = []
    stats = None
    final = {}
    try:
        if lock:
            lock.acquire()
        if data.get("proxmox_targets"):
            RUN_DIR, playbook = ansible_helper.prepare_proxmox_run(
                data["proxmox_targets"],
                data["proxmox_action"],
                data["vault_password"],
                data["become_file"],
                script=data.get("proxmox_script", ""),
            )
        else:
            RUN_DIR, playbook = ansible_helper.run_ansible(
                data["hosts"],
                data["playbook"],
                data["vault_password"],
                data["become_file"],
                ssh_key_file=data.get("ssh_key", ""),
                totp_file=data.get("totp_file", ""),
                vault_format=data.get("vault_format", "standard"),
            )
        redis_client.hset(job_id, "status", "running")
        db["labyrinth"]["ansible_runs"].update_one(
            {"job_id": job_id},
            {"$set": {"status": "running", "started_at": utc_now()}},
        )
        thread, runner = ansible_runner.run_async(
            private_data_dir=RUN_DIR,
            playbook=f"{playbook}.yml",
            cmdline="-vvvvv --vault-password-file ../vault.pass",
            quiet=True,
        )

        while thread.is_alive():
            for event in runner.events:
                stdout = event.get("stdout", "")
                if stdout:
                    results.append(stdout)
                    redis_client.rpush(f"{job_id}_log", stdout)

                event_data = event.get("event_data", {})
                if event.get("event") in (
                    "runner_on_failed",
                    "runner_on_unreachable",
                ) and not event_data.get("ignore_errors"):
                    res = event_data.get("res", {})
                    failures.append(
                        {
                            "host": event_data.get("host"),
                            "task": event_data.get("task"),
                            "event": event["event"],
                            "msg": str(res.get("msg") or res.get("stderr") or "")[
                                :2000
                            ],
                        }
                    )
                elif event.get("event") == "playbook_on_stats":
                    stats = {
                        key: event_data.get(key, {})
                        for key in (
                            "ok",
                            "changed",
                            "failures",
                            "dark",
                            "skipped",
                            "rescued",
                            "ignored",
                        )
                    }
            time.sleep(0.1)

        redis_client.hset(job_id, "status", "completed")
        redis_client.hset(job_id, "results", json.dumps(results))

        # No recap means the play never really ran (syntax error, vault failure, etc.)
        succeeded = stats is not None and not stats["failures"] and not stats["dark"]
        final = {"status": "completed", "outcome": "success" if succeeded else "failed"}

    except Exception as e:
        redis_client.hset(job_id, "status", "error")
        redis_client.hset(job_id, "error", str(e))
        final = {"status": "error", "outcome": "failed", "error": str(e)}

    finally:
        # Credentials first, so a database outage below can't leave them on disk
        if RUN_DIR and "vault.pass" in os.listdir(RUN_DIR):
            os.remove(f"{RUN_DIR}/vault.pass")
        if RUN_DIR:
            shutil.rmtree(RUN_DIR)
        if lock:
            lock.release()

        logs = []
        size = 0
        for line in reversed(results):
            size += len(line)
            if size > ANSIBLE_LOG_LIMIT:
                break
            logs.append(line)
        logs.reverse()

        db["labyrinth"]["ansible_runs"].update_one(
            {"job_id": job_id},
            {
                "$set": {
                    **final,
                    "finished_at": utc_now(),
                    "stats": stats,
                    "failures": failures,
                    "logs": logs,
                    "logs_truncated": len(logs) < len(results),
                }
            },
        )

        # The agent waiting in the conversation wakes on this message
        if data.get("conversation_id"):
            post_conversation_message(
                data["conversation_id"],
                "system",
                "run",
                (
                    "Run succeeded"
                    if final.get("outcome") == "success"
                    else "Run failed"
                ),
                request_id=data.get("request_id", ""),
                job_id=job_id,
                status=final.get("status", "error"),
                outcome=final.get("outcome", "failed"),
                error=final.get("error", ""),
                stats=stats,
                failures=failures[:20],
            )


def start_ansible_job(job_id, data):
    """Queue a run: Redis status for live polling, an `ansible_runs` record, then the background process."""
    redis.Redis(host=os.environ.get("REDIS_HOST")).hset(job_id, "status", "queued")

    hosts = data["hosts"]
    if isinstance(hosts, str):
        hosts = [x.strip() for x in hosts.split(",") if x.strip()]
    db["labyrinth"]["ansible_runs"].insert_one(
        {
            "job_id": job_id,
            "request_id": data.get("request_id", ""),
            "conversation_id": data.get("conversation_id", ""),
            "playbook": data["playbook"],
            "hosts": hosts,
            "become_file": data["become_file"],
            "vault_format": data.get("vault_format", "standard"),
            "status": "queued",
            "created_at": utc_now(),
        }
    )

    process = Process(target=run_ansible_background, args=(job_id, data))
    process.start()


@app.route("/ansible_runner/", methods=["POST"])
@requires_auth_admin
def run_ansible_endpoint(inp_data=""):
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data")
        if not data:
            return "Invalid data", 481

    data = json.loads(data)
    required_keys = ["hosts", "playbook", "vault_password", "become_file"]
    if not all(key in data for key in required_keys):
        return "Invalid data", 482
    if data.get("vault_format", "standard") not in ansible_helper.VAULT_FORMATS:
        return INVALID_VAULT_FORMAT, 482

    job_id = f"ansible_job_{uuid.uuid4()}"
    start_ansible_job(job_id, data)

    return {"job_id": job_id, "status": "started"}, 200


@app.route("/proxmox_deploy/", methods=["POST"])
@requires_auth_admin
def run_proxmox_deploy(inp_data=""):
    """
    Run an action (Telegraf install, apt upgrade, custom script) inside chosen
    Proxmox VMs/LXCs by connecting only to their hypervisors, with the per-node
    root credentials from an encrypted vault file. Guests are re-resolved
    against live Proxmox data rather than trusting the request.
    """
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data")
        if not data:
            return "Invalid data", 481

    data = json.loads(data)
    action = data.get("action", "")
    script = data.get("script", "")
    credentials_file = secure_filename(data.get("credentials_file", "")).replace(
        ".yml", ""
    )
    selected = data.get("guests") or []
    if (
        action not in ansible_helper.PROXMOX_ACTIONS
        or not credentials_file
        or not data.get("vault_password")
        or not selected
        or (action == "script" and not script.strip())
    ):
        return (
            "action, credentials_file, vault_password, guests (and script for the script action) are required",
            482,
        )
    if not become_file_exists(credentials_file):
        return "Credentials file not found", 483

    _, guests, _ = _proxmox_guests_with_matches()
    known = {(g["cluster_name"], g["node"], g["type"], str(g["id"])): g for g in guests}
    telegraf_confs = os.listdir("/src/uploads/telegraf") if action == "telegraf" else []
    targets, errors = [], []
    # Errors name a guest by its position in the request and use fixed text:
    # echoing submitted values back would be reflected XSS
    for position, item in enumerate(selected, start=1):
        key = (
            item.get("cluster_name"),
            item.get("node"),
            item.get("type"),
            str(item.get("id")),
        )
        guest = known.get(key)
        if not guest:
            errors.append({"guest": position, "problem": "not found on Proxmox"})
            continue
        if not guest["running"]:
            errors.append({"guest": position, "problem": "not running"})
            continue

        conf = ""
        if action == "telegraf":
            ips = {m["ip"] for m in guest["labyrinth_matches"] if m.get("ip")}
            if len(ips) != 1:
                errors.append(
                    {
                        "guest": position,
                        "problem": "needs exactly one matching Labyrinth host IP to pick its Telegraf config",
                    }
                )
                continue
            conf = secure_filename(ips.pop())
            if f"{conf}.conf" not in telegraf_confs:
                errors.append(
                    {"guest": position, "problem": "no Telegraf config saved"}
                )
                continue

        targets.append(
            {
                "cluster": guest["cluster_name"],
                "node": guest["node"],
                "type": guest["type"],
                "vmid": str(guest["id"]),
                "name": guest["name"],
                "telegraf_conf": conf,
            }
        )

    if errors:
        return {"errors": errors}, 484

    job_id = f"ansible_job_{uuid.uuid4()}"
    start_ansible_job(
        job_id,
        {
            "playbook": f"proxmox:{action}",
            "hosts": [
                f"{t['cluster']}/{t['node']}/{t['type']} {t['vmid']} ({t['name']})"
                for t in targets
            ],
            "become_file": credentials_file,
            "vault_format": "proxmox",
            "vault_password": data["vault_password"],
            "proxmox_targets": targets,
            "proxmox_action": action,
            "proxmox_script": script,
        },
    )
    return {"job_id": job_id, "status": "started"}, 200


@app.route("/ansible_status/<job_id>", methods=["GET"])
@app.route("/ansible_status/<job_id>/", methods=["GET"])
@requires_auth_admin
def get_ansible_status(job_id):
    redis_client = redis.Redis(host=os.environ.get("REDIS_HOST"))
    status = redis_client.hget(job_id, "status")
    if not status:
        return {"error": "Job not found"}, 404

    logs = redis_client.lrange(f"{job_id}_log", 0, -1)
    results = redis_client.hget(job_id, "results")

    return {
        "job_id": str(escape(job_id)),
        "status": status.decode("utf-8"),
        "logs": [log.decode("utf-8") for log in logs],
        "results": json.loads(results.decode("utf-8")) if results else None,
        "error": (
            redis_client.hget(job_id, "error").decode("utf-8")
            if redis_client.hget(job_id, "error")
            else ""
        ),
    }, 200


@app.route("/ansible_runs/")
@app.route("/ansible_runs/<int:limit>")
@requires_auth_admin
def list_ansible_runs(limit=25):
    """Recent ansible runs, newest first, without their logs."""
    runs = db["labyrinth"]["ansible_runs"].find({}).sort("created_at", -1).limit(limit)
    return (
        json.dumps(
            [{k: v for k, v in x.items() if k not in ("_id", "logs")} for x in runs]
        ),
        200,
    )


@app.route("/ansible_run/<job_id>")
@requires_auth_admin
def get_ansible_run(job_id):
    """Full record of one ansible run; unfinished runs carry their live Redis log."""
    run = db["labyrinth"]["ansible_runs"].find_one({"job_id": job_id})
    if not run:
        return "Run not found", 404
    run.pop("_id", None)

    if run["status"] in ("queued", "running"):
        redis_client = redis.Redis(host=os.environ.get("REDIS_HOST"))
        run["logs"] = [
            x.decode("utf-8") for x in redis_client.lrange(f"{job_id}_log", 0, -1)
        ]
    return json.dumps(run), 200


# First line of a playbook the MCP agent saved; deleting it hands the playbook to humans
AGENT_PLAYBOOK_MARKER = (
    "# Written by the Labyrinth agent - delete this line to stop it changing this file"
)


def agent_may_replace_playbook(playbook):
    """
    Whether agent content may overwrite a saved playbook: one the agent wrote
    (staged generated content, or saved with the marker), never a human's
    """
    if db["labyrinth"]["ansible_requests"].find_one(
        {"playbook": playbook, "generated": True}
    ):
        return True
    path = "/src/uploads/ansible/{}.yml".format(playbook)
    if not os.path.exists(path):
        return False
    with open(path) as f:
        return f.readline().strip() == AGENT_PLAYBOOK_MARKER


# Held while a staged deployment runs (see deploy_ansible_request)
ANSIBLE_REQUEST_LOCK = "ansible-request-run:{}"


@app.route("/ansible_request/", methods=["POST"])
@requires_auth_admin
def create_ansible_request(inp_data=""):
    """
    Stages a deployment (hosts, playbook, become file) for a human to launch from
    the Deploy page with just the vault password.  An optional `playbook_content`
    carries an AI-generated playbook, held to the same rules as AI chat drafts and
    saved only when the human deploys it.  The become file may be left for the
    human to pick.  Every staged deployment belongs to a conversation: the one
    given in `conversation_id`, else a new one.
    """
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data")
        if not data:
            return "Invalid data", 481
    data = json.loads(data)

    playbook = secure_filename(data.get("playbook", "")).replace(".yml", "")
    become_file = secure_filename(data.get("become_file", "")).replace(".yml", "")
    vault_format = data.get("vault_format") or "standard"
    hosts = data.get("hosts", [])
    if isinstance(hosts, str):
        hosts = [x.strip() for x in hosts.split(",") if x.strip()]
    content = data.get("playbook_content", "")

    if not playbook or not hosts:
        return "playbook and hosts are required", 482
    if vault_format not in ansible_helper.VAULT_FORMATS:
        return INVALID_VAULT_FORMAT, 482

    if become_file and not become_file_exists(become_file):
        return "Become file not found: {}".format(escape(become_file)), 483

    conversation = None
    if data.get("conversation_id"):
        conversation = db["labyrinth"]["conversations"].find_one(
            {"conversation_id": data["conversation_id"]}
        )
        if not conversation:
            return "Conversation not found", 404

    requests = db["labyrinth"]["ansible_requests"]
    playbook_exists = f"{playbook}.yml" in os.listdir("/src/uploads/ansible")
    if content:
        error = ansible_helper.validate_ai_playbook(content, forbidden_hosts=hosts)
        if error:
            return error, 471
        # Generated content may replace an earlier generated playbook, never a human one
        if playbook_exists and not agent_may_replace_playbook(playbook):
            return (
                "Playbook {} already exists; choose a new name".format(
                    escape(playbook)
                ),
                409,
            )
    elif not playbook_exists:
        return "Playbook not found: {}".format(escape(playbook)), 484

    if not conversation:
        conversation = start_conversation(
            data.get("notes") or "Deploy {}".format(playbook)
        )
    # The stored id, never the submitted one: it goes back in the response
    # (py/reflective-xss)
    conversation_id = conversation["conversation_id"]
    # Before the deploy message, which is what raises the Armada request
    save_armada_callback(conversation_id, data.get("armada_callback", ""))

    request_id = str(uuid.uuid4())
    requests.insert_one(
        {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "playbook": playbook,
            "playbook_content": content,
            "generated": bool(content),
            "hosts": hosts,
            "become_file": become_file,
            "vault_format": vault_format,
            "ssh_key": data.get("ssh_key", ""),
            "totp_file": data.get("totp_file", ""),
            "notes": data.get("notes", ""),
            "created_at": utc_now(),
        }
    )
    message = post_conversation_message(
        conversation_id,
        "agent",
        "deploy",
        data.get("notes", ""),
        request_id=request_id,
        playbook=playbook,
        hosts=hosts,
        become_file=become_file,
        vault_format=vault_format,
        generated=bool(content),
    )
    return {
        "request_id": request_id,
        "path": f"/deploy?request={request_id}",
        "conversation_id": conversation_id,
        "notified": message["notified"],
        "armada_request": message["armada_request"],
    }, 200


@app.route("/ansible_request/<request_id>")
@requires_auth_admin
def get_ansible_request(request_id):
    """
    A staged deployment along with summaries of the runs launched from it, and
    `active_job`: the run going now, if any.  That comes from the run's lock,
    not the run records, which a backend restart can leave saying "running".
    """
    found = db["labyrinth"]["ansible_requests"].find_one({"request_id": request_id})
    if not found:
        return "Request not found", 404
    found.pop("_id", None)
    active = redis.Redis(host=os.environ.get("REDIS_HOST")).get(
        ANSIBLE_REQUEST_LOCK.format(request_id)
    )
    found["active_job"] = active.decode() if active else None

    runs = (
        db["labyrinth"]["ansible_runs"]
        .find({"request_id": request_id})
        .sort("created_at", 1)
    )
    found["runs"] = [
        {k: v for k, v in x.items() if k not in ("_id", "logs")} for x in runs
    ]
    return json.dumps(found), 200


@app.route("/ansible_request/<request_id>/deploy", methods=["POST"])
@requires_auth_admin
def deploy_ansible_request(request_id, inp_data=""):
    """
    Launches a staged deployment; the human supplies only the vault password,
    plus the become file when the agent left it open (or to swap it, or its
    vault format).  Generated content is saved server-side first, so what runs
    is exactly what was staged and reviewed.  Only one run at a time, however
    many windows have the deployment open: a launch while one runs gets 409.
    """
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data")
        if not data:
            return "Invalid data", 481
    data = json.loads(data)
    if not data.get("vault_password"):
        return "Vault password required", 482

    staged = db["labyrinth"]["ansible_requests"].find_one({"request_id": request_id})
    if not staged:
        return "Request not found", 404

    become_file = (
        secure_filename(data.get("become_file", "")).replace(".yml", "")
        or staged["become_file"]
    )
    if not become_file:
        return "Choose a become file", 482
    if not become_file_exists(become_file):
        return "Become file not found", 483
    # Requests staged before formats existed carry none
    vault_format = data.get("vault_format") or staged.get("vault_format", "standard")
    if vault_format not in ansible_helper.VAULT_FORMATS:
        return INVALID_VAULT_FORMAT, 482

    # Taken before the playbook is saved, which a refused launch must not do
    # (it would rewrite the running playbook's become file).  The run adopts it.
    job_id = f"ansible_job_{uuid.uuid4()}"
    lock = ANSIBLE_REQUEST_LOCK.format(request_id)
    redis_client = redis.Redis(host=os.environ.get("REDIS_HOST"))
    if not redis_client.set(lock, job_id, nx=True, ex=DEFAULT_TTL_SECONDS):
        return "This deployment is already running", 409

    if staged["playbook_content"]:
        try:
            result = ansible_helper.persist_reviewed_playbook(
                staged["playbook"],
                staged["playbook_content"],
                become_file,
                forbidden_hosts=staged["hosts"],
            )
        except (ValueError, OSError):
            redis_client.delete(lock)
            return "Unable to save the staged playbook", 482
        if not result[0]:
            redis_client.delete(lock)
            return (
                json.dumps(
                    {
                        "error": "Playbook validation failed",
                        "stdout": str(result[1]),
                        "stderr": str(result[2]),
                    }
                ),
                471,
            )

    conversation_id = staged.get("conversation_id", "")
    start_ansible_job(
        job_id,
        {
            "lock": lock,
            "request_id": request_id,
            "conversation_id": conversation_id,
            "hosts": staged["hosts"],
            "playbook": staged["playbook"],
            "vault_password": data["vault_password"],
            "become_file": become_file,
            "vault_format": vault_format,
            "ssh_key": staged.get("ssh_key", ""),
            "totp_file": data.get("totp_file") or staged.get("totp_file", ""),
        },
    )
    if conversation_id:
        post_conversation_message(
            conversation_id,
            "human",
            "launched",
            request_id=request_id,
            job_id=job_id,
            become_file=become_file,
        )
    return {"job_id": job_id, "status": "started"}, 200


@app.route("/ansible_request/<request_id>/decline", methods=["POST"])
@requires_auth_admin
def decline_ansible_request(request_id, inp_data=""):
    """The human turns a staged deployment down, optionally saying why, and the agent is told."""
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data") or "{}"
    data = json.loads(data)

    requests = db["labyrinth"]["ansible_requests"]
    staged = requests.find_one({"request_id": request_id})
    if not staged:
        return "Request not found", 404
    requests.update_one(
        {"request_id": request_id}, {"$set": {"declined_at": utc_now()}}
    )
    if staged.get("conversation_id"):
        post_conversation_message(
            staged["conversation_id"],
            "human",
            "declined",
            data.get("text", ""),
            request_id=request_id,
        )
    return "Declined", 200


# Agent conversations
#
# A conversation is the record of one piece of work an agent (via the MCP
# server) carries out with a human: its messages and questions, the
# deployments it staged, the human's replies, and the results of the runs the
# human launched.  The agent can stage and ask but never run anything; it
# waits for the human's turn instead.  `pending` lists what the human still
# owes - open questions and staged deployments; an open conversation with
# anything pending `needs_human` (derived on read, never stored).
#
# An agent working in an Armada session hands over that session's callback
# URL (`armada_callback`).  Each ask then also raises an Armada request, kept
# in `armada_requests` with the URL it went to, and the human's answer
# finishes them, which tells the agent to look again.  Launching the last
# thing the human owed only marks them in progress: the human is done, but the
# agent waits on, and the run's result finishes them.  The URL is the only
# credential for the session, so neither field is ever logged or returned.

ARMADA_CALLBACK = re.compile(r"https?://[^/@\s]+/api/session-callback/[0-9a-f]{64}")
ARMADA_PRIVATE = ("armada_callback", "armada_requests")


def save_armada_callback(conversation_id, callback):
    """
    Follow the Armada session the agent is in now; anything that is not a
    session-callback URL (including blank, outside Armada) is ignored.
    """
    if ARMADA_CALLBACK.fullmatch(callback or ""):
        db["labyrinth"]["conversations"].update_one(
            {"conversation_id": conversation_id},
            {"$set": {"armada_callback": callback}},
        )


def swap_armada_requests(conversation_id, change):
    """
    Atomically replace a conversation's Armada requests with change(current)
    and return current.  A compare-and-swap on the whole list, since the
    adapters offer neither $addToSet nor find_one_and_update: of two parallel
    answers only one takes the requests, and a parallel ask is never lost.
    """
    conversations = db["labyrinth"]["conversations"]
    while True:
        found = conversations.find_one({"conversation_id": conversation_id})
        current = found.get("armada_requests")
        if conversations.update_one(
            {
                "conversation_id": conversation_id,
                "armada_requests": ({"$exists": False} if current is None else current),
            },
            {"$set": {"armada_requests": change(current or [])}},
        ).matched_count:
            return current or []


def start_conversation(title):
    """Open a new, empty conversation and return its record."""
    now = utc_now()
    conversation = {
        "conversation_id": str(uuid.uuid4()),
        "title": (title or "").strip()[:200] or "Untitled",
        "status": "open",
        "pending": [],
        "messages": [],
        "created_at": now,
        "updated_at": now,
    }
    db["labyrinth"]["conversations"].insert_one(dict(conversation))
    return conversation


def post_conversation_message(conversation_id, author, kind, text="", **fields):
    """
    Append a message (author agent, human or system) and update what the
    conversation is waiting on.  An agent `question` or `deploy` puts it on the
    human and raises an Alertmanager alert; a human `reply` answers every open
    question, `launched`/`declined` settle that deployment, and `closed`
    settles everything.  Returns the message, or None for an unknown
    conversation.
    """
    conversations = db["labyrinth"]["conversations"]
    found = conversations.find_one({"conversation_id": conversation_id})
    if not found:
        return None

    message = {
        "id": uuid.uuid4().hex[:12],
        "at": utc_now(),
        "author": author,
        "kind": kind,
        "text": text,
        **fields,
    }
    # Every change is an atomic operator on the stored document, never a value
    # computed from `found`: the agent's parallel tool calls, a forked run's
    # result and the human's reply can all land at once, and a write built
    # from a stale read would undo the others.
    update = {"$set": {"updated_at": message["at"]}, "$push": {"messages": message}}
    if kind == "question":
        update["$push"]["pending"] = {"type": "question", "id": message["id"]}
    elif kind == "deploy":
        update["$push"]["pending"] = {"type": "deploy", "id": fields["request_id"]}
    elif kind == "reply":
        update["$pull"] = {"pending": {"type": "question"}}
    elif kind in ("launched", "declined"):
        update["$pull"] = {"pending": {"type": "deploy", "id": fields["request_id"]}}
    elif kind == "closed":
        update["$set"]["pending"] = []

    # Whoever speaks reopens a closed conversation; a late run result does not
    if kind == "closed":
        update["$set"]["status"] = "closed"
    elif author != "system":
        update["$set"]["status"] = "open"

    conversations.update_one({"conversation_id": conversation_id}, update)

    if author == "agent" and kind in ("question", "deploy"):
        path = (
            "/deploy?request={}".format(fields["request_id"])
            if kind == "deploy"
            else "/conversations/{}".format(conversation_id)
        )
        summary = text or "Deployment of {} staged for review".format(
            fields.get("playbook")
        )
        # Best effort: the nav badge still flags it if Alertmanager is down.
        # One alert per ask: with the conversation's labels alone, a second ask
        # within resolve_timeout merged into the first alert and never notified.
        try:
            message["notified"] = watcher.send_alert(
                "Agent needs a response",
                found["title"],
                "{}/{}".format(conversation_id, message["id"]),
                severity="warning",
                summary=summary[:500],
                url=labyrinth_url(path),
            ).ok
        except (OSError, requests.RequestException):
            message["notified"] = False

        # Best effort too, and never logging the URL: it is the credential
        message["armada_request"] = False
        callback = found.get("armada_callback")
        if callback:
            try:
                response = requests.post(
                    callback,
                    json={
                        "url": labyrinth_url(path),
                        "title": ("Labyrinth: " + found["title"])[:200],
                        "message": summary[:1000],
                    },
                    timeout=10,
                )
                response.raise_for_status()
                entry = {"callback": callback, "id": response.json()["id"]}
                swap_armada_requests(
                    conversation_id,
                    lambda current: (
                        current + [entry] if entry not in current else current
                    ),
                )
                message["armada_request"] = True
            except (OSError, ValueError, KeyError, requests.RequestException):
                print("Armada request failed for conversation", conversation_id)

    # A launch is not the end of the human's turn as check_response counts it:
    # the agent waits on for the run's result, which finishes the requests
    # below.  But when it leaves the human owing nothing more, Armada is told
    # the requests are in progress, so the session stops asking for them.
    elif kind == "launched":
        after = conversations.find_one({"conversation_id": conversation_id})
        if not after["pending"]:
            for entry in after.get("armada_requests") or []:
                try:
                    requests.patch(
                        "{}/{}".format(entry["callback"], entry["id"]),
                        json={"status": "in_progress"},
                        timeout=10,
                    ).raise_for_status()
                except (OSError, requests.RequestException):
                    print(
                        "Marking an Armada request in progress failed for",
                        conversation_id,
                    )

    # The human's turn is over, so finish what was raised in Armada.  So does
    # closing, whoever closes: the asks are dropped and nothing would finish
    # them later.
    elif found.get("armada_requests") and (kind == "closed" or author != "agent"):
        for entry in swap_armada_requests(conversation_id, lambda current: []):
            try:
                requests.delete(
                    "{}/{}".format(entry["callback"], entry["id"]), timeout=10
                ).raise_for_status()
            except (OSError, requests.RequestException):
                print("Finishing an Armada request failed for", conversation_id)
    return message


@app.route("/conversations/")
@app.route("/conversations/<state>")
@requires_auth_admin
def list_conversations(state=""):
    """
    Conversations, most recently active first, without their messages.
    state "waiting" keeps only those waiting on the human (the nav badge).
    """
    if state not in ("", "waiting"):
        return "Unknown state; use waiting or leave it out", 404
    found = (
        db["labyrinth"]["conversations"]
        .find({"status": "open"} if state else {})
        .sort("updated_at", -1)
        .limit(200)
    )
    listed = []
    for x in found:
        needs_human = x["status"] == "open" and bool(x["pending"])
        if state and not needs_human:
            continue
        listed.append(
            {
                **{
                    k: v
                    for k, v in x.items()
                    if k not in ("_id", "messages", *ARMADA_PRIVATE)
                },
                "needs_human": needs_human,
                "message_count": len(x["messages"]),
                "last_message": x["messages"][-1] if x["messages"] else None,
            }
        )
    return json.dumps(listed), 200


@app.route("/conversation/<conversation_id>")
@requires_auth_admin
def get_conversation(conversation_id):
    """
    One conversation with all its messages, plus each deployment it staged
    (under `requests`, by request_id) along with the runs launched from it.
    """
    found = db["labyrinth"]["conversations"].find_one(
        {"conversation_id": conversation_id}
    )
    if not found:
        return "Conversation not found", 404
    for key in ("_id", *ARMADA_PRIVATE):
        found.pop(key, None)
    found["needs_human"] = found["status"] == "open" and bool(found["pending"])

    staged = {}
    for x in db["labyrinth"]["ansible_requests"].find(
        {"conversation_id": conversation_id}
    ):
        x.pop("_id", None)
        staged[x["request_id"]] = {**x, "runs": []}
    for x in (
        db["labyrinth"]["ansible_runs"]
        .find({"conversation_id": conversation_id})
        .sort("created_at", 1)
    ):
        if x["request_id"] in staged:
            staged[x["request_id"]]["runs"].append(
                {k: v for k, v in x.items() if k not in ("_id", "logs")}
            )
    found["requests"] = staged
    return json.dumps(found), 200


@app.route("/conversation/<conversation_id>/reply", methods=["POST"])
@requires_auth_admin
def reply_conversation(conversation_id, inp_data=""):
    """The human answers the agent; this answers every open question."""
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data") or "{}"
    text = json.loads(data).get("text", "").strip()
    if not text:
        return "Reply text is required", 482
    if not post_conversation_message(conversation_id, "human", "reply", text):
        return "Conversation not found", 404
    return "Sent", 200


@app.route("/conversation/<conversation_id>/close", methods=["POST"])
@requires_auth_admin
def close_conversation(conversation_id, inp_data=""):
    """The human ends a conversation, dropping whatever it still waited on."""
    if inp_data:
        data = inp_data
    else:  # pragma: no cover
        data = request.form.get("data") or "{}"
    text = json.loads(data).get("text", "").strip()
    if not post_conversation_message(conversation_id, "human", "closed", text):
        return "Conversation not found", 404
    return "Closed", 200


@app.route("/mac/<old_mac>/<new_mac>/")
@requires_auth_write
def update_mac(old_mac, new_mac):
    """
    Re-keys a host, carrying uplinks and map placements that named the old key
    with it.  Metrics already recorded keep the old key.
    """
    hosts = db["labyrinth"]["hosts"]
    if old_mac != new_mac and hosts.find_one({"mac": new_mac}):
        return "A host already has that key", 409
    hosts.update_one({"mac": old_mac}, {"$set": {"mac": new_mac}})
    hosts.update_many({"uplink": old_mac}, {"$set": {"uplink": new_mac}})
    for board in db["labyrinth"]["dashboards"].find({"placements": {"$exists": True}}):
        placements = [
            dict(p, key=new_mac) if p.get("key") == old_mac else p
            for p in board["placements"]
        ]
        if placements != board["placements"]:
            db["labyrinth"]["dashboards"].update_one(
                {"_id": board["_id"]}, {"$set": {"placements": placements}}
            )
    return "Success", 200


@app.route("/ip/<mac>/<new_ip>/")
@requires_auth_write
def update_ip(mac, new_ip):
    """Updates an IP for a given MAC address"""
    db["labyrinth"]["hosts"].update_one({"mac": mac}, {"$set": {"ip": new_ip}})
    return "Success", 200


# Dashboard


def index_helper():  # pragma: no cover
    """
    Helps with ensuring indexes are created
    """

    # db["labyrinth"]["metrics"].create_index(
    #    [("timestamp", pymongo.DESCENDING)]
    # )
    # db["labyrinth"]["metrics"].create_index("name")
    # db["labyrinth"]["metrics"].create_index("tags")
    db["labyrinth"]["metrics-latest"].create_index("tags")

    """
    db["labyrinth"]["metrics"].create_index(
        [
            ("tags.ip", pymongo.DESCENDING),
            ("tags.host", pymongo.DESCENDING),
            ("tags.mac", pymongo.DESCENDING),
        ]
    )
    """

    db["labyrinth"]["services"].create_index("name")
    db["labyrinth"]["services"].create_index("display_name")
    db["labyrinth"]["hosts"].create_index("ip")
    db["labyrinth"]["hosts"].create_index("mac")
    db["labyrinth"]["hosts"].create_index("subnet")
    db["labyrinth"]["hosts"].create_index("location")
    db["labyrinth"]["locations"].create_index("name_key")
    db["labyrinth"]["settings"].create_index("name")
    db["labyrinth"]["proxmox_clusters"].create_index("name")
    db["labyrinth"]["aws_accounts"].create_index("name")
    # db["labyrinth"]["metrics"].create_index([("timestamp", -1)])

    # Make Metrics Latest expire after a certain time period
    db["labyrinth"]["metrics-latest"].create_index(
        [("timestamp", 1)], expireAfterSeconds=36000
    )


DEFAULT_PORT_STALE_HOURS = 12


def _port_stale_seconds():
    """
    How old a port scan can be before open/closed port checks report stale
        - Scans of a subnet can be hours apart, so this is much longer than the
          window for telegraf checks
        - Set via the `port_stale_hours` setting
    """
    setting = db["labyrinth"]["settings"].find_one({"name": "port_stale_hours"})
    try:
        hours = float(setting["value"])
    except (TypeError, KeyError, ValueError):
        hours = DEFAULT_PORT_STALE_HOURS
    if hours <= 0:
        hours = DEFAULT_PORT_STALE_HOURS
    return hours * 3600


@app.route("/dashboard/<val>")
@app.route("/dashboard/")
@requires_auth_read
def dashboard(val="", report=False, flapping_delay=1300):
    """
    Dashboard
        - This is also called to judge and send out alerts (flag `report`)
        - `flapping_delay` is how long a metric must be failing before a report is sent out (in seconds)
    """

    # Sorting helper for groups
    def group_sorting_helper(x):
        """
        Sorting helper for groups
            - This fixes unicode groups (like a star)
        """
        try:
            val = ord(x[0].lower())
            if val < 10000:
                val = val + 200000
            return val
        except IndexError:
            return 0

    # Get all the subnets

    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    if str(val) == "1":
        cachedboard = rc.get("dashboard")
        if cachedboard:
            return rc.get("dashboard"), 200

    subnets = {}

    for item in json.loads(unwrap(list_subnets)()[0]):
        subnets[item] = {}

    for item in subnets.keys():
        subnets[item] = json.loads(unwrap(list_subnet)(item)[0])

    # Get all the hosts
    hosts = [x for x in db["labyrinth"]["hosts"].find({})]

    host_keys = {x.get("mac") for x in hosts if x.get("mac")}

    # Get all services
    all_services = list(db["labyrinth"]["services"].find({}))

    port_stale_seconds = _port_stale_seconds()

    # Get latest metrics

    latest_metrics = {}
    for item in db["labyrinth"]["metrics-latest"].find(
        {}, sort=[("_id", pymongo.ASCENDING)]
    ):
        if "name" in item:
            if item["name"] not in latest_metrics:
                latest_metrics[item["name"]] = []
            latest_metrics[item["name"]].append(item)

    def find_metric(service_name, host, tag_name="", tag_value=""):
        """
        Finds a metric from the latest metrics list
        """
        processed = service_name.strip()
        if processed not in latest_metrics:
            return None
        found = None
        for item in latest_metrics[processed]:
            mac_clause = (
                "tags" in item
                and "mac" in item["tags"]
                and "mac" in host
                and item["tags"]["mac"] == host["mac"]
            )
            ip_clause = (
                "tags" in item
                and "ip" in item["tags"]
                and "ip" in host
                and item["tags"]["ip"] == host["ip"]
                # Telegraf agents carry the IP their config was generated with, so a
                # moved host's agent still reports its old IP.  Its mac tag is its own
                # record's key: never credit its metrics to the new holder of that IP
                and (
                    item["tags"].get("mac") == host.get("mac")
                    or item["tags"].get("mac") not in host_keys
                )
            )

            if tag_name:
                additional_tag_clause = (
                    "tags" in item
                    and tag_name in item["tags"]
                    and item["tags"][tag_name] == tag_value
                )
            else:
                additional_tag_clause = True

            if (mac_clause or ip_clause) and additional_tag_clause:
                if found and "timestamp" in found and type(found["timestamp"]) == float:
                    found["timestamp"] = datetime.datetime.fromtimestamp(
                        found["timestamp"]
                    )
                if item and "timestamp" in item and type(item["timestamp"]) == float:
                    item["timestamp"] = datetime.datetime.fromtimestamp(
                        item["timestamp"]
                    )

                if found is None or (
                    "timestamp" in item and item["timestamp"] > found["timestamp"]
                ):
                    found = item

        return found

    def find_service(name):
        """
        Returns the given service
        """
        for item in all_services:
            if item["display_name"] == name:
                return item
        return None

    # Get the hosts latest metrics for states
    alerts, held = [], []
    for host in [x for x in hosts if "services" in x]:
        service_results = {}
        for service in host["services"]:
            or_clause = []

            if service.strip() == "open_ports" or service.strip() == "closed_ports":
                latest_metric = find_metric("open_ports", host)
                found_service = service

                result = mc.judge_port(
                    latest_metric, service, host, stale_time=port_stale_seconds
                )
            else:
                found_service = find_service(service)

                if found_service and "display_name" in found_service:
                    if (
                        "tag_name" in found_service
                        and found_service["tag_name"]
                        and "tag_value" in found_service
                    ):
                        latest_metric = find_metric(
                            found_service["name"],
                            host,
                            found_service["tag_name"],
                            found_service["tag_value"],
                        )
                    else:
                        latest_metric = find_metric(found_service["name"], host)

                    if not latest_metric:
                        result = False
                    else:
                        result = mc.judge(latest_metric, found_service)
                else:
                    result = False

            # Alerting section - this code is tested elsewhere
            if (
                report
                and (not result or result == -1)
                and ("monitor" in host and str(host["monitor"]).lower() == "true")
            ):  # pragma: no cover
                alert_name = "PROBLEM"
                metric_name = "None"
                if latest_metric is not None and "name" in latest_metric:
                    metric_name = latest_metric["name"]
                else:
                    metric_name = service

                host_name = host["host"] or host["ip"] or host["mac"]

                if result == -1:
                    summary = "No metric received in the window expected."
                else:
                    summary = "A service failed the metric check. | {} | {}".format(
                        json.dumps(latest_metric, default=str) or "",
                        json.dumps(found_service, default=str) or "",
                    )

                # Handle found_service severity
                severity = "error"
                if "service_level" in host and host["service_level"] == "warning":
                    severity = "warning"
                elif "service_levels" in host:
                    for item in host["service_levels"]:
                        # Check for open_ports and closed_ports, which are special
                        if (
                            item
                            and "service" in item
                            and found_service
                            and item["service"] == found_service
                            and "level" in item
                            and item["level"] == "warning"
                        ):
                            severity = "warning"
                        if (
                            item
                            and "service" in item
                            and found_service
                            and "display_name" in found_service
                            and item["service"] == found_service["display_name"]
                            and "level" in item
                            and item["level"] == "warning"
                        ):
                            severity = "warning"
                            break
                alert = {
                    "alert_name": alert_name,
                    "service": metric_name,
                    "instance": host_name,
                    "summary": summary,
                    "severity": severity,
                }

                # Only alert once a service has also failed the previous run,
                # but a gap between runs doesn't count as recovering
                key_name = f"{alert_name}{metric_name}{host_name}".replace(" ", "")
                found_key = rc.get(key_name)
                if found_key and time.time() - float(found_key) < flapping_delay:
                    alerts.append(alert)
                else:
                    held.append(alert)
                rc.set(key_name, time.time())

            service_results[service] = {
                "name": service,
                "state": result,
                "found_service": found_service,
                "latest_metric": latest_metric,
            }
        for item in service_results:
            host["services"] = [service_results[x] for x in service_results]

    if report:  # pragma: no cover
        # Cron runs the watcher every 10 minutes; a 30 minute hold keeps
        # failing services firing across a slow or skipped run
        watcher.report_problems(
            rc, "watcher", alerts, watcher.backoff_settings(db), hold=1800, held=held
        )

    # Sort hosts into subnets
    for item in hosts:
        if "subnet" in item and item["subnet"] in subnets:
            if "hosts" not in subnets[item["subnet"]]:
                subnets[item["subnet"]]["hosts"] = []
            subnets[item["subnet"]]["hosts"].append(item)

    # Within each subnet, sort into groups
    subnets = [subnets[x] for x in subnets]
    for subnet in [x for x in subnets if "hosts" in x]:
        groups = {}
        for host in sorted(
            [x for x in subnet["hosts"] if "group" in x],
            key=lambda x: int(x["ip"].split(".")[-1]),
        ):
            if host["group"] not in groups:
                groups[host["group"]] = []
            groups[host["group"]].append(host)

        if "groups" not in subnet:
            subnet["groups"] = []

        for group in sorted(groups.keys(), key=group_sorting_helper):
            subnet["groups"].append({"name": group, "hosts": groups[group]})
        del subnet["hosts"]

    if (
        not rc.get("dashboard_time")
        or time.time() - float(rc.get("dashboard_time")) > 5
    ):
        rc.set("dashboard", json.dumps(subnets, default=str))
        rc.set("dashboard_time", str(time.time()))
    return json.dumps(subnets, default=str), 200


## Custom Dashboards
@app.route("/custom_dashboards/")
@app.route("/custom_dashboards/<dashboard>")
@requires_auth_read
def list_custom_dashboards(dashboard=""):
    """
    Lists Custom Dashboards or single dashboard
    """
    criteria = {}
    if dashboard:
        criteria = {"name": dashboard}
    a = list(db["labyrinth"]["dashboards"].find(criteria))
    if dashboard and not a:
        return "Dashboard not found", 404
    return json.dumps(a, default=str), 200


@app.route("/custom_dashboard/<dashboard>", methods=["POST"])
@requires_auth_write
def create_edit_custom_dashboard(dashboard, data=""):
    """
    Creates/Edits a Custom Dashboard
    """
    if data == "":
        data = json.loads(request.form.get("data"))

    db["labyrinth"]["dashboards"].delete_many({"name": dashboard})

    data["name"] = dashboard

    db["labyrinth"]["dashboards"].insert_one(data)
    return "Success", 200


@app.route("/custom_dashboard/<dashboard>", methods=["DELETE"])
@requires_auth_write
def delete_custom_dashboard(dashboard):
    """
    Deletes a custom dashboard
    """
    db["labyrinth"]["dashboards"].delete_many({"name": dashboard})
    return "Success", 200


### Custom Dashboards Images
@app.route("/custom_dashboard_images/", methods=["GET"])
@requires_auth_read
def custom_dashboard_list_images():
    """
    Lists available images for Custom Dashboards
    """
    if os.path.exists("/src/uploads/images"):
        return json.dumps(os.listdir("/src/uploads/images"), default=str), 200

    return json.dumps([]), 200


@app.route("/custom_dashboard_images/<filename>", methods=["GET"])
@requires_auth_read
def custom_dashboard_return_image(filename):
    """
    Returns a map image (floor plans are not public)
        - Authenticated by the usual Authorization header: the UI fetches the
          image and shows it through a blob URL, so no token is put in a URL
          (where request logs and caches would keep it)
    """
    filename = secure_filename(filename)
    if os.path.exists("/src/uploads/images") and filename in os.listdir(
        "/src/uploads/images"
    ):
        return send_file(os.path.join("/src/uploads/images/", filename))
    return "Not found", 404


@app.route("/custom_dashboard_images/<dashboard_image>", methods=["DELETE"])
@requires_auth_write
def custom_dashboard_delete_image(dashboard_image):
    """
    Deletes a Custom Dashboard Image
    """
    dashboard_image = secure_filename(dashboard_image)
    dir_list = os.listdir("/src/uploads/images")
    if dashboard_image not in dir_list:
        return "Not Found", 404

    if os.path.exists("/src/uploads/images/{}".format(dashboard_image)):
        os.remove("/src/uploads/images/{}".format(dashboard_image))

    return "Success", 200


@app.route("/custom_dashboard_images/", methods=["POST"])
@requires_auth_write
def custom_dashboard_image_upload():
    """
    Saves an uploaded floor plan image, refusing anything that isn't one.
    Checked in memory and written straight into place, never via /tmp
    """
    if "file" not in request.files:
        return "No file included", 407
    file = request.files["file"]
    filename = secure_filename(file.filename)
    if not filename:
        return "No file selected", 409
    data = file.read()
    try:
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        return "Invalid file", 484
    os.makedirs("/src/uploads/images", exist_ok=True)
    with open(os.path.join("/src/uploads/images", filename), "wb") as f:
        f.write(data)
    return "Success", 200


## Locations and inventory
#
# Hosts double as the device inventory: any host, including IP-less "label"
# devices such as unmanaged switches, may carry the optional fields below.  A
# location is a site/building (with optional racks); hosts, subnets and maps
# (custom dashboards) refer to it by name.
#
# Error responses here are fixed text: Flask sends a returned string as
# text/html, so echoing a submitted value back would be reflected XSS, and
# exception text is never returned either.

INVENTORY_FIELDS = {
    "device_type": str,
    "location": str,
    "rack": str,
    "rack_unit": int,
    "rack_height": int,
    "vendor": str,
    "model": str,
    "serial": str,
    "uplink": str,
    "link_type": str,
    "proxmox_node": str,
    "proxmox_vmid": int,
}
DEVICE_TYPES = [
    "server",
    "vm",
    "lxc",
    "pc",
    "laptop",
    "switch",
    "router",
    "firewall",
    "ap",
    "bridge",
    "plc",
    "iot",
    "camera",
    "printer",
    "phone",
    "ups",
    "storage",
    "patch-panel",
    "other",
]
LINK_TYPES = ["ethernet", "fiber", "wireless", "vpn"]


def _clean_inventory_fields(doc):
    """
    Coerces any inventory fields in `doc` to their types in place and drops
    blank ones, so the rack/map views can trust them.  Returns what is wrong
    with the first invalid field, or None.
    """
    for field, kind in INVENTORY_FIELDS.items():
        if field not in doc:
            continue
        value = doc[field]
        if isinstance(value, str):
            value = value.strip()
        if value in ("", None):
            del doc[field]
            continue

        try:
            value = kind(value)
        except (TypeError, ValueError):
            return "{} must be a whole number".format(field)
        if field == "device_type" and value not in DEVICE_TYPES:
            return "Unknown device type; use one of: " + ", ".join(DEVICE_TYPES)
        if field == "link_type" and value not in LINK_TYPES:
            return "Unknown link type; use one of: " + ", ".join(LINK_TYPES)
        if field in ("rack_unit", "rack_height") and value < 1:
            return "{} must be 1 or more".format(field)
        doc[field] = value


@app.route("/locations/", methods=["GET"])
@requires_auth_read
def list_locations():
    """Lists all locations (sites/buildings) with their racks"""
    return (
        json.dumps(
            list(db["labyrinth"]["locations"].find({}, sort=[("name", 1)])),
            default=str,
        ),
        200,
    )


def _move_unifi_sites(old, new):
    """Points UniFi site mappings at a renamed location, or unmaps them when `new` is blank"""
    controllers = db["labyrinth"]["unifi_controllers"]
    for controller in controllers.find({}):
        sites = controller.get("sites") or []
        moved = [
            dict(x, location=new) if x.get("location") == old else x for x in sites
        ]
        if moved != sites:
            controllers.update_one(
                {"_id": controller["_id"]}, {"$set": {"sites": moved}}
            )


def _move_outage_sources(old, new):
    """Gives a renamed location's lines & cameras sources its new name, or none when `new` is blank"""
    db["labyrinth"]["outage_sources"].update_many(
        {"location": old}, {"$set": {"location": new}}
    )


@app.route("/location/", methods=["POST"])
@requires_auth_write
def create_edit_location(inp=""):
    """
    Creates a location, or updates one when `_id` is given
        - Names are unique (case-insensitive) and stored by name on hosts, subnets, maps
          and UniFi site mappings, so a rename is carried over to all of them
        - A rack sent with `previous_name` was renamed and keeps its hosts; hosts in racks
          that no longer exist are un-racked
    """
    if inp != "":
        data = inp
    else:  # pragma: no cover
        data = json.loads(request.form.get("data"))

    name = str(data.get("name") or "").strip()
    if not name or "/" in name:
        return "A location needs a name without '/'", 407

    racks = []
    renamed_racks = {}
    for rack in data.get("racks") or []:
        if not isinstance(rack, dict):
            return "Racks must be objects with a name and units", 407
        rack_name = str(rack.get("name") or "").strip()
        try:
            units = int(rack.get("units") or 42)
        except (TypeError, ValueError):
            return "Rack units must be a whole number", 407
        if not rack_name or not 1 <= units <= 60:
            return "Each rack needs a name and 1-60 units", 407
        racks.append({"name": rack_name, "units": units})
        if rack.get("previous_name") and rack["previous_name"] != rack_name:
            renamed_racks[str(rack["previous_name"])] = rack_name
    if len({x["name"] for x in racks}) != len(racks):
        return "Rack names must be unique within a location", 409

    doc = {
        "name": name,
        "name_key": name.casefold(),
        "address": str(data.get("address") or "").strip(),
        "notes": str(data.get("notes") or ""),
        "racks": racks,
    }

    labyrinth = db["labyrinth"]
    clash = labyrinth["locations"].find_one({"name_key": doc["name_key"]})

    if not data.get("_id"):
        if clash:
            return "A location with that name already exists", 409
        return (
            json.dumps(
                {"_id": str(labyrinth["locations"].insert_one(doc).inserted_id)}
            ),
            200,
        )

    try:
        object_id = _validate_object_id(str(data["_id"]))
    except ValueError:
        return "Invalid location ID", 400
    existing = labyrinth["locations"].find_one({"_id": object_id})
    if not existing:
        return "Location not found", 404
    # Compare as text: Postgres ids are strings, Mongo's are ObjectIds
    if clash and str(clash["_id"]) != str(object_id):
        return "A location with that name already exists", 409

    labyrinth["locations"].update_one({"_id": object_id}, {"$set": doc})
    if existing["name"] != name:
        for collection in ["hosts", "subnets", "dashboards"]:
            labyrinth[collection].update_many(
                {"location": existing["name"]}, {"$set": {"location": name}}
            )
        _move_unifi_sites(existing["name"], name)
        _move_outage_sources(existing["name"], name)
    for previous, new in renamed_racks.items():
        labyrinth["hosts"].update_many(
            {"location": name, "rack": previous}, {"$set": {"rack": new}}
        )
    rack_names = [x["name"] for x in racks]
    for host in labyrinth["hosts"].find({"location": name, "rack": {"$exists": True}}):
        if host["rack"] not in rack_names:
            labyrinth["hosts"].update_one(
                {"_id": host["_id"]}, {"$unset": {"rack": "", "rack_unit": ""}}
            )
    return json.dumps({"_id": str(object_id)}), 200


@app.route("/location/<location_id>", methods=["DELETE"])
@requires_auth_write
def delete_location(location_id):
    """Deletes a location; its hosts, subnets, maps and UniFi sites become unassigned, not deleted"""
    try:
        object_id = _validate_object_id(location_id)
    except ValueError:
        return "Invalid location ID", 400

    labyrinth = db["labyrinth"]
    found = labyrinth["locations"].find_one({"_id": object_id})
    if not found:
        return "Location not found", 404
    labyrinth["locations"].delete_one({"_id": object_id})

    labyrinth["hosts"].update_many(
        {"location": found["name"]},
        {"$unset": {"location": "", "rack": "", "rack_unit": ""}},
    )
    labyrinth["subnets"].update_many(
        {"location": found["name"]}, {"$unset": {"location": ""}}
    )
    labyrinth["dashboards"].update_many(
        {"location": found["name"]}, {"$set": {"location": ""}}
    )
    _move_unifi_sites(found["name"], "")
    _move_outage_sources(found["name"], "")
    return "Success", 200


@app.route("/host/<host>/inventory", methods=["POST"])
@requires_auth_write
def update_host_inventory(host, inp=""):
    """
    Updates only the inventory fields of a host (by MAC/key or IP), leaving its
    monitoring setup untouched.  Blank values clear a field.
        - The location, rack and uplink must exist; moving to another location
          without naming a rack un-racks the host
    """
    if inp != "":
        data = dict(inp)
    else:  # pragma: no cover
        data = json.loads(request.form.get("data"))

    if any(x not in INVENTORY_FIELDS for x in data):
        return (
            "Unknown inventory field; the fields are: " + ", ".join(INVENTORY_FIELDS),
            407,
        )

    hosts = db["labyrinth"]["hosts"]
    found = hosts.find_one({"$or": [{"mac": host}, {"ip": host}]})
    if not found:
        return "Host not found", 404

    cleared = [x for x in data if data[x] in ("", None)]
    problem = _clean_inventory_fields(data)
    if problem:
        return problem, 407

    location = data.get(
        "location", "" if "location" in cleared else found.get("location")
    )
    if location != found.get("location") and "rack" not in data:
        cleared += ["rack"]
    if "rack" in cleared:
        cleared += ["rack_unit"]
    cleared = sorted({x for x in cleared if x not in data})
    rack = "" if "rack" in cleared else data.get("rack", found.get("rack"))

    if location:
        found_location = db["labyrinth"]["locations"].find_one({"name": location})
        if not found_location:
            return "Unknown location", 404
        if rack and rack not in [x["name"] for x in found_location.get("racks", [])]:
            return "Unknown rack for that location", 404
    elif rack:
        return "A rack needs a location", 407

    if data.get("uplink"):
        if data["uplink"] == found["mac"]:
            return "A device cannot uplink to itself", 407
        if not hosts.find_one({"mac": data["uplink"]}):
            return "Unknown uplink device", 404

    update = {}
    if data:
        update["$set"] = data
    if cleared:
        update["$unset"] = dict.fromkeys(cleared, "")
    if update:
        hosts.update_one({"_id": found["_id"]}, update)
    return json.dumps(hosts.find_one({"_id": found["_id"]}), default=str), 200


@app.route("/alive/check/<host>", methods=["GET"])
@requires_auth_write
def alive_check(host):
    """
    Checks one host's reachability right now (e.g. just after it was added)
    and records it, instead of waiting for the next alive cron run
    """
    found = db["labyrinth"]["hosts"].find_one({"$or": [{"mac": host}, {"ip": host}]})
    if not found or not found.get("ip"):
        return "Host not found, or it has no IP to check", 404

    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    result = alive.check_host(found, alive.resolve_names([found], rc)[0])
    rc.hset(alive.ALIVE_KEY, found["ip"], json.dumps(result))
    return json.dumps(result), 200


@app.route("/inventory/", methods=["GET"])
@requires_auth_read
def inventory():
    """
    Hosts viewed as a physical/virtual inventory (location maps, racks, the MCP)
        - Each host gains a `_live` block: its effective type and location (explicit,
          else inherited from its Proxmox node, else from the UniFi site it is seen
          at, else from its subnet), its last reachability check, a service summary,
          a rolled-up `status`, and its effective `uplink`/`link_type` (its own,
          else the switch or access point UniFi sees it on)
        - `_live.unifi` is what UniFi knows of it (unifi_helper.link): the device,
          camera or client it is, its state, the switch port it is on and, for a
          switch, what is plugged into each port.  UniFi's view decides
          reachability for what it covers: offline there means down, connected
          means up even when pings go unanswered
        - `proxmox` is the cached node -> VM/LXC tree, with nodes and guests matched
          to hosts by explicit proxmox_node/proxmox_vmid, else by short hostname
    """
    labyrinth = db["labyrinth"]
    hosts = list(labyrinth["hosts"].find({}))
    by_key = {x["mac"]: x for x in hosts}

    def short_name(name):
        return str(name or "").strip().lower().split(".")[0]

    by_name = {}
    explicit = {"proxmox_node": {}, "proxmox_vmid": {}}
    for host in hosts:
        host["_live"] = {"key": host["mac"], "proxmox": None, "parent": ""}
        if short_name(host.get("host")):
            by_name.setdefault(short_name(host.get("host")), host)
        for field in explicit:
            if host.get(field) not in ("", None):
                explicit[field].setdefault(str(host[field]), []).append(host)

    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")

    # Proxmox: physical nodes and the VMs/LXCs on them, from the refresh cache
    proxmox = []
    for cluster in labyrinth["proxmox_clusters"].find({}):
        cluster_names = {"", str(cluster["_id"]), str(cluster.get("name"))}

        def match(field, value, name):
            for host in explicit[field].get(str(value), []):
                if str(host.get("proxmox_cluster") or "") in cluster_names:
                    return host
            return by_name.get(short_name(name))

        payload = proxmox_helper.get_cached_proxmox_disk_data(
            cluster, redis_client=rc
        ) or {"error": "No cached Proxmox data yet"}
        nodes = []
        for node in payload.get("nodes") or []:
            node_host = match("proxmox_node", node.get("name"), node.get("name"))
            if node_host:
                node_host["_live"]["proxmox"] = {
                    "cluster": cluster.get("name"),
                    "node": node.get("name"),
                    "kind": "node",
                    "status": node.get("status"),
                }
            guests = []
            for kind, items in (
                ("vm", node.get("vms")),
                ("lxc", node.get("containers")),
            ):
                for guest in items or []:
                    guest_host = match(
                        "proxmox_vmid", guest.get("id"), guest.get("name")
                    )
                    if guest_host is node_host:
                        guest_host = None
                    if guest_host:
                        guest_host["_live"]["proxmox"] = {
                            "cluster": cluster.get("name"),
                            "node": node.get("name"),
                            "vmid": guest.get("id"),
                            "kind": kind,
                            "status": guest.get("status"),
                        }
                        guest_host["_live"]["parent"] = (
                            node_host["mac"] if node_host else ""
                        )
                    guests.append(
                        {
                            "vmid": guest.get("id"),
                            "name": guest.get("name"),
                            "kind": kind,
                            "status": guest.get("status"),
                            "disk": guest.get("disk"),
                            "maxdisk": guest.get("maxdisk"),
                            "mem": guest.get("mem"),
                            "maxmem": guest.get("maxmem"),
                            "host_key": guest_host["mac"] if guest_host else "",
                        }
                    )
            nodes.append(
                {
                    "name": node.get("name"),
                    "status": node.get("status"),
                    "host_key": node_host["mac"] if node_host else "",
                    "guests": guests,
                }
            )
        proxmox.append(
            {
                "cluster": cluster.get("name"),
                "error": payload.get("error"),
                "nodes": nodes,
            }
        )

    _, unifi = unifi_helper.link(
        list(labyrinth["unifi_controllers"].find({})), hosts, rc
    )

    # Judged services, as shown on the main dashboard
    judged = {}
    for subnet in json.loads(unwrap(dashboard)()[0]):
        for group in subnet.get("groups", []):
            for host in group.get("hosts", []):
                judged[host["mac"]] = host

    subnet_locations = {
        x["subnet"]: x["location"]
        for x in labyrinth["subnets"].find({})
        if x.get("location")
    }
    alive_records = {
        k.decode(): json.loads(v) for k, v in rc.hgetall(alive.ALIVE_KEY).items()
    }

    for host in hosts:
        live = host["_live"]
        live["unifi"] = unifi.get(host["mac"])
        seen = live["unifi"] or {}
        if host.get("location"):
            live["location"], live["location_source"] = host["location"], "explicit"
        elif seen.get("location"):
            live["location"], live["location_source"] = seen["location"], "unifi"
        elif subnet_locations.get(host.get("subnet")):
            live["location"] = subnet_locations[host["subnet"]]
            live["location_source"] = "subnet"
        else:
            live["location"], live["location_source"] = "", ""

        kind = (live["proxmox"] or {}).get("kind")
        live["type"] = (
            host.get("device_type")
            or {"node": "server", "vm": "vm", "lxc": "lxc"}.get(kind)
            or {"device": seen.get("type"), "camera": "camera"}.get(seen.get("kind"))
            or ""
        )

        if host.get("uplink"):
            live["uplink"], live["link_type"] = host["uplink"], host.get(
                "link_type", ""
            )
        elif (seen.get("uplink") or {}).get("key"):
            live["uplink"] = seen["uplink"]["key"]
            live["link_type"] = seen["uplink"]["link_type"]
        else:
            live["uplink"], live["link_type"] = "", ""

        # A stale record (alive cron not running) says nothing about now
        record = alive_records.get(host.get("ip") or "")
        if record and time.time() - record.get("checked", 0) > 600:
            record = None
        live["alive"] = record

        services = None
        if host["mac"] in judged:
            judged_host = judged[host["mac"]]
            warning_services = {
                x.get("service")
                for x in judged_host.get("service_levels") or []
                if x and x.get("level") == "warning"
            }
            services = {"ok": 0, "warning": 0, "failed": 0, "failing": []}
            for service in judged_host.get("services") or []:
                if service["state"] is True:
                    services["ok"] += 1
                    continue
                services["failing"].append(service["name"])
                if (
                    service["state"] == -1
                    or judged_host.get("service_level") == "warning"
                    or service["name"] in warning_services
                ):
                    services["warning"] += 1
                else:
                    services["failed"] += 1
        live["services"] = services

        # Hosts that drop pings but report healthy metrics, or that UniFi sees
        # connected, are still up
        healthy_metrics = services and services["ok"] and not services["failed"]
        if not host.get("ip"):
            live["status"] = "none"
        elif seen.get("offline"):
            live["status"] = "down"
        elif (
            record
            and not record["up"]
            and not healthy_metrics
            and not seen.get("online")
        ):
            live["status"] = "down"
        elif services and services["failed"]:
            live["status"] = "error"
        elif services and services["warning"]:
            live["status"] = "warning"
        elif (
            (record and record["up"])
            or (services and services["ok"])
            or seen.get("online")
        ):
            live["status"] = "up"
        else:
            live["status"] = "unknown"

    # VMs and LXCs sit wherever their Proxmox node physically is
    for host in hosts:
        parent = by_key.get(host["_live"]["parent"])
        if parent and not host.get("location") and parent["_live"]["location"]:
            host["_live"]["location"] = parent["_live"]["location"]
            host["_live"]["location_source"] = "proxmox"

    return (
        json.dumps(
            {
                "locations": list(labyrinth["locations"].find({}, sort=[("name", 1)])),
                "devices": hosts,
                "proxmox": proxmox,
            },
            default=str,
        ),
        200,
    )


# Metric


@app.route("/metrics/<int:count>", methods=["GET"])
@requires_auth_read
def last_metrics(count):
    """
    Lists the last <count> of metrics
    """
    return (
        json.dumps(
            [
                x
                for x in db["labyrinth"]["metrics-latest"]
                .find({})
                .sort([("metrics-latest.timestamp", pymongo.ASCENDING)])
            ],
            default=str,
        ),
        200,
    )


@app.route("/metrics/<host>")
@app.route("/metrics/<host>/<service>")
@app.route("/metrics/<host>/<service>/<int:count>")
@app.route("/metrics/<host>/<service>/<option>")
@requires_auth_read
def read_metrics(host, service="", count=100, option=""):
    """
    Returns the latest metrics for a given host
    """
    or_clause = {"$or": [{"tags.host": host}, {"tags.ip": host}, {"tags.mac": host}]}

    found_host = db["labyrinth"]["hosts"].find_one(
        {"$or": [{"mac": host}, {"ip": host}]}
    )

    found_service = db["labyrinth"]["services"].find_one({"display_name": service})

    if service.strip() in ("open_ports", "closed_ports"):
        # Both are judged from the finder's open_ports scans; nothing is
        # ever stored as closed_ports, so its history was always empty.
        or_clause["tags.labyrinth_name"] = "open_ports"
    elif service != "" and found_service:
        or_clause["tags.labyrinth_name"] = found_service["name"]
        if (
            "tag_name" in found_service
            and found_service["tag_name"]
            and "tag_value" in found_service
        ):
            or_clause["tags.{}".format(found_service["tag_name"])] = found_service[
                "tag_value"
            ]
    elif service != "":
        or_clause["tags.labyrinth_name"] = service

    print(or_clause)

    table = "metrics"
    if option == "latest":
        table = "metrics-latest"

    retval = [
        x for x in db["labyrinth"][table].find(or_clause).sort("_id", -1).limit(count)
    ]

    # Staleness (vs. wall-clock "now") only makes sense for the single
    # latest-value fetch, which reflects current live status. Historical
    # rows should be judged on whether they passed/failed at the time they
    # were recorded, not on how old they are relative to right now -
    # otherwise nearly every point in a History graph older than a few
    # minutes would be marked "-1"/stale and render as a failure.
    is_latest = option == "latest"
    port_stale_time = _port_stale_seconds() if is_latest else float("inf")
    check_stale_time = 600 if is_latest else float("inf")

    if service.strip() == "open_ports" or service.strip() == "closed_ports":
        for item in retval:
            item["judgement"] = mc.judge_port(
                item, service, found_host, stale_time=port_stale_time
            )
            item["judgement_debug"] = {
                "item": json.dumps(item, default=str),
                "service": service,
                "found_host": found_host,
            }
    else:
        for item in retval:
            if item is None or found_service is None:
                item["judgement"] = False
            else:
                item["judgement"] = mc.judge(
                    item, found_service, stale_time=check_stale_time
                )

    def _sort_key(item):
        ts = item.get("timestamp")
        if isinstance(ts, datetime.datetime):
            return ts.timestamp()
        try:
            return float(ts)
        except (TypeError, ValueError):
            return 0

    retval.sort(key=_sort_key)

    return (
        json.dumps(retval, default=str),
        200,
    )


@app.route("/metrics/<metric_id>", methods=["DELETE"])
@requires_auth_write
def delete_metric(metric_id):
    """
    Deletes a metric id
    """
    try:
        object_id = _validate_object_id(metric_id)
        db["labyrinth"]["metrics-latest"].delete_one({"_id": object_id})
        return "Success", 200
    except ValueError:
        return json.dumps({"error": "Invalid metric ID"}), 400


@app.route("/metrics/", methods=["POST"])
@requires_header
def insert_metric(inp=""):
    """
    Inserts metric
    """
    if inp != "":
        data = inp
    elif request.method == "POST":  # pragma: no cover
        data = json.loads(request.data.decode("utf-8"))
    else:  # pragma: no cover
        return "Invalid data", 419

    if "metrics" not in data:  # pragma: no cover
        return "Invalid data", 421

    # Telegraf agents post here through the Go ingest service (metrics-go).
    # This route stays as a fallback, so it uses one connection and one
    # pipelined round trip rather than a connection pool per metric.
    a = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    pipeline = a.pipeline()
    queued = False

    for item in data["metrics"]:

        if "tags" in item and "name" in item:

            name = json.dumps({"name": item["name"], "tags": item["tags"]}, default=str)
            pipeline.set(f"METRIC-{name}", json.dumps(item, default=str), ex=120)
            queued = True

    if queued:
        pipeline.execute()

    return "Success", 200


@app.route("/metrics_counts/<host>", methods=["GET"])
@requires_auth_read
def read_metric_counts(host):
    """
    Telegraf ingest counters for a host - how many requests and metrics it has
    sent, plus the last hour a minute at a time.  Written by the Go ingest
    service; see backend/ingest_counters.py for the key layout.
    """
    found_host = (
        db["labyrinth"]["hosts"].find_one({"$or": [{"mac": host}, {"ip": host}]}) or {}
    )

    return (
        json.dumps(
            ingest_counters.read_counts(
                mac=found_host.get("mac", ""),
                ip=found_host.get("ip", ""),
                requested=host,
            ),
            default=str,
        ),
        200,
    )


@app.route("/metrics_counts/<host>", methods=["DELETE"])
@requires_auth_write
def reset_metric_counts(host):
    """
    Zeroes a host's ingest counters, so a change to its Telegraf config can be
    measured against a clean slate.
    """
    found_host = (
        db["labyrinth"]["hosts"].find_one({"$or": [{"mac": host}, {"ip": host}]}) or {}
    )

    deleted = ingest_counters.reset_counts(
        mac=found_host.get("mac", ""),
        ip=found_host.get("ip", ""),
        requested=host,
    )

    return json.dumps({"deleted": deleted}), 200


@app.route("/bulk_insert/", methods=["GET"])
@requires_auth_write
def bulk_insert():
    """
    Bulk insert of the redis entries into mongo
        - Can be called manually or periodically
    """
    metrics_latest_updates = []
    metrics_updates = []

    a = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")

    # Find all metrics from Redis
    metrics = a.keys(pattern="METRIC-*")
    for metric in metrics:
        print("Inserting", metric)

        raw = a.get(metric)
        if raw is None:
            # Expired between the KEYS and the GET
            continue

        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            print("Unparseable metric - skipping", metric)
            continue

        print("Item:", item)

        # Guard before dereferencing: a metric with no tags used to raise a
        # KeyError here and lose the entire batch, not just its own row.
        if not isinstance(item, dict) or "tags" not in item or "name" not in item:
            continue

        # Throttle per metric series.  The Redis key already uniquely
        # identifies name + tags, so reuse it rather than the host's IP.
        throttle_key = "last_metric_{}".format(
            metric.decode("utf-8") if isinstance(metric, bytes) else metric
        )
        last_time = a.get(throttle_key)
        try:
            last_time = float(last_time) if last_time else None
        except (TypeError, ValueError):
            last_time = None

        if "timestamp" in item:
            try:
                item["timestamp"] = datetime.datetime.fromtimestamp(item["timestamp"])
            except Exception:
                print("Problem with timestamp - ", sys.exc_info())

        if type(item["tags"]) == type({}):
            item["tags"]["labyrinth_name"] = item["name"]
            item["tags"]["agent_name"] = socket.gethostname()

        if last_time and (time.time() - last_time) <= METRICS_LATEST_MIN_INTERVAL:
            pass
        else:
            """
            db["labyrinth"]["metrics-latest"].replace_one(
                {"tags": item["tags"], "name": item["name"]}, item, upsert=True
            )
            """
            metrics_latest_updates.append(
                db_base.ReplaceOne(
                    {"tags": item["tags"], "name": item["name"]}, item, upsert=True
                )
            )

        if last_time and (time.time() - last_time) <= METRICS_HISTORY_MIN_INTERVAL:
            pass
        else:

            """
            db["labyrinth"]["metrics"].insert_one(item)
            """
            metrics_updates.append(db_base.InsertOne(item))

            a.set(
                throttle_key,
                time.time(),
                ex=max(METRICS_HISTORY_MIN_INTERVAL * 10, 3600),
            )

    # Bulk writes
    if metrics_latest_updates:
        db["labyrinth"]["metrics-latest"].bulk_write(metrics_latest_updates)

    if metrics_updates:
        db["labyrinth"]["metrics"].bulk_write(metrics_updates)

    # Emulate Mongo's metrics-latest TTL index (expireAfterSeconds=36000,
    # see index_helper()) - Postgres has no per-row TTL primitive, so this
    # runs the equivalent sweep here instead, on the same ~1-minute cadence
    # as Mongo's own background TTL monitor. A harmless no-op on the Mongo
    # backend itself (real TTL index already covers it).
    ttl_cutoff = datetime.datetime.now() - datetime.timedelta(seconds=36000)
    db["labyrinth"]["metrics-latest"].delete_many({"timestamp": {"$lt": ttl_cutoff}})

    return len(metrics), 200


# Disk Space Monitoring

# EC2 <-> Labyrinth host matching lives in aws_helper.py (shared with
# ec2_unmatched_check.py's alert cron, which cannot import serve.py without
# creating a circular import). Re-exported here under their historical names
# since existing tests call them as serve._candidate_host_names(), etc.
_normalize_match_string = aws_helper._normalize_match_string
_candidate_host_names = aws_helper._candidate_host_names
_candidate_instance_names = aws_helper._candidate_instance_names
_truthy_monitor_value = aws_helper._truthy_monitor_value
_build_labyrinth_host_match = aws_helper._build_labyrinth_host_match


def _enrich_aws_instances_with_matches(instances):
    hosts = list(db["labyrinth"]["hosts"].find({}))
    return aws_helper._enrich_aws_instances_with_matches(instances, hosts)


@app.route("/disk-space/proxmox", methods=["GET"])
@requires_auth_read
def get_proxmox_disk_space():
    """
    Get disk space data from all configured Proxmox clusters
    """
    try:
        clusters = list(db["labyrinth"]["proxmox_clusters"].find({}))
        redis_client = proxmox_helper.get_redis_client()
        qemu_agent_ignore_list = proxmox_helper.get_qemu_agent_ignore_list(db)

        result = {"proxmox_hosts": []}

        for cluster in clusters:
            data = proxmox_helper.get_proxmox_disk_data_cached(
                cluster,
                redis_client=redis_client,
            )
            proxmox_helper.apply_qemu_agent_ignore_list(data, qemu_agent_ignore_list)
            result["proxmox_hosts"].append(data)

        return json.dumps(result, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve disk space data"}), 500


@app.route("/disk-space/proxmox/refresh", methods=["POST"])
@app.route("/disk-space/proxmox/refresh/", methods=["POST"])
@requires_auth_write
def refresh_proxmox_disk_space():
    """
    Force a live query of all configured Proxmox clusters, bypassing the
    Redis cache, and re-cache the freshly fetched payloads.
    """
    try:
        clusters = list(db["labyrinth"]["proxmox_clusters"].find({}))
        redis_client = proxmox_helper.get_redis_client()
        qemu_agent_ignore_list = proxmox_helper.get_qemu_agent_ignore_list(db)

        refreshed = proxmox_helper.refresh_proxmox_cluster_cache(
            clusters,
            redis_client=redis_client,
        )
        for data in refreshed:
            proxmox_helper.apply_qemu_agent_ignore_list(data, qemu_agent_ignore_list)

        result = {"proxmox_hosts": refreshed}

        return json.dumps(result, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to refresh disk space data"}), 500


def _proxmox_guests_with_matches():
    """
    Flatten every VM/LXC across all Proxmox clusters and match each one by
    name to Labyrinth hosts. Shared by the Telegraf and Graylog checks.
    """
    hosts = list(db["labyrinth"]["hosts"].find({}))
    clusters = list(db["labyrinth"]["proxmox_clusters"].find({}))
    redis_client = proxmox_helper.get_redis_client()
    guests, errors = [], []

    for cluster in clusters:
        data = proxmox_helper.get_proxmox_disk_data_cached(
            cluster, redis_client=redis_client
        )
        cluster_name = cluster.get("name")
        if data.get("error"):
            errors.append({"cluster_name": cluster_name, "error": data.get("error")})
            continue

        for node in data.get("nodes", []):
            for kind, key in [("vm", "vms"), ("lxc", "containers")]:
                for guest in node.get(key, []):
                    names = set()
                    name = _normalize_match_string(guest.get("name"))
                    if name:
                        names.add(name)
                        names.add(name.split(".")[0])

                    matches = [
                        m
                        for m in (
                            aws_helper._build_host_match(h, set(), names) for h in hosts
                        )
                        if m
                    ]
                    guests.append(
                        {
                            "cluster_name": cluster_name,
                            "node": node.get("name"),
                            "type": kind,
                            "id": guest.get("id"),
                            "name": guest.get("name"),
                            "status": guest.get("status"),
                            "running": str(guest.get("status") or "").lower()
                            == "running",
                            "labyrinth_matches": matches,
                            "matched": bool(matches),
                            "monitoring_enabled": any(
                                _truthy_monitor_value(m.get("monitor"))
                                or m.get("service_count", 0) > 0
                                for m in matches
                            ),
                        }
                    )

    return clusters, guests, errors


def _latest_metric_by_host(query):
    """Map each reporting IP / hostname to its newest metrics-latest entry."""
    latest = {}
    for item in db["labyrinth"]["metrics-latest"].find(query):
        stamp = item.get("timestamp")
        if not isinstance(stamp, datetime.datetime):
            continue
        for field in ["ip", "host"]:
            key = _normalize_match_string((item.get("tags") or {}).get(field))
            if key and (key not in latest or stamp > latest[key]["timestamp"]):
                latest[key] = item
    return latest


def _latest_metric_for_matches(matches, latest):
    """Newest metric reported by any of a guest's matched Labyrinth hosts."""
    found = None
    for m in matches:
        for value in [m.get("ip"), m.get("host")]:
            item = latest.get(_normalize_match_string(value))
            if item and (found is None or item["timestamp"] > found["timestamp"]):
                found = item
    return found


@app.route("/disk-space/proxmox/telegraf-check", methods=["GET"])
@app.route("/disk-space/proxmox/telegraf-check/", methods=["GET"])
@requires_auth_read
def get_proxmox_telegraf_check():
    """
    Check that every Proxmox VM/LXC maps to a monitored Labyrinth host that is
    actively reporting Telegraf metrics.
    """
    try:
        stale_minutes = int(request.args.get("stale_minutes", 15))
        cutoff = datetime.datetime.now() - datetime.timedelta(minutes=stale_minutes)

        clusters, guests, errors = _proxmox_guests_with_matches()
        latest = _latest_metric_by_host({})

        for guest in guests:
            metric = _latest_metric_for_matches(guest["labyrinth_matches"], latest)
            guest["telegraf_last_seen"] = metric["timestamp"] if metric else None
            guest["telegraf_reporting"] = bool(metric and metric["timestamp"] >= cutoff)

            if not guest["running"]:
                guest["check_status"] = "stopped"
            elif not guest["matched"]:
                guest["check_status"] = "unmatched"
            elif not guest["monitoring_enabled"]:
                guest["check_status"] = "not_monitored"
            elif not guest["telegraf_reporting"]:
                guest["check_status"] = "no_telegraf"
            else:
                guest["check_status"] = "ok"

        summary = {
            "cluster_count": len(clusters),
            "guest_count": len(guests),
            "stale_minutes": stale_minutes,
        }
        for status in ["ok", "unmatched", "not_monitored", "no_telegraf", "stopped"]:
            summary[f"{status}_count"] = len(
                [g for g in guests if g["check_status"] == status]
            )

        return (
            json.dumps(
                {
                    "clusters": [
                        {"_id": str(c.get("_id")), "name": c.get("name")}
                        for c in clusters
                    ],
                    "guests": guests,
                    "errors": errors,
                    "summary": summary,
                },
                default=str,
            ),
            200,
        )
    except Exception as e:
        return json.dumps({"error": "Failed to run Telegraf check"}), 500


GRAYLOG_CHECK_SETTING = "proxmox_graylog_check"
GRAYLOG_DEFERRALS_SETTING = "proxmox_graylog_deferrals"


@app.route("/disk-space/proxmox/graylog-check", methods=["GET"])
@app.route("/disk-space/proxmox/graylog-check/", methods=["GET"])
@requires_auth_read
def get_proxmox_graylog_check():
    """
    Check that every Proxmox VM/LXC reports a passing check_graylog metric
    (rsyslog installed, running, and forwarding to Graylog).

    Deliberately looser than the Telegraf check: a long freshness window,
    missing/stale data is only a warning, and guests can be deferred until a
    date or permanently.
    """
    try:
        settings, deferrals = {}, []
        for name in [GRAYLOG_CHECK_SETTING, GRAYLOG_DEFERRALS_SETTING]:
            row = db["labyrinth"]["settings"].find_one({"name": name})
            value = row.get("value") if row else None
            if isinstance(value, str) and value.strip():
                value = json.loads(value)
            if name == GRAYLOG_CHECK_SETTING:
                settings = value or {}
            else:
                deferrals = value or []

        metric_name = settings.get("metric_name") or "check_graylog"
        stale_hours = float(settings.get("stale_hours") or 24)
        now = datetime.datetime.now()
        cutoff = now - datetime.timedelta(hours=stale_hours)
        today = now.date().isoformat()

        active_deferrals = {
            (str(d.get("cluster_name")), str(d.get("id"))): d
            for d in deferrals
            if not d.get("until") or str(d.get("until")) >= today
        }

        clusters, guests, errors = _proxmox_guests_with_matches()
        latest = _latest_metric_by_host({"name": metric_name})

        for guest in guests:
            metric = _latest_metric_for_matches(guest["labyrinth_matches"], latest)
            fields = (metric or {}).get("fields") or {}
            guest["graylog_last_seen"] = metric["timestamp"] if metric else None
            guest["graylog_fields"] = fields
            guest["graylog_target"] = ((metric or {}).get("tags") or {}).get("target")
            guest["deferral"] = active_deferrals.get(
                (str(guest["cluster_name"]), str(guest["id"]))
            )

            if not guest["running"]:
                status = "stopped"
            elif not guest["matched"]:
                status = "unmatched"
            elif metric is None:
                status = "not_deployed"
            elif metric["timestamp"] < cutoff:
                status = "stale"
            elif str(fields.get("ok")) in ["1", "True", "true"]:
                status = "ok"
            else:
                status = "failing"

            guest["result_status"] = status
            guest["check_status"] = (
                "deferred"
                if guest["deferral"] and status not in ["ok", "stopped"]
                else status
            )

        summary = {
            "cluster_count": len(clusters),
            "guest_count": len(guests),
            "metric_name": metric_name,
            "stale_hours": stale_hours,
        }
        for status in [
            "ok",
            "failing",
            "stale",
            "not_deployed",
            "unmatched",
            "deferred",
            "stopped",
        ]:
            summary[f"{status}_count"] = len(
                [g for g in guests if g["check_status"] == status]
            )

        return (
            json.dumps(
                {
                    "guests": guests,
                    "errors": errors,
                    "summary": summary,
                    "settings": {
                        "metric_name": metric_name,
                        "stale_hours": stale_hours,
                    },
                    "deferrals": deferrals,
                },
                default=str,
            ),
            200,
        )
    except Exception as e:
        return json.dumps({"error": "Failed to run Graylog check"}), 500


@app.route("/disk-space/manual", methods=["GET"])
@requires_auth_read
def get_manual_disk_space():
    """
    Get disk space data from manually configured hosts
    """
    try:
        manual_hosts = []
        for setting in db["labyrinth"]["settings"].find(
            {"name": {"$regex": "^manual_disk_host_"}}
        ):
            host_config = setting.get("value")
            if isinstance(host_config, str):
                host_config = json.loads(host_config)
            host_config.setdefault(
                "id", setting["name"].replace("manual_disk_host_", "")
            )
            manual_hosts.append(host_config)

        result = {"manual_hosts": manual_hosts}

        return json.dumps(result, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve manual disk space hosts"}), 500


@app.route("/disk-space/manual", methods=["POST"])
@app.route("/disk-space/manual/", methods=["POST"])
@requires_auth_admin
def add_manual_disk_host():
    """
    Add a manually configured host for disk space monitoring
    Expected JSON: {"name": "host_name", "ip": "ip_address", "type": "ec2|oraclevbox|generic"}
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            data = {
                "name": request.form.get("name"),
                "ip": request.form.get("ip"),
                "type": request.form.get("type"),
                "description": request.form.get("description", ""),
                "service": request.form.get("service", ""),
            }

        if data is None:
            return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        required_fields = ["name", "ip", "type"]

        if not all(data.get(field) for field in required_fields):
            return json.dumps({"error": "Missing required fields"}), 400

        # Generate unique ID
        host_id = str(uuid.uuid4())
        setting_name = f"manual_disk_host_{host_id}"

        stored_data = {
            "id": host_id,
            "name": data["name"],
            "ip": data["ip"],
            "type": data["type"],
            "description": data.get("description", ""),
            "service": data.get("service", ""),
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

        db["labyrinth"]["settings"].insert_one(
            {"name": setting_name, "value": json.dumps(stored_data)}
        )

        return json.dumps({"id": host_id, "status": "created"}), 201
    except Exception as e:
        return json.dumps({"error": "Failed to create manual disk space host"}), 500


@app.route("/disk-space/manual/<host_id>", methods=["DELETE"])
@requires_auth_admin
def delete_manual_disk_host(host_id):
    """
    Delete a manually configured disk space monitoring host
    """
    try:
        setting_name = f"manual_disk_host_{host_id}"
        result = db["labyrinth"]["settings"].delete_one({"name": setting_name})

        if result.deleted_count == 0:
            return json.dumps({"error": "Host not found"}), 404

        return json.dumps({"status": "deleted"}), 200
    except Exception as e:
        return json.dumps({"error": "Failed to delete manual disk space host"}), 500


@app.route("/disk-space/settings", methods=["GET"])
@requires_auth_read
def get_disk_space_settings():
    """
    Get disk space monitoring settings (clusters, tags, alert threshold/recipients)
    """
    try:
        tag_setting = db["labyrinth"]["settings"].find_one({"name": "proxmox_tag"})
        threshold_setting = db["labyrinth"]["settings"].find_one(
            {"name": "disk_space_alert_threshold"}
        )
        recipients_setting = db["labyrinth"]["settings"].find_one(
            {"name": "disk_space_alert_recipients"}
        )

        recipients_list = _parse_recipients_setting(recipients_setting)
        threshold_percent = _parse_threshold_setting(threshold_setting)
        proxmox_tag = tag_setting.get("value") if tag_setting else "Proxmox"
        qemu_agent_ignore_list = proxmox_helper.get_qemu_agent_ignore_list(db)

        result = {
            "proxmox_tag": proxmox_tag,
            "disk_space_alert_threshold": threshold_percent,
            "disk_space_alert_recipients": recipients_list,
            # Normalized entries (as typed, whitespace stripped) so the UI can
            # round-trip the setting without re-parsing.
            "proxmox_qemu_agent_ignore_vms": [
                entry["raw"] for entry in qemu_agent_ignore_list
            ],
            "clusters": [],
            "unconfigured_proxmox_hosts": [],
        }

        # Get all clusters
        clusters = list(db["labyrinth"]["proxmox_clusters"].find({}))
        for cluster in clusters:
            cluster.pop("token_secret", None)
            cluster["_id"] = str(cluster["_id"])
            result["clusters"].append(cluster)

        # Get list of Proxmox-tagged hosts without cluster assignment
        for host in db["labyrinth"]["hosts"].find({}):
            if _is_unconfigured_proxmox_host(host, proxmox_tag):
                result["unconfigured_proxmox_hosts"].append(
                    {
                        "mac": host.get("mac"),
                        "ip": host.get("ip"),
                        "name": host.get("host") or host.get("name"),
                    }
                )

        return json.dumps(result, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve disk space settings"}), 500


def _parse_recipients_setting(recipients_setting):
    """Parse recipients setting into a list."""
    raw_recipients = recipients_setting.get("value") if recipients_setting else ""
    if isinstance(raw_recipients, str):
        return [r.strip() for r in raw_recipients.split(",") if r.strip()]
    elif isinstance(raw_recipients, list):
        return raw_recipients
    return []


def _parse_threshold_setting(threshold_setting):
    """Parse threshold setting into a percentage."""
    threshold_value = threshold_setting.get("value") if threshold_setting else None
    try:
        return int(threshold_value) if threshold_value not in (None, "") else 80
    except (TypeError, ValueError):
        return 80


def _is_unconfigured_proxmox_host(host, proxmox_tag):
    """Check if a host has the Proxmox tag but no cluster assignment."""
    raw_tags = host.get("tags", "")
    if not raw_tags:
        return False
    host_tags = [t.strip() for t in raw_tags.split(",")]
    return proxmox_tag in host_tags and not (host.get("proxmox_cluster") or "").strip()


@app.route("/disk-space/test-email", methods=["POST"])
@app.route("/disk-space/test-email/", methods=["POST"])
@requires_auth_admin
def send_disk_space_test_email():
    """
    Manually trigger a disk space alert test email.

    Expected JSON body: {
        "mode": "simple" | "full",   # default "simple"
        "recipients": ["a@example.com"]  # optional, overrides saved settings
    }

    - "simple": sends a minimal message confirming SMTP is configured
      correctly, without querying Proxmox.
    - "full": queries live/cached Proxmox cluster data using the saved (or
      overridden) alert threshold and sends the real alert template,
      always sending even if zero disks are currently over threshold, so
      admins can preview formatting and confirm delivery.
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            try:
                data = (
                    json.loads(request.get_data(as_text=True))
                    if request.get_data(as_text=True)
                    else {}
                )
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        mode = (data.get("mode") or "simple").lower()
        if mode not in ("simple", "full"):
            return json.dumps({"error": "mode must be 'simple' or 'full'"}), 400

        recipients = _get_test_email_recipients(data)
        if not recipients:
            return (
                json.dumps(
                    {
                        "error": "No recipients configured. Add recipients first or include them in the request."
                    }
                ),
                400,
            )

        if mode == "full":
            result = proxmox_disk_check.send_full_test_email(
                recipients,
                db=db,
                redis_client=proxmox_helper.get_redis_client(),
            )
            return (
                json.dumps(
                    {
                        "status": "sent",
                        "mode": "full",
                        **result,
                    }
                ),
                200,
            )

        proxmox_disk_check.send_simple_test_email(recipients)
        return (
            json.dumps(
                {
                    "status": "sent",
                    "mode": "simple",
                }
            ),
            200,
        )
    except ValueError as e:
        return json.dumps({"error": "Invalid email configuration"}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to send test email"}), 500


def _get_test_email_recipients(data):
    """Get recipients from request data or fall back to saved settings."""
    recipients = data.get("recipients")
    if isinstance(recipients, str):
        recipients = [r.strip() for r in recipients.split(",") if r.strip()]

    if recipients:
        return recipients

    # Fall back to saved recipients (same settings the alert cron uses)
    recipients_setting = db["labyrinth"]["settings"].find_one(
        {"name": "disk_space_alert_recipients"}
    )
    return _parse_recipients_setting(recipients_setting)


@app.route("/ai/settings", methods=["GET"])
@app.route("/ai/settings/", methods=["GET"])
@requires_auth_read
def get_ai_settings():
    """
    Get AI alert settings (prompt, model, recipients, subject template, from
    name) used by the hourly AI dashboard summary/alert job.
    """
    try:
        return json.dumps(get_ai_alert_settings(db)), 200
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve AI settings"}), 500


@app.route("/ai/settings", methods=["POST"])
@app.route("/ai/settings/", methods=["POST"])
@requires_auth_admin
def save_ai_settings():
    """
    Save AI alert settings.
    Expected JSON (any subset of these fields; omitted fields are left
    unchanged): {
        "prompt": "...",
        "model": "gpt-5-mini",
        "recipients": "a@example.com, b@example.com",
        "subject_template": "Labyrinth IT AI ALERT [{time}]",
        "from_name": "Labyrinth AI"
    }
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            try:
                data = json.loads(request.get_data(as_text=True))
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        field_to_setting_name = {
            "prompt": "ai_prompt",
            "model": "ai_model",
            "recipients": "ai_alert_recipients",
            "subject_template": "ai_alert_subject_template",
            "from_name": "ai_alert_from_name",
        }

        settings_collection = db["labyrinth"]["settings"]
        for field, setting_name in field_to_setting_name.items():
            if field not in data:
                continue
            value = data[field]
            if isinstance(value, list):
                value = ", ".join(str(v) for v in value)
            settings_collection.delete_one({"name": setting_name})
            settings_collection.insert_one({"name": setting_name, "value": value})

        return json.dumps(get_ai_alert_settings(db)), 200
    except Exception as e:
        return json.dumps({"error": "Failed to save AI settings"}), 500


@app.route("/ai/test-email", methods=["POST"])
@app.route("/ai/test-email/", methods=["POST"])
@requires_auth_admin
def send_ai_test_email():
    """
    Manually trigger an AI alert test email, so admins can confirm their
    saved prompt/model/recipient settings work without waiting for the next
    scheduled run.

    Expected JSON body: {
        "mode": "simple" | "full",   # default "simple"
        "recipients": ["a@example.com"]  # optional, overrides saved settings
    }

    - "simple": sends a minimal message confirming recipients/subject/from
      name are wired correctly, without calling ChatGPT.
    - "full": runs the real dashboard -> ChatGPT -> email pipeline using the
      saved prompt/model, and always sends the resulting email (even if the
      model decides not to wake up the IT director) so admins can preview
      real output and confirm the current prompt still behaves sensibly.
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            try:
                data = (
                    json.loads(request.get_data(as_text=True))
                    if request.get_data(as_text=True)
                    else {}
                )
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        mode = (data.get("mode") or "simple").lower()
        if mode not in ("simple", "full"):
            return json.dumps({"error": "mode must be 'simple' or 'full'"}), 400

        recipients = data.get("recipients")
        if isinstance(recipients, str):
            recipients = [r.strip() for r in recipients.split(",") if r.strip()]
        recipients = recipients or None

        if mode == "full":
            result = send_full_test_email(recipients, db=db)
            return json.dumps({"status": "sent", "mode": "full", **result}), 200

        ai_settings = get_ai_alert_settings(db)
        to = recipients or ai_settings["recipients"]
        if not to:
            return (
                json.dumps(
                    {
                        "error": "No recipients configured. Add recipients first or include them in the request."
                    }
                ),
                400,
            )
        send_simple_test_email(to, ai_settings)
        return json.dumps({"status": "sent", "mode": "simple"}), 200
    except ValueError as e:
        return json.dumps({"error": "Invalid email configuration"}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to send test email"}), 500


@app.route("/proxmox-clusters", methods=["GET"])
@app.route("/proxmox-clusters/", methods=["GET"])
@requires_auth_read
def list_proxmox_clusters():
    """
    List all Proxmox clusters
    """
    try:
        clusters = list(db["labyrinth"]["proxmox_clusters"].find({}))
        # Remove sensitive data from response
        for cluster in clusters:
            cluster.pop("token_secret", None)
        return json.dumps(clusters, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve Proxmox clusters"}), 500


@app.route("/proxmox-clusters", methods=["POST"])
@app.route("/proxmox-clusters/", methods=["POST"])
@requires_auth_admin
def create_proxmox_cluster():
    """
    Create a new Proxmox cluster configuration
    Expected JSON: {
        "name": "cluster-1",
        "host": "10.1.1.1",
        "user": "root@pam",
        "token_id": "token-id",
        "token_secret": "token-secret",
        "verify_ssl": false
    }
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            # Try to parse raw request body as JSON
            try:
                data = json.loads(request.get_data(as_text=True))
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        required_fields = ["name", "host", "user", "token_id", "token_secret"]
        if not all(data.get(field) for field in required_fields):
            return (
                json.dumps(
                    {"error": f"Missing required fields: {', '.join(required_fields)}"}
                ),
                400,
            )

        # Sanitize name early to prevent taint tracking issues
        safe_cluster_name = _sanitize_string_value(data["name"])
        safe_cluster_name_key = safe_cluster_name.casefold()

        # Check if cluster with this name already exists
        if db["labyrinth"]["proxmox_clusters"].find_one(
            {"name_key": safe_cluster_name_key}
        ):
            return json.dumps({"error": "Cluster with this name already exists"}), 409

        cluster_doc = {
            "name": safe_cluster_name,
            "name_key": safe_cluster_name_key,
            "host": _sanitize_db_value(data["host"]),
            "user": _sanitize_db_value(data["user"]),
            "token_id": _sanitize_db_value(data["token_id"]),
            "token_secret": _sanitize_db_value(data["token_secret"]),
            "verify_ssl": _sanitize_db_value(data.get("verify_ssl", False)),
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

        result = db["labyrinth"]["proxmox_clusters"].insert_one(cluster_doc)

        proxmox_helper.delete_cached_proxmox_disk_data(str(result.inserted_id))

        return json.dumps({"id": str(result.inserted_id), "status": "created"}), 201
    except Exception as e:
        return (
            json.dumps({"error": "Failed to create Proxmox cluster configuration"}),
            500,
        )


@app.route("/proxmox-clusters/<cluster_id>", methods=["GET"])
@requires_auth_read
def get_proxmox_cluster(cluster_id):
    """
    Get a specific Proxmox cluster configuration
    """
    try:
        object_id = _validate_object_id(cluster_id)
        cluster = db["labyrinth"]["proxmox_clusters"].find_one({"_id": object_id})
        if not cluster:
            return json.dumps({"error": "Cluster not found"}), 404

        cluster.pop("token_secret", None)
        return json.dumps(cluster, default=str), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_CLUSTER_ID}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve Proxmox cluster"}), 500


@app.route("/proxmox-clusters/<cluster_id>", methods=["PUT"])
@requires_auth_admin
def update_proxmox_cluster(cluster_id):
    """
    Update a Proxmox cluster configuration
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        object_id = _validate_object_id(cluster_id)
        cluster = db["labyrinth"]["proxmox_clusters"].find_one({"_id": object_id})
        if not cluster:
            return json.dumps({"error": ERROR_CLUSTER_NOT_FOUND}), 404

        # Update allowed fields
        update_doc = {}
        allowed_fields = ["host", "user", "token_id", "token_secret", "verify_ssl"]
        for field in allowed_fields:
            if field in data:
                update_doc[field] = _sanitize_db_value(data[field])

        if update_doc:
            update_doc["updated"] = datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            db["labyrinth"]["proxmox_clusters"].update_one(
                {"_id": object_id}, {"$set": update_doc}
            )
            proxmox_helper.delete_cached_proxmox_disk_data(cluster_id)

        updated_cluster = db["labyrinth"]["proxmox_clusters"].find_one(
            {"_id": object_id}
        )
        updated_cluster.pop("token_secret", None)
        return json.dumps(updated_cluster, default=str), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_CLUSTER_ID}), 400
    except Exception as e:
        return (
            json.dumps({"error": "Failed to update Proxmox cluster configuration"}),
            500,
        )


@app.route("/proxmox-clusters/<cluster_id>", methods=["DELETE"])
@requires_auth_admin
def delete_proxmox_cluster(cluster_id):
    """
    Delete a Proxmox cluster configuration
    """
    try:
        proxmox_helper.delete_cached_proxmox_disk_data(cluster_id)
        object_id = _validate_object_id(cluster_id)
        result = db["labyrinth"]["proxmox_clusters"].delete_one({"_id": object_id})
        if result.deleted_count == 0:
            return json.dumps({"error": ERROR_CLUSTER_NOT_FOUND}), 404

        return json.dumps({"status": "deleted"}), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_CLUSTER_ID}), 400
    except Exception as e:
        return (
            json.dumps({"error": "Failed to delete Proxmox cluster configuration"}),
            500,
        )


@app.route("/aws/ec2-instances", methods=["GET"])
@app.route("/aws/ec2-instances/", methods=["GET"])
@requires_auth_read
def get_aws_ec2_instances():
    """
    List EC2 instances across all configured AWS accounts.
    """
    try:
        accounts = list(db["labyrinth"]["aws_accounts"].find({}))
        result = {
            "accounts": [],
            "instances": [],
            "errors": [],
            "summary": {
                "account_count": len(accounts),
                "instance_count": 0,
                "matched_instance_count": 0,
                "unmatched_instance_count": 0,
            },
        }

        for account in accounts:
            account_name = account.get("name")
            account_region = account.get("region")
            inventory = aws_helper.list_ec2_instances(account)
            result["accounts"].append(
                {
                    "_id": str(account.get("_id")),
                    "name": account_name,
                    "region": account_region,
                }
            )

            if inventory.get("error"):
                result["errors"].append(
                    {
                        "account_name": account_name,
                        "region": account_region,
                        "error": inventory.get("error"),
                    }
                )
                continue

            enriched_instances = _enrich_aws_instances_with_matches(
                inventory.get("instances", [])
            )
            result["instances"].extend(enriched_instances)

        result["instances"] = sorted(
            result["instances"],
            key=lambda item: (
                _normalize_match_string(item.get("account_name")),
                _normalize_match_string(item.get("region")),
                _normalize_match_string(item.get("name")),
            ),
        )
        result["summary"]["instance_count"] = len(result["instances"])
        result["summary"]["matched_instance_count"] = len(
            [item for item in result["instances"] if item.get("matched")]
        )
        result["summary"]["unmatched_instance_count"] = len(
            [item for item in result["instances"] if not item.get("matched")]
        )

        return json.dumps(result, default=str), 200
    except aws_helper.AWSDependencyError as e:
        return json.dumps({"error": "Failed to retrieve AWS EC2 instances"}), 500
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve AWS EC2 instances"}), 500


@app.route("/aws/accounts", methods=["GET"])
@app.route("/aws/accounts/", methods=["GET"])
@requires_auth_read
def list_aws_accounts():
    """
    List all configured AWS accounts.
    """
    try:
        accounts = list(db["labyrinth"]["aws_accounts"].find({}))
        for account in accounts:
            account.pop("secret_access_key", None)
            account.pop("session_token", None)
        return json.dumps(accounts, default=str), 200
    except Exception as e:
        return json.dumps({"error": "Failed to list AWS accounts"}), 500


@app.route("/aws/accounts", methods=["POST"])
@app.route("/aws/accounts/", methods=["POST"])
@requires_auth_admin
def create_aws_account():
    """
    Create a new AWS account configuration.
    Expected JSON: {
        "name": "prod-account",
        "region": "us-east-1",
        "access_key_id": "AKIA...",
        "secret_access_key": "...",
        "session_token": "optional"
    }
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            try:
                data = json.loads(request.get_data(as_text=True))
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        required_fields = ["name", "region", "access_key_id", "secret_access_key"]
        if not all(data.get(field) for field in required_fields):
            return (
                json.dumps(
                    {"error": f"Missing required fields: {', '.join(required_fields)}"}
                ),
                400,
            )

        safe_name = _sanitize_string_value(data["name"])
        if db["labyrinth"]["aws_accounts"].find_one({"name": safe_name}):
            return (
                json.dumps({"error": "AWS account with this name already exists"}),
                409,
            )

        account_doc = {
            "name": safe_name,
            "region": _sanitize_db_value(data["region"]),
            "access_key_id": _sanitize_db_value(data["access_key_id"]),
            "secret_access_key": _sanitize_db_value(data["secret_access_key"]),
            "session_token": _sanitize_db_value(data.get("session_token", "")),
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

        result = db["labyrinth"]["aws_accounts"].insert_one(account_doc)

        return json.dumps({"id": str(result.inserted_id), "status": "created"}), 201
    except Exception as e:
        return json.dumps({"error": "Failed to create AWS account configuration"}), 500


@app.route("/aws/accounts/<account_id>", methods=["GET"])
@requires_auth_read
def get_aws_account(account_id):
    """
    Get a specific AWS account configuration.
    """
    try:
        object_id = _validate_object_id(account_id)
        account = db["labyrinth"]["aws_accounts"].find_one({"_id": object_id})
        if not account:
            return json.dumps({"error": "AWS account not found"}), 404

        account.pop("secret_access_key", None)
        account.pop("session_token", None)
        return json.dumps(account, default=str), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_ACCOUNT_ID}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve AWS account"}), 500


@app.route("/aws/accounts/<account_id>", methods=["PUT"])
@requires_auth_admin
def update_aws_account(account_id):
    """
    Update an AWS account configuration.
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        object_id = _validate_object_id(account_id)
        account = db["labyrinth"]["aws_accounts"].find_one({"_id": object_id})
        if not account:
            return json.dumps({"error": ERROR_AWS_ACCOUNT_NOT_FOUND}), 404

        update_doc = {}
        allowed_fields = [
            "name",
            "region",
            "access_key_id",
            "secret_access_key",
            "session_token",
        ]
        for field in allowed_fields:
            if field not in data:
                continue
            if field in ["secret_access_key", "session_token"] and not data.get(field):
                continue
            update_doc[field] = _sanitize_db_value(data[field])

        if update_doc.get("name") and update_doc["name"] != account.get("name"):
            duplicate = db["labyrinth"]["aws_accounts"].find_one(
                {"name": _sanitize_string_value(update_doc["name"])}
            )
            if duplicate:
                return (
                    json.dumps({"error": "AWS account with this name already exists"}),
                    409,
                )

        if update_doc:
            update_doc["updated"] = datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat()
            db["labyrinth"]["aws_accounts"].update_one(
                {"_id": object_id}, {"$set": update_doc}
            )

        updated_account = db["labyrinth"]["aws_accounts"].find_one({"_id": object_id})
        updated_account.pop("secret_access_key", None)
        updated_account.pop("session_token", None)
        return json.dumps(updated_account, default=str), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_ACCOUNT_ID}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to update AWS account"}), 500


@app.route("/aws/accounts/<account_id>", methods=["DELETE"])
@requires_auth_admin
def delete_aws_account(account_id):
    """
    Delete an AWS account configuration.
    """
    try:
        object_id = _validate_object_id(account_id)
        result = db["labyrinth"]["aws_accounts"].delete_one({"_id": object_id})
        if result.deleted_count == 0:
            return json.dumps({"error": ERROR_AWS_ACCOUNT_NOT_FOUND}), 404

        return json.dumps({"status": "deleted"}), 200
    except ValueError:
        return json.dumps({"error": ERROR_INVALID_ACCOUNT_ID}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to delete AWS account"}), 500


@app.route("/aws/settings", methods=["GET"])
@app.route("/aws/settings/", methods=["GET"])
@requires_auth_read
def get_aws_settings():
    """
    Get AWS inventory settings.
    """
    try:
        accounts = list(db["labyrinth"]["aws_accounts"].find({}))
        sanitized_accounts = []
        for account in accounts:
            account.pop("secret_access_key", None)
            account.pop("session_token", None)
            account["_id"] = str(account["_id"])
            sanitized_accounts.append(account)

        recipients_setting = db["labyrinth"]["settings"].find_one(
            {"name": "ec2_alert_recipients"}
        )

        return (
            json.dumps(
                {
                    "accounts": sanitized_accounts,
                    "ec2_alert_recipients": _parse_recipients_setting(
                        recipients_setting
                    ),
                },
                default=str,
            ),
            200,
        )
    except Exception as e:
        return json.dumps({"error": "Failed to retrieve AWS settings"}), 500


@app.route("/aws/test-email", methods=["POST"])
@app.route("/aws/test-email/", methods=["POST"])
@requires_auth_admin
def send_ec2_unmatched_test_email():
    """
    Manually trigger an EC2 unmatched-instance alert test email.

    Expected JSON body: {
        "mode": "simple" | "full",   # default "simple"
        "recipients": ["a@example.com"]  # optional, overrides saved settings
    }

    - "simple": sends a minimal message confirming SMTP is configured
      correctly, without querying AWS.
    - "full": queries live AWS EC2 data using the same matching logic as the
      real alert and sends the real alert template, always sending even if
      zero instances are currently unmatched, so admins can preview
      formatting and confirm delivery.
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            try:
                data = (
                    json.loads(request.get_data(as_text=True))
                    if request.get_data(as_text=True)
                    else {}
                )
            except (ValueError, json.JSONDecodeError):
                return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400

        mode = (data.get("mode") or "simple").lower()
        if mode not in ("simple", "full"):
            return json.dumps({"error": "mode must be 'simple' or 'full'"}), 400

        recipients = _get_ec2_test_email_recipients(data)
        if not recipients:
            return (
                json.dumps(
                    {
                        "error": "No recipients configured. Add recipients first or include them in the request."
                    }
                ),
                400,
            )

        if mode == "full":
            result = ec2_unmatched_check.send_full_test_email(
                recipients,
                db=db,
            )
            return (
                json.dumps(
                    {
                        "status": "sent",
                        "mode": "full",
                        **result,
                    }
                ),
                200,
            )

        ec2_unmatched_check.send_simple_test_email(recipients)
        return (
            json.dumps(
                {
                    "status": "sent",
                    "mode": "simple",
                }
            ),
            200,
        )
    except ValueError as e:
        return json.dumps({"error": "Invalid email configuration"}), 400
    except Exception as e:
        return json.dumps({"error": "Failed to send test email"}), 500


def _get_ec2_test_email_recipients(data):
    """Get recipients from request data or fall back to saved settings."""
    recipients = data.get("recipients")
    if isinstance(recipients, str):
        recipients = [r.strip() for r in recipients.split(",") if r.strip()]

    if recipients:
        return recipients

    # Fall back to saved recipients (same settings the alert cron uses)
    recipients_setting = db["labyrinth"]["settings"].find_one(
        {"name": "ec2_alert_recipients"}
    )
    return _parse_recipients_setting(recipients_setting)


## UniFi
#
# Controllers - UniFi OS consoles or self-hosted Network applications - are
# polled every minute by cron into Redis (unifi_helper.py); these routes manage
# them and read the snapshots.  API keys and passwords never leave the backend.


@app.route("/unifi/controllers/", methods=["GET"])
@requires_auth_read
def list_unifi_controllers():
    """Lists the UniFi controllers, with whether a key/password is saved instead of it"""
    controllers = list(
        db["labyrinth"]["unifi_controllers"].find({}, sort=[("name", 1)])
    )
    for controller in controllers:
        controller["has_api_key"] = bool(controller.pop("api_key", ""))
        controller["has_password"] = bool(controller.pop("password", ""))
    return json.dumps(controllers, default=str), 200


@app.route("/unifi/controller/", methods=["POST"])
@requires_auth_admin
def create_edit_unifi_controller(inp=""):
    """
    Creates a UniFi controller, or updates one when `_id` is given
        - `url` is the console's address; `auth` is "api_key" (UniFi OS) or
          "login" (a local account, which also works on a self-hosted Network
          application).  A blank API key or password keeps the saved one,
          unless the URL changes: saved secrets are never sent to a new address
        - `network` (on unless given) watches its UniFi Network devices and
          switch ports, `protect` its Protect cameras: an NVR runs only Protect.
          `add_devices` adds its devices and cameras to the inventory
        - `sites` maps UniFi site names to Labyrinth locations, and a site with
          `monitor` false is not polled
    """
    if inp != "":
        data = inp
    else:  # pragma: no cover
        data = json.loads(request.form.get("data"))

    controllers = db["labyrinth"]["unifi_controllers"]
    existing = {}
    if data.get("_id"):
        try:
            object_id = _validate_object_id(str(data["_id"]))
        except ValueError:
            return "Invalid controller ID", 400
        existing = controllers.find_one({"_id": object_id})
        if not existing:
            return "Controller not found", 404

    def given(field, default=""):
        return data[field] if field in data else existing.get(field, default)

    name = str(given("name") or "").strip()
    if not name:
        return "A controller needs a name", 407
    url = urllib.parse.urlsplit(str(given("url") or "").strip())
    if (
        url.scheme not in ("http", "https")
        or not url.netloc
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        return (
            "The URL must be just the controller's address, e.g. "
            "https://192.168.1.1 or https://unifi.example.com:8443",
            407,
        )
    doc = {
        "name": name,
        "name_key": name.casefold(),
        "url": "{}://{}".format(url.scheme, url.netloc),
        "verify_ssl": bool(given("verify_ssl", False)),
        "network": bool(given("network", True)),
        "protect": bool(given("protect", False)),
        "add_devices": bool(given("add_devices", True)),
    }
    if not (doc["network"] or doc["protect"]):
        return "Watch its UniFi Network devices, its Protect cameras, or both", 407
    # Saved secrets stay with the URL they were entered for, so an admin cannot
    # send credentials they are unable to read to an address of their choosing
    keep = existing.get("url") == doc["url"]
    for field in ("api_key", "username", "password"):
        doc[field] = str(data.get(field) or "").strip() or (
            existing.get(field, "") if keep or field == "username" else ""
        )
    again = " again for the new URL" if existing and not keep else ""
    doc["auth"] = given("auth") or ("api_key" if doc["api_key"] else "login")
    if doc["auth"] == "api_key" and not doc["api_key"]:
        return "Enter the API key" + again, 407
    if doc["auth"] == "login" and not (doc["username"] and doc["password"]):
        return "Enter the local account's username and password" + again, 407
    if doc["auth"] not in ("api_key", "login"):
        return "auth must be api_key or login", 407

    sites = given("sites", [])
    if not isinstance(sites, list) or not all(
        isinstance(x, dict) and str(x.get("site") or "").strip() for x in sites
    ):
        return "Sites must be a list of {site, location, monitor}", 407
    locations = {x["name"] for x in db["labyrinth"]["locations"].find({})}
    doc["sites"] = []
    for site in sites:
        location = str(site.get("location") or "").strip()
        if location and location not in locations:
            return "Unknown location", 404
        doc["sites"].append(
            {
                "site": str(site["site"]).strip(),
                "location": location,
                "monitor": site.get("monitor") is not False,
            }
        )

    clash = controllers.find_one({"name_key": doc["name_key"]})
    if clash and str(clash["_id"]) != str(existing.get("_id")):
        return "A controller with that name already exists", 409

    doc["updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if not existing:
        doc["created"] = doc["updated"]
        return json.dumps({"_id": str(controllers.insert_one(doc).inserted_id)}), 200

    controllers.update_one({"_id": existing["_id"]}, {"$set": doc})
    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    # New credentials need a fresh login, and another console's data must not linger
    if any(
        doc[x] != existing.get(x)
        for x in ("url", "auth", "api_key", "username", "password")
    ):
        rc.delete(
            unifi_helper.SESSION_KEY.format(existing["_id"]),
            unifi_helper.LOGIN_WAIT_KEY.format(existing["_id"]),
        )
    if doc["url"] != existing["url"]:
        rc.delete(unifi_helper.CACHE_KEY.format(existing["_id"]))
    return json.dumps({"_id": str(existing["_id"])}), 200


@app.route("/unifi/controller/<controller_id>", methods=["DELETE"])
@requires_auth_admin
def delete_unifi_controller(controller_id):
    """Deletes a UniFi controller and its cached data; hosts it added are kept"""
    try:
        object_id = _validate_object_id(controller_id)
    except ValueError:
        return "Invalid controller ID", 400
    if (
        not db["labyrinth"]["unifi_controllers"]
        .delete_one({"_id": object_id})
        .deleted_count
    ):
        return "Controller not found", 404
    redis.Redis(host=os.environ.get("REDIS_HOST") or "redis").delete(
        *[
            key.format(object_id)
            for key in (
                unifi_helper.CACHE_KEY,
                unifi_helper.SESSION_KEY,
                unifi_helper.LOGIN_WAIT_KEY,
            )
        ]
    )
    return "Success", 200


@app.route("/unifi/", methods=["GET"])
@requires_auth_read
def unifi_status():
    """
    Each UniFi controller's latest snapshot tied to hosts (unifi_helper.link),
    and its current problems, those of stale snapshots marked `stale`
        - Clients are only counted: the switch ports list the wired ones
    """
    snapshots, _ = unifi_helper.link(
        list(db["labyrinth"]["unifi_controllers"].find({}, sort=[("name", 1)])),
        list(db["labyrinth"]["hosts"].find({})),
        redis.Redis(host=os.environ.get("REDIS_HOST") or "redis"),
    )
    alerts, held = unifi_helper.problems(snapshots)
    for snapshot in snapshots:
        for site in snapshot["sites"]:
            site["client_count"] = len([x for x in site.pop("clients") if x["active"]])
    return (
        json.dumps(
            {
                "controllers": snapshots,
                "problems": alerts + [dict(x, stale=True) for x in held],
            },
            default=str,
        ),
        200,
    )


@app.route("/unifi/refresh/", methods=["POST"])
@requires_auth_write
def refresh_unifi():
    """
    Polls every UniFi controller now instead of at the next cron run, and
    answers as unifi_status() does.  New devices still join the inventory on
    the cron run
    """
    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    for controller in db["labyrinth"]["unifi_controllers"].find({}):
        unifi_helper.refresh(controller, rc)
    return unwrap(unifi_status)()


## Lines & cameras
#
# Cron reads the sources every minute and tells people about outages
# (outage_watch.py); these routes manage the sources and show the state.  The
# router's key and Kremlin's token never leave the backend.


def _outage_view(state):
    """outage_watch.view() plus the settings and who gets the emails"""
    cfg = outage_watch.get_settings(db)
    sources = list(db["labyrinth"]["outage_sources"].find({}, sort=[("name", 1)]))
    return (
        json.dumps(
            {
                **outage_watch.view(state, sources),
                "settings": cfg,
                "recipients": outage_watch.get_recipients(db, cfg),
            },
            default=str,
        ),
        200,
    )


@app.route("/outage-watch/", methods=["GET"])
@requires_auth_read
def outage_status():
    """The sources (without secrets), every line's and camera's present state, and the settings"""
    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    return _outage_view(outage_watch.load(rc))


@app.route("/outage-watch/check/", methods=["POST"])
@requires_auth_write
def check_outages():
    """
    Asks every source right now and answers as outage_status() does
        - Sends nothing and saves nothing: only the cron run moves the clocks
    """
    rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
    state, _ = outage_watch.decide(
        outage_watch.load(rc),
        outage_watch.fetch_all(db, rc),
        time.time(),
        outage_watch.get_settings(db),
    )
    return _outage_view(state)


@app.route("/outage-watch/source/", methods=["POST"])
@requires_auth_admin
def create_edit_outage_source(inp=""):
    """
    Creates a source of lines or cameras, or updates one when `_id` is given
        - `type` (fixed once created) is "opnsense" (`url`, `key`, `secret`),
          "unifi" (`controller`, a UniFi controller with Protect on), or
          "kremlin" (`url` of its MCP server, `token`)
        - A blank key, secret or token keeps the saved one, unless the URL
          changes: saved secrets are never sent to a new address
        - `items` changes only the lines and cameras it lists: `name` is a name
          of their own, `watch` false leaves one alone.  `watch` null goes back
          to the default: all but IPv6 lines are watched
    """
    if inp != "":
        data = inp
    else:  # pragma: no cover
        data = json.loads(request.form.get("data"))

    sources = db["labyrinth"]["outage_sources"]
    existing = {}
    if data.get("_id"):
        try:
            object_id = _validate_object_id(str(data["_id"]))
        except ValueError:
            return "Invalid source ID", 400
        existing = sources.find_one({"_id": object_id})
        if not existing:
            return "Source not found", 404

    def given(field, default=""):
        return data[field] if field in data else existing.get(field, default)

    name = str(given("name") or "").strip()
    if not name:
        return "A source needs a name", 407
    kind = existing.get("type") or data.get("type")
    if kind not in outage_watch.TYPES:
        return "type must be opnsense, unifi or kremlin", 407
    location = str(given("location") or "").strip()
    if location and not db["labyrinth"]["locations"].find_one({"name": location}):
        return "Unknown location", 404
    doc = {
        "name": name,
        "name_key": name.casefold(),
        "type": kind,
        "location": location,
    }

    if kind == "unifi":
        try:
            controller_id = _validate_object_id(str(given("controller") or ""))
        except ValueError:
            return "Choose a UniFi controller", 407
        controller = db["labyrinth"]["unifi_controllers"].find_one(
            {"_id": controller_id}
        )
        if not controller or not controller.get("protect"):
            return "Choose a UniFi controller whose Protect cameras are watched", 407
        doc["controller"] = str(controller["_id"])
    else:
        try:
            url = urllib.parse.urlsplit(str(given("url") or "").strip())
            usable = url.hostname and url.port != 0
        except ValueError:  # an unclosed "[", or a port that is no number
            url, usable = urllib.parse.urlsplit(""), False
        path = url.path.rstrip("/")
        if (
            url.scheme not in ("http", "https")
            or not usable
            or re.search(r"[\s@]", url.netloc)
            or url.query
            or url.fragment
            or (path and kind == "opnsense")
        ):
            return (
                "The URL must be just the router's address, e.g. https://192.168.1.1, "
                "or that of Kremlin's MCP server, e.g. "
                "https://kremlin.example.com/kremlin-mcp/mcp",
                407,
            )
        doc["url"] = "{}://{}{}".format(url.scheme, url.netloc, path)
        # A router's certificate is mostly self-signed, Kremlin's a real one
        doc["verify_ssl"] = bool(given("verify_ssl", kind == "kremlin"))
        # Saved secrets stay with the URL they were entered for, so an admin
        # cannot send ones they are unable to read to an address of their choosing
        keep = existing.get("url") == doc["url"]
        for field in ("key", "secret") if kind == "opnsense" else ("token",):
            doc[field] = str(data.get(field) or "").strip() or (
                existing.get(field, "") if keep else ""
            )
            if not doc[field]:
                return (
                    "Enter the API key and secret, or Kremlin's token"
                    + (" again for the new URL" if existing and not keep else ""),
                    407,
                )
            # They go into HTTP headers
            if not re.fullmatch(r"[!-~]+", doc[field]):
                return "A key or token has no spaces or special characters", 407

    items = {x["id"]: x for x in existing.get("items") or []}
    changes = data.get("items") or []
    if not isinstance(changes, list):
        return "items must be a list of {id, name, watch}", 407
    for change in changes:
        if (
            not isinstance(change, dict)
            or not str(change.get("id") or "").strip()
            or change.get("watch") not in (True, False, None)
        ):
            return "items must be a list of {id, name, watch}", 407
        item = items.setdefault(str(change["id"]), {"id": str(change["id"])})
        if "name" in change:
            item["name"] = " ".join(str(change["name"] or "").split())[:80]
        if "watch" in change:
            item["watch"] = change["watch"]
    doc["items"] = list(items.values())

    clash = sources.find_one({"name_key": doc["name_key"]})
    if clash and str(clash["_id"]) != str(existing.get("_id")):
        return "A source with that name already exists", 409

    doc["updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if not existing:
        doc["created"] = doc["updated"]
        return json.dumps({"_id": str(sources.insert_one(doc).inserted_id)}), 200

    sources.update_one({"_id": existing["_id"]}, {"$set": doc})
    if kind == "kremlin":
        rc = redis.Redis(host=os.environ.get("REDIS_HOST") or "redis")
        if doc["token"] != existing["token"]:
            rc.delete(outage_watch.NAMES_ASKED_KEY.format(existing["_id"]))
        if doc["url"] != existing["url"]:
            rc.delete(outage_watch.NAMES_KEY.format(existing["_id"]))
    return json.dumps({"_id": str(existing["_id"])}), 200


@app.route("/outage-watch/source/<source_id>", methods=["DELETE"])
@requires_auth_admin
def delete_outage_source(source_id):
    """Deletes a source; the next cron run forgets what it watched"""
    try:
        object_id = _validate_object_id(source_id)
    except ValueError:
        return "Invalid source ID", 400
    if (
        not db["labyrinth"]["outage_sources"]
        .delete_one({"_id": object_id})
        .deleted_count
    ):
        return "Source not found", 404
    redis.Redis(host=os.environ.get("REDIS_HOST") or "redis").delete(
        outage_watch.NAMES_KEY.format(object_id),
        outage_watch.NAMES_ASKED_KEY.format(object_id),
    )
    return "Success", 200


@app.route("/outage-watch/settings", methods=["POST"])
@requires_auth_admin
def save_outage_settings():
    """
    Saves who gets the emails and when an outage is told
        - JSON with any of `recipients` (comma separated; blank uses the hourly
          AI summary's), `down_minutes` and `picture_minutes`
        - Parsed whatever the Content-Type: Helper.apiPost sends none
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return json.dumps({"error": ERROR_INVALID_JSON_BODY}), 400
    cfg = outage_watch.get_settings(db)
    cfg.update({k: data[k] for k in outage_watch.DEFAULTS if k in data})
    if not all(
        isinstance(cfg[x], (int, float))
        and not isinstance(cfg[x], bool)
        and 1 <= cfg[x] <= 1440
        for x in ("down_minutes", "picture_minutes")
    ):
        return json.dumps({"error": "Both times must be 1 to 1440 minutes"}), 400
    if not isinstance(cfg["recipients"], str) or not all(
        re.fullmatch(r"[^\s@,]+@[^\s@,]+", x.strip())
        for x in cfg["recipients"].split(",")
        if x.strip()
    ):
        return (
            json.dumps(
                {"error": "Recipients must be email addresses, comma separated"}
            ),
            400,
        )
    db["labyrinth"]["settings"].delete_one({"name": outage_watch.SETTING})
    db["labyrinth"]["settings"].insert_one({"name": outage_watch.SETTING, "value": cfg})
    return json.dumps(cfg), 200


if __name__ == "__main__":  # pragma: no cover
    if len(sys.argv) > 1 and sys.argv[1] == "watcher":
        # One run at a time: overlapping runs would each create silences for
        # the same due reminders, and only one would be tracked
        try:
            with single_run(
                redis.Redis(host=os.environ.get("REDIS_HOST") or "redis"),
                "labyrinth-watcher",
            ):
                index_helper()
                unwrap(dashboard)(report=True)
        except LockNotAcquired as exc:
            print("Skipping watcher run - {}".format(exc))
    elif len(sys.argv) > 1 and sys.argv[1] == "updater":
        # Metrics transfer: Redis (short-lived, overwritten in place) ->
        # Postgres (permanent). Cron fires this every minute; the lock makes
        # a run that spills past the minute mark hold the next tick back
        # rather than running two transfers over the same Redis keys.
        #
        # Nothing above this point touches the database - `db` is lazy and
        # index_helper() moved inside the lock - so a waiting process costs
        # one Redis connection, not a Postgres pool. That matters when a
        # slow transfer leaves several ticks queued up behind it.
        try:
            with single_run(
                redis.Redis(host=os.environ.get("REDIS_HOST") or "redis"),
                "labyrinth-bulk-insert",
            ) as lock:
                if lock.waited_seconds > 1:
                    print(
                        "Waited {:.1f}s for the previous transfer to finish.".format(
                            lock.waited_seconds
                        )
                    )
                index_helper()
                unwrap(bulk_insert)()
        except LockNotAcquired as exc:
            # Not data loss: the metrics are still in Redis and the next
            # tick retries. Loud, because a transfer this stuck is a bug.
            print("Skipping bulk insert - {}".format(exc))
    else:
        index_helper()
        # Development only (production runs gunicorn): reloads on a code change.
        # Listens on all interfaces because Caddy reaches it from another container
        app.run(  # NOSONAR
            host="0.0.0.0",
            port=int(os.environ.get("PORT", 7000)),
            use_reloader=True,
        )
