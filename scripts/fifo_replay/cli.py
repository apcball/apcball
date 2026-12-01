"""Command line: check, dry, apply, rollback, cutover.

dry and check only read. apply, rollback and cutover write, and refuse
production unless CONFIRM=APPLY-PROD is set.
"""
import argparse
import csv
import io
import json
import os
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from fifo_replay import db, sql
from fifo_replay.engine import replay
from fifo_replay.load import load_decisions, load_layers, load_lc_lines
from fifo_replay.model import BANGKOK
from fifo_replay.report import write_report
from fifo_replay.serialize import result_from_json, result_to_json
from fifo_replay.verify import check, control_group

FOREVER = "9999-01-01 00:00:00"
CONFIRM = "APPLY-PROD"
CUTOVER_CLOSED = (
    "cutover is closed on real databases: the live engine still reads the landed "
    "cost side table and old origin links (docs/fifo-replay-phase0-findings.md "
    "section 2)")


class Refused(Exception):
    """The command may not run; nothing was sent to the database."""


def _out_root():
    return Path(os.environ.get("FIFO_REPLAY_OUT") or "~/fifo_replay_out").expanduser()


def _month(text):
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", text) or text < "2026-04":
        raise Refused("month must be YYYY-MM from 2026-04 on, not %r" % text)
    return text


def _month_end(month):
    """UTC instant at which the Bangkok month ends."""
    year, number = (int(part) for part in month.split("-"))
    following = datetime(year + number // 12, number % 12 + 1, 1)
    return (following - BANGKOK).strftime("%Y-%m-%d %H:%M:%S")


def _guard_write(target, backup=False):
    if target is None:
        raise Refused("a command that writes needs an explicit --target")
    if target != "prod":
        return
    if os.environ.get("CONFIRM") != CONFIRM:
        raise Refused("writing to production needs CONFIRM=%s" % CONFIRM)
    if backup:
        path = os.environ.get("BACKUP_FILE") or ""
        if not path or not db.remote_file_exists(path):
            raise Refused("dump MOG_LIVE first, then set BACKUP_FILE to the dump "
                          "on mog-prod")


def _scalar(target, query):
    return db.run_sql(target, "COPY (%s) TO STDOUT;\n" % query).strip()


def _new_run(name):
    folder = _out_root() / sql._name(name)
    if folder.exists():
        raise Refused("run folder %s already exists" % folder)
    folder.mkdir(parents=True)
    return folder


def _default_name(prefix):
    return "%s-%s" % (prefix, datetime.now().strftime("%Y%m%d-%H%M%S"))


def _replay_to(target, month, end, run_name, decisions_path):
    """Extract, replay and write a run folder; return (folder, layers, result, meta).

    The replay always reads up to now, so that a month holds the same values a
    cutover would. ``end`` bounds the fingerprint that protects the apply.
    """
    started = time.time()
    folder = _new_run(run_name)
    decisions = load_decisions(decisions_path)
    tables = _scalar(target, "SELECT to_regclass('fifo_replay_orig') IS NOT NULL") == "t"
    fingerprint = _scalar(target, sql.fingerprint_sql(end))
    layer_csv = folder / "layers.csv"
    layer_csv.write_text(
        db.run_sql(target, sql.extract_layers(FOREVER, tables)), encoding="utf-8")
    lines_csv = folder / "lc_lines.csv"
    lines_csv.write_text(db.run_sql(target, sql.extract_lc_lines()), encoding="utf-8")
    names = {"product": {}, "warehouse": {}}
    for row in csv.DictReader(io.StringIO(db.run_sql(target, sql.extract_names()))):
        names[row["kind"]][int(row["id"])] = row["code"]
    precutoff = {int(line) for line in
                 db.run_sql(target, sql.precutoff_products()).split()}
    drifted = _scalar(target, sql.drift_query()).split() if tables else []
    if _scalar(target, sql.fingerprint_sql(end)) != fingerprint:
        raise Refused("layers changed while they were read, run again")

    layers = load_layers(layer_csv)
    result = replay(layers, load_lc_lines(lines_csv), decisions=decisions)
    violations = [
        "DRIFT layer %s: value changed after a replay run; review it, then set "
        "fifo_replay_orig.value for that layer" % layer_id for layer_id in drifted]
    violations += check(layers, result)
    compared, mismatches = control_group(layers, result, exclude=precutoff)
    shown = "9999-99" if end == FOREVER else month  # months this run reports on
    blocked = sum(1 for since in result.blocked.values() if since <= shown)
    meta = dict(
        month=month, target=target, fingerprint=fingerprint, until=end,
        usable=not violations, layers=len(layers),
        issues=dict(Counter(i.code for i in result.issues if i.month <= shown)),
        blocked=blocked, violations=violations[:200],
        control_group=dict(compared=compared, mismatches=len(mismatches),
                           examples=mismatches[:200]),
        seconds=round(time.time() - started, 1))
    (folder / "result.json").write_text(result_to_json(result), encoding="utf-8")
    write_report(folder / "report.xlsx", month, layers, result, names)
    (folder / "meta.json").write_text(
        json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")

    print("run folder: %s" % folder)
    print("layers %s, blocked products %s, %ss" % (
        len(layers), blocked, meta["seconds"]))
    print("issues: %s" % meta["issues"])
    print("control group: %s products compared, %s mismatches" % (
        compared, len(mismatches)))
    for line in mismatches[:20]:
        print("  " + line)
    print("verify: %s violations" % len(violations))
    for line in violations[:20]:
        print("  " + line)
    return folder, layers, result, meta


def run_dry(args):
    month = _month(args.arg)
    *_, meta = _replay_to(
        args.target or "prod", month, _month_end(month),
        args.run or _default_name("dry-" + month), args.decisions)
    return 0 if meta["usable"] else 1


def run_apply(args):
    if args.target is None:
        _guard_write(args.target)
    folder = _out_root() / sql._name(args.arg or "")
    if not (folder / "meta.json").exists():
        raise Refused("no dry run in %s" % folder)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    if not meta["usable"]:
        raise Refused("this dry run failed verification and cannot be applied")
    if meta["target"] != args.target:
        raise Refused("this dry run read %s, not %s" % (meta["target"], args.target))
    _guard_write(args.target, backup=True)
    script = sql.apply_sql(
        args.arg, meta["month"],
        result_from_json((folder / "result.json").read_text(encoding="utf-8")),
        load_layers(folder / "layers.csv"), meta["fingerprint"], meta["until"])
    (folder / "apply.sql").write_text(script, encoding="utf-8")
    print(db.run_sql(args.target, script, readonly=False))
    print("applied %s (%s) on %s; undo with: run.sh rollback %s --target %s" % (
        args.arg, meta["month"], args.target, args.arg, args.target))
    return 0


def run_rollback(args):
    script = sql.rollback_sql(args.arg or "")
    _guard_write(args.target)
    db.run_sql(args.target, script, readonly=False)
    print("rolled back %s on %s" % (args.arg, args.target))
    return 0


def run_cutover(args):
    month = _month(args.arg or "")
    if args.target is None:
        _guard_write(args.target)
    if args.target in ("prod", "uat"):
        raise Refused(CUTOVER_CLOSED)
    if os.environ.get("FREEZE_CONFIRMED") != "1":
        raise Refused("freeze stock moves, landed costs and vendor bills first, "
                      "then set FREEZE_CONFIRMED=1")
    _guard_write(args.target, backup=True)
    name = args.run or _default_name("cutover")
    folder, layers, result, meta = _replay_to(
        args.target, month, FOREVER, name, args.decisions)
    if not meta["usable"]:
        return 1
    script = sql.cutover_sql(
        name, month, result, layers, meta["fingerprint"], FOREVER,
        zero_precutoff=os.environ.get("ZERO_PRECUTOFF") == "1")
    (folder / "cutover.sql").write_text(script, encoding="utf-8")
    print(db.run_sql(args.target, script, readonly=False))
    print("cutover %s from %s on %s" % (name, month, args.target))
    return 0


def run_check(args):
    folder = _new_run(args.run or _default_name("check"))
    target = args.target or "prod"
    failed = 0
    for name, query in sql.CHECKS.items():
        try:
            output = db.run_sql(target, query + ";\n")
        except RuntimeError as error:
            failed += 1
            print("%-26s ERROR %s" % (name, error))
            continue
        (folder / (name + ".txt")).write_text(output, encoding="utf-8")
        print("%-26s %s rows" % (name, max(len(output.strip().splitlines()) - 2, 0)))
    print("outputs in %s" % folder)
    return 1 if failed else 0


COMMANDS = {"check": run_check, "dry": run_dry, "apply": run_apply,
            "rollback": run_rollback, "cutover": run_cutover}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="run.sh", description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("arg", nargs="?",
                        help="month (dry, cutover) or run name (apply, rollback)")
    parser.add_argument(
        "--target", help="prod, uat or test:<container>; dry and check default to "
        "prod, commands that write have no default")
    parser.add_argument("--run", help="name of the new run folder (dry, cutover, check)")
    parser.add_argument("--decisions", help="CSV layer_id,decision (keep or zero)")
    args = parser.parse_args(argv)
    if args.command == "dry":
        args.arg = args.arg or ""
    try:
        return COMMANDS[args.command](args)
    except (Refused, ValueError, RuntimeError) as error:
        print("refused: %s" % error)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
