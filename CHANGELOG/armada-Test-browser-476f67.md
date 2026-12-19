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

## 2026-12-19 02:32 CST
Added browser-mcp-captcha-proxy/ (proxy.mjs, 7 tests, README): a small Node proxy for the shared browser MCP (microsoft/playwright-mcp). When a tool result shows a CAPTCHA it appends a stop-and-wait notice for the agent and alerts a person through the calling session's Armada callback, so they can solve it in the live browser desktop and press Done. It is meant to run in CT 132 on pve5 (the browser VM cannot reach Armada), installed by a Labyrinth playbook that checks the file against its sha256. Nothing is deployed or routed to it yet. Needs the header X-Armada-Callback: {armada_callback_url} on the browser MCP server in Armada.

## 2026-12-19 02:37 CST
Deployed the CAPTCHA proxy through Labyrinth: installed it as the browser-captcha-proxy service in CT 132 (Node 18.19.1, 10.1.2.1:8941) and pointed the browser.mcp.north.altamontco.com Caddy route at it (backup Caddyfile.bak-hammy-captcha-20261219-0837 in /root/caddy-auth0; roll back by copying it over Caddyfile and reloading Caddy). Browser MCP still works through it (Reddit r/guns loaded). The CAPTCHA notice and alert have not been exercised live: Reddit passed its automatic check this time. Still needs the X-Armada-Callback: {armada_callback_url} header on the browser MCP server in Armada.
