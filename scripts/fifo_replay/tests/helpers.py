"""Layer factories shared by the engine tests."""
from datetime import datetime
from decimal import Decimal

from fifo_replay.model import Layer

D = Decimal

_DEFAULT_MOVE = object()


def L(id, qty, value, day, kind=None, wh=1, product=1, move=_DEFAULT_MOVE, hour=3, **kw):
    """Build a layer; ``day`` is "MM-DD" of 2026, ``hour`` is UTC."""
    month, dom = (int(part) for part in day.split("-"))
    acc = datetime(2026, month, dom, hour, 0)
    qty = D(str(qty))
    kw.setdefault("created", acc)
    return Layer(
        id=id,
        product_id=product,
        wh_id=wh,
        qty=qty,
        value=D(str(value)),
        acc=acc,
        kind=kind or ("root" if qty > 0 else "out"),
        move_id=id if move is _DEFAULT_MOVE else move,
        **kw,
    )


def T(id, qty, day, wh, move, **kw):
    """Transfer leg carrying a deliberately wrong stored value."""
    return L(id, qty, 999 if qty > 0 else -1, day, kind="transfer", wh=wh, move=move, **kw)


def C(id, qty, value, day, product, mo="mo:1", **kw):
    """Component consumption; ``value`` is negative."""
    return L(id, qty, value, day, kind="consume", product=product, mo_key=mo, **kw)


def P(id, qty, value, day, product, mo="mo:1", **kw):
    """Manufacturing (or unbuild) output."""
    return L(id, qty, value, day, kind="produce", product=product, mo_key=mo, **kw)


def LC(id, value, day, wh=1, move=1, **kw):
    """Landed cost number 9 on the receipt layer 1."""
    kw.setdefault("parent_id", 1)
    return L(id, 0, value, day, kind="lc", wh=wh, move=move, lc_id=9, **kw)


# receipt -> transfer -> consume -> produce -> delivery -> landed cost -> May issue
SCENARIO = [
    L(1, 10, 100, "04-01"),
    T(2, -6, "04-02", 1, 50),
    T(3, 6, "04-02", 2, 50),
    C(4, -4, -40, "04-03", product=1, wh=2),
    P(5, 2, 55, "04-03", product=2, wh=2),
    L(6, -1, -27, "04-04", product=2, wh=2, move=60),
    LC(7, 20, "04-05"),
    L(8, -1, -10, "05-02"),
]
SCENARIO_LC_LINES = {(9, 1): D("20")}
