# Changelog: Test browser

- Armada session: `Test browser`
- Branch: `armada/Test-browser-476f67`
- Base branch: `master`
- Started: 2026-12-18 22:01 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-18 16:02 CST
Smoke-tested the browser MCP; no code changes. Navigation, page snapshots and
screenshots work. Reddit answers this browser with a reCAPTCHA page, so its
content could not be read.

## 2026-12-18 22:18 CST
No code changes. Infrastructure work done through Labyrinth-staged Ansible (each run approved by the human) to let a person take over the browser MCP's Chrome when it hits a CAPTCHA:
- Confirmed the browser MCP is microsoft/playwright-mcp (npm @playwright/mcp 0.0.86) on VM 137 "browser" on pve5, behind Caddy in CT 132.
- VM 137: x11vnc shares the Chrome display :99 on 10.1.2.5:5900 (MCP network only, password in /etc/x11vnc/password.txt).
- CT 132: socat service vnc-relay-browser on 192.168.9.106:5900 forwards to the VM and accepts only 192.168.9.101 (Armada's guacd host on pve3 VM 200), because vmbr2 exists only on pve5.
- Known gap: x11vnc still listens on [::]:5900 (-no6 does not stop it in 0.9.16); the VM firewall drops IPv6 input.
- Pending: add the VNC desktop in Armada (admin), then the CAPTCHA detector and Armada alert.
