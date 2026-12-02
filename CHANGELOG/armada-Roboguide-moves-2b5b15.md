# Changelog: Roboguide moves

- Armada session: `Roboguide moves`
- Branch: `armada/Roboguide-moves-2b5b15`
- Base branch: `master`
- Started: 2026-12-01 05:47 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-30 23:58 CST
Started the roboguide moves on the north Proxmox cluster: roboguide-2 (VM 133) goes from pve3 to pve5, and windows-roboguide-template (VM 127) from pve5 to pve3, where it is cloned into a new VM with roboguide-2's settings. No code changes. Staged a read-only survey (`roboguide-moves-survey`, request 55fe3606) in Labyrinth conversation 4985065e. It reads both VMs' configs, Proxmox's migration prechecks, node CPU, RAM, storage and bridges, and roboguide-2's address on pve3's vmbr1. Noted that pve5's vmbr1 ("Roboguide Emu Network") is a different isolated bridge from pve3's vmbr1 ("Caddy Private Network"), so the move changes roboguide-2's network.

## 2026-12-01 00:10 CST
The survey (ansible_job_7741d80c) succeeded. pve5's vmbr1 ("Roboguide Emu Network") has no guests and no DHCP. The template's disks are on ssd1 (thick LVM, pve5 only), with a local ISO in its CD drive, so it can't migrate as it is. Both nodes have Haswell-EP v3 Xeons. Decided with the user: roboguide-2 keeps vmbr1, and the new VM is roboguide-3 (VMID 136) with 12425 MiB, roboguide-2's pending RAM value. Staged two runs, each with a read-only preflight. `roboguide-2-to-pve5` (request 5df434a2) is a live migration with local disks to pve5's main-pool, with a CPU-feature check because the VM uses cpu: host. `roboguide-template-to-pve3` (request 7f778482) empties the template's CD drive, migrates the template offline to pve3's local-lvm, full-clones roboguide-3 onto overflow-pool-1 with roboguide-2's RAM, NIC and bridge, then starts it. Found an unreferenced 64G LV ssd1:vm-133-disk-0 on pve5, left alone.

## 2026-12-01 00:13 CST
Run 1 (ansible_job_f825507d) stopped in its read-only preflight, so nothing changed. The CPU check found pve3 reports `invpcid_single` and pve5 doesn't. That's a flag the Linux kernel adds for its own page-table isolation, not a CPUID feature KVM gives guests, and the real features (`pcid`, `invpcid`) are on both nodes. Added it to the check's ignore list and restaged run 1 as request 2856e4d0. Run 2 (request 7f778482) is unchanged and still waits for run 1.

## 2026-12-01 00:32 CST
roboguide-2 (VM 133) is on pve5. The live migration took 12m36s with 68 ms of downtime, and a live Proxmox query confirms it is running there. Its old disk on pve3's overflow-pool-1 is gone. The run still reported failure: `pvesh create` waited for the task and returned the log together with the task ID, and the script's status poll choked on that. Rewrote run 2 to call `qm` directly (locally on pve5, over cluster SSH on pve3). qm waits for each task and its exit code shows success or failure. Run 2 also now continues if the template is already on pve3. Staged it as request 963b8538, which replaces 7f778482 (to be declined).

## 2026-12-01 00:54 CST
Finished the roboguide moves (ansible_job_ecbc108d succeeded). windows-roboguide-template (127) is now a template on pve3, with its disks on local-lvm and its CD drive empty; the ssd1 copies on pve5 were removed. roboguide-3 (136) is a full clone on pve3's overflow-pool-1 with roboguide-2's settings: 2x2 vCPUs (cpu host), 12425 MiB RAM, e1000 on vmbr1 (the Caddy Private Network), boot from disk first. It is running at 10.1.1.137 by DHCP. RDP and SMB don't answer yet, most likely Windows' Public-network firewall on the new NIC. Still open for the user: decline the obsolete request 7f778482, the orphaned 64G LV ssd1:vm-133-disk-0 on pve5, and possibly re-activating the ROBOGUIDE license on roboguide-3.

## 2026-12-01 23:14 CST
The roboguide VMs were created with OS type "Linux" (ostype l26), so Proxmox starts these Windows guests without Hyper-V enlightenments and with a UTC clock. Staged `roboguide-windows-ostype` (request d486fa4e) to set ostype win10 on roboguide-2 (133), roboguide-3 (136) and windows-roboguide-template (127), behind a read-only preflight. Nothing is restarted. The template's change applies at once, and future clones inherit it. On the two running VMs it waits until a stop and start from Proxmox.

## 2026-12-01 23:19 CST
`roboguide-windows-ostype` (ansible_job_1fe3dead) succeeded. The template is win10 now, with Hyper-V enlightenments, base=localtime and the kvm-pit discard policy in its command line. On roboguide-2 and roboguide-3 the change is pending until a stop and start from Proxmox. Both nodes are on America/Chicago, so the guests' clocks will start at Central time. Side effect: pve5 (Proxmox 8.3) pinned roboguide-2 to machine pc-i440fx-9.0, the version Windows was installed on. pve3 (Proxmox 8.1) pinned nothing, and its fallback for unpinned Windows VMs is pc-i440fx-5.1, so roboguide-3 and future clones would start on that older chipset. Staged `roboguide-windows-machine-pin` (request 541082de) to pin both to the machine type roboguide-3 runs today, before its next restart.

## 2026-12-01 23:20 CST
`roboguide-windows-machine-pin` (ansible_job_0d4c9b15) succeeded. The template is pinned to machine pc-i440fx-8.1, and its command line now starts with type=pc-i440fx-8.1+pve0, the Hyper-V enlightenments and base=localtime. roboguide-3 has ostype win10 and machine pc-i440fx-8.1 pending, roboguide-2 has ostype win10, machine pc-i440fx-9.0 and 12425 MiB pending. Both apply at a stop and start from Proxmox, which is left to the user.

## 2026-12-01 23:27 CST
The user asked for roboguide-2 and roboguide-3 to be restarted to apply their pending changes. Staged `roboguide-restart` (request 60870f77). Its read-only preflight requires each VM to be running and unlocked with exactly the expected pending changes. Then, roboguide-3 first, it shuts each one down by ACPI (10-minute timeout, never forced) and starts it again. It confirms no pending changes remain, then waits for traffic only a booted Windows sends (NetBIOS, LLMNR, SSDP, mDNS or Microsoft DHCP) on the VM's tap interface. That check needs no guest agent and works on roboguide-2's isolated network. If roboguide-3 doesn't come back cleanly, roboguide-2 is not touched.

## 2026-12-01 23:41 CST
`roboguide-restart` (ansible_job_c1225bfa) did not restart anything. Windows on roboguide-3 ignored the ACPI shutdown for the full 10 minutes ("VM quit/powerdown failed - got timeout"). As designed, the run left it running without forcing it and never touched roboguide-2, so both keep their pending changes. A live Proxmox query confirms roboguide-3 is still running. Staged `roboguide-console-look` (request 1ed02941), a look-only run that sends one Shift key to wake each display and then screenshots both consoles. The screenshots are QEMU screendumps turned into grayscale PNGs and returned base64-encoded in the run log. They should show why Windows ignores the power button, before anything is forced. It is also a first test of the console screenshots discussed for agents.

## 2026-12-01 23:45 CST
The first `roboguide-console-look` run (ansible_job_e5c41d94) succeeded, but its screenshots never reached the stored log. `run_ansible_background` keeps only the last ANSIBLE_LOG_LIMIT (1 MB) of a run's log lines, counting back from the end, and at verbosity 5 each screenshot's base64 appears several times, so only the play recap survived. Restaged it as request 83a4293d with a smaller encoder. It picks the best of PNG's None, Sub and Up row filters, and reduces gray levels and then resolution until each image is at most 220 KB. On a noisy synthetic 1280x800 screen that came to 112 KB. For agent console access, this log limit means screenshots belong in a dedicated tool rather than in Ansible run output.

## 2026-12-01 23:50 CST
The second `roboguide-console-look` (ansible_job_d3ebdd0a) returned both screenshots: 143 KB at 64 gray levels and 204 KB at 16. roboguide-3 sits at the Windows lock screen, where it ignored the ACPI shutdown, and its QEMU status is running, not suspended. roboguide-2 is signed in at an idle desktop. Both Windows installs are on Pacific time. With ostype win10 the RTC starts at the node's Central time, so Windows would run 2 hours fast, and roboguide-2 is offline and can't correct it. Restaged `roboguide-restart` (request 0488c380). roboguide-3 gets a forced `qm stop`, since it is a fresh clone at its lock screen, then a start, a check for Windows traffic and a screenshot. roboguide-2 gets Win+R typed through `qm sendkey` to run `cmd /c tzutil /s "Central Standard Time" & shutdown /s /t 0`, an unforced Windows shutdown. The run waits up to 10 minutes and never forces it, then starts it, checks it the same way and screenshots it.
