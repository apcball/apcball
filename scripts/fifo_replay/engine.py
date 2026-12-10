"""Replay FIFO over valuation layers in document-date order.

Pure functions: layers in, new values out. Nothing here reads or writes a
database.
"""
from bisect import insort
from collections import defaultdict
from decimal import Decimal

from fifo_replay.model import (
    CENT, CUTOFF, QTY_EPS, Insert, Issue, Lot, Result, bangkok_day, money, month_of)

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
        if layer.kind == "transfer" and layer.qty:
            key = ("move", layer.move_id)
        elif layer.kind == "lc" and not layer.frozen:
            key = ("lc", layer.lc_id, layer.move_id)
        else:
            key = ("layer", layer.id)
        events.setdefault(key, []).append(layer)
    return list(events.values())


def _split(total, weights):
    """Share ``total`` over ``weights`` in cents; the last takes the remainder."""
    if not sum(weights):
        weights = [Decimal(1)] * len(weights)
    parts = [money(total * w / sum(weights)) for w in weights]
    parts[-1] = total - sum(parts[:-1], ZERO)
    return parts


class _Replay:
    def __init__(self, layers, lc_lines, decisions):
        self.layers = sorted(layers, key=_order)
        self.lc_lines = lc_lines
        self.decisions = decisions
        self.by_id = {layer.id: layer for layer in self.layers}
        self.receipts = defaultdict(list)  # move_id -> incoming layers
        # (product, wh) -> [(order key, Lot)], kept oldest first
        self.queues = defaultdict(list)
        self.result = Result()
        self.month = None  # month of the day being replayed
        self.deliveries = defaultdict(list)  # move_id -> issuing layers
        self.components = defaultdict(list)  # mo_key -> consume layers, corrections
        self.outputs = defaultdict(list)  # mo_key -> produce layers, by id
        self.taken_back = defaultdict(Decimal)  # move_id -> unbuild receipt qty undone
        self.unbuilt = {}  # mo_key -> {produce layer id: value}
        for layer in self.layers:
            if layer.qty > 0:
                self.receipts[layer.move_id].append(layer)
            if layer.kind in ("out", "consume") and layer.qty < 0:
                self.deliveries[layer.move_id].append(layer)
            if layer.kind == "consume":
                self.components[layer.mo_key].append(layer)
            elif layer.kind == "produce":
                self.outputs[layer.mo_key].append(layer)
            elif layer.kind == "unproduce":
                self.taken_back[layer.move_id] -= layer.qty
        consumption = {l.move_id for rows in self.components.values() for l in rows}
        for layer in self.layers:
            # quantity given back on a component move lowers the order's cost
            if (layer.kind == "return_in" and layer.mo_key
                    and layer.origin_move_id in consumption):
                self.components[layer.mo_key].append(layer)
        for outputs in self.outputs.values():
            outputs.sort(key=lambda l: l.id)

    # -- queue ------------------------------------------------------------

    def add_lot(self, layer, qty, value, root_id, lineage):
        lot = Lot(layer.id, layer.product_id, layer.wh_id, qty, value, root_id,
                  frozenset(lineage))
        insort(self.queues[(layer.product_id, layer.wh_id)], (_order(layer), lot))

    def consume(self, product_id, wh_id, qty, prefer=None):
        """Take ``qty`` from the oldest lots; return [(qty, value, lot)] pieces.

        Lots whose lineage holds a key of ``prefer`` go first (stock that came in
        by the move being returned), the oldest lots cover the rest.
        """
        queue = self.queues[(product_id, wh_id)]
        pieces = []
        for only_preferred in ((True, False) if prefer else (False,)):
            i = 0
            while qty > QTY_EPS and i < len(queue):
                lot = queue[i][1]
                if only_preferred and not lot.lineage & prefer:
                    i += 1
                    continue
                if qty >= lot.qty - QTY_EPS:
                    taken, value = lot.qty, lot.value
                    queue.pop(i)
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

    def run_return_out(self, layer):
        """Stock sent back leaves at the cost of the receipt's own lots.

        The lots that came from that receipt are taken out of the queue first, at
        the value they carry, so the queue and the book stay equal; the oldest
        lots only cover what the receipt no longer holds. Without a receipt in
        this replay it is an ordinary issue.
        """
        origins = [o for o in self.receipts.get(layer.origin_move_id, [])
                   if o.product_id == layer.product_id and o.wh_id == layer.wh_id]
        if not origins or not all(o.id in self.result.values for o in origins):
            if origins:
                self.report(layer, "return_before_origin",
                            "origin move %s" % layer.origin_move_id)
            self.run_out(layer)
            return
        keys = frozenset(_lkey(o) for o in origins)
        pieces = self.consume(layer.product_id, layer.wh_id, -layer.qty, keys)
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
            prefer = (frozenset({layer.origin_move_id})
                      if layer.origin_move_id is not None else None)
            taken = self.consume(layer.product_id, layer.wh_id, -layer.qty, prefer)
            self.result.values[layer.id] = -sum((v for _, v, _ in taken), ZERO)
            pieces.extend([qty, value, lot] for qty, value, lot in taken)
        for layer in ins:
            self.fill(layer, pieces)

    def run_in_place(self, event):
        """Price a transfer that moved no available stock at its stored value."""
        outs = sorted((l for l in event if l.qty < 0), key=lambda l: l.id)
        ins = [l for l in event if l.qty > 0]
        for layer in ins:
            self.result.values[layer.id] = layer.value
        parts = _split(-sum((l.value for l in ins), ZERO), [l.qty for l in outs])
        self.result.values.update((l.id, part) for l, part in zip(outs, parts))
        self.report(outs[0], "transfer_without_stock", "move %s" % outs[0].move_id)

    def apply_with_latest(self, event):
        """Legs of one transfer are written together, in the later leg's month."""
        latest = max(month_of(layer.acc) for layer in event)
        self.result.deferred.update(
            (layer.id, latest) for layer in event if month_of(layer.acc) < latest)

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

    def run_return(self, layer):
        origins = self.deliveries.get(layer.origin_move_id, [])
        value = layer.value
        if origins:
            if all(o.id in self.result.values for o in origins):
                cost = sum((abs(self.result.values[o.id]) for o in origins), ZERO)
                value = money(layer.qty * cost / sum(abs(o.qty) for o in origins))
            else:
                self.report(layer, "return_before_origin",
                            "origin move %s" % layer.origin_move_id)
        self.result.values[layer.id] = value
        self.add_lot(layer, layer.qty, value, layer.id, {_lkey(layer)})

    def component_blocked(self, layer):
        """A component of this output is blocked in the output's month or before."""
        month = month_of(layer.acc)
        return any(self.is_excluded(c.product_id, month)
                   for c in self.components.get(layer.mo_key, []))

    def run_produce(self, layer):
        components = self.components.get(layer.mo_key, [])
        if self.component_blocked(layer):
            self.block(layer, "blocked_component", layer.mo_key)
            return
        day = bangkok_day(layer.acc)
        late = [c.id for c in components if bangkok_day(c.acc) > day]
        if late:
            self.block(layer, "late_component", "%s layers %s" % (layer.mo_key, late[:5]))
            return
        if any(c.id not in self.result.values for c in components):
            self.block(layer, "unresolved_component", layer.mo_key)
            return
        if layer.mo_key.startswith("ub:") and components:
            value = self.unbuild_values(layer, components)[layer.id]
        else:
            value = layer.value + self.share_of_delta(layer, components)
        if value < 0:
            self.block(layer, "negative_cost", "%s value %s" % (layer.mo_key, value))
            return
        self.result.values[layer.id] = value
        self.add_lot(layer, layer.qty, value, layer.id, {_lkey(layer)})

    def share_of_delta(self, layer, components):
        """Part of the change in component cost that this output carries."""
        delta = sum((c.value - self.result.values[c.id] for c in components), ZERO)
        outputs = self.outputs[layer.mo_key]
        weights = [o.value for o in outputs]
        if not sum(weights):
            weights = [o.qty for o in outputs]
        return _split(delta, weights)[outputs.index(layer)]

    def kept_share(self, outputs):
        """Per output, the part of its move's quantity that was not taken back."""
        made = defaultdict(Decimal)
        for output in outputs:
            made[output.move_id] += output.qty
        return [max(ZERO, made[o.move_id] - self.taken_back.get(o.move_id, ZERO))
                / made[o.move_id] for o in outputs]

    def unbuild_values(self, layer, components):
        """Values of the components an unbuild gives, by produce layer id.

        What stays in stock carries exactly the new value of what was unbuilt,
        shared by the stored values (a component stored at zero stays at zero).
        A receipt taken back on its own move leaves at the value it came in at,
        so it carries nothing. With no stored value to share by, the stored
        values are kept and the difference is reported.
        """
        if layer.mo_key not in self.unbuilt:
            outputs = self.outputs[layer.mo_key]
            parent = -sum((self.result.values[c.id] for c in components), ZERO)
            kept = self.kept_share(outputs)
            weights = [o.value * share for o, share in zip(outputs, kept)]
            total = sum(weights, ZERO)
            if total <= 0:
                values = [o.value for o in outputs]
                if abs(parent) > CENT:
                    self.report(layer, "unbuild_unbalanced",
                                "%s unbuilt %s, nothing to share it by"
                                % (layer.mo_key, parent))
            else:
                values = [money(o.value * parent / total) for o in outputs]
                whole = [i for i, share in enumerate(kept) if share == 1]
                if whole:
                    biggest = max(whole, key=lambda i: (weights[i], -outputs[i].id))
                    values[biggest] += parent - sum(
                        (money(v * share) for v, share in zip(values, kept)), ZERO)
            self.unbuilt[layer.mo_key] = {o.id: v for o, v in zip(outputs, values)}
        return self.unbuilt[layer.mo_key]

    def report(self, layer, code, detail=""):
        self.result.issues.append(Issue(
            code, layer.product_id, month_of(layer.acc), layer.id, layer.wh_id, detail))

    def block(self, layer, code, detail=""):
        month = month_of(layer.acc)
        self.report(layer, code, detail)
        current = self.result.blocked.get(layer.product_id)
        self.result.blocked[layer.product_id] = min(current or month, month)

    def is_excluded(self, product_id, month):
        blocked = self.result.blocked.get(product_id)
        return blocked is not None and month >= blocked

    # -- value-only layers --------------------------------------------------

    def open_lots(self, product_id, key=None, wh_id=None):
        """Open lots of a product, oldest first, optionally by origin and warehouse."""
        found = []
        for (product, wh), queue in sorted(self.queues.items()):
            if product != product_id or wh_id not in (None, wh):
                continue
            found.extend(
                (order, lot) for order, lot in queue
                if key is None or key in lot.lineage)
        return [lot for _, lot in sorted(found, key=lambda item: item[0])]

    def adjust(self, layer, wh_id, amount, month=None):
        """Record that the queue holds ``amount`` more than the book."""
        key = (month or month_of(layer.acc), layer.product_id, wh_id)
        self.result.adjustments[key] = self.result.adjustments.get(key, ZERO) + amount

    def delivered(self, layer, wh_id, amount):
        """Book against queue when value reaches the lots of ``wh_id`` today."""
        if layer.wh_id is None:  # never in a warehouse's book
            key = (layer.product_id, wh_id)
            self.result.nowh_value[key] = self.result.nowh_value.get(key, ZERO) + amount
            self.adjust(layer, wh_id, amount, self.month)
        elif month_of(layer.acc) != self.month:  # booked before the stock arrived
            self.adjust(layer, wh_id, -amount)
            self.adjust(layer, wh_id, amount, self.month)

    def unplaced(self, layer):
        """The layer keeps its value but no lot can carry it."""
        if layer.wh_id is None:
            return
        key = (layer.product_id, layer.wh_id)
        self.result.unplaced[key] = self.result.unplaced.get(key, ZERO) + layer.value
        self.adjust(layer, layer.wh_id, -layer.value)

    def add_to_lots(self, lots, value):
        for lot, part in zip(lots, _split(value, [lot.qty for lot in lots])):
            lot.value += part
            yield lot, part

    def target_of(self, layer):
        """(lineage key, target layers) of a value row, or None without a target."""
        if layer.parent_id is not None:
            parent = self.by_id.get(layer.parent_id)
            return (_lkey(parent), [parent]) if parent else (None, [])
        if layer.kind == "lc":
            if layer.move_id is None:
                return None, []
            return layer.move_id, self.receipts.get(layer.move_id, [])
        return None

    def arrival_day(self, layer):
        """Day the target of a value row arrives, or None when it needs none."""
        if layer.kind == "vacuum" and not layer.frozen:
            return None
        if layer.kind == "lc" and not layer.frozen and (
                layer.lc_id, layer.move_id) in self.lc_lines:
            targets = self.receipts.get(layer.move_id, [])
        else:
            targets = (self.target_of(layer) or (None, []))[1]
        if not targets:
            return None
        return min(bangkok_day(t.acc) for t in targets)

    def keep_value(self, layer):
        """Keep a row's value and carry it on the open lots it belongs to."""
        self.result.values[layer.id] = layer.value
        target = self.target_of(layer)
        if target is None:  # manual row without a parent: oldest lot of its warehouse
            lots = self.open_lots(layer.product_id, wh_id=layer.wh_id)[:1]
        else:
            key, targets = target
            if not targets:  # the target is not part of this replay
                self.unplaced(layer)
                return
            lots = self.open_lots(layer.product_id, key, layer.wh_id)
        if not lots:
            self.report(layer, "value_unplaced", str(layer.value))
            self.unplaced(layer)
            return
        for lot, part in self.add_to_lots(lots, layer.value):
            self.delivered(layer, lot.wh_id, part)

    def run_landed_cost(self, rows):
        """Re-price one landed cost on the share of its target still in stock."""
        first = rows[0]
        total = self.lc_lines.get((first.lc_id, first.move_id))
        if total is None or any(row.wh_id is None for row in rows):
            for row in rows:
                self.report(row, "lc_no_line")
                self.keep_value(row)
            return
        targets = self.receipts.get(first.move_id, [])
        if not targets:
            for row in rows:
                self.result.values[row.id] = row.value
                self.unplaced(row)
            return
        stock = defaultdict(list)  # wh -> lots of the target still open
        for lot in self.open_lots(first.product_id, first.move_id):
            stock[lot.wh_id].append(lot)
        open_qty = {wh: sum(lot.qty for lot in lots) for wh, lots in stock.items()}
        target_qty = sum(t.qty for t in targets)
        in_stock = sum(open_qty.values(), ZERO)
        whole = max(target_qty, in_stock)
        shares = {wh: money(total * open_qty[wh] / whole) for wh in sorted(open_qty)}
        if shares and in_stock >= target_qty - QTY_EPS:
            last = max(shares)
            shares[last] = total - sum(v for wh, v in shares.items() if wh != last)
        by_wh = defaultdict(list)
        for row in sorted(rows, key=lambda r: r.id):
            by_wh[row.wh_id].append(row)
        for wh in sorted(set(by_wh) | set(shares)):
            share = shares.get(wh, money(ZERO))
            if wh in by_wh:
                parts = _split(share, [row.value for row in by_wh[wh]])
                self.result.values.update(
                    (row.id, part) for row, part in zip(by_wh[wh], parts))
            else:
                self.result.inserts.append(Insert(
                    first.lc_id, first.move_id, first.product_id, wh, first.acc,
                    share, min(row.id for row in rows), self.month))
            if wh in stock:
                list(self.add_to_lots(stock[wh], share))
                self.delivered(first, wh, share)
        dropped = total - sum(shares.values(), ZERO)
        if dropped > CENT:
            self.report(first, "lc_consumed", str(dropped))

    def run_value(self, rows):
        layer = rows[0]
        if layer.frozen or layer.kind == "price_diff":
            self.keep_value(layer)
        elif layer.kind == "lc":
            self.run_landed_cost(rows)
        elif layer.kind == "vacuum":
            if layer.parent_id in self.by_id:
                self.result.values[layer.id] = money(ZERO)
                self.report(layer, "vacuum_zeroed", str(layer.value))
            else:
                self.result.values[layer.id] = layer.value
                self.unplaced(layer)
        else:
            decision = self.decisions.get(layer.id)
            if decision == "zero":
                self.result.values[layer.id] = money(ZERO)
                return
            if decision != "keep":
                self.report(layer, "manual_undecided", str(layer.value))
            self.keep_value(layer)

    # -- readiness ---------------------------------------------------------

    def available(self, product_id, wh_id):
        return sum((lot.qty for _, lot in self.queues[(product_id, wh_id)]), ZERO)

    def shortfall(self, event):
        """(layer, needed, available) when a queue cannot serve the event."""
        if any(layer.frozen for layer in event):
            return None  # let it run so that it is reported
        needed = {}
        for layer in event:
            if layer.qty < 0:
                key = (layer.product_id, layer.wh_id)
                first, total = needed.get(key, (layer, ZERO))
                needed[key] = (first, total - layer.qty)
        if event[0].kind == "transfer" and abs(sum(l.qty for l in event)) > QTY_EPS:
            return None  # unbalanced: let it run so that it is reported
        for key, (layer, total) in needed.items():
            have = self.available(*key)
            if total > have + QTY_EPS:
                return layer, total, have
        return None

    def waits(self, event):
        """True while a cost this event is derived from is still to be computed."""
        layer = event[0]
        day = bangkok_day(layer.acc)
        if layer.kind == "return_in":
            sources = self.deliveries.get(layer.origin_move_id, [])
        elif layer.kind in ("return_out", "unproduce"):
            sources = [o for o in self.receipts.get(layer.origin_move_id, [])
                       if o.product_id == layer.product_id and o.wh_id == layer.wh_id]
        elif layer.kind == "produce":
            if self.component_blocked(layer):
                return False
            sources = self.components.get(layer.mo_key, [])
        else:
            return False
        if any(bangkok_day(c.acc) > day for c in sources):
            return False
        return any(c.id not in self.result.values
                   and c.product_id not in self.result.blocked for c in sources)

    def execute(self, event):
        first = event[0]
        frozen = next((layer for layer in event if layer.frozen), None)
        if frozen:
            self.block(frozen, "frozen_qty_layer")
        elif first.kind == "transfer":
            self.apply_with_latest(event)
            self.run_transfer(event)
        elif first.kind in ("return_out", "unproduce"):
            self.run_return_out(first)
        elif first.qty < 0:
            self.run_out(first)
        elif first.kind == "return_in":
            self.run_return(first)
        elif first.kind == "produce":
            self.run_produce(first)
        else:
            self.run_root(first)

    def return_feeding_its_origin(self, pending, short):
        """A waiting return whose own origin is short of the returned stock."""
        lacking = {(layer.id, layer.product_id, layer.wh_id) for layer, _, _ in short}
        for event in pending:
            layer = event[0]
            if layer.kind == "return_in" and any(
                    (o.id, layer.product_id, layer.wh_id) in lacking
                    for o in self.deliveries.get(layer.origin_move_id, [])):
                return event
        return None

    def cancelling_transfers(self, pending):
        """Waiting transfers of one product that net to zero in every warehouse.

        A move inside a warehouse, or a transfer returned the same day: no
        warehouse ends up negative although none holds the stock to move.
        """
        by_product = defaultdict(list)
        for event in pending:
            if event[0].kind == "transfer" and not any(l.frozen for l in event):
                by_product[event[0].product_id].append(event)
        for events in by_product.values():
            net = defaultdict(Decimal)
            for event in events:
                for layer in event:
                    net[layer.wh_id] += layer.qty
            if all(abs(qty) <= QTY_EPS for qty in net.values()):
                return events
        return []

    def unstick(self, pending):
        """Nothing in the day can run: block the product that lacks stock.

        A product with a return or output still waiting may be short only
        because of that wait, so other short products are blamed first.
        """
        short = [s for s in (self.shortfall(event) for event in pending) if s]
        if not short:
            self.execute(pending[0])  # circular dependency: price it as it is
            return
        cancelling = self.cancelling_transfers(pending)
        if cancelling:
            for event in cancelling:
                self.apply_with_latest(event)
                self.run_in_place(event)
            return
        circle = self.return_feeding_its_origin(pending, short)
        if circle:
            self.execute(circle)
            return
        waiting = {e[0].product_id for e in pending if self.waits(e)}
        layer, needed, have = next(
            (s for s in short if s[0].product_id not in waiting), short[0])
        self.block(layer, "shortage", "need %s, available %s, %s"
                   % (needed, have, layer.ref))

    # -- driver -----------------------------------------------------------

    def run_day(self, pending):
        while pending:
            stalled = []
            for event in pending:
                if event[0].product_id in self.result.blocked:
                    continue
                if self.waits(event) or self.shortfall(event):
                    stalled.append(event)
                else:
                    self.execute(event)
            if len(stalled) == len(pending):
                self.unstick(stalled)
                # an event that was forced through is done
                stalled = [e for e in stalled if e[0].id not in self.result.values]
            pending = stalled

    def run(self):
        events = _group_events(self.layers)
        later = defaultdict(list)  # arrival day -> value rows waiting for their stock
        days = defaultdict(list)
        for event in events:
            days[bangkok_day(event[0].acc)].append(event)
        for day in sorted(days):
            day_events = days[day]
            self.month = month_of(day_events[0][0].acc)
            self.run_day([e for e in day_events if e[0].qty])
            values = []
            for event in day_events:
                if not event[0].qty:
                    arrival = self.arrival_day(event[0])
                    if arrival and arrival > day:
                        self.report(event[0], "value_before_receipt")
                        later[arrival].append(event)
                    else:
                        values.append(event)
            for event in later.pop(day, []) + values:  # value-only rows close the day
                if event[0].product_id not in self.result.blocked:
                    self.run_value(event)
                    self.result.deferred.update(
                        (row.id, self.month) for row in event
                        if month_of(row.acc) < self.month)
        self.cascade()
        self.finish()
        return self.result

    def cascade(self):
        """Block outputs whose component was blocked after they were priced."""
        changed = True
        while changed:
            changed = False
            for outputs in self.outputs.values():
                for layer in outputs:
                    month = month_of(layer.acc)
                    if (not self.is_excluded(layer.product_id, month)
                            and self.component_blocked(layer)):
                        self.block(layer, "blocked_component", layer.mo_key)
                        changed = True

    def finish(self):
        result = self.result
        for layer in self.layers:
            if self.is_excluded(layer.product_id, month_of(layer.acc)):
                result.values.pop(layer.id, None)
        result.inserts = [
            row for row in result.inserts
            if not self.is_excluded(row.product_id, month_of(row.acc))]
        result.queue = [
            lot for key in sorted(self.queues) if key[0] not in result.blocked
            for _, lot in self.queues[key]]
        moves = defaultdict(lambda: [ZERO, ZERO])
        for layer in self.layers:
            if layer.id in result.values and layer.wh_id is not None:
                delta = moves[(layer.product_id, layer.wh_id, month_of(layer.acc))]
                delta[0] += layer.qty
                delta[1] += result.values[layer.id]
        for row in result.inserts:
            moves[(row.product_id, row.wh_id, month_of(row.acc))][1] += row.value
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
    return _Replay(layers, lc_lines or {}, decisions or {}).run()
