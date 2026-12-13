"""Write the two small synthetic evaluation fixtures (Issue #42; POLICY D-3).

Standard library only, deterministic (no randomness, no real data). Run from the repository root:

    py -3.12 eval/gold/fixtures/make_fixtures.py

- ``null_amounts/orders.csv``: 12 fictional orders, 3 with a blank amount (the null case, G44).
- ``many_orders/orders.csv``: 6,000 fictional orders, more than the 5,000-row limit (the
  truncation case, G45).

The files are committed and their SHA-256 hashes are frozen in ``gold_set.json``; rerunning this
script must reproduce them exactly.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

HERE = Path(__file__).parent
CATEGORIES = ("Books", "Garden", "Home", "Toys")


def null_amounts() -> str:
    lines = ["order_id,order_date,category,amount"]
    for i in range(12):
        day = dt.date(2026, 1, 5) + dt.timedelta(days=9 * i)
        amount = "" if i in (2, 6, 9) else f"{20 + 7.25 * i:.2f}"
        lines.append(f"{5001 + i},{day.isoformat()},{CATEGORIES[i % 4]},{amount}")
    return "\n".join(lines) + "\n"


def many_orders() -> str:
    lines = ["order_id,order_date,category,amount"]
    for i in range(6000):
        day = dt.date(2025, 1, 1) + dt.timedelta(days=i % 500)
        lines.append(f"{100001 + i},{day.isoformat()},{CATEGORIES[i % 4]},{(i % 97) + 0.5:.2f}")
    return "\n".join(lines) + "\n"


def main() -> None:
    for folder, text in (("null_amounts", null_amounts()), ("many_orders", many_orders())):
        target = HERE / folder / "orders.csv"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(text.encode("utf-8"))


if __name__ == "__main__":
    main()
