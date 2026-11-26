"""Replay results as JSON, so that apply uses exactly what was reviewed."""
import json
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from fifo_replay.model import Insert, Issue, Lot, Result

_PAIR_VALUES = ("nowh_value", "unplaced", "adjustments")


def _plain(value):
    if isinstance(value, (Decimal, datetime)):
        return str(value)
    if isinstance(value, frozenset):
        return sorted(value)
    raise TypeError(type(value))


def result_to_json(result):
    data = dict(
        values=result.values,
        queue=[asdict(lot) for lot in result.queue],
        inserts=[asdict(row) for row in result.inserts],
        blocked=result.blocked,
        issues=[asdict(issue) for issue in result.issues],
        deferred=result.deferred,
        closing=[[key, value] for key, value in result.closing.items()],
    )
    for name in _PAIR_VALUES:
        data[name] = [[key, value] for key, value in getattr(result, name).items()]
    return json.dumps(data, default=_plain)


def result_from_json(text):
    data = json.loads(text)
    return Result(
        values={int(k): Decimal(v) for k, v in data["values"].items()},
        queue=[Lot(**dict(lot, qty=Decimal(lot["qty"]), value=Decimal(lot["value"]),
                          lineage=frozenset(lot["lineage"])))
               for lot in data["queue"]],
        inserts=[Insert(**dict(row, acc=datetime.fromisoformat(row["acc"]),
                               value=Decimal(row["value"])))
                 for row in data["inserts"]],
        blocked={int(k): v for k, v in data["blocked"].items()},
        issues=[Issue(**issue) for issue in data["issues"]],
        deferred={int(k): v for k, v in data["deferred"].items()},
        closing={tuple(k): (Decimal(q), Decimal(v)) for k, (q, v) in data["closing"]},
        **{name: {tuple(k): Decimal(v) for k, v in data[name]} for name in _PAIR_VALUES},
    )
