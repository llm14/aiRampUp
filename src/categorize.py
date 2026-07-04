"""
Stages 1-2 — Categorize bank transactions with Claude.

This is NOT an agent. It is plain code that makes ONE call to Claude. Your code
stays in control the whole time and follows a fixed script:

  1. Read a bank statement (CSV or XLSX) from disk into a list of transactions.
  2. Load the INSTRUCTIONS layer (instructions.md) that tells Claude how to behave.
  3. Send the transactions to Claude in ONE request and get back STRUCTURED data.
  4. Print a summary.

Concepts this file teaches:
  - Calling the Claude API with the official `anthropic` SDK.
  - Structured outputs (forcing Claude to answer in a shape your code can trust).
  - Instructions (Stage 2): the "how to behave" guidance is NOT hard-coded here.
    It lives in ../instructions.md and is sent to Claude as the system prompt.
    Edit that file to change behavior without touching any code.

Run it (SAFE BY DEFAULT — no real call, no cost, unless you ask for it):
    python src/categorize.py               # MOCK: fake the model, free, no key
    python src/categorize.py --dry-run     # parse + print only, free, no key
    python src/categorize.py --real        # REAL Claude call (needs key, costs money)
    python src/categorize.py --real path/to/your.xlsx

Mock vs real: they run the SAME pipeline — both read instructions.md and produce
the same structured result. The ONLY difference is that --real asks Claude to
decide the categories, while the mock substitutes dumb keyword rules. So editing
instructions.md (e.g. the category list) changes the mock's output too, for free;
only --real exercises the model's actual judgment.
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

# The "instructions" layer (Stage 2). The categories and rules used to live in
# this file as code; they now live in instructions.md at the project root, which
# is sent to Claude as the system prompt. Editing that text file changes behavior
# with no code change. Resolved relative to this file so it works from any dir.
INSTRUCTIONS_PATH = Path(__file__).resolve().parent.parent / "instructions.md"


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
    category: str  # one of the categories declared in instructions.md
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
# Step 2 — The instructions layer (Stage 2).
# Both the real call and the mock read this, so they behave the same way.
# ---------------------------------------------------------------------------

def load_instructions() -> str:
    """Read the instructions layer (the system prompt) from instructions.md.

    This is the heart of Stage 2: the guidance that steers Claude is DATA in a
    text file, not code. Change the file -> change the behavior.
    """
    if not INSTRUCTIONS_PATH.exists():
        raise SystemExit(f"Instructions file not found: {INSTRUCTIONS_PATH}")
    return INSTRUCTIONS_PATH.read_text(encoding="utf-8")


def parse_categories(instructions: str) -> list[str]:
    """Pull the allowed category list out of the instructions text.

    Convention: instructions.md has a line containing 'category from this list:'
    and the categories are the comma-separated words after the colon (or on the
    next non-empty line). This is what lets editing instructions.md change even
    the MOCK's behavior — the mock can only choose from the categories it finds
    here, just like the real model is told to.
    """
    lines = instructions.splitlines()
    for i, line in enumerate(lines):
        if "category from this list" in line.lower():
            after = line.split(":", 1)[1] if ":" in line else ""
            if not after.strip():  # categories are on the next non-empty line
                for nxt in lines[i + 1:]:
                    if nxt.strip():
                        after = nxt
                        break
            cats = [c.strip() for c in after.split(",") if c.strip()]
            if cats:
                return cats
    # Safety net if the convention isn't found, so the app still runs.
    return ["Income", "Other"]


# ---------------------------------------------------------------------------
# Step 3 — Turn transactions into categorized results.
# categorize()      -> the REAL Claude call
# categorize_mock() -> the same flow, but keyword rules stand in for the model
# ---------------------------------------------------------------------------

def _build_user_message(transactions: list[dict]) -> str:
    """The per-request user message. Shared shape for real and (conceptually) mock."""
    lines = [
        f"{i}. date={t['date']} | amount={t['amount']:.2f} | {t['description']}"
        for i, t in enumerate(transactions, start=1)
    ]
    return "Categorize these transactions:\n" + "\n".join(lines)


def categorize(transactions: list[dict], instructions: str) -> CategorizationResult:
    """The REAL call: Claude decides the categories."""
    # anthropic.Anthropic() automatically reads ANTHROPIC_API_KEY from the
    # environment (which load_dotenv put there from our .env file).
    from anthropic import Anthropic

    client = Anthropic()

    # client.messages.parse() is the structured-output helper: we pass our
    # Pydantic schema as output_format, and the SDK returns a validated object.
    # `system=instructions` is the instructions layer loaded from instructions.md.
    response = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=instructions,
        messages=[{"role": "user", "content": _build_user_message(transactions)}],
        output_format=CategorizationResult,
    )
    return response.parsed_output


def categorize_mock(transactions: list[dict], instructions: str) -> CategorizationResult:
    """The MOCK: identical flow to categorize(), except keyword rules replace the
    model's judgment. It still reads the instructions layer, so the categories it
    may assign come from instructions.md — edit that file and the mock changes too.
    The one and only thing it does NOT do is call Claude.
    """
    allowed = parse_categories(instructions)

    # keyword -> category name. If a mapped category isn't in `allowed` (because
    # you edited the list in instructions.md), we fall back to Other/last.
    keyword_map = {
        "continente": "Groceries", "pingo doce": "Groceries",
        "padaria": "Groceries", "mercado": "Groceries",
        "galp": "Transport", "uber": "Transport", "combustivel": "Transport",
        "edp": "Utilities", "meo": "Utilities", "vodafone": "Utilities", "agua": "Utilities",
        "netflix": "Entertainment", "spotify": "Entertainment", "cinema": "Entertainment",
        "farmacia": "Health", "hospital": "Health", "clinica": "Health",
        "amazon": "Shopping", "decathlon": "Shopping", "fnac": "Shopping", "worten": "Shopping",
        "restaurante": "Dining", "cafe": "Dining", "mcdonald": "Dining",
        "renda": "Housing", "condominio": "Housing",
        "comissao": "Fees", "taxa": "Fees",
        "mbway": "Transfers", "trf p/": "Transfers",
    }
    fallback = "Other" if "Other" in allowed else allowed[-1]

    out = []
    for t in transactions:
        desc = t["description"].lower()
        if t["amount"] > 0:
            category = "Income" if "Income" in allowed else fallback
        else:
            category = fallback
            for keyword, mapped in keyword_map.items():
                if keyword in desc:
                    category = mapped if mapped in allowed else fallback
                    break
        out.append(
            CategorizedTransaction(
                date=t["date"],
                description=t["description"],
                amount=t["amount"],
                category=category,
                reason="(mock: keyword rule)",
            )
        )
    return CategorizationResult(transactions=out)


# ---------------------------------------------------------------------------
# Step 4 — Show the results.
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
    # The three run modes are mutually exclusive. Default (no flag) = mock, so a
    # real paid call NEVER happens by accident — you must ask for it with --real.
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Only parse and print the file; no categorization. Free, no key.",
    )
    mode.add_argument(
        "--mock",
        action="store_true",
        help="Fake the model's judgment offline (this is the default). Free, no key.",
    )
    mode.add_argument(
        "--real",
        action="store_true",
        help="Make the REAL Claude API call. Needs ANTHROPIC_API_KEY and costs money.",
    )
    args = parser.parse_args()

    path = Path(args.file)
    if not path.exists():
        raise SystemExit(f"File not found: {path}")

    transactions = load_transactions(path)

    if args.dry_run:
        print_raw(transactions)
        return

    # Both mock and real read the SAME instructions layer here.
    instructions = load_instructions()
    n_categories = len(parse_categories(instructions))
    print(
        f"Loaded instructions from {INSTRUCTIONS_PATH.name} "
        f"({len(instructions)} chars, {n_categories} categories)."
    )

    # Safe by default: unless --real is passed explicitly, use the free offline
    # mock. This makes it impossible to spend money by simply forgetting a flag.
    if not args.real:
        print("[MOCK MODE] Keyword rules stand in for Claude's judgment - no call, no cost.")
        print("            Pass --real to have Claude decide the categories.\n")
        result = categorize_mock(transactions, instructions)
        print_summary(result)
        return

    if not os.getenv("ANTHROPIC_API_KEY"):
        raise SystemExit(
            "No ANTHROPIC_API_KEY found (required for --real).\n"
            "  1. Copy .env.example to .env\n"
            "  2. Paste your key from https://console.anthropic.com\n"
            "Or drop --real to use the free offline mock."
        )

    print(f"[REAL CALL] Sending {len(transactions)} transactions to {MODEL}...")
    result = categorize(transactions, instructions)
    print_summary(result)


if __name__ == "__main__":
    main()
