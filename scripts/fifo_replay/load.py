"""Turn extracted CSV files into engine input."""
import csv
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from fifo_replay.model import Layer

STOCK_USAGES = ("internal", "transit")


def classify(row, move_signs):
    """Kind of one layer; ``move_signs`` are the quantity signs on its move."""
    qty = Decimal(row["qty"])
    if not qty:
        if row["lc_id"]:
            return "lc"
        if row["account_move_id"]:
            return "price_diff"
        if row["parent_qty"] and Decimal(row["parent_qty"]) < 0:
            return "vacuum"
        return "manual_value"
    mixed = {-1, 1} <= set(move_signs)
    if mixed and row["src_usage"] in STOCK_USAGES and row["dst_usage"] in STOCK_USAGES:
        return "transfer"
    unbuild = row["unbuild_id"]
    if qty < 0:
        if row["raw_material_production_id"] or (
                unbuild and row["dst_usage"] == "production"):
            return "consume"
        if unbuild and row["src_usage"] == "production":
            return "unproduce"  # a component receipt of the unbuild taken back
        if row["origin_returned_move_id"]:
            return "return_out"  # stock sent back: leaves at the cost it came in at
        return "out"
    if row["production_id"] or (unbuild and row["src_usage"] == "production"):
        return "produce"
    # a positive layer next to negative ones corrects that same delivery
    if row["origin_returned_move_id"] or mixed:
        return "return_in"
    return "root"


def _int(text):
    return int(text) if text else None


def _read(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def load_layers(csv_path):
    rows = _read(csv_path)
    signs = defaultdict(set)
    for row in rows:
        qty = Decimal(row["qty"])
        if row["move_id"] and qty:
            signs[row["move_id"]].add(1 if qty > 0 else -1)
    one_sided = sorted({
        int(row["move_id"]) for row in rows
        if row["move_id"] and Decimal(row["qty"])
        and row["src_usage"] in STOCK_USAGES and row["dst_usage"] in STOCK_USAGES
        and len(signs[row["move_id"]]) < 2})
    if one_sided:
        raise ValueError("transfer moves with only one leg: %s" % one_sided[:20])
    layers = []
    for row in rows:
        kind = classify(row, signs.get(row["move_id"], set()))
        origin = _int(row["origin_returned_move_id"])
        if kind == "unproduce" or (kind == "return_in" and origin is None):
            origin = _int(row["move_id"])
        order = row["production_id"] or row["raw_material_production_id"]
        mo_key = ("mo:%s" % order if order
                  else "ub:%s" % row["unbuild_id"] if row["unbuild_id"] else None)
        layers.append(Layer(
            id=int(row["id"]),
            product_id=int(row["product_id"]),
            wh_id=_int(row["wh_id"]),
            qty=Decimal(row["qty"]),
            value=Decimal(row["value"] or 0),
            acc=datetime.fromisoformat(row["acc"]),
            created=datetime.fromisoformat(row["created"]),
            kind=kind,
            move_id=_int(row["move_id"]),
            parent_id=_int(row["parent_id"]),
            lc_id=_int(row["lc_id"]),
            origin_move_id=origin,
            mo_key=mo_key,
            frozen=bool(row["account_move_id"]) or row["locked"] == "t",
            ref=row["ref"],
            src_usage=row["src_usage"],
        ))
    return layers


def load_lc_lines(csv_path):
    """{(landed cost, move): amount}; a line without an amount counts as absent."""
    return {(int(r["cost_id"]), int(r["move_id"])): Decimal(r["total"])
            for r in _read(csv_path) if r["total"]}


def load_decisions(csv_path):
    if csv_path is None:
        return {}
    decisions = {}
    for row in _read(csv_path):
        if row["decision"] not in ("keep", "zero"):
            raise ValueError("layer %s: decision must be keep or zero, not %r"
                             % (row["layer_id"], row["decision"]))
        decisions[int(row["layer_id"])] = row["decision"]
    return decisions
