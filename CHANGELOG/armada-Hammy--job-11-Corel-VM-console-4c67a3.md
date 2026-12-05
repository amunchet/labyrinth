# Changelog: Hammy: job 11 Corel VM console

- Armada session: `Hammy: job 11 Corel VM console`
- Branch: `armada/Hammy--job-11-Corel-VM-console-4c67a3`
- Base branch: `master`
- Started: 2026-12-05 20:26 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-05 14:33 CST
Ops only, no code change. Over the Proxmox console, VM 133 (roboguide-2, DESKTOP-SFGH5JV) now has a static 10.1.2.2/24 on "Ethernet", with no gateway or DNS. Its network profile is Private, and a new inbound firewall rule "MCP 8768 (Hammy job 11)" (TCP 8768, Private) is in place. config.toml was not changed because allowed_hosts is empty. CorelDRAW MCP /health answers on 127.0.0.1 and 10.1.2.2. FOBA MCP (8768) is not installed or running on this VM. The Private profile may revert when netguard cycles the adapter. Both points were reported to Hammy.
