#!/bin/sh
# Starts the logger writing into recordings/, sampling every 1000 us and
# starting a new timestamped file every hour, on the hour.
# Used by power-logger.service.
set -eu
cd "$(dirname "$0")/.."
mkdir -p recordings
exec ./build/logger recordings 1000 3600
