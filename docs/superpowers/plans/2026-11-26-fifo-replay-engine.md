# FIFO Replay Engine (Phase 0–1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Offline tool that replays FIFO from the 31/03/2026 cut-off in document-date order, reports the new valuation per month and warehouse, and can write it back with backup and rollback.

**Architecture:** A pure Python engine (no Odoo, no I/O) turns a list of valuation layers into new values, a final queue, blocked products and issues. Thin modules around it extract layers over `ssh` + `psql`, write an Excel report, and generate one-transaction apply / rollback SQL. This plan stops at a read-only April dry run on production; Phases 2–5 of the spec get their own plans.

**Tech Stack:** Python 3 (`decimal`, `unittest`, `csv`, `json`), `openpyxl`, PostgreSQL SQL, Docker `postgres:16` for SQL tests.

**Spec:** `docs/superpowers/specs/2026-11-26-fifo-replay-design.md` (read §4 and §9 before Task 1).

## Global Constraints

- All code under `scripts/fifo_replay/`. No Odoo module is created or changed.
- Quantities are never changed. Writes are limited to `value`, `unit_cost`, `remaining_qty`, `remaining_value`, `origin_remaining_qty`, `origin_remaining_value`, `origin_valuation_layer_id`, plus inserted qty-0 landed-cost layers and the tool's own `fifo_replay_*` tables.
- Cut-off: `2026-03-30 17:00:00` UTC. Layers before it are never read into the engine.
- Months are Bangkok (UTC+7) months; 31/03 folds into `2026-04`.
- `QTY_EPS = Decimal("0.0001")`; values round to `Decimal("0.01")` half-up.
- Rows with `account_move_id` or `locked IS TRUE`: value never written.
- Extraction is read-only (`default_transaction_read_only=on`). This plan never runs `apply` / `cutover` against target `prod`; both refuse `prod` unless `CONFIRM=APPLY-PROD` is set.
- Every engine run uses original values (`fifo_replay_orig` overlay) and excludes rows listed in `fifo_replay_insert`.
- Run output (CSV, JSON, xlsx) goes to `~/fifo_replay_out/`, never into the repo.
- Commit only after the user confirms (repo `CLAUDE.md` hard rule). Work on a new branch `feat/fifo-replay` cut from the branch the user names. Do not push.
- Tests: `cd scripts && python3 -m unittest discover -s fifo_replay/tests -t . -v`.

## Review Focus

1. Timestamps either side of Bangkok midnight (16:59:59 vs 17:00:00 UTC) land in the right day and month (Task 3).
2. A lot consumed in many small pieces leaves exactly 0.00 value at 0 quantity (Task 1).
3. A return whose original delivery is outside the input (pre-cutoff) keeps its stored value (Task 4).
4. Running again after an apply does not add MO deltas or landed cost twice (Task 8).
5. A back-dated layer entered between `dry` and `apply` makes `apply` refuse (Task 8).

## File Structure

| File (under `scripts/fifo_replay/`) | Responsibility |
|--|--|
| `model.py` | dataclasses, constants, `month_of`, `bangkok_day` |
| `engine.py` | event grouping, day loop, blocking, rules per kind, final state |
| `verify.py` | invariants over a `Result` |
| `load.py` | `classify`, CSV → `Layer`, decisions file |
| `sql.py` | extract / check / fingerprint / apply / rollback SQL text |
| `db.py` | run SQL on `prod`, `uat`, `test:<container>` |
| `report.py` | `Result` → xlsx |
| `serialize.py` | `Result` ↔ JSON |
| `cli.py`, `run.sh` | `check`, `dry`, `apply`, `rollback`, `cutover` |
| `tests/` | `__init__.py`, `helpers.py`, one test file per task |

`scripts/fifo_replay/__init__.py` is empty.

---

### Task 1: Model and single-warehouse FIFO

**Files:** Create `__init__.py`, `model.py`, `engine.py`, `tests/__init__.py`, `tests/helpers.py`, `tests/test_queue.py`.

**Interfaces — Produces:**

```python
# model.py
CUTOFF = datetime(2026, 3, 30, 17, 0)          # naive UTC
QTY_EPS = Decimal("0.0001"); CENT = Decimal("0.01")
KINDS = ("root", "out", "transfer", "return_in", "produce", "consume",
         "lc", "price_diff", "vacuum", "manual_value")

@dataclass(frozen=True)
class Layer:
    id: int; product_id: int; wh_id: int | None
    qty: Decimal; value: Decimal                # value = original value
    acc: datetime; created: datetime            # naive UTC
    kind: str
    move_id: int | None = None
    parent_id: int | None = None                # stock_valuation_layer_id
    lc_id: int | None = None
    origin_move_id: int | None = None           # origin_returned_move_id
    mo_key: str | None = None                   # "mo:<id>" / "ub:<id>"
    frozen: bool = False                        # has GL entry or locked
    ref: str = ""

@dataclass
class Lot:
    layer_id: int; product_id: int; wh_id: int
    qty: Decimal; value: Decimal
    root_id: int; lineage: frozenset            # move ids this stock passed through

@dataclass
class Issue:
    code: str; product_id: int; month: str
    layer_id: int | None = None; wh_id: int | None = None; detail: str = ""

@dataclass
class Insert:                                   # new qty-0 landed-cost layer
    lc_id: int; move_id: int; product_id: int; wh_id: int
    acc: datetime; value: Decimal; parent_id: int

@dataclass
class Result:
    values: dict      # layer_id -> Decimal
    queue: list       # [Lot] open at end
    inserts: list     # [Insert]
    blocked: dict     # product_id -> "YYYY-MM"
    issues: list      # [Issue]
    closing: dict     # (month, product_id, wh_id) -> (qty, value), cumulative
    nowh_value: dict  # (product_id, wh_id) -> value added to lots from rows with no warehouse
    unplaced: dict    # (product_id, wh_id) -> kept value that sits in the book but in no lot

def bangkok_day(ts: datetime) -> date
def month_of(ts: datetime) -> str               # "2026-03" folds into "2026-04"

# engine.py
def replay(layers: list[Layer], lc_lines: dict | None = None,
           until: datetime | None = None, decisions: dict | None = None) -> Result
```

```python
# tests/helpers.py
def L(id, qty, value, day, kind=None, wh=1, product=1, move=None, hour=3, **kw) -> Layer
#  day "04-05" -> datetime(2026, 4, 5, hour, 0); created defaults to acc; move defaults to id;
#  kind defaults to "root" if qty > 0, "out" if qty < 0; qty/value passed as str or int
D = Decimal
```

- [ ] **Step 1: Write the failing tests** (`tests/test_queue.py`)

```python
class TestQueue(unittest.TestCase):
    def test_out_consumes_oldest_document_date_first(self):
        r = replay([L(1, 10, 100, "04-02"), L(2, 10, 300, "04-01"), L(3, -12, -1, "04-03")])
        self.assertEqual(r.values[3], D("-320.00"))        # 10@30 + 2@10
        self.assertEqual([(l.layer_id, l.qty, l.value) for l in r.queue], [(1, D(8), D("80.00"))])

    def test_many_small_outs_leave_no_residue(self):
        r = replay([L(1, 3, 10, "04-01")] + [L(i, -1, 0, "04-02") for i in (2, 3, 4)])
        self.assertEqual(sum(r.values[i] for i in (2, 3, 4)), D("-10.00"))
        self.assertEqual(r.queue, [])
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(0), D("0.00")))

    def test_warehouses_have_separate_queues(self):
        r = replay([L(1, 5, 50, "04-01", wh=1), L(2, 5, 500, "04-01", wh=2), L(3, -5, 0, "04-02", wh=2)])
        self.assertEqual(r.values[3], D("-500.00"))

    def test_root_value_kept_and_until_excludes_later_layers(self):
        r = replay([L(1, 1, 7, "04-01"), L(2, 1, 9, "05-02")], until=datetime(2026, 4, 30, 17))
        self.assertEqual(r.values, {1: D("7.00")})

    def test_layers_before_cutoff_rejected(self):
        with self.assertRaises(ValueError):
            replay([L(1, 1, 7, "03-01")])
```

- [ ] **Step 2: Run** `cd scripts && python3 -m unittest fifo_replay.tests.test_queue -v` → FAIL (`ImportError`).
- [ ] **Step 3: Implement.** Piece value on consumption: taking the whole lot (`take >= lot.qty - QTY_EPS`) takes `lot.value`; otherwise `lot.value * take / lot.qty` rounded to `CENT`. Out layer value is minus the sum of pieces. A root lot has `root_id = layer.id`, `lineage = {move_id}`.
- [ ] **Step 4: Run** same command → 5 tests OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): FIFO core with per-warehouse queues`), after the user confirms.

---

### Task 2: Paired transfers

**Files:** Modify `engine.py`, `tests/helpers.py`; create `tests/test_transfer.py`.

**Rule:** layers sharing `move_id` with kind `transfer` form one event. Negative layers (by id) consume their warehouse queue; the pieces, in order, fill positive layers (by id). New lot lineage = union of piece lineages plus `move_id`; `root_id` = root of the largest piece by quantity.

- [ ] **Step 1: Failing tests**

```python
# helpers.py: transfer leg carrying a deliberately wrong stored value
def T(id, qty, day, wh, move, **kw):
    return L(id, qty, 999 if qty > 0 else -1, day, kind="transfer", wh=wh, move=move, **kw)

class TestTransfer(unittest.TestCase):
    def test_in_leg_equals_out_leg(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -4, "04-02", 1, 50), T(3, 4, "04-02", 2, 50)])
        self.assertEqual((r.values[2], r.values[3]), (D("-40.00"), D("40.00")))

    def test_split_in_layers_follow_lot_order_and_root(self):
        r = replay([L(1, 2, 20, "04-01"), L(2, 2, 100, "04-02"),
                    T(3, -4, "04-03", 1, 50), T(4, 2, "04-03", 2, 50), T(5, 2, "04-03", 2, 50)])
        self.assertEqual((r.values[4], r.values[5]), (D("20.00"), D("100.00")))
        self.assertEqual({l.layer_id: l.root_id for l in r.queue}, {4: 1, 5: 2})
        self.assertIn(50, r.queue[0].lineage)

    def test_unequal_quantities_block_product(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -4, "04-02", 1, 50), T(3, 3, "04-02", 2, 50)])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual(r.issues[0].code, "unbalanced_move")
        self.assertNotIn(2, r.values)
```

- [ ] **Step 2: Run** `... fifo_replay.tests.test_transfer` → FAIL.
- [ ] **Step 3: Implement** event grouping in `engine.py`.
- [ ] **Step 4: Run** all tests → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): paired transfer costing`).

---

### Task 3: Day ordering, shortage and blocking

**Files:** Modify `engine.py`; create `tests/test_blocking.py`.

**Rule:** process one Bangkok day at a time. Within a day, events are sorted by `(acc, created, min layer id)`; loop over pending events, running each that is ready, until a pass makes no progress. Then take the first stalled event that lacks stock, record issue `shortage` (detail: needed, available, `ref`), block its product from that month, drop that product's pending events, and resume. A blocked product produces no `values`, `queue` or `closing` for months ≥ the blocked month; earlier months stay.

- [ ] **Step 1: Failing tests**

```python
class TestBlocking(unittest.TestCase):
    def test_same_day_receipt_after_issue_is_not_a_shortage(self):
        r = replay([L(1, -2, 0, "04-05", hour=1), L(2, 2, 20, "04-05", hour=9)])
        self.assertEqual((r.blocked, r.values[1]), ({}, D("-20.00")))

    def test_same_day_chain_of_transfers_resolves_in_dependency_order(self):
        r = replay([T(3, -1, "04-05", 2, 61, hour=1), T(4, 1, "04-05", 3, 61, hour=1),
                    T(1, -1, "04-05", 1, 60, hour=2), T(2, 1, "04-05", 2, 60, hour=2),
                    L(5, 1, 8, "04-05", hour=13)])
        self.assertEqual((r.blocked, r.values[4]), ({}, D("8.00")))

    def test_bangkok_midnight_splits_days_and_months(self):
        issue = replace(L(1, -1, 0, "04-30"), acc=datetime(2026, 4, 30, 16, 59, 59))
        receipt = replace(L(2, 1, 5, "04-30"), acc=datetime(2026, 4, 30, 17, 0, 0))
        r = replay([issue, receipt])
        self.assertEqual(r.blocked, {1: "2026-04"})
        self.assertEqual(month_of(receipt.acc), "2026-05")
        self.assertEqual(month_of(datetime(2026, 3, 31, 2)), "2026-04")

    def test_blocked_from_month_keeps_earlier_months(self):
        r = replay([L(1, 5, 50, "04-01"), L(2, -1, 0, "04-02"), L(3, -9, 0, "05-02"), L(4, 1, 1, "06-01")])
        self.assertEqual(r.blocked, {1: "2026-05"})
        self.assertEqual(set(r.values), {1, 2})
        self.assertEqual(r.queue, [])
        self.assertEqual([k[0] for k in r.closing], ["2026-04"])

    def test_other_products_unaffected(self):
        r = replay([L(1, -1, 0, "04-02", product=1), L(2, 1, 3, "04-02", product=2)])
        self.assertEqual(set(r.values), {2})
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): day-level ordering and shortage blocking`).

---

### Task 4: Returns, manufacturing and unbuild

**Files:** Modify `engine.py`, `tests/helpers.py`; create `tests/test_derived.py`.

**Rules:**
- `return_in`: if the input holds out-kind layers of `origin_move_id`, value = `qty * Σ|new value| / Σ|qty|` of those layers. Origin absent: keep. Origin present but not processed by the end of the return's day: keep, issue `return_before_origin`. New lot: `root_id = layer.id`.
- `produce`: ready when every `consume` layer with the same `mo_key` dated on or before that day is processed. `delta = Σ(-new consume values) - Σ(-original consume values)`; `value = original + share * delta`; share = original value / Σ original produce values of the `mo_key` (quantity share when that sum is 0); rounding remainder on the highest-id produce layer. Result below 0: issue `negative_cost`, block. A consume layer of the same key on a later day: issue `late_component`, block the produced product.
- Cascade: if any component product of a `mo_key` is blocked at a month ≤ the output's month, block the output product from the output's month, issue `blocked_component`.
- A `frozen` layer with `qty != 0`: issue `frozen_qty_layer`, block.

- [ ] **Step 1: Failing tests**

```python
# helpers.py
def C(id, qty, value, day, product, mo="mo:1", **kw):   # value negative
    return L(id, qty, value, day, kind="consume", product=product, mo_key=mo, **kw)
def P(id, qty, value, day, product, mo="mo:1", **kw):
    return L(id, qty, value, day, kind="produce", product=product, mo_key=mo, **kw)

class TestDerived(unittest.TestCase):
    def test_customer_return_uses_new_cost_of_delivery(self):
        r = replay([L(1, 4, 40, "04-01"), L(2, -4, -999, "04-02", move=20),
                    L(3, 1, 250, "04-09", kind="return_in", origin_move_id=20)])
        self.assertEqual(r.values[3], D("10.00"))

    def test_return_of_precutoff_delivery_keeps_value(self):
        r = replay([L(3, 1, 250, "04-09", kind="return_in", origin_move_id=777)])
        self.assertEqual(r.values[3], D("250.00"))

    def test_produce_adds_component_delta_and_keeps_overhead(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 25, "04-02", product=2)])
        self.assertEqual(r.values[3], D("35.00"))          # 25 + (30 - 20)

    def test_two_outputs_split_delta_by_original_value(self):
        r = replay([L(1, 2, 30, "04-01"), C(2, -2, -20, "04-02", product=1),
                    P(3, 1, 15, "04-02", product=2), P(4, 1, 5, "04-02", product=3)])
        self.assertEqual((r.values[3], r.values[4]), (D("22.50"), D("7.50")))

    def test_short_component_blocks_finished_good(self):
        r = replay([C(2, -2, -20, "04-02", product=1), P(3, 1, 25, "04-02", product=2)])
        self.assertEqual(r.blocked, {1: "2026-04", 2: "2026-04"})
        self.assertIn("blocked_component", [i.code for i in r.issues])

    def test_late_component_blocks_output(self):
        r = replay([L(1, 2, 30, "04-01"), P(3, 1, 25, "04-02", product=2),
                    C(2, -2, -20, "04-03", product=1)])
        self.assertEqual(r.blocked, {2: "2026-04"})
        self.assertIn("late_component", [i.code for i in r.issues])
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): returns and manufacturing delta costing`).

---

### Task 5: Value-only layers

**Files:** Modify `engine.py`, `tests/helpers.py`; create `tests/test_value_only.py`.

`lc_lines: dict[(lc_id, move_id), Decimal]` = summed `additional_landed_cost`.

**Rules** (run after all stock events of their day; not ready until the target move is processed; target on a later day: keep value, issue `value_before_receipt`; target outside input: keep value, attach to nothing). The target move of `lc` is its `move_id`; of the others it is the parent layer's move. Every kept value that reaches no lot (these two cases and `value_unplaced`) is added to `unplaced[(product, row wh)]` when the row has a warehouse.
- `lc`: group rows by `(lc_id, move_id)`. `target_qty` = Σ positive qty of that move. Per warehouse, `share = total * open_qty_in_lineage / target_qty`, rounded. Rows of that warehouse take the share pro rata original value (remainder on last); rows of a warehouse with no open lot become 0; open stock in a warehouse with no row produces an `Insert` (parent = first row id). Each share is added to the open lots pro rata quantity. Missing `lc_lines` entry: keep value, issue `lc_no_line`, behave as `price_diff`. When total shares are below `total`, record issue `lc_consumed` with the difference in `detail`.
- `price_diff`: value kept; added pro rata quantity to open lots whose lineage holds the target move, **only lots in the row's own warehouse** (the book entry cannot move warehouse). A row with `wh_id None` adds into such lots in any warehouse and records `nowh_value`. No eligible lot: keep, issue `value_unplaced`.
- `vacuum` (negative-inventory correction written by `_run_fifo_vacuum`): its parent is an out layer that the replay already prices at full FIFO cost, so when the parent is in the input the value becomes 0, issue `vacuum_zeroed` (detail: old value). Parent outside the input: keep, behave as unplaced.
- `manual_value`: `decisions[layer_id]` is `"keep"` (behave as `price_diff`) or `"zero"` (value 0). Missing: behave as keep, issue `manual_undecided`. A manual row with no parent keeps its value and attaches to the oldest open lot of its product and warehouse.
- Frozen value rows always behave as `price_diff`.

- [ ] **Step 1: Failing tests**

```python
# helpers.py
def LC(id, value, day, wh=1, move=1):
    return L(id, 0, value, day, kind="lc", wh=wh, move=move, lc_id=9, parent_id=1)

class TestValueOnly(unittest.TestCase):
    def test_lc_only_in_stock_share(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -6, 0, "04-02"), LC(3, 50, "04-03")], {(9, 1): D(50)})
        self.assertEqual(r.values[3], D("20.00"))
        self.assertEqual(r.queue[0].value, D("60.00"))

    def test_lc_follows_transferred_stock_with_insert(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -5, "04-02", 1, 50), T(3, 5, "04-02", 2, 50),
                    LC(4, 50, "04-03")], {(9, 1): D(50)})
        self.assertEqual(r.values[4], D("25.00"))
        self.assertEqual([(i.wh_id, i.value) for i in r.inserts], [(2, D("25.00"))])
        self.assertEqual(r.closing[("2026-04", 1, 2)], (D(5), D("75.00")))

    def test_lc_after_full_consumption_is_zero(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -10, 0, "04-02"), LC(3, 50, "04-03")], {(9, 1): D(50)})
        self.assertEqual(r.values[3], D("0.00"))
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(0), D("0.00")))

    def test_price_diff_without_warehouse_spreads_and_is_recorded(self):
        r = replay([L(1, 10, 100, "04-01"),
                    L(3, 0, -30, "04-03", kind="price_diff", wh=None, move=1, parent_id=1, frozen=True)])
        self.assertEqual(r.values[3], D("-30.00"))
        self.assertEqual(r.queue[0].value, D("70.00"))
        self.assertEqual(r.nowh_value, {(1, 1): D("-30.00")})

    def test_manual_zero_and_undecided(self):
        layers = [L(1, 10, 100, "04-01"),
                  L(3, 0, 8, "04-03", kind="manual_value", move=None, parent_id=None)]
        self.assertEqual(replay(layers, decisions={3: "zero"}).values[3], D("0.00"))
        r = replay(layers)
        self.assertEqual(r.values[3], D("8.00"))
        self.assertEqual([i.code for i in r.issues], ["manual_undecided"])

    def test_vacuum_row_is_zeroed_because_parent_is_repriced(self):
        r = replay([L(1, 10, 100, "04-01"), L(2, -4, -999, "04-02", move=20),
                    L(3, 0, -12, "04-02", kind="vacuum", move=20, parent_id=2)])
        self.assertEqual((r.values[2], r.values[3]), (D("-40.00"), D("0.00")))
        self.assertEqual(r.closing[("2026-04", 1, 1)], (D(6), D("60.00")))
        self.assertIn("vacuum_zeroed", [i.code for i in r.issues])

    def test_price_diff_after_stock_left_its_warehouse_is_unplaced(self):
        r = replay([L(1, 10, 100, "04-01"), T(2, -10, "04-02", 1, 50), T(3, 10, "04-02", 2, 50),
                    L(4, 0, -30, "04-03", kind="price_diff", move=1, parent_id=1, frozen=True)])
        self.assertEqual(r.unplaced, {(1, 1): D("-30.00")})
        self.assertEqual(r.queue[0].value, D("100.00"))
        self.assertEqual(r.values[4], D("-30.00"))
```

`L(..., move=None)` must keep `None` (use a sentinel default in `L` for "move defaults to id").

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): landed cost, price difference and manual value layers`).

---

### Task 6: Invariants

**Files:** Create `verify.py`, `tests/test_verify.py`; modify `tests/helpers.py`.

**Produces:** `check(layers: list[Layer], result: Result) -> list[str]` (empty = pass) and `control_group(layers, result) -> tuple[int, list[str]]` (products compared, mismatches). Control group = products where every layer is kind `root` or `out`, all in one warehouse, and `bangkok_day(created) == bangkok_day(acc)`; the live engine consumed these in the same order, so each new `value` must be within 0.01 of the stored one. It is a test of the engine, not a data check. Messages start with a code:
- `G2` closing qty 0 with `abs(value - unplaced) > 0.01`, or qty > 0 with `value - unplaced < -0.01`
- `G3T` a transfer move whose new values do not sum to 0
- `G3M` an `mo_key` where Δ produce ≠ Δ consume (±0.01)
- `G6` per (product, wh) not blocked: Σ queue qty ≠ final closing qty, or Σ queue value ≠ final closing value + `nowh_value` − `unplaced` (±0.01)

- [ ] **Step 1: Failing tests:** `test_clean_scenario_returns_empty` (receipt → transfer → consume → produce → delivery → LC, as `SCENARIO` and `SCENARIO_LC_LINES` in `helpers.py`); `test_unplaced_value_is_not_a_violation` (scenario of Task 5's unplaced price difference); `test_detects_each_violation`, mutating the `Result` once per code and asserting that code appears; `test_replay_is_deterministic_under_input_shuffle` (`replay(shuffled) == replay(SCENARIO)` for 20 seeds).
Also `test_control_group` (one clean product counted and matching; same product with a stored out value off by 1 reports it; a product with a back-dated layer is not counted).

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): result invariants`).

---

### Task 7: Load, database access and Phase 0 checks

**Files:** Create `load.py`, `db.py`, `sql.py`, `tests/test_load.py`.

**Produces:**

```python
# load.py
def classify(row: dict, move_signs: set[int]) -> str          # one of KINDS
def load_layers(csv_path: Path) -> list[Layer]
def load_lc_lines(csv_path: Path) -> dict                     # columns cost_id, move_id, total
def load_decisions(csv_path: Path | None) -> dict             # columns layer_id, decision

# db.py
def run_sql(target: str, script: str, *, readonly: bool = True) -> str   # raises on psql error
# sql.py
def extract_layers(end_utc: str, has_replay_tables: bool) -> str   # COPY ... TO STDOUT CSV HEADER
def extract_lc_lines() -> str
def extract_names() -> str                                         # product and warehouse codes
CHECKS: dict[str, str]                                             # name -> SELECT
```

`classify`, in this order: qty 0 → `lc` if `lc_id`, else `price_diff` if `account_move_id`, else `vacuum` if `parent_qty < 0`, else `manual_value`; move has both signs → `transfer`; qty < 0 → `consume` if `raw_material_production_id` or (`unbuild_id` and `dst_usage == "production"`), else `out`; qty > 0 → `produce` if `production_id` or (`unbuild_id` and `src_usage == "production"`), else `return_in` if `origin_returned_move_id`, else `root`. `mo_key`: `mo:<production_id or raw_material_production_id>` else `ub:<unbuild_id>`. This database never sets `consume_unbuild_id`.

CSV columns from `extract_layers`: `id, product_id, wh_id, qty, value, acc, created, move_id, parent_id, parent_qty, lc_id, account_move_id, locked, ref, src_usage, dst_usage, origin_returned_move_id, production_id, raw_material_production_id, unbuild_id`. `acc` = `COALESCE(accounting_date, create_date)`; filter `>= '2026-03-30 17:00'` and `< end_utc`. `lc` lines: `stock_valuation_adjustment_lines` summed by `(cost_id, move_id)` joined to `stock_landed_cost` with `state = 'done'`.

`db.run_sql` targets: `prod` = `ssh mog-prod`, reading `db_password` from `/etc/instance1.conf` into `PGPASSWORD` on the remote side, `psql -h localhost -U odoo MOG_LIVE`; `uat` = `ssh mog-prod docker exec -i postgres psql -U root -d MOG_LIVE`; `test:<name>` = `docker exec -i <name> psql -U postgres -d postgres`. All use `-X -v ON_ERROR_STOP=1`, script on stdin. `readonly=True` must put `PGOPTIONS='-c default_transaction_read_only=on'` **inside the remote command**: as a shell assignment in the ssh command string for `prod`, as `docker exec -e PGOPTIONS=...` for `uat` and `test:`. A local `subprocess(env=...)` does not reach the remote psql. The password is never echoed, logged or passed on the local command line.

`CHECKS` names: `vacuum_layers` (qty-0 non-LC non-GL rows whose parent has qty < 0, count and value by month), `future_dated`, `year_wrong` (accounting vs create date over 180 days), `unbalanced_moves`, `mo_without_output`, `output_without_component`, `late_component`, `lc_without_line`, `value_only_by_origin` (qty-0 non-LC rows grouped by has GL, has move, and `description` prefix, so period-cost overhead is told apart from manual fixes), `precutoff_open_queue`, `transit_shapes`, `window_qty_vs_quant`, `modules_state`, `lock_dates`.

- [ ] **Step 1: Failing tests:** `test_classify` as a table of (row, move_signs, expected kind) covering: LC row; qty-0 row with GL; qty-0 row without GL; qty-0 row without GL whose parent qty is negative → `vacuum`; transfer positive leg; MO component; MO finished; unbuild consumed (`dst production`); unbuild produced (`src production`); customer return; vendor receipt; supplier→transit single sign → `root`; delivery. `test_readonly_flag_is_inside_remote_command` (patch `subprocess.run`; for `prod`, `uat` and `test:x` the argv contains `default_transaction_read_only=on` when `readonly=True` and not when `False`); `test_readonly_blocks_ddl` against a throwaway `postgres:16` container only (`run_sql("test:<name>", "CREATE TABLE fifo_x(a int)")` raises with `read-only transaction`; skipped without docker); `test_load_layers_roundtrip` from an inline CSV string (empty `wh_id` → `None`; `locked` `t` or non-empty `account_move_id` → `frozen`; `mo_key` as above).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `load.py`, `db.py`, `sql.py`.
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Smoke on prod, read-only:** first `run_sql("prod", "SHOW default_transaction_read_only;")` must print `on` (stop if not); then run every `CHECKS` entry → no error. Never send DDL or DML to `prod` or `uat` to prove read-only mode.
- [ ] **Step 6: Commit** (`feat(fifo_replay): extraction, classification and phase-0 checks`).

---

### Task 8: Apply, rollback and cutover SQL

**Files:** Modify `sql.py`; create `tests/test_apply_sql.py`.

**Produces:**

```python
def fingerprint_sql(end_utc: str) -> str
    # md5 over id, quantity, value, accounting_date, stock_move_id, warehouse_id,
    # stock_valuation_layer_id of rows with COALESCE(accounting_date, create_date) < end_utc, ordered by id
def apply_sql(run_name: str, month: str, result: Result, layers: list[Layer],
              fingerprint: str, end_utc: str) -> str
def cutover_sql(run_name: str, from_month: str, result: Result, layers: list[Layer],
                fingerprint: str, end_utc: str) -> str
def rollback_sql(run_name: str) -> str
```

Both writers are one `BEGIN … COMMIT` script that, in order: creates `fifo_replay_run`, `fifo_replay_orig`, `fifo_replay_backup`, `fifo_replay_insert` if absent; raises if `run_name` exists or the fingerprint differs; loads new values into a temp table; raises if any target has `account_move_id` or `locked IS TRUE`; inserts originals with `ON CONFLICT DO NOTHING`; copies every targeted row's writable columns to `fifo_replay_backup` under the run; updates; replaces earlier inserted LC rows of the same months; raises unless the updated row count equals the target count and `quantity` sums are unchanged. `run_name` is validated against `^[A-Za-z0-9_-]+$` before it is placed in SQL.

- `apply_sql` writes `value`, and `unit_cost = value / quantity` where quantity ≠ 0, for layers with `month_of(acc) == month`, plus that month's inserts. Layers with frozen rows are left out of the target set. Raises `ValueError` if the month has a `manual_undecided` issue.
- `cutover_sql` writes the same for every month `>= from_month`, then `remaining_qty` / `remaining_value` for all unblocked-product layers (0 unless in `result.queue`), root rows' `origin_remaining_qty` / `origin_remaining_value` = Σ open lots with that `root_id`, open non-root rows' `origin_valuation_layer_id = root_id`, and 0 origin totals on every other unblocked row. Queue writes include frozen rows (only `value` is protected). Blocked products' queue columns are untouched. Pre-cutoff `remaining_*` are zeroed only when `ZERO_PRECUTOFF=1`.

- [ ] **Step 1: Failing tests** against a throwaway container (`setUpClass`: `docker run -d --rm -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16`, wait for `pg_isready`, create a minimal `stock_valuation_layer` table with the columns above; class skipped when docker is unavailable):
  - `test_apply_writes_only_target_month` (May row unchanged)
  - `test_stale_fingerprint_aborts` (insert a back-dated April row after computing the fingerprint → script raises, no row changed)
  - `test_live_queue_writes_do_not_change_fingerprint` (update `remaining_qty` → fingerprint equal)
  - `test_rerun_after_apply_is_idempotent` (apply → extract with `has_replay_tables=True` → replay → identical `values`; second apply leaves one copy of each inserted row)
  - `test_rollback_restores_every_column_and_removes_inserts`
  - `test_frozen_row_aborts` (row becomes `locked` after the replay)
  - `test_cutover_queue_matches_book` (after cutover, Σ `remaining_value` = Σ `value` for `SCENARIO`)
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK, 0 skipped.
- [ ] **Step 5: Commit** (`feat(fifo_replay): transactional apply, cutover and rollback`).

---

### Task 9: Report and command line

**Files:** Create `report.py`, `serialize.py`, `cli.py`, `run.sh`, `tests/test_report_cli.py`.

**Produces:**

```python
def write_report(path: Path, month: str, layers: list[Layer], result: Result, names: dict) -> None
def result_to_json(result: Result) -> str          # Decimal as str, tuple keys as lists
def result_from_json(text: str) -> Result
```

`run.sh <check|dry|apply|rollback|cutover> <month|run-name> [--target prod|uat|test:x]`.

Sheets: `สรุป` (per warehouse, in spec §3.1 order: old out value, new out value, difference, old closing, new closing, blocked products); one sheet per warehouse (product code, qty, old and new closing value, old and new COGS); `ติดลบ` (product, warehouse, date, document, short qty, nearest later receipt); `ถูกหยุด`; `ให้บัญชีตรวจ` (customer returns with no origin, `manual_undecided`, `value_unplaced`, `lc_consumed`, every other issue); `รายการเปลี่ยน` (layer id, old, new), split across sheets past 1,000,000 rows.

`dry` writes `~/fifo_replay_out/<run>/{layers.csv, lc_lines.csv, result.json, report.xlsx, meta.json}` (`meta.json`: month, target, fingerprint, until, issue counts) and prints `verify.check` output; non-empty output → exit 1 and the run is marked unusable for `apply`. `apply` takes a run name and generates SQL from that folder, never recomputing. `cutover` recomputes up to now and requires `FREEZE_CONFIRMED=1`.

- [ ] **Step 1: Failing tests:** `test_report_has_sheets_and_totals` (open with openpyxl; `สรุป` difference equals Σ new − old out values of `SCENARIO`); `test_result_json_roundtrip` (`result_from_json(result_to_json(r)) == r`); `test_prod_apply_needs_confirm` (exit ≠ 0 without `CONFIRM=APPLY-PROD`, no `run_sql` call); `test_dry_never_calls_writable_sql` (patch `db.run_sql`, assert every call has `readonly=True`); `test_apply_refuses_failed_dry_run`; `test_cutover_needs_freeze_flag`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all → OK.
- [ ] **Step 5: Commit** (`feat(fifo_replay): excel report and command line`).

---

### Task 10: Phase 0 findings and April pilot dry run (read-only)

**Files:** Create `docs/fifo-replay-phase0-findings.md`.

- [ ] **Step 1:** `bash scripts/fifo_replay/run.sh check --target prod`. Record every `CHECKS` result in the findings file, with row ids for non-zero exceptions.
- [ ] **Step 2:** Find readers of `consumed_origin_splits`, `stock_valuation_layer_landed_cost` and `stock_valuation_layer_usage` (`git grep`), and decide for each whether `cutover` must write it. A "yes" stops here: report to the user before changing Task 8.
- [ ] **Step 3:** `run.sh dry 2026-04 --target prod`. Expected: exit 0, empty verify output, xlsx written. Record runtime, issue counts by code, blocked products, COGS difference per warehouse.
- [ ] **Step 4a (gate):** On the April dry run call `control_group`, leaving out products listed by `precutoff_open_queue`. Expected: more than 0 products compared, 0 mismatches. Any unexplained difference is an engine bug: stop, fix in the owning task, rerun. Record the product count.
- [ ] **Step 4b:** Hand-check `MA00040BFC10000`, `3ACA0041100`, `MCV0000E0010000`, `SP0024100`: for each, list April movements, expected FIFO cost, engine value.
- [ ] **Step 5:** Oracle: in a read-only odoo shell with rollback (pattern of `scripts/stockcard_vs_imex_compare.sh`), export `buz_stock_po_lot_report` ending lots at 30/04 for 50 products across RM01, RM02, PD01, FG10; compare lot quantities with the engine queue at 30/04; explain every quantity difference. Unexplained differences block the next phase.
- [ ] **Step 6:** Capture baselines of the four reports at 30/04 for the same products.
- [ ] **Step 7:** Write the accounting question list (filed months, manual layer groups keep or zero, customer returns with no origin, 9 pre-cutoff open layers, expected report differences from spec §9) and give it with the xlsx to the user. Commit the findings file after the user confirms.

---

## Spec coverage

§4.1 → T1, T3. §4.2 → T1, T2, T4, T5. §4.3 → T3, T4, T9. §4.4 → T8. §4.5 → T8, T9. §4.6 → T7 `modules_state`. §4.7 → T8 `ZERO_PRECUTOFF`. §5 Phase 0 → T7, T10. §5 Phase 1 → T1–T9. §6 gates 1–3 and 6 → T6, T8; gates 4–5 need applied data and belong to the Phase 3 plan (baselines captured in T10). §5 Phases 2–5 → later plans.
