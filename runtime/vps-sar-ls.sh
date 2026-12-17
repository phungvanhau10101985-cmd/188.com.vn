#!/bin/bash
set -eu
ls -lh /var/log/sysstat | tail -30
echo "=== which day files ==="
ls /var/log/sysstat | head -40
