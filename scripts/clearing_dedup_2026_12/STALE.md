# STALE — do not run against prod as-is

`pairs.csv` / `dryrun_20261209_045705.json` were produced on 2026-12-09 ~11:57 (71 split-duplicate
"Clearing:" pairs). Since then:

- CUC pairs (20): accounting reversed the original clearings themselves (e.g. BNK5/26080051 →
  reversal BNK5/26100012), so the pair pattern no longer holds.
- Shopee pairs (3): fixed by accounting-requested JV/2610116 (see `../shopee_clearing_jv_2026_12/`).
- Still open: บุญถาวร สาขาบางนา (47 pairs, receipt RD69060326) and ถึงเจียงใหม่ (1 pair) —
  waiting for accounting to choose: cancel duplicate (this script) vs correcting JV.

Before any real run: rebuild `pairs.csv` with a fresh scan, dry-run, take a MOG_LIVE backup.
`run_dedup.py` re-validates every pair at run time and skips drifted ones, but re-scan anyway.
