"""
Hostname identity helpers

Hosts on DHCP change IP, so the hostname is the first thing a host is matched
on, falling back to the MAC/IP key.  Names come both from reverse DNS
(`desktop-x.north.example.com`) and from people (`desktop-x`), so a bare name
matches the first label of a fully-qualified one.
"""

import re


def hostnames_match(a, b):
    """True when two hostnames name the same device"""
    a = (a or "").strip().rstrip(".").lower()
    b = (b or "").strip().rstrip(".").lower()
    if not a or not b:
        return False
    if "." in a and "." in b:
        return a == b
    return a.split(".")[0] == b.split(".")[0]


def same_subnet(ip_a, ip_b):
    """True when two IPv4 addresses share a /24 - the scope a DHCP host moves within"""
    return bool(ip_a and ip_b) and ip_a.split(".")[:3] == ip_b.split(".")[:3]


def valid_subnet(subnet):
    """
    True for text nmap can only read as one scan target, never as an option: a
    /24 prefix (10.0.0), an address, CIDR, range or wildcard, or a hostname
    """
    return isinstance(subnet, str) and bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.,:*/_-]*", subnet)
    )


def valid_ping_target(target):
    """
    True unless ping could never reach this text: anything goes (IPv4, IPv6 with
    a zone, any kind of hostname) but a leading dash, whitespace, control
    characters, or more text than a name can have
    """
    return isinstance(target, str) and bool(
        re.fullmatch(r"(?!-)[^\s\x00-\x1f\x7f-\x9f]{1,255}", target)
    )
