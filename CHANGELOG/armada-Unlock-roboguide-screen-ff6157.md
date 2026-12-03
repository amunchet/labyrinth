# Changelog: Unlock roboguide screen

- Armada session: `Unlock roboguide screen`
- Branch: `armada/Unlock-roboguide-screen-ff6157`
- Base branch: `master`
- Started: 2026-12-03 18:33 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-03 12:45 CST
Unlocked roboguide-3 (Proxmox VM 136, Windows 10 Pro, local user `roboguide`) and made it stay unlocked for the RoboguideMCP server, which runs in the user session from the Startup folder (`RoboguideMCP.lnk` -> `RoboguideMCPTray.exe`). This was a VM configuration change only, with no code changes in this repo:
- Power (Balanced scheme): display-off, sleep, hibernate and disk timeouts set to never (they were 10 min display off / 30 min sleep). Unattended sleep is 0, "require sign-in on wake" (CONSOLELOCK) is off, and hibernation is disabled (`powercfg /hibernate off`, which also turns off Fast Startup).
- Screen saver off and not password-protected (HKCU `ScreenSaveActive`/`ScreenSaverIsSecure`/`ScreenSaveTimeOut` = 0). Dynamic Lock off (`EnableGoodbye` = 0). Lock-screen policy `NoLockScreen` = 1. Confirmed there is no machine inactivity limit, screen-saver policy or logon banner.
- Auto-logon after a reboot: Winlogon `AutoAdminLogon`=1, `DefaultUserName`=roboguide, `DefaultDomainName`=DESKTOP-SFGH5JV, `DefaultPassword` set (stored in plain text in HKLM, which is how Windows' built-in auto-logon works). No `AutoLogonCount`.
- Not yet reboot-tested. Another MCP client (10.1.1.132) was using RoboGuide at the time. RoboGuide (RGCore.exe) exited at about 10:40 VM time with no crash logged; it was not relaunched. The "TSMON update demo (Billy job 3)" session was told.
