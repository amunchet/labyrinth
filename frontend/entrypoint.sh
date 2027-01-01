#!/bin/bash
set -euo pipefail

echo 'Installing project...'
# Exactly the lockfile, with dependency install scripts off; canvas is the one
# package that needs its script (it fetches the native binary jsdom loads in the
# unit tests)
cd /src/labyrinth && npm ci --ignore-scripts && npm rebuild canvas


# Avoid runtime mass upgrades that break compatibility
# echo "Running npm upgrade..."  # (intentionally disabled)

if [[ -z "${TESTBED:-}" ]]; then
  # Built in /tmp/dist, so the pages in dist stay up meanwhile, and stay as they
  # are when the build fails.  --dest because a local vue.config.js makes Vue
  # ignore package.json's outputDir, and it would then delete dist itself
  echo "Building vue app..."
  rm -rf /tmp/dist
  npm run build -- --dest /tmp/dist
  test -s /tmp/dist/index.html

  # Change what is in dist, never the folder itself: Caddy has this very folder
  # mounted and would serve the deleted, empty one until it is restarted
  echo "Putting the new pages in..."
  mkdir -p dist
  cp -R /tmp/dist/. dist/
  (cd dist && find . -type f | while IFS= read -r f; do [[ -e "/tmp/dist/$f" ]] || rm -f "$f"; done)
  find dist -mindepth 1 -type d -empty -delete
  echo "Build complete"
else
  echo "Starting Vue UI (dev) ..."
  cd /src/labyrinth
  # vue ui serves on 0.0.0.0:8000 by default
  # vue ui -D -H 0.0.0.0
  npm run serve
fi

