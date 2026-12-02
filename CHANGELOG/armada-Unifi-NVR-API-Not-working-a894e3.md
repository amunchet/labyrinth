# Changelog: Unifi NVR API Not working

- Armada session: `Unifi NVR API Not working`
- Branch: `armada/Unifi-NVR-API-Not-working-a894e3`
- Base branch: `master`
- Started: 2026-12-02 21:59 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-02 16:11 CST
UniFi NVRs (consoles that run only Protect) now work. Every controller was polled for UniFi
Network sites first, and a UNVR has no Network application: UniFi OS answers
`/proxy/network/...` with its own web page, so the poll failed with "Unexpected answer from
/api/self/sites" whether it signed in by API key or local account, and Protect was never reached.
- Controllers have a `network` setting (on by default, so existing ones are unchanged; the
  settings form has a "Watch its UniFi Network devices" box). Off, only Protect is polled. At
  least one of Network/Protect must be on.
- A console answering a Network or Protect path with its web page now says that application does
  not run there (and, for Network, to turn the box off) instead of "Unexpected answer".
- Protect's official API (checked against Ubiquiti's 7.3.74 spec) gives a camera's MAC but no IP,
  so cameras now take their IP, switch port and location from whichever controller's Network sees
  them, not only from their own console's.
