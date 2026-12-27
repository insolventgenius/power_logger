#!/bin/sh
# Starts the logger writing into recordings/. It saves a new file every time its
# buffer fills up (RECORD_COUNT in log_format.h), about every 5 min 20 s.
# Used by power-logger.service.
set -eu
cd "$(dirname "$0")/.."
mkdir -p recordings
exec ./build/logger recordings
