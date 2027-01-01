#!/usr/bin/env python3
"""
Which permission each route requires, checked by the real auth decorators
with signed tokens.  Other tests `unwrap()` the routes, which skips the check.
"""
import io
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jwt

import serve
from common import auth

# No Auth0 check: `insert_metric` has its own header key
NO_TOKEN = {"static", "insecure", "insert_metric"}

# A route that changes anything belongs in WRITE (or needs admin), never here
READ = {
    "custom_dashboard_list_images",
    "custom_dashboard_return_image",
    "dashboard",
    "get_ai_settings",
    "get_alert_backoff",
    "get_aws_account",
    "get_aws_ec2_instances",
    "get_aws_settings",
    "get_comment",
    "get_disk_space_settings",
    "get_manual_disk_space",
    "get_proxmox_cluster",
    "get_proxmox_disk_space",
    "get_proxmox_graylog_check",
    "get_proxmox_telegraf_check",
    "get_setting",
    "get_structure",
    "inventory",
    "last_metrics",
    "list_aws_accounts",
    "list_custom_dashboards",
    "list_host",
    "list_hosts",
    "list_hosts_by_tag",
    "list_locations",
    "list_proxmox_clusters",
    "list_services",
    "list_subnet",
    "list_subnets",
    "list_subnets_group_members",
    "list_subnets_groups",
    "list_tag_members",
    "list_tags",
    "list_themes",
    "list_unifi_controllers",
    "outage_status",
    "read_metric_counts",
    "read_metrics",
    "read_redis",
    "read_service",
    "secure",
    "unifi_status",
}

WRITE = {
    "alive_check",
    "bulk_insert",
    "check_outages",
    "create_edit_custom_dashboard",
    "create_edit_host",
    "create_edit_link",
    "create_edit_location",
    "create_edit_service",
    "create_edit_subnet",
    "custom_dashboard_delete_image",
    "custom_dashboard_image_upload",
    "delete_custom_dashboard",
    "delete_host",
    "delete_location",
    "delete_metric",
    "delete_service",
    "delete_subnet",
    "group_add_service",
    "group_delete_service",
    "group_icon",
    "group_monitor",
    "group_rename",
    "host_group_rename",
    "put_structure",
    "refresh_proxmox_disk_space",
    "refresh_unifi",
    "reset_metric_counts",
    "scan",
    "update_host_inventory",
    "update_host_service_level",
    "update_host_tags",
    "update_ip",
    "update_mac",
}


@pytest.fixture
def sign(monkeypatch):
    """Returns a function signing a token with the given permissions, by a key the app trusts"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    jwks = {"keys": [{**jwk.construct(public, "RS256").to_dict(), "kid": "test"}]}
    jwks["keys"][0]["use"] = "sig"
    monkeypatch.setattr(
        auth, "urlopen", lambda url: io.BytesIO(json.dumps(jwks).encode())
    )
    monkeypatch.setitem(serve.app.config, "TESTING", True)

    def token(*permissions):
        claims = {
            "iss": "https://" + auth.AUTH0_DOMAIN + "/",
            "aud": auth.API_IDENTIFIER,
            "azp": "test",
            "exp": int(time.time()) + 300,
            "permissions": list(permissions),
        }
        return jwt.encode(claims, private, "RS256", headers={"kid": "test"})

    return token


class Admitted(Exception):
    """The permission check passed"""


class StopBeforeHandler:
    """Stands in for the context auth.py stores the user on once a token is
    accepted, just before it calls the handler: no route's code ever runs"""

    @property
    def top(self):
        raise Admitted


@pytest.mark.parametrize("permission", ["read", "write", "admin"])
def test_each_route_admits_only_its_permission(sign, monkeypatch, permission):
    """Every route, by every method, admits the permission listed above and no other"""
    monkeypatch.setattr(auth, "_request_ctx_stack", StopBeforeHandler())
    token = sign(permission)
    urls = serve.app.url_map.bind("localhost")
    client = serve.app.test_client()

    admitted = set()
    checked = set()
    for rule in serve.app.url_map.iter_rules():
        if rule.endpoint in NO_TOKEN:
            continue
        checked.add(rule.endpoint)
        values = {x: token if x == "override_token" else "1" for x in rule.arguments}
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            url = urls.build(rule.endpoint, values, method=method)
            try:
                response = client.open(
                    url, method=method, headers={"Authorization": "Bearer " + token}
                )
            except Admitted:
                admitted.add(rule.endpoint)
            else:
                assert response.status_code == 401, (method, url)

    expected = {"read": READ, "write": WRITE, "admin": checked - READ - WRITE}
    assert admitted == expected[permission]


def test_read_routes_are_get_only():
    """Nothing a read-only user may call takes a changing method"""
    for rule in serve.app.url_map.iter_rules():
        if rule.endpoint in READ:
            assert rule.methods <= {"GET", "HEAD", "OPTIONS"}, rule


def test_host_save_needs_write(sign):
    """A read-only user cannot create or overwrite a host; a writer can"""
    hosts = serve.db["labyrinth"]["hosts"]
    subnets = serve.db["labyrinth"]["subnets"]
    hosts.delete_many({})
    subnets.delete_many({})
    client = serve.app.test_client()

    def save(name, *permissions):
        return client.post(
            "/host/",
            data={"data": json.dumps({"mac": "AA", "ip": "10.0.0.5", "host": name})},
            headers={"Authorization": "Bearer " + sign(*permissions)},
        ).status_code

    assert save("reader", "read") == 401
    assert not list(hosts.find({}))
    assert not list(subnets.find({}))

    assert save("writer", "read", "write") == 200
    assert save("reader", "read") == 401
    assert [x["host"] for x in hosts.find({})] == ["writer"]

    hosts.delete_many({})
    subnets.delete_many({})
