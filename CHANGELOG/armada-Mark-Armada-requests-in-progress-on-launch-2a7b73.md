# Changelog: Mark Armada requests in progress on launch

- Armada session: `Mark Armada requests in progress on launch`
- Branch: `armada/Mark-Armada-requests-in-progress-on-launch-2a7b73`
- Base branch: `master`
- Started: 2026-12-02 06:52 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-02 00:56 CST
Launching a staged deployment now tells Armada the human's part is done. When a
human `launched` leaves the conversation with nothing pending, Labyrinth PATCHes
each stored Armada request (`{callback}/{id}`, `{"status": "in_progress"}`), so
the session stops showing Warning, "Needs you" and an alert for the whole run.
The requests stay in `armada_requests`, and the run's result still DELETEs them,
which tells the agent "[Armada] Request completed". With an open question or
another staged deployment still pending, nothing is sent. The PATCH is best
effort like the POST/DELETE beside it (10 s timeout, failures printed without
the URL); an Armada that predates the endpoint answers 405 and the request just
stays as before. Tests cover the launch/run round trip, the pending cases, and
failed or 405 PATCHes; CLAUDE.md and the MCP README describe the new call.
