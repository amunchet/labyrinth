# Changelog: Install Roboguide

- Armada session: `Install Roboguide`
- Branch: `armada/Install-Roboguide-0bfff1`
- Base branch: `master`
- Started: 2026-12-02 19:07 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-02 13:59 CST
Installed FANUC ROBOGUIDE V8.3075 (Rev.J) on Proxmox VM 136 (`roboguide-3`, pve3) from the
transfer spike already unpacked at `C:\Install\ROBOGUIDE_V8_RevJ_Spike`. No repository code changed.

- Verified the spike zip against `C:\Install\SHA256SUMS.txt` and checked the unpacked folder
  matches the zip (209 files, same total size).
- Enabled .NET Framework 3.5 with `DISM /Online /Enable-Feature /FeatureName:NetFx3 /All`
  (Windows Update source), as FANUC's readme requires before setup.
- Ran the DVD `setup.exe` elevated: prerequisites (VC++ runtimes, VB PowerPacks, MSXML 4.0, Chart
  Controls), then ROBOGUIDE with the default process plug-ins (all except PickPRO, matching the old
  workstation), default utility plug-ins, DiagnosticsPRO set to 10 robot connections (per the
  desktop SERIALS file), FRVRC V8.30, Robot Server, Robot Neighborhood, Vision Controls V8 and
  Vision PC Controls V7.70. Rebooted when setup asked; ROBOGUIDE opens and reports build 8.3075.00.07.
- Licensing left for the human: License Manager shows every product in evaluation. The serials are
  quoted to FANUC (or used in the license transfer); the license manager has no local serial field.
- Gap: `WinOLPC\Versions` holds V6.40-V8.30 (11 controllers); V5.30, V6.22 and V6.31 from the old
  workstation's list were not installed by setup. User files and workcells were not restored.
