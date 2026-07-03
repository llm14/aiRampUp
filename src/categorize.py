"""
Stage 1 — Categorize bank transactions with a single Claude API call.

This is NOT an agent. It is plain code that makes ONE call to Claude. Your code
stays in control the whole time and follows a fixed script:

  1. Read a bank statement (CSV or XLSX) from disk into a list of transactions.
  2. Send those transactions to Claude in ONE request, asking it to assign a
     category to each one.
  3. Get back STRUCTURED data (validated JSON, not free text) and print a summary.

Concepts this file teaches:
  - Calling the Claude API with the official `anthropic` SDK.
  - System prompts (how you set the model's role and rules).
  - Structured outputs (forcing Claude to answer in a shape your code can trust,
    instead of parsing free-form text).

Run it:
    python src/categorize.py                 # uses the sample file, real Claude call
    python src/categorize.py --dry-run       # just parse + print, no API call (free)
    python src/categorize.py path/to/your.xlsx
"""

from __future__ import annotations

import argparse
import csv
import os
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# The model to use. claude-opus-4-8 is Anthropic's most capable model.
# For a high-volume, simple task like this you could switch to a cheaper/faster
# model — "claude-haiku-4-5" — by changing just this one line.
MODEL = "claude-opus-4-8"

# The fixed set of categories Claude must choose from. Editing this list is the
# simplest way to change how your spending gets grouped — try it.
CATEGORIES = [
    "Groceries",
    "Dining",
    "Transport",
    "Utilities",
    "Housing",
    "Shopping",
    "Entertainment",
    "Health",
    "Income",
    "Transfers",
    "Fees",
    "Other",
]


# ---------------------------------------------------------------------------
# The shape of the answer we want back from Claude.
#
# These Pydantic classes ARE the "structured output" schema. Instead of asking
# Claude for text and hoping it's parseable, we hand it this schema and the SDK
# guarantees the reply matches it — every transaction comes back with exactly
# these fields, correctly typed. This is the single biggest reliability win when
# building on LLMs.
# ---------------------------------------------------------------------------

class CategorizedTransaction(BaseModel):
    date: str
    description: str
    amount: float
    category: str  # one of CATEGORIES
    reason: str    # a short human explanation — handy for learning/debugging


class CategorizationResult(BaseModel):
    transactions: list[CategorizedTransaction]


# ---------------------------------------------------------------------------
# Step 1 — Read the statement file into plain Python data.
# This part is ordinary Python; no AI involved yet.
# ---------------------------------------------------------------------------

def load_transactions(path: Path) -> list[dict]:
    """Read a CSV or XLSX file with columns: Date, Description, Amount."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _load_csv(path)
    if suffix in (".xlsx", ".xls"):
        return _load_xlsx(path)
    raise ValueError(f"Unsupported file type: {suffix}. Use .csv or .xlsx")


def _load_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [_normalize_row(row) for row in csv.DictReader(f)]


def _load_xlsx(path: Path) -> list[dict]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = ws.iter_rows(values_only=True)
    headers = [str(h).strip() for h in next(rows)]
    result = []
    for values in rows:
        if values is None or all(v is None for v in values):
            continue
        result.append(_normalize_row(dict(zip(headers, values))))
    return result


def _normalize_row(row: dict) -> dict:
    """Accept common header spellings and coerce the amount to a float."""
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    return {
        "date": str(lower.get("date", "")).strip(),
        "description": str(lower.get("description", "")).strip(),
        "amount": float(lower.get("amount", 0) or 0),
    }


# ---------------------------------------------------------------------------
# Step 2 — Ask Claude to categorize the transactions (the AI part).
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = f"""You are a personal-finance assistant that categorizes bank \
transactions.

For EACH transaction you receive, assign exactly one category from this list:
{", ".join(CATEGORIES)}

Rules:
- Positive amounts are money coming in (usually "Income"); negative amounts are \
spending.
- Use "Transfers" for money moved to/from people or your own accounts (e.g. MBWAY, \
peer transfers) that isn't clearly a purchase.
- Use "Fees" for bank charges and commissions.
- If nothing fits, use "Other".
- Keep each "reason" to a short phrase (a few words).
Return every transaction you were given, in the same order."""


def categorize(transactions: list[dict]) -> CategorizationResult:
    # anthropic.Anthropic() automatically reads ANTHROPIC_API_KEY from the
    # environment (which load_dotenv put there from our .env file).
    from anthropic import Anthropic

    client = Anthropic()

    # Build a compact, numbered list of transactions for the prompt. Giving the
    # model clean, minimal input is a big part of prompt engineering.
    lines = [
        f"{i}. date={t['date']} | amount={t['amount']:.2f} | {t['description']}"
        for i, t in enumerate(transactions, start=1)
    ]
    user_message = "Categorize these transactions:\n" + "\n".join(lines)

    # client.messages.parse() is the structured-output helper: we pass our
    # Pydantic schema as output_format, and the SDK returns a validated object.
    response = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
        output_format=CategorizationResult,
    )
    return response.parsed_output


# ---------------------------------------------------------------------------
# Step 3 — Show the results.
# ---------------------------------------------------------------------------

def print_summary(result: CategorizationResult) -> None:
    by_category: dict[str, float] = defaultdict(float)
    for t in result.transactions:
        by_category[t.category] += t.amount

    print("\n=== Categorized transactions ===")
    for t in result.transactions:
        print(f"  {t.date}  {t.amount:>9.2f}  {t.category:<13} {t.description}")
        print(f"{'':>25}-> {t.reason}")

    print("\n=== Spending by category (negative = money out) ===")
    for category, total in sorted(by_category.items(), key=lambda kv: kv[1]):
        print(f"  {category:<15} {total:>10.2f}")

    spending = sum(v for v in by_category.values() if v < 0)
    income = sum(v for v in by_category.values() if v > 0)
    print(f"\n  Total in:  {income:>10.2f}")
    print(f"  Total out: {spending:>10.2f}")
    print(f"  Net:       {income + spending:>10.2f}")


def print_raw(transactions: list[dict]) -> None:
    print("\n=== Parsed transactions (dry run - no Claude call) ===")
    for t in transactions:
        print(f"  {t['date']}  {t['amount']:>9.2f}  {t['description']}")
    print(f"\n  {len(transactions)} transactions parsed.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    load_dotenv()  # load ANTHROPIC_API_KEY from .env into the environment

    parser = argparse.ArgumentParser(description="Categorize bank transactions with Claude.")
    parser.add_argument(
        "file",
        nargs="?",
        default="data/sample_statement.csv",
        help="Path to a CSV or XLSX bank statement (default: the sample file).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only parse and print the file; do not call Claude (free, no API key needed).",
    )
    args = parser.parse_args()

    path = Path(args.file)
    if not path.exists():
        raise SystemExit(f"File not found: {path}")

    transactions = load_transactions(path)

    if args.dry_run:
        print_raw(transactions)
        return

    if not os.getenv("ANTHROPIC_API_KEY"):
        raise SystemExit(
            "No ANTHROPIC_API_KEY found.\n"
            "  1. Copy .env.example to .env\n"
            "  2. Paste your key from https://console.anthropic.com\n"
            "Or try 'python src/categorize.py --dry-run' to test parsing without a key."
        )

    print(f"Sending {len(transactions)} transactions to {MODEL}...")
    result = categorize(transactions)
    print_summary(result)


if __name__ == "__main__":
    main()
