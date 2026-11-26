#!/bin/sh
# usage: run.sh <check|dry|apply|rollback|cutover> <month|run-name> [--target prod|uat|test:x]
cd "$(dirname "$0")/.." && exec python3 -m fifo_replay.cli "$@"
