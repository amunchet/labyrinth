# Changelog: Hammy: polaris full version as default (job 41)

- Armada session: `Hammy: polaris full version as default (job 41)`
- Branch: `armada/Hammy--polaris-full-version-as-default--job-41-119541`
- Base branch: `master`
- Started: 2026-12-24 07:50 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-24 08:02 UTC
Work for this session is in amunchet/polaris, not this repository: https://github.com/amunchet/polaris/pull/13
(branch `armada/polaris-full-stack-default`). `caddy-auth0.Caddyfile` now ships with the full stack's site
active and the read-only one commented out, so an update can no longer switch the server's login page to
"Read-only deployment" (405). `docker-compose-readonly.yml` gets its own project name (`polaris-readonly`)
so its `up` no longer replaces the full app. The README covers the swap for read-only servers and a one-time
move off the old project name. Tested with compose throwaways, `caddy validate` on the real caddy-auth0 build,
and caddy-auth0's mock Auth0 login rules; all passed. No change to Labyrinth.
