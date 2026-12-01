#!/usr/bin/env bash
# Pre-cutoff reset.  usage: run.sh <uat|prod> <dry|apply|rollback>
#   dry        run everything in one transaction and roll it back
#   apply      table backup, then run and COMMIT only if the mandatory checks pass
#   rollback   undo an applied run from its audit tables
# uat  = docker stack on mog-prod (container "postgres", DB MOG_LIVE)
# prod = native MOG_LIVE on mog-prod. apply and rollback additionally need CONFIRM=APPLY-PROD;
#        apply needs BACKUP_FILE=<full dump on mog-prod, newer than 2 hours>.
# ZERO_HEAD=1 also zeroes the header of pre-cut-off done moves without a line (off by default).
# BYPASS_LOCK=1 lets rollback write inside a locked period.
# The SQL checks the cluster id, so a wrong target stops before anything is read.
# Output: $OUT/<target>_<mode>_<stamp>.log plus pairs / locations CSV (default OUT=~/precutoff_reset_out).
set -euo pipefail
TARGET="${1:-}"; MODE="${2:-}"
usage() { echo "usage: $0 <uat|prod> <dry|apply|rollback>" >&2; exit 2; }
case "$TARGET" in uat|prod) ;; *) usage;; esac
case "$MODE" in dry|apply|rollback) ;; *) usage;; esac
case "${ZERO_HEAD:-0}" in 0|1) ;; *) echo "ZERO_HEAD must be 0 or 1" >&2; exit 2;; esac
case "${BYPASS_LOCK:-0}" in 0|1) ;; *) echo "BYPASS_LOCK must be 0 or 1" >&2; exit 2;; esac
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${OUT:-$HOME/precutoff_reset_out}"
mkdir -p "$OUT"
STAMP=$(date +%Y%m%d_%H%M%S)
LOG="$OUT/${TARGET}_${MODE}_${STAMP}.log"
TABLES='-t stock_valuation_layer -t stock_move -t stock_move_line -t stock_picking -t stock_quant'
PRODENV='PW=$(grep -E "^db_password" /etc/instance1.conf); export PGPASSWORD="${PW##*= }"'
if [ "$TARGET" = uat ]; then
  PSQL='docker exec -i postgres psql -X -U root -d MOG_LIVE'
  DUMP="docker exec postgres pg_dump -U root -Fc $TABLES MOG_LIVE"
else
  PSQL="$PRODENV; psql -X -h localhost -U odoo MOG_LIVE"
  DUMP="$PRODENV; pg_dump -h localhost -U odoo -Fc $TABLES MOG_LIVE"
  if [ "$MODE" != dry ] && [ "${CONFIRM:-}" != APPLY-PROD ]; then
    echo "writing to production needs CONFIRM=APPLY-PROD" >&2; exit 2
  fi
  if [ "$MODE" = apply ]; then
    case "${BACKUP_FILE:-}" in
      /*) ;; *) echo "dump MOG_LIVE first, then set BACKUP_FILE to the dump path on mog-prod" >&2; exit 2;;
    esac
    case "$BACKUP_FILE" in *[!A-Za-z0-9_./-]*) echo "BACKUP_FILE: plain path only" >&2; exit 2;; esac
    ssh mog-prod "test -s '$BACKUP_FILE' && test -n \"\$(find '$BACKUP_FILE' -mmin -120)\"" \
      || { echo "BACKUP_FILE is missing, empty or older than 2 hours" >&2; exit 2; }
  fi
fi

if [ "$MODE" = rollback ]; then
  ssh mog-prod "$PSQL -v target=$TARGET -v bypass=${BYPASS_LOCK:-0}" < "$HERE/rollback.sql" 2>&1 | tee "$LOG"
  exit 0
fi

if [ "$MODE" = apply ]; then
  F="db_backups/${TARGET}_precutoff_${STAMP}.dump"
  echo ">>> table backup on mog-prod ~/$F"
  ssh mog-prod "set -e; mkdir -p ~/db_backups; $DUMP > ~/$F; test -s ~/$F; ls -l ~/$F"
fi
APPLY=0; [ "$MODE" = apply ] && APPLY=1
START=$(date +%s)
ssh mog-prod "$PSQL -v target=$TARGET -v apply=$APPLY -v zero_head=${ZERO_HEAD:-0}" < "$HERE/reset.sql" > "$LOG" 2>&1 \
  || { tail -30 "$LOG"; echo "FAILED, transaction not committed: $LOG" >&2; exit 1; }
awk -v out="$OUT/${TARGET}_${MODE}_${STAMP}" '
  /^@@@PAIRS/{f=out "_pairs.csv"; next} /^@@@LOCATIONS/{f=out "_locations.csv"; next} /^@@@END/{f=""; next}
  f!=""{print > f; next} {print}' "$LOG"
echo ">>> $TARGET $MODE finished in $(( $(date +%s) - START ))s, log $LOG"
