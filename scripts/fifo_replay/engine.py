"""Replay FIFO over valuation layers in document-date order.

Pure functions: layers in, new values out. Nothing here reads or writes a
database.
"""
from bisect import insort
from collections import defaultdict
from decimal import Decimal

from fifo_replay.model import CUTOFF, QTY_EPS, Lot, Result, money, month_of

ZERO = Decimal(0)


def _order(layer):
    return (layer.acc, layer.created, layer.id)


def _lkey(layer):
    """Key identifying where stock came from; layers without a move use their id."""
    return layer.move_id if layer.move_id is not None else -layer.id


class _Replay:
    def __init__(self, layers):
        self.layers = sorted(layers, key=_order)
        # (product, wh) -> [(order key, Lot)], kept oldest first
        self.queues = defaultdict(list)
        self.result = Result()

    # -- queue ------------------------------------------------------------

    def add_lot(self, layer, qty, value, root_id, lineage):
        lot = Lot(layer.id, layer.product_id, layer.wh_id, qty, value, root_id,
                  frozenset(lineage))
        insort(self.queues[(layer.product_id, layer.wh_id)], (_order(layer), lot))

    def consume(self, product_id, wh_id, qty):
        """Take ``qty`` from the oldest lots; return [(qty, value, lot)] pieces."""
        queue = self.queues[(product_id, wh_id)]
        pieces = []
        while qty > QTY_EPS and queue:
            lot = queue[0][1]
            if qty >= lot.qty - QTY_EPS:
                taken, value = lot.qty, lot.value
                queue.pop(0)
            else:
                taken = qty
                value = money(lot.value * taken / lot.qty)
                lot.qty -= taken
                lot.value -= value
            pieces.append((taken, value, lot))
            qty -= taken
        return pieces

    # -- events -----------------------------------------------------------

    def run_root(self, layer):
        self.result.values[layer.id] = layer.value
        self.add_lot(layer, layer.qty, layer.value, layer.id, {_lkey(layer)})

    def run_out(self, layer):
        pieces = self.consume(layer.product_id, layer.wh_id, -layer.qty)
        self.result.values[layer.id] = -sum((v for _, v, _ in pieces), ZERO)

    # -- driver -----------------------------------------------------------

    def run(self):
        for layer in self.layers:
            if layer.qty > 0:
                self.run_root(layer)
            else:
                self.run_out(layer)
        self.finish()
        return self.result

    def finish(self):
        result = self.result
        result.queue = [lot for key in sorted(self.queues) for _, lot in self.queues[key]]
        moves = defaultdict(lambda: [ZERO, ZERO])
        for layer in self.layers:
            if layer.id in result.values and layer.wh_id is not None:
                delta = moves[(layer.product_id, layer.wh_id, month_of(layer.acc))]
                delta[0] += layer.qty
                delta[1] += result.values[layer.id]
        running = {}
        for product_id, wh_id, month in sorted(moves):
            qty, value = running.get((product_id, wh_id), (ZERO, ZERO))
            qty += moves[(product_id, wh_id, month)][0]
            value += moves[(product_id, wh_id, month)][1]
            running[(product_id, wh_id)] = (qty, value)
            result.closing[(month, product_id, wh_id)] = (qty, value)


def replay(layers, lc_lines=None, until=None, decisions=None):
    """Return the new valuation of ``layers`` replayed from the cut-off."""
    early = [layer.id for layer in layers if layer.acc < CUTOFF]
    if early:
        raise ValueError("layers before the cut-off: %s" % early[:10])
    if until is not None:
        layers = [layer for layer in layers if layer.acc < until]
    return _Replay(layers).run()
