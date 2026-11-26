"""Replay FIFO over valuation layers in document-date order.

Pure functions: layers in, new values out. Nothing here reads or writes a
database.
"""
from bisect import insort
from collections import defaultdict
from decimal import Decimal

from fifo_replay.model import CUTOFF, QTY_EPS, Issue, Lot, Result, money, month_of

ZERO = Decimal(0)


def _order(layer):
    return (layer.acc, layer.created, layer.id)


def _lkey(layer):
    """Key identifying where stock came from; layers without a move use their id."""
    return layer.move_id if layer.move_id is not None else -layer.id


def _group_events(layers):
    """Layers that must be priced together; ``layers`` is already in order."""
    events = {}
    for layer in layers:
        key = ("move", layer.move_id) if layer.kind == "transfer" else ("layer", layer.id)
        events.setdefault(key, []).append(layer)
    return list(events.values())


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

    def run_transfer(self, layers):
        outs = sorted((l for l in layers if l.qty < 0), key=lambda l: l.id)
        ins = sorted((l for l in layers if l.qty > 0), key=lambda l: l.id)
        gap = sum((l.qty for l in layers), ZERO)
        if abs(gap) > QTY_EPS:
            self.block(layers[0], "unbalanced_move", "move %s differs by %s"
                       % (layers[0].move_id, gap))
            return
        pieces = []
        for layer in outs:
            taken = self.consume(layer.product_id, layer.wh_id, -layer.qty)
            self.result.values[layer.id] = -sum((v for _, v, _ in taken), ZERO)
            pieces.extend([qty, value, lot] for qty, value, lot in taken)
        for layer in ins:
            self.fill(layer, pieces)

    def fill(self, layer, pieces):
        """Give an incoming transfer leg the next pieces of the outgoing legs."""
        need = layer.qty
        value = ZERO
        lineage = {layer.move_id}
        biggest, root_id = ZERO, layer.id
        while need > QTY_EPS and pieces:
            qty, piece_value, lot = pieces[0]
            if need >= qty - QTY_EPS:
                taken, taken_value = qty, piece_value
                pieces.pop(0)
            else:
                taken = need
                taken_value = money(piece_value * taken / qty)
                pieces[0][0] -= taken
                pieces[0][1] -= taken_value
            need -= taken
            value += taken_value
            lineage |= lot.lineage
            if taken > biggest:
                biggest, root_id = taken, lot.root_id
        self.result.values[layer.id] = value
        self.add_lot(layer, layer.qty, value, root_id, lineage)

    def block(self, layer, code, detail=""):
        month = month_of(layer.acc)
        self.result.issues.append(Issue(
            code, layer.product_id, month, layer.id, layer.wh_id, detail))
        current = self.result.blocked.get(layer.product_id)
        self.result.blocked[layer.product_id] = min(current or month, month)

    def is_excluded(self, product_id, month):
        blocked = self.result.blocked.get(product_id)
        return blocked is not None and month >= blocked

    # -- driver -----------------------------------------------------------

    def run(self):
        for event in _group_events(self.layers):
            first = event[0]
            if first.product_id in self.result.blocked:
                continue
            if first.kind == "transfer":
                self.run_transfer(event)
            elif first.qty > 0:
                self.run_root(first)
            else:
                self.run_out(first)
        self.finish()
        return self.result

    def finish(self):
        result = self.result
        for layer in self.layers:
            if self.is_excluded(layer.product_id, month_of(layer.acc)):
                result.values.pop(layer.id, None)
        result.queue = [
            lot for key in sorted(self.queues) if key[0] not in result.blocked
            for _, lot in self.queues[key]]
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
