# Changelog: Pages stay up during build

- Armada session: `Hammy: job 60 tests and page build`
- Branch: `armada/pages-stay-up-during-build`
- Base branch: `master`
- Started: 2027-01-01 23:19 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2027-01-01 17:19 CST
The web pages stay up while `devel` builds new ones, and stay as they were when a build fails. `frontend/entrypoint.sh` used to delete `dist` before building; the web server has that very folder mounted, so it served nothing until it was restarted. The script now builds in `/tmp/dist` (passed as `--dest`, because a local `vue.config.js` overrides `outputDir` in `package.json`), checks that there is an `index.html`, and only then changes what is in `dist`, never the folder itself. The image moves from Debian 11 to Debian 12, same Node 16: Debian 11's security packages were archived, so the image could no longer be built from nothing.
