# Changelog: Sync Roboguide

- Armada session: `Sync Roboguide`
- Branch: `armada/Sync-Roboguide-16abdb`
- Base branch: `master`
- Started: 2026-12-02 20:54 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-02 15:40 CST
Checked VM 133 (roboguide-2) against Dropbox. Already archived:
- Moonshot_Sanding and R39_OSFG_Sanding: their `.rgx` archives hold the VM's current cells. Only PGTrace program traces and two cache files are missing.
- R39_Backup, R39_Decode, MCP_HostTest, HandlingPRO1 and the spike.

Missing from Dropbox:
- R39_TD_Sim, made 11/24 as a copy of the OS FG cell;
- 8 Moonshot_Sanding_mcpverify cells;
- the RoboguideMCP work folders (backups, staging, controller, logs).

These are now zipped into `Documents\Dropbox_Outbox_20261202` on the VM, with full zips of the two archived cells.

The VM can't upload them yet. Since its move to pve5, its only NIC is on the isolated "Roboguide Emu Network" bridge, which has no DHCP. Staged Labyrinth playbook `roboguide-2-temp-lan` (conversation 2b731e45), which:
- hot-plugs a second e1000 NIC on pve5's LAN;
- Proxmox-firewalls it to the Roboguide MCP port;
- removes it again by itself after 8 hours.

The first staging (c147c8d5) failed at launch, because Ansible's free-form `shell:` argument splitting choked on an apostrophe in a heredoc comment. It is restaged as 96bb693a, with the `cmd:` form throughout.

## 2026-12-02 15:50 CST
The second try of `roboguide-2-temp-lan` (run ansible_job_292d573c) did the following:
- wrote VM 133's firewall file;
- hot-plugged the temporary NIC with its link down;
- then stopped, saying pve-firewall had loaded no rules for it.

The cause was the playbook's own check. `iptables-save | grep -q` under `pipefail` gives a false "not ready", because grep exiting early kills `iptables-save` with SIGPIPE. Reproduced locally.

Restaged as bd332dd0, which:
- reads the rule set into a variable before grepping;
- resumes from the half-done state: it accepts its own net1 and firewall file, and creates the revert timer only once;
- prints firewall diagnostics if the rules really don't load.

## 2026-12-02 16:09 CST
The resumable `roboguide-2-temp-lan` run (ansible_job_fb5b761d) succeeded. Its firewall check found the rules, and VM 133 got 192.168.9.54 on a temporary NIC that passes only the Roboguide MCP port. The NIC is due to be removed at 23:55 CST.

Copied everything from VM 133 that was missing in Dropbox to `/ai/roboguide2_vm133_sync_20261202/` (21 zips, 846 MB, with README and SHA256SUMS):
- R39_TD_Sim;
- the 8 Moonshot_Sanding_mcpverify cells;
- full zips of Moonshot_Sanding and R39_OSFG_Sanding;
- the RoboguideMCP work folders (backups, staging, controller, logs);
- the CorelDRAW work: Colt Python scroll / Country Guitar / Leaf Scroll art, `.cdr` files and `C:\CorelDrawMCP\work`.

Every file's SHA-256 matches on the VM, as read off it, and as read back from Dropbox. The full cell zips contain every file of the archived `.rgx` files, plus the PGTrace data the `.rgx` packing leaves out.

Staged optional `roboguide-2-temp-lan-revert-now` (01759edc), to take the temporary NIC away before the timer does.

## 2026-12-02 16:27 CST
Ran `roboguide-2-temp-lan-revert-now` (ansible_job_195a057a). It hot-unplugged VM 133's temporary LAN NIC, deleted its firewall file and cancelled the 23:55 timer. roboguide-2 is back to only net0 on pve5's isolated "Roboguide Emu Network", as before. Closed Labyrinth conversation 2b731e45.

## 2026-12-02 17:51 CST
Brought roboguide-3 (VM 136 on pve3, the new ROBOGUIDE install) up to roboguide-2's state.

From Dropbox, copied over the Roboguide MCP (17 files, every SHA-256 checked against the Dropbox checksum lists on arrival) and installed by a script on the VM:
- R39_OSFG_Sanding, R39_TD_Sim and the current Moonshot_Sanding into My Workcells. The 10/27 Moonshot_Sanding it replaced is kept in `C:\RoboguideMCP\pre_dropbox_sync_20261202`.
- The 10 Moonshot_Sanding mcpverify cells into `My Workcells\_mcp_verify`, where roboguide-2 has them.
- roboguide-2's MCP backups and staging merged into the MCP's work folder, without overwriting anything newer. Its logs are kept apart in `work\logs\roboguide-2_20261202`.

The MCP now lists the same 24 cells as roboguide-2. R39_OSFG_Sanding, R39_TD_Sim and Moonshot_Sanding pass `cell_validate`, and the OS FG cell's 43 restorable backups are there.

Network: roboguide-3 is now static 10.1.1.135/24 (gateway 10.1.1.1, DNS 192.168.10.101, the values development-caddy's DHCP gave it at .137). The MCP answers there at the configured address. The network is now classed Private instead of Public, so the installer's MCP firewall rule (Domain/Private) applies. 10.1.1.135 is inside development-caddy's dhcpd pool with no reservation, as it was for roboguide-2.

## 2026-12-02 18:10 CST
Updated the Roboguide MCP on roboguide-3 from its 10/01 build (8702cf5, plus patches made by hand) to c935a0f, the build roboguide-2 runs. This is the first build that can update itself.
- The CI artifact roboguide-2 was installed from had expired, so the bundle was rebuilt from the same commit (amunchet/roboguide-mcp build-bundle run 46996432519). Its tray job failed twice, on the push-update round trip's "old tree (prev-*) not deleted" check: the test looks for the deleted tree as soon as the helper reports `result ok`, before the helper has deleted it. The third run of the whole workflow passed.
- Followed the manual first-install steps in the bundle's `windows/README.md`, using a script on the VM:
  - checked the zip and all 5744 bundle files against the build's `BUNDLE_FILES.sha256`;
  - stopped the tray and server;
  - swapped the bundle in, keeping `config.toml` (bearer token unchanged) and `work`;
  - ran `install_startup.ps1 -StartNow`.
- The old bundle is in `C:\RoboguideMCP\prev-8702cf5-20261202`.
- At 10.1.1.135:8765 the server reports build c935a0f (CI, not dirty). It has 169 tools, including `server_update_*`, so later builds can be pushed with `push_update.py` instead of through the console.
- `server_update_status` shows the Startup shortcut (RoboguideMCPTray.exe at logon) as ok. The firewall rule is re-created for the new python.
- The tray and server are running from the bundle folder, and all 24 cells are listed.

## 2026-12-02 19:57 CST
ROBOGUIDE on roboguide-3 is not registered: it shows FANUC's "Evaluation License" box ("licensed for evaluation only on this PC. After the trial period has expired, the program will not run") on every start, until someone registers it with a FANUC licence via Help->Register.
- The box held up the "Update Colt FG Robot Program" session while it opened R39_TD_Sim. The Roboguide MCP refuses to press licence buttons itself.
- With the user's go-ahead, I clicked OK on the VM console, leaving "Don't show this again" unticked. The cell then loaded, and its virtual controller cold-started normally (SYST-026).

## 2026-12-02 19:59 CST
On roboguide-3, after the "Evaluation License" box, ROBOGUIDE's start-up also shows two more boxes:
- "Transfer License": informational, its only button is OK, and it transfers nothing. I clicked OK on the console for the "Update Colt FG Robot Program" session. The MCP rates it `nag_unsafe` and will not press it.
- "Show Tutorial": an ordinary nag the MCP answers itself, so I left it to that session.

Unless someone ticks "Don't show this again", both boxes will appear on every start.

## 2026-12-02 20:05 CST
ROBOGUIDE's start-up boxes on roboguide-3 no longer block the Roboguide MCP. The user will transfer the FANUC licence by hand.
- Once the Colt FG session had closed ROBOGUIDE, I started it once with a throwaway `_mcp_verify` Moonshot copy, ticked "Don't show this again" on "Evaluation License" and "Transfer License", and closed it without saving.
- RGCore's user.config now has `HiddenNagboxes` = `PayloadSettingChangeAck,ObjectQuality,ShowTutorial,ShowSimPROEvaluation,ShowTransfer`.
- The evaluation box's key is `ShowSimPROEvaluation`, which is missing from the MCP's design notes.
- The trial itself is still running: the title bar reads "HandlingPRO - Evaluation - (30 days left)" as of 12/2, so it ends around 2027-01-01 unless the licence is transferred.
- The MCP's host-test cell (MCP_HostTest\MCP_HT_WCE) can't open on roboguide-3: its controller needs FRVRC V7.70, and only V8.30 is installed.
