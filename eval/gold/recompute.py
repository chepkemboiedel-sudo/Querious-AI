"""Recompute every gold result straight from the CSV files, independently of Querious (Issue #42).

Standard library only: this script imports nothing from ``backend/app``, runs no SQL and calls no
model. Each answerable question has its own small function below that reads the frozen CSVs with
the ``csv`` module and computes the expected result by hand. The method is written down in
``eval/gold/METHOD.md``.

    py -3.12 eval/gold/recompute.py          # check: every gold result matches (exit 1 if not)
    py -3.12 eval/gold/recompute.py --write  # rewrite the gold results (only after owner approval)

Relative dates count back from the fixed evaluation date in ``gold_set.json`` (2026-06-01):
"the last N days" is the window from the evaluation date minus N days to the evaluation date,
both ends included.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
GOLD = Path(__file__).with_name("gold_set.json")
PLACES = 6  # results are rounded to 6 decimal places before they are stored or compared


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class Data:
    """One dataset's tables, typed by hand: amounts as numbers, dates as dates, blanks as None."""

    def __init__(self, folder: Path):
        self.orders = _read(folder / "orders.csv")
        for o in self.orders:
            o["amount"] = float(o["amount"]) if o["amount"] != "" else None
            o["date"] = dt.date.fromisoformat(o["order_date"])
        self.customers = _read(folder / "customers.csv") if (folder / "customers.csv").exists() else []
        for c in self.customers:
            c["signup"] = dt.date.fromisoformat(c["signup_date"])
        self.by_id = {c["customer_id"]: c for c in self.customers}

    def customer(self, order: dict[str, Any]) -> dict[str, str]:
        return self.by_id[order["customer_id"]]


def _r(value: float) -> float:
    return round(value, PLACES)


def _avg(values: list[float]) -> float:
    return _r(sum(values) / len(values))


def _between(day: dt.date, low: str, high: str) -> bool:
    return dt.date.fromisoformat(low) <= day <= dt.date.fromisoformat(high)


def _last(day: dt.date, today: dt.date, days: int) -> bool:
    return today - dt.timedelta(days=days) <= day <= today


def _grouped(pairs, reduce: Callable[[list[Any]], Any]) -> list[list[Any]]:
    groups: dict[Any, list[Any]] = defaultdict(list)
    for key, value in pairs:
        groups[key].append(value)
    return [[*(key if isinstance(key, tuple) else (key,)), reduce(values)] for key, values in groups.items()]


def _top(rows: list[list[Any]], n: int) -> list[list[Any]]:
    return sorted(rows, key=lambda row: -row[-1])[:n]


def _month(day: dt.date) -> str:
    return day.replace(day=1).isoformat()


def _quarter(day: dt.date) -> str:
    return dt.date(day.year, 3 * ((day.month - 1) // 3) + 1, 1).isoformat()


def _total(values: list[float]) -> float:
    return _r(sum(values))


def _count(values: list[Any]) -> int:
    return len(values)


def _distinct(values: list[Any]) -> int:
    return len(set(values))


# One function per answerable question: (data, evaluation date) -> rows. Columns come from the
# question's gold plan aliases; they are listed here too so a mismatch shows clearly.
def results(d: Data, today: dt.date) -> dict[str, tuple[list[str], list[list[Any]]]]:
    O, C = d.orders, d.customers
    completed = [o for o in O if o["status"] == "completed"] if O and "status" in O[0] else []
    in_2025 = [o for o in O if o["date"].year == 2025]
    return {
        "G01": (["orders"], [[len(O)]]),
        "G02": (["total amount"], [[_total([o["amount"] for o in completed])]]),
        "G03": (["category", "total amount"], _grouped(((o["category"], o["amount"]) for o in O), _total)),
        "G04": (["month", "orders"], _grouped(((_month(o["date"]), o) for o in in_2025), _count)),
        "G05": (["city", "total amount"],
                _top(_grouped(((d.customer(o)["city"], o["amount"]) for o in O), _total), 3)),
        "G06": (["segment", "customers"], _grouped(((c["segment"], c) for c in C), _count)),
        "G07": (["city", "customers"],
                _grouped(((d.customer(o)["city"], o["customer_id"]) for o in in_2025), _distinct)),
        "G08": (["active customers"], [[_distinct([o["customer_id"] for o in O if _last(o["date"], today, 90)])]]),
        "G09": (["average amount"],
                [[_avg([o["amount"] for o in O if _between(o["date"], "2026-01-01", "2026-03-31")])]]),
        "G10": (["orders"], [[len([o for o in O if o["status"] in ("cancelled", "refunded")])]]),
        "G11": (["orders"], [[len([o for o in O if _last(o["date"], today, 30)])]]),
        "G12": (["orders"], [[len([o for o in O if o["date"].year == 2024])]]),
        "G13": (["segment", "category", "total amount"],
                _grouped((((d.customer(o)["segment"], o["category"]), o["amount"]) for o in O), _total)),
        "G21": (["customers"], [[len(C)]]),
        "G22": (["average amount"], [[_avg([o["amount"] for o in O])]]),
        "G23": (["largest amount"], [[max(o["amount"] for o in O)]]),
        "G24": (["smallest amount"], [[min(o["amount"] for o in completed)]]),
        "G25": (["status", "orders"], _grouped(((o["status"], o) for o in O), _count)),
        "G26": (["quarter", "total amount"],
                _grouped(((_quarter(o["date"]), o["amount"]) for o in completed if o["date"].year == 2025), _total)),
        "G27": (["customers"], [[len([c for c in C if _between(c["signup"], "2025-07-01", "2025-12-31")])]]),
        "G28": (["orders"], [[len([o for o in O if _between(o["date"], "2025-10-01", "2025-12-31")])]]),
        "G29": (["orders"], [[len([o for o in O if _between(o["date"], "2025-12-01", "2026-01-31")])]]),
        "G30": (["customer_name", "total amount"],
                _top(_grouped(((d.customer(o)["customer_name"], o["amount"]) for o in completed), _total), 5)),
        "G31": (["category", "average amount"], _top(_grouped(((o["category"], o["amount"]) for o in O), _avg), 1)),
        "G32": (["customers"], [[_distinct([o["customer_id"] for o in O if o["category"] == "Electronics"])]]),
        "G33": (["city", "total amount"], _grouped(((d.customer(o)["city"], o["amount"]) for o in completed), _total)),
        "G34": (["segment", "active customers"],
                _grouped(((d.customer(o)["segment"], o["customer_id"]) for o in O if _last(o["date"], today, 90)),
                         _distinct)),
        "G35": (["orders"], [[len([o for o in O if o["amount"] > 300])]]),
        "G36": (["month", "average amount"],
                _grouped(((_month(o["date"]), o["amount"]) for o in O if o["date"].year == 2026), _avg)),
        "G37": (["orders"], [[len([o for o in O if o["status"] == "refunded" and o["date"].year == 2026])]]),
        "G38": (["total amount"], [[_total([o["amount"] for o in O if _last(o["date"], today, 7)])]]),
    }


def fixture_results(name: str, d: Data) -> dict[str, tuple[list[str], list[list[Any]]]]:
    if name == "null_amounts":  # G44: blank amounts are left out of the sum, as SQL SUM does
        return {"G44": (["total amount"], [[_total([o["amount"] for o in d.orders if o["amount"] is not None])]])}
    return {}


def sha256(path: Path) -> str:
    """The file's SHA-256 with line endings normalised to LF, so a Windows checkout (CRLF) and CI
    (LF) give the same frozen hash; any change to the content still changes it."""
    return "sha256:" + hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def compute(gold: dict[str, Any]) -> dict[str, tuple[list[str], list[list[Any]]]]:
    today = dt.date.fromisoformat(gold["evaluation_date"])
    computed: dict[str, tuple[list[str], list[list[Any]]]] = {}
    for name, dataset in gold["datasets"].items():
        folder = ROOT / dataset["path"]
        for file, digest in dataset["files"].items():
            if sha256(folder / file) != digest:
                raise SystemExit(f"{name}/{file} is not the frozen version ({digest}).")
        data = Data(folder)
        computed.update(results(data, today) if name == "sample" else fixture_results(name, data))
    return computed


def _canonical(columns: list[str], rows: list[list[Any]], ordered: bool) -> dict[str, Any]:
    rows = [[_r(v) if isinstance(v, float) else v for v in row] for row in rows]
    return {"columns": columns, "rows": rows if ordered else sorted(rows, key=lambda r: json.dumps(r))}


def main(argv: list[str]) -> int:
    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    computed = compute(gold)
    problems = []
    for q in gold["questions"]:
        if "gold_plan" not in q or "truncated" in q["gold_result"]:
            continue  # unsupported, ambiguous and scripted questions, and the truncation case, have no rows
        if q["id"] not in computed:
            problems.append(f"{q['id']}: no independent computation")
            continue
        expected = _canonical(*computed[q["id"]], q["gold_result"].get("ordered", False))
        if "--write" in argv:
            q["gold_result"].update(expected)
        elif {k: q["gold_result"][k] for k in ("columns", "rows")} != expected:
            problems.append(f"{q['id']}: gold {q['gold_result']['rows']} != recomputed {expected['rows']}")
    if "--write" in argv:
        GOLD.write_text(json.dumps(gold, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for problem in problems:
        print(problem)
    print("recompute: OK" if not problems else f"recompute: {len(problems)} mismatch(es)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
