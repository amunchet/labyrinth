# Changelog: Hammy: Roboguide PC, part 2 (job 39)

- Armada session: `Hammy: Roboguide PC, part 2 (job 39)`
- Branch: `armada/Hammy--Roboguide-PC--part-2--job-39-f558e6`
- Base branch: `master`
- Started: 2026-12-24 05:16 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-12-23 23:17 CST
Operations session, no code changes. Setup of the replacement Roboguide PC is
blocked at its Windows sign-in: the account has a password this session was not
given. The old PC was checked read-only and is not in use. Reported to Hammy.

## 2026-12-24 01:09 CST
The sign-in block on the new Roboguide PC (VM 139) is cleared and the PC is ready for the swap.
ROBOGUIDE V8.3075 (Rev.J) runs on its 30-day evaluation, RoboguideMCP build 6487b16 answers with all
10 modules, and the old PC's files were copied and compared by count and size. Automatic sign-in is set
but not yet proven by a restart. The old PC is unchanged and keeps 10.1.1.135 until the swap is approved.
No code changes.

## 2026-12-24 02:04 CST
Swapped the Roboguide PC: VM 139 now holds 10.1.1.135, signs in by itself and serves RoboguideMCP build
6487b16; VM 136 is shut down with nothing deleted and must stay off, since it has the same address.
The new PC's ROBOGUIDE runs on an evaluation with 29 days left. A call through the Roboguide connection
is still unproven, because this session lost that connection during the swap. No code changes.

## 2026-12-24 02:12 CST
The Roboguide connection to the new PC is confirmed: a user listed all 52 cells with 10 modules loaded and
ran a program without a fault. Job closed. No code changes.
