"""The database side of the lock: the safety net under the Python checks.

It sees every write, including raw SQL from modules and scripts. A script that
has to write inside the locked period on purpose says so in its own transaction:

    SET LOCAL buz.valuation_lock_bypass = 'on';

No Odoo imports, so the same SQL can be tried on a throwaway database.
"""

PARAM = "buz_valuation_lock.lock_date"
BYPASS_SETTING = "buz.valuation_lock_bypass"
TIMEZONE = "Asia/Bangkok"

# table -> (date column, other columns that are frozen on a locked "done" row)
DOCUMENTS = {
    "stock_move": ("date", (
        "state", "product_id", "product_uom", "product_uom_qty", "quantity",
        "location_id", "location_dest_id")),
    "stock_move_line": ("date", (
        "state", "product_id", "product_uom_id", "quantity", "location_id",
        "location_dest_id", "lot_id")),
    "stock_picking": ("date_done", ("state",)),
    "mrp_production": ("date_finished", ("state",)),
    "stock_landed_cost": ("date", ("state",)),
}
LAYER_TABLE = "stock_valuation_layer"

_FUNCTIONS = """
CREATE OR REPLACE FUNCTION buz_vlock_date() RETURNS date
LANGUAGE plpgsql STABLE AS $f$
DECLARE setting text;
BEGIN
    SELECT value INTO setting FROM ir_config_parameter WHERE key = '%(param)s';
    IF setting IS NULL OR btrim(setting) = '' THEN
        RETURN NULL;
    END IF;
    RETURN btrim(setting)::date;
END $f$;

-- the local calendar day of a stored (UTC) timestamp or of a plain date
CREATE OR REPLACE FUNCTION buz_vlock_day(stamp text) RETURNS date
LANGUAGE sql STABLE AS $f$
    SELECT CASE
        WHEN stamp IS NULL THEN NULL
        WHEN length(stamp) = 10 THEN stamp::date
        ELSE ((stamp::timestamp AT TIME ZONE 'UTC') AT TIME ZONE '%(tz)s')::date
    END
$f$;

CREATE OR REPLACE FUNCTION buz_vlock_open() RETURNS boolean
LANGUAGE sql STABLE AS $f$
    SELECT COALESCE(current_setting('%(bypass)s', true), '') = 'on'
$f$;

CREATE OR REPLACE FUNCTION buz_vlock_refuse(source text, row_id integer, day date,
                                            locked date) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
    RAISE EXCEPTION 'VALUATION_LOCK: ช่วงถึงวันที่ %% ถูกล็อก แก้ สร้าง หรือย้ายรายการวันที่ %% ไม่ได้ (%% id %%)',
        locked, day, source, row_id;
END $f$;

CREATE OR REPLACE FUNCTION buz_vlock_layer() RETURNS trigger
LANGUAGE plpgsql AS $f$
DECLARE
    locked date;
    old_day date;
    new_day date;
    same_transaction boolean := false;
BEGIN
    IF NOT buz_vlock_open() THEN
        locked := buz_vlock_date();
    END IF;
    IF locked IS NULL THEN
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END IF;
    IF TG_OP <> 'INSERT' THEN
        old_day := buz_vlock_day(COALESCE(OLD.accounting_date, OLD.create_date)::text);
        same_transaction := COALESCE(
            OLD.create_date = (transaction_timestamp() AT TIME ZONE 'UTC'), false);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_day := buz_vlock_day(COALESCE(
            NEW.accounting_date, NEW.create_date,
            transaction_timestamp() AT TIME ZONE 'UTC')::text);
    END IF;

    IF TG_OP = 'INSERT' THEN
        -- Odoo's negative stock correction is dated like the issue it corrects.
        -- Refusing it would block today's receipts.
        IF new_day <= locked AND NOT (
                COALESCE(NEW.quantity, 0) = 0
                AND NEW.stock_landed_cost_id IS NULL
                AND NEW.account_move_line_id IS NULL
                AND EXISTS (SELECT 1 FROM stock_valuation_layer issue
                             WHERE issue.id = NEW.stock_valuation_layer_id
                               AND issue.quantity < 0
                               AND issue.stock_move_id = NEW.stock_move_id)) THEN
            PERFORM buz_vlock_refuse(TG_TABLE_NAME::text, NEW.id, new_day, locked);
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF old_day <= locked AND NOT same_transaction THEN
            PERFORM buz_vlock_refuse(TG_TABLE_NAME::text, OLD.id, old_day, locked);
        END IF;
        RETURN OLD;
    END IF;

    IF NEW.accounting_date IS DISTINCT FROM OLD.accounting_date THEN
        IF new_day <= locked THEN
            PERFORM buz_vlock_refuse(TG_TABLE_NAME::text, NEW.id, new_day, locked);
        END IF;
        IF old_day <= locked AND NOT same_transaction THEN
            PERFORM buz_vlock_refuse(TG_TABLE_NAME::text, OLD.id, old_day, locked);
        END IF;
    END IF;
    -- the queue columns (remaining_*, origin_*) stay free: every issue today
    -- takes from old receipts
    IF old_day <= locked AND NOT same_transaction AND (
            NEW.quantity IS DISTINCT FROM OLD.quantity
            OR NEW.value IS DISTINCT FROM OLD.value
            OR NEW.unit_cost IS DISTINCT FROM OLD.unit_cost
            OR NEW.product_id IS DISTINCT FROM OLD.product_id
            OR NEW.company_id IS DISTINCT FROM OLD.company_id
            OR NEW.stock_move_id IS DISTINCT FROM OLD.stock_move_id
            OR (OLD.warehouse_id IS NOT NULL
                AND NEW.warehouse_id IS DISTINCT FROM OLD.warehouse_id)) THEN
        PERFORM buz_vlock_refuse(TG_TABLE_NAME::text, OLD.id, old_day, locked);
    END IF;
    RETURN NEW;
END $f$;

-- Documents: only "done" rows matter. Arguments: date column, frozen columns.
CREATE OR REPLACE FUNCTION buz_vlock_document() RETURNS trigger
LANGUAGE plpgsql AS $f$
DECLARE
    locked date;
    before jsonb;
    after jsonb;
    was_done boolean := false;
    is_done boolean := false;
    old_day date;
    new_day date;
    moved boolean := false;
    changed boolean := false;
    same_transaction boolean := false;
    position integer;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        before := to_jsonb(OLD);
        was_done := COALESCE(before ->> 'state' = 'done', false);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        after := to_jsonb(NEW);
        is_done := COALESCE(after ->> 'state' = 'done', false);
    END IF;
    IF (was_done OR is_done) AND NOT buz_vlock_open() THEN
        locked := buz_vlock_date();
    END IF;
    IF locked IS NOT NULL THEN
        IF TG_OP <> 'INSERT' THEN
            old_day := buz_vlock_day(before ->> TG_ARGV[0]);
            same_transaction := COALESCE(
                (before ->> 'create_date')::timestamp
                = (transaction_timestamp() AT TIME ZONE 'UTC'), false);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            new_day := buz_vlock_day(after ->> TG_ARGV[0]);
        END IF;
        IF TG_OP = 'UPDATE' THEN
            moved := (after ->> TG_ARGV[0]) IS DISTINCT FROM (before ->> TG_ARGV[0]);
            FOR position IN 1 .. TG_NARGS - 1 LOOP
                changed := changed OR (after ->> TG_ARGV[position])
                    IS DISTINCT FROM (before ->> TG_ARGV[position]);
            END LOOP;
        END IF;
        -- becoming done in the locked period, or re-dated into it
        IF is_done AND (NOT was_done OR moved) AND new_day <= locked THEN
            PERFORM buz_vlock_refuse(
                TG_TABLE_NAME::text, (after ->> 'id')::integer, new_day, locked);
        END IF;
        -- a done row of the locked period: moved out, altered or deleted
        IF was_done AND old_day <= locked AND NOT same_transaction
                AND (TG_OP = 'DELETE' OR moved OR changed) THEN
            PERFORM buz_vlock_refuse(
                TG_TABLE_NAME::text, (before ->> 'id')::integer, old_day, locked);
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $f$;
"""


def functions_sql():
    return _FUNCTIONS % {"param": PARAM, "tz": TIMEZONE, "bypass": BYPASS_SETTING}


def layer_trigger_sql():
    return (
        "DROP TRIGGER IF EXISTS buz_vlock ON %(table)s;\n"
        "CREATE TRIGGER buz_vlock BEFORE INSERT OR UPDATE OR DELETE ON %(table)s\n"
        "    FOR EACH ROW EXECUTE FUNCTION buz_vlock_layer();\n"
    ) % {"table": LAYER_TABLE}


def document_trigger_sql(table):
    date_column, frozen = DOCUMENTS[table]
    columns = ", ".join((date_column,) + frozen)
    arguments = ", ".join("'%s'" % name for name in (date_column,) + frozen)
    return (
        "DROP TRIGGER IF EXISTS buz_vlock ON %(table)s;\n"
        "CREATE TRIGGER buz_vlock BEFORE INSERT OR DELETE OR UPDATE OF %(columns)s\n"
        "    ON %(table)s FOR EACH ROW EXECUTE FUNCTION buz_vlock_document(%(args)s);\n"
    ) % {"table": table, "columns": columns, "args": arguments}


def install_sql():
    return functions_sql() + layer_trigger_sql() + "".join(
        document_trigger_sql(table) for table in DOCUMENTS)


def uninstall_sql():
    statements = [
        "DROP TRIGGER IF EXISTS buz_vlock ON %s;" % table
        for table in [LAYER_TABLE] + list(DOCUMENTS)]
    statements += [
        "DROP FUNCTION IF EXISTS %s;" % name for name in (
            "buz_vlock_layer()", "buz_vlock_document()",
            "buz_vlock_refuse(text, integer, date, date)", "buz_vlock_open()",
            "buz_vlock_day(text)", "buz_vlock_date()")]
    return "\n".join(statements)
