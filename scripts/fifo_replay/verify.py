"""Invariants a replay result must satisfy, and the engine control group."""
from collections import defaultdict
from decimal import Decimal

from fifo_replay.model import CENT, QTY_EPS, bangkok_day, month_of

ZERO = Decimal(0)


def _excluded(result, product_id, month):
    blocked = result.blocked.get(product_id)
    return blocked is not None and month >= blocked


def _stock_value(result):
    """Yield (month, product, wh, qty, queue value expected from the book)."""
    months = defaultdict(set)
    for month, product, wh in list(result.closing) + list(result.adjustments):
        if not _excluded(result, product, month):
            months[(product, wh)].add(month)
    for (product, wh), active in sorted(months.items()):
        qty, book, adjustment = ZERO, ZERO, ZERO
        for month in sorted(active):
            qty, book = result.closing.get((month, product, wh), (qty, book))
            adjustment += result.adjustments.get((month, product, wh), ZERO)
            yield month, product, wh, qty, book + adjustment


def _check_closing(result):
    final = {}
    for month, product, wh, qty, value in _stock_value(result):
        final[(product, wh)] = (qty, value)
        if abs(qty) <= QTY_EPS and abs(value) > CENT:
            yield "G2 %s product %s wh %s: no stock but value %s" % (month, product, wh, value)
        elif qty > QTY_EPS and value < -CENT:
            yield "G2 %s product %s wh %s: qty %s with value %s" % (
                month, product, wh, qty, value)
    queue = defaultdict(lambda: [ZERO, ZERO])
    for lot in result.queue:
        queue[(lot.product_id, lot.wh_id)][0] += lot.qty
        queue[(lot.product_id, lot.wh_id)][1] += lot.value
    for key in sorted(set(final) | set(queue)):
        if key[0] in result.blocked:
            continue
        qty, value = final.get(key, (ZERO, ZERO))
        held_qty, held_value = queue.get(key, (ZERO, ZERO))
        if abs(held_qty - qty) > QTY_EPS or abs(held_value - value) > CENT:
            yield "G6 product %s wh %s: queue %s / %s, book %s / %s" % (
                key + (held_qty, held_value, qty, value))


def _check_transfers(layers, result):
    moves = defaultdict(list)
    for layer in layers:
        if layer.kind == "transfer" and layer.qty:
            moves[layer.move_id].append(layer)
    for move_id, legs in sorted(moves.items()):
        if all(leg.id in result.values for leg in legs):
            total = sum(result.values[leg.id] for leg in legs)
            if total:
                yield "G3T move %s: legs sum to %s" % (move_id, total)


def _check_manufacturing(layers, result):
    orders = defaultdict(lambda: ([], []))  # mo_key -> (consumed, produced)
    consumption = {l.move_id for l in layers if l.kind == "consume"}
    for layer in layers:
        if layer.kind in ("consume", "produce"):
            orders[layer.mo_key][layer.kind == "produce"].append(layer)
        elif (layer.kind == "return_in" and layer.mo_key
              and layer.origin_move_id in consumption):
            orders[layer.mo_key][0].append(layer)
    taken_back = defaultdict(Decimal)
    for layer in layers:
        if layer.kind == "unproduce":
            taken_back[layer.move_id] -= layer.qty
    for key, (consumed, produced) in sorted(orders.items()):
        if not produced or any(l.id not in result.values for l in consumed + produced):
            continue
        if key.startswith("ub:") and consumed:
            made = defaultdict(Decimal)
            for layer in produced:
                made[layer.move_id] += layer.qty
            kept = [max(ZERO, made[l.move_id] - taken_back[l.move_id]) / made[l.move_id]
                    for l in produced]
            if sum((l.value * share for l, share in zip(produced, kept)), ZERO) <= 0:
                continue  # nothing to share by: reported as unbuild_unbalanced
            unbuilt = -sum((result.values[l.id] for l in consumed), ZERO)
            stays = sum((result.values[l.id] * share
                         for l, share in zip(produced, kept)), ZERO)
            if abs(stays - unbuilt) > CENT * len(produced):
                yield "G3U %s: components keep %s, unbuilt %s" % (key, stays, unbuilt)
            continue
        out = sum((l.value - result.values[l.id] for l in consumed), ZERO)
        into = sum((result.values[l.id] - l.value for l in produced), ZERO)
        if abs(into - out) > CENT:
            yield "G3M %s: outputs changed %s, components changed %s" % (key, into, out)


def check(layers, result):
    """Return the violations of ``result``; an empty list means it passes."""
    return (list(_check_closing(result))
            + list(_check_transfers(layers, result))
            + list(_check_manufacturing(layers, result)))


def _out_of_order(rows):
    ids = [r.id for r in sorted(rows, key=lambda r: (r.created, r.id))]
    return ids != sorted(ids)


def control_group(layers, result, exclude=()):
    """Compare new and stored values where nothing should have changed.

    Products with only receipts and issues, in one warehouse, none back-dated
    or entered out of order: the live engine should have consumed them in the
    same order as the replay, so a difference is an engine bug or a stored value
    that was never repriced, and has to be explained.
    Returns (products compared, mismatches).
    """
    products = defaultdict(list)
    for layer in layers:
        products[layer.product_id].append(layer)
    compared, mismatches = 0, []
    for product, rows in sorted(products.items()):
        if (product in exclude or product in result.blocked
                or len({r.wh_id for r in rows}) != 1
                or any(r.kind not in ("root", "out")
                       or bangkok_day(r.created) != bangkok_day(r.acc) for r in rows)
                or _out_of_order(rows)):
            continue
        priced = [r for r in rows if r.id in result.values]
        if not priced:
            continue
        compared += 1
        mismatches.extend(
            "product %s layer %s %s: stored %s, replay %s" % (
                product, r.id, month_of(r.acc), r.value, result.values[r.id])
            for r in priced if abs(result.values[r.id] - r.value) > CENT)
    return compared, mismatches
