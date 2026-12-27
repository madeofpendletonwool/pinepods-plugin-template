"""For Docker's health check: `python -m pinepods_plugin.health`. Succeeds while connected."""

import os
import sys
import time

path = os.environ.get("HEALTH_FILE") or "/tmp/pinepods-plugin-health"
try:
    age = time.time() - os.stat(path).st_mtime
except OSError:
    sys.exit("never connected")
sys.exit(0 if age < 60 else f"not connected for {age:.0f} seconds")
