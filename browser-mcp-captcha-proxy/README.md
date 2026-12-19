# Browser MCP CAPTCHA proxy

A small proxy in front of the shared browser MCP ([microsoft/playwright-mcp](https://github.com/microsoft/playwright-mcp)).
When a tool result shows a CAPTCHA it

1. appends a notice to the result telling the agent not to try to get past it, to stop and to wait, and
2. alerts a person through the calling session's Armada callback (`POST /api/session-callback/<token>`), linking to Armada, where the live browser desktop is.

The person solves the CAPTCHA in the live desktop and presses **Done** on the Armada alert. Armada then types
`[Armada] Request completed` into the agent's session, and the agent takes a new snapshot and carries on.
The proxy does not need to notice that the CAPTCHA was solved.

It uses only Node's standard library and is written for Node 18 or newer.

## Where it runs

On the front-door container (CT 132 on pve5), not on the browser VM. The VM is firewalled off from every internal
address, Armada included, so it cannot send the alert. CT 132 reaches both:

```
agent -> Armada -> Caddy + Auth0 (CT 132) -> this proxy (10.1.2.1:8941) -> playwright-mcp (VM 137, 10.1.2.5:8931)
                                                  \-> Armada callback (https, from CT 132)
```

Each session must send its callback URL to the browser MCP. In Armada, add the header
`X-Armada-Callback: {armada_callback_url}` to the browser MCP server. Without it the notice still reaches the agent,
but it says nobody was alerted. The proxy removes the header before the request reaches the browser MCP, never logs it,
and only calls callback URLs that start with `ARMADA_URL`.

## Settings (environment)

| Variable | Default | Meaning |
|---|---|---|
| `ARMADA_URL` | required | Armada address, e.g. `https://armada.example.com`. Callbacks must start with `<ARMADA_URL>/api/session-callback/`. |
| `LISTEN_HOST` / `LISTEN_PORT` | `10.1.2.1` / `8941` | Where the proxy listens. |
| `UPSTREAM_HOST` / `UPSTREAM_PORT` | `10.1.2.5` / `8931` | The browser MCP. |
| `ALERT_COOLDOWN_SECONDS` | `60` | At most one alert per session in this time. |

`GET /healthz` answers `ok` without touching the browser MCP.

## What counts as a CAPTCHA

A tool result whose `Page Title` is a known challenge title, or whose snapshot has an "I'm not a robot" checkbox,
a "prove your humanity" or "verify you are human" heading, or a Cloudflare, hCaptcha or reCAPTCHA challenge.
The patterns are at the top of `proxy.mjs`. "Just a moment" is Cloudflare's wait page and sometimes clears
on its own, so it can raise a needless alert. The cooldown keeps that to one.

## Tests

```
node --test
```

The tests start a fake Armada and a fake browser MCP, so they need no network.
