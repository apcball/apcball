#!/usr/bin/env bash
# Lock the stock valuation up to 31/03/2026, right after the pre-cutoff reset.
# usage: lock.sh <uat|prod> <check|apply|unlock>     (prod apply and unlock need CONFIRM=APPLY-PROD)
# Goes through the module's own wizard in an odoo shell, so the change is logged and the
# parameter cache of the running server is invalidated. check = report only, rolled back.
# unlock removes the lock date (same wizard, empty date); it is logged like any other change.
set -euo pipefail
TARGET="${1:-}"; MODE="${2:-}"
usage() { echo "usage: $0 <uat|prod> <check|apply|unlock>" >&2; exit 2; }
case "$TARGET" in uat|prod) ;; *) usage;; esac
case "$MODE" in check|apply|unlock) ;; *) usage;; esac
if [ "$TARGET" = uat ]; then
  SYSID=7648189425599078439
  SHELL_CMD="docker exec -i -e MODE=$MODE -e SYSID=$SYSID odoo odoo shell -c /etc/odoo/odoo.conf -d MOG_LIVE --no-http --log-level=error"
else
  SYSID=7576184105925921775
  if [ "$MODE" != check ] && [ "${CONFIRM:-}" != APPLY-PROD ]; then
    echo "changing the production lock needs CONFIRM=APPLY-PROD" >&2; exit 2
  fi
  SHELL_CMD="cd /opt/instance1/odoo17 && source /opt/instance1/odoo17-venv/bin/activate && MODE=$MODE SYSID=$SYSID python3 odoo-bin shell -c /etc/instance1.conf -d MOG_LIVE --no-http --log-level=error"
fi
OUTPUT="$(ssh mog-prod "$SHELL_CMD 2>&1" <<'PYEOF'
import os
LOCK = "2026-03-31"
env = env(user=2)
cr = env.cr
def one(sql):
    cr.execute(sql)
    return cr.fetchone()[0]
sysid = one("SELECT system_identifier::text FROM pg_control_system()") if os.environ["SYSID"] else ""
if sysid != os.environ["SYSID"]:
    raise SystemExit("ROW wrong cluster %s" % sysid)
applied = one("SELECT to_regclass('precutoff_reset_after') IS NOT NULL")
pairs = one("""SELECT count(*) FROM (SELECT 1 FROM stock_valuation_layer l JOIN product_product p ON p.id = l.product_id
    JOIN product_template t ON t.id = p.product_tmpl_id AND t.detailed_type = 'product'
    WHERE coalesce(l.accounting_date, l.create_date) < '2026-03-30 17:00'
    GROUP BY l.product_id, l.warehouse_id HAVING abs(sum(l.quantity)) >= 0.00005 OR abs(round(sum(l.value), 2)) >= 0.01) x""")
current = env["buz.valuation.lock"]._lock_date()
print("ROW reset applied: %s | pre-cutoff pairs not 0: %s | lock now: %s" % (applied, pairs, current or "none"))
manager = env.user.has_group("buz_valuation_lock.group_lock_manager")
print("ROW user %s may set the lock: %s | may bypass it: %s" % (env.user.id, manager, env.user.has_group("buz_valuation_lock.group_lock_bypass")))
if os.environ["MODE"] == "apply":
    if not manager:
        raise SystemExit("ROW refused: user 2 is not a lock manager")
    if not applied or pairs:
        raise SystemExit("ROW refused: apply the reset first (pre-cutoff pairs must all be 0)")
    if current:
        raise SystemExit("ROW refused: a lock date is already set")
    env["buz.valuation.lock.wizard"].create({"new_date": LOCK}).action_apply()
    cr.commit()
    env.registry.signal_changes()
    print("ROW LOCKED up to %s, read back: %s" % (LOCK, env["buz.valuation.lock"]._lock_date()))
elif os.environ["MODE"] == "unlock":
    if not manager:
        raise SystemExit("ROW refused: user 2 is not a lock manager")
    if not current:
        raise SystemExit("ROW refused: no lock date is set")
    env["buz.valuation.lock.wizard"].create({"new_date": False}).action_apply()
    cr.commit()
    env.registry.signal_changes()
    print("ROW UNLOCKED (was %s), read back: %s" % (current, env["buz.valuation.lock"]._lock_date() or "none"))
else:
    cr.rollback()
PYEOF
)" || true
printf '%s\n' "$OUTPUT" | grep '^ROW' || { printf '%s\n' "$OUTPUT" | tail -20; exit 1; }
if [ "$MODE" = apply ]; then printf '%s\n' "$OUTPUT" | grep -q '^ROW LOCKED' || exit 1; fi
if [ "$MODE" = unlock ]; then printf '%s\n' "$OUTPUT" | grep -q '^ROW UNLOCKED' || exit 1; fi
