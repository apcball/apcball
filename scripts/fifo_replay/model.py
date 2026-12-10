"""Data classes and constants of the FIFO replay. No Odoo, no I/O."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

CUTOFF = datetime(2026, 3, 30, 17, 0)  # naive UTC = 31/03/2026 00:00 Bangkok
BANGKOK = timedelta(hours=7)
OPENING_MONTH = "2026-04"  # 31/03 is reviewed and applied with April
QTY_EPS = Decimal("0.0001")
CENT = Decimal("0.01")
KINDS = ("root", "out", "transfer", "return_in", "return_out", "produce", "consume",
         "unproduce", "lc", "price_diff", "vacuum", "manual_value")


@dataclass(frozen=True)
class Layer:
    id: int
    product_id: int
    wh_id: int | None
    qty: Decimal
    value: Decimal  # original value
    acc: datetime  # naive UTC
    created: datetime  # naive UTC
    kind: str
    move_id: int | None = None
    parent_id: int | None = None  # stock_valuation_layer_id
    lc_id: int | None = None
    origin_move_id: int | None = None  # origin_returned_move_id
    mo_key: str | None = None  # "mo:<id>" / "ub:<id>"
    frozen: bool = False  # has a journal entry or is locked
    ref: str = ""
    src_usage: str = ""  # usage of the move source location


@dataclass
class Lot:
    layer_id: int
    product_id: int
    wh_id: int
    qty: Decimal
    value: Decimal
    root_id: int
    lineage: frozenset  # move keys this stock passed through


@dataclass
class Issue:
    code: str
    product_id: int
    month: str
    layer_id: int | None = None
    wh_id: int | None = None
    detail: str = ""


@dataclass
class Insert:
    """A new quantity-0 landed-cost layer."""
    lc_id: int
    move_id: int
    product_id: int
    wh_id: int
    acc: datetime
    value: Decimal
    parent_id: int
    month: str = ""  # month whose apply writes it


@dataclass
class Result:
    values: dict = field(default_factory=dict)  # layer_id -> Decimal
    queue: list = field(default_factory=list)  # [Lot] open at the end
    inserts: list = field(default_factory=list)  # [Insert]
    blocked: dict = field(default_factory=dict)  # product_id -> "YYYY-MM"
    issues: list = field(default_factory=list)  # [Issue]
    closing: dict = field(default_factory=dict)  # (month, product, wh) -> (qty, value)
    nowh_value: dict = field(default_factory=dict)  # (product, wh) -> value
    unplaced: dict = field(default_factory=dict)  # (product, wh) -> value
    # (month, product, wh) -> what the queue holds beyond the book in that month
    adjustments: dict = field(default_factory=dict)
    # layer_id -> month that applies it, where that is later than the layer's own
    deferred: dict = field(default_factory=dict)


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def bangkok_day(ts: datetime) -> date:
    return (ts + BANGKOK).date()


def month_of(ts: datetime) -> str:
    return max(bangkok_day(ts).strftime("%Y-%m"), OPENING_MONTH)


def apply_month(result: Result, layer: Layer) -> str:
    """Month whose apply writes ``layer``: the latest one its value depends on."""
    return result.deferred.get(layer.id, month_of(layer.acc))
