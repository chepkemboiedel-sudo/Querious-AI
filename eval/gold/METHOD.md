# Gold set: how it was made and checked (Issue #42, TMP-33)

The gold set is the fixed, owner-labelled list of questions the MVP is measured against (US-13, SDD §7.2). It lives in `gold_set.json`. Nothing in the app reads it, and it is never used to tune prompts or plans (POLICY E-4).

## Datasets: frozen and synthetic (POLICY D-3)

| Name | Files | Use |
|---|---|---|
| `sample` (`sample-v1`) | `backend/app/pipeline/sample_data/customers.csv`, `orders.csv` | The app's two-table sample: 20 fictional customers and 80 fictional orders from 2025-01-17 to 2026-05-28. |
| `null_amounts` (`null-amounts-v1`) | `fixtures/null_amounts/orders.csv` | 12 fictional orders, 3 with a blank amount (G44). |
| `many_orders` (`many-orders-v1`) | `fixtures/many_orders/orders.csv` | 6,000 fictional orders, more than the 5,000-row limit (G45). |

- Each file's SHA-256 is recorded in `gold_set.json`, computed with line endings normalised to LF, so a Windows (CRLF) and a CI (LF) checkout give the same hash. `backend/tests/test_gold_set.py` fails if any file changes, so the sample stays frozen.
- The two fixtures are written by `fixtures/make_fixtures.py`, which is deterministic and uses no randomness and no real data. The test checks that it reproduces them exactly.
- The owner decided that the sample stays unchanged. The blank-value and truncation cases use these separate small files. The correction-limit case (G46) uses a scripted mock provider, not the real model.

## Evaluation date

The evaluation date is fixed at **2026-06-01**. "The last N days" means the window from 2026-06-01 minus N days to 2026-06-01, with both ends included. For example, the 90-day "active customer" window runs from 2026-03-03. The compiler resolves relative dates the same way, and the evaluation runner (#7) passes this date in as "today".

## Labels and expected answers (OD-3)

- AiDev drafted the candidates. The owner approved every label and expected answer in the Issue #42 comments:
  - G01–G20 on 2026-12-12; G12's expected answer was changed to "0 (empty-result warning)".
  - G21–G46 on 2026-12-13.
- The set has 46 questions: 34 answerable (including the three fixture and scripted cases), 5 ambiguous and 7 unsupported.
- The cases include:
  - missing column (G14, G19);
  - date boundary (G04, G09, G26–G29, G36);
  - null (G44);
  - join multiplication (G07);
  - empty result (G12);
  - truncation (G45);
  - correction limit (G46).
- Answerable questions have a `gold_plan` (the plan format, IR v1), a `gold_result` and a `risk_class`. Ambiguous and unsupported questions have no plan and no result, only the expected behaviour.
- `risk_class` is the class the fixed risk policy (`risk-policy-v1`) gives the gold plan. The owner approved them as the gold classes on 2026-12-13 (option (a), recorded on #42). Because they equal the policy's own output, the harness uses them only to group checks by risk class and reports no agreement figure.

## How the expected answers were checked independently of Querious

1. **Independent recomputation.** `recompute.py` uses only the Python standard library. It imports nothing from `backend/app`, runs no SQL and calls no model; a test checks its imports. For each answerable question it has a small function that reads the CSV files with the `csv` module and computes the result by hand:
   - counts and distinct counts are Python `len`/`set`;
   - sums and averages are Python arithmetic;
   - date filters compare `datetime.date` values;
   - joins are a dictionary lookup on `customer_id`;
   - blank amounts are left out of a sum, as SQL `SUM` does.

   Results are rounded to 6 decimal places, and rows are sorted unless the question asks for an order (top N). `py -3.12 eval/gold/recompute.py` exits 1 if any stored gold result differs.
2. **Owner check.** The owner checked G01–G42's expected answers against the sample CSVs independently before approving (Issue #42 comments).
3. **Consistency with the plans.** `test_gold_set.py` also runs each gold plan through the validator, compiler and read-only executor on its frozen dataset at the evaluation date, and checks that the result equals the recomputed gold result. This checks the plans, not the gold: the gold comes from step 1.

## Changing the set

Changing the set needs the owner's approval of the question, label and expected answer (OD-3). After an approved change, run `py -3.12 eval/gold/recompute.py --write` to rewrite the gold results, then review the diff of `gold_set.json`.
