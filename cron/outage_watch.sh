#!/bin/sh
# Lines & cameras: tell people once when an internet line or a camera goes down, once when it is back
cd /src/
if [ -f .env ]; then
	set -a
	. .env
	set +a
fi
PYTHONPATH=. python3 outage_watch.py 2>&1
