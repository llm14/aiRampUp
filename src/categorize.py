"""
Stages 1-3 — Categorize bank transactions with Claude.

This is still NOT an agent. Your code controls the flow. But in Stage 3 the model
can call a TOOL (a function you provide) mid-request, so one categorization may
take a few API round-trips in a bounded loop that YOUR code drives.

  1. Read a bank statement (CSV or XLSX) into a list of transactions.
  2. Load the INSTRUCTIONS layer (instructions.md) that tells Claude how to behave.
  3. Ask Claude to categorize. Claude may call the lookup_category_rule TOOL to
     check the user's personal rules (rules.json); your code runs it and hands the
     result back. Loop until Claude returns the final STRUCTURED data.
  4. Print a summary.

Concepts this file teaches:
  - Calling the Claude API with the official `anthropic` SDK.
  - Structured outputs (forcing Claude to answer in a shape your code can trust).
  - Instructions (Stage 2): "how to behave" guidance lives in ../instructions.md.
  - Tools (Stage 3): Claude can CALL your functions. Here, lookup_category_rule
    lets Claude consult the user's personal rules (rules.json) that it could not
    otherwise know. Tools = "Claude acts", not just "Claude answers". Note that
    tools alone do NOT make an agent — your code still drives the loop.
  - MCP (Stage 4): with --store, this script becomes an MCP CLIENT of the
    finance_memory_server.py server (see that file for the server side). That
    server persists categorized runs in SQLite so spending questions can be
    answered across statements and from other MCP clients (e.g. Claude
    Desktop) — not just from this one process, the way lookup_category_rule
    was confined to it.

Run it (SAFE BY DEFAULT — no real call, no cost, unless you ask for it):
    python src/categorize.py               # MOCK: fake the model, free, no key
    python src/categorize.py --dry-run     # parse + print only, free, no key
    python src/categorize.py --real        # REAL Claude call (needs key, costs money)
    python src/categorize.py --real path/to/your.xlsx
    python src/categorize.py --store       # also persist the result (Stage 4, opt-in)

Mock vs real: they run the SAME pipeline — both read instructions.md and produce
the same structured result. The ONLY difference is that --real asks Claude to
decide the categories, while the mock substitutes dumb keyword rules. So editing
instructions.md (e.g. the category list) changes the mock's output too, for free;
only --real exercises the model's actual judgment.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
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

# The user's PERSONAL rules (Stage 3), consulted by the lookup_category_rule tool.
# These capture facts only you know (e.g. a transfer that is really rent). Editable.
RULES_PATH = Path(__file__).resolve().parent.parent / "rules.json"

# Safety cap on the tool-use loop so a misbehaving run can't loop forever.
MAX_TOOL_ITERATIONS = 10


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
# Step 2.5 — Tools (Stage 3).
# A "tool" is a function you let Claude call. You describe it with a JSON schema
# (TOOLS below); Claude decides WHEN to call it; your code runs it (run_tool) and
# returns the result. The function runs on YOUR machine, not Anthropic's.
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "lookup_category_rule",
        "description": (
            "Look up the USER'S PERSONAL categorization rule for a transaction. "
            "Personal rules capture facts only the user knows (e.g. that a "
            "particular transfer is actually rent). Prefer a returned rule over "
            "your own judgment. Returns a category name, or 'no personal rule'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "The transaction description to look up.",
                }
            },
            "required": ["description"],
        },
    }
]


def load_user_rules() -> dict[str, str]:
    """Read the user's personal rules from rules.json: {substring: category}."""
    if not RULES_PATH.exists():
        return {}
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    return {str(k).lower(): str(v) for k, v in data.items()}


def lookup_category_rule(description: str) -> str:
    """The tool's actual implementation. Runs locally, not on Anthropic's servers.

    Both the real tool-use loop and the mock call this same function, so they
    honor the user's personal rules identically.
    """
    desc = description.lower()
    for substring, category in load_user_rules().items():
        if substring in desc:
            return category
    return "no personal rule"


def run_tool(name: str, tool_input: dict) -> str:
    """Dispatch a tool call requested by Claude to the matching Python function."""
    if name == "lookup_category_rule":
        return lookup_category_rule(str(tool_input.get("description", "")))
    return f"Unknown tool: {name}"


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
    """The REAL call: Claude decides the categories, and may call our tool.

    This is the tool-use LOOP. We keep calling the API; whenever Claude asks to
    use a tool (stop_reason == "tool_use"), we run the matching Python function,
    hand the result back, and continue — until Claude returns the final
    structured answer. YOUR code drives this loop (that's why tools alone are
    not yet an agent).
    """
    # anthropic.Anthropic() automatically reads ANTHROPIC_API_KEY from the
    # environment (which load_dotenv put there from our .env file).
    from anthropic import Anthropic

    client = Anthropic()

    messages: list[dict] = [
        {"role": "user", "content": _build_user_message(transactions)}
    ]

    for _ in range(MAX_TOOL_ITERATIONS):
        # Same structured-output call as before, now WITH tool definitions.
        response = client.messages.parse(
            model=MODEL,
            max_tokens=16000,
            system=instructions,
            messages=messages,
            tools=TOOLS,
            output_format=CategorizationResult,
        )

        # Not a tool request -> this is the final structured answer. Done.
        if response.stop_reason != "tool_use":
            return response.parsed_output

        # Claude wants to call one or more tools. Record its turn verbatim, run
        # each requested tool, and return ALL results in a single user message.
        messages.append({"role": "assistant", "content": response.content})
        tool_results = []
        for block in response.content:
            if block.type == "tool_use":
                output = run_tool(block.name, block.input)
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,  # must match the tool_use block
                        "content": output,
                    }
                )
        messages.append({"role": "user", "content": tool_results})

    raise SystemExit(
        f"Tool loop did not finish within {MAX_TOOL_ITERATIONS} iterations."
    )


def categorize_mock(transactions: list[dict], instructions: str) -> CategorizationResult:
    """The MOCK: identical flow to categorize(), except dumb logic replaces the
    model's judgment. It still (a) reads the instructions layer for the allowed
    categories and (b) consults the SAME personal rules via lookup_category_rule
    that the real tool uses. The one and only thing it does NOT do is call Claude.
    """
    allowed = parse_categories(instructions)

    # keyword -> category name. Stands in for the model's world knowledge. If a
    # mapped category isn't in `allowed` (because you edited instructions.md), we
    # fall back to Other/last.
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

        # 1) Personal rule first — the SAME tool function the real loop calls.
        rule = lookup_category_rule(t["description"])
        if rule != "no personal rule":
            category, reason = rule, "(mock: personal rule)"
        # 2) Otherwise, keyword rules stand in for the model's world knowledge.
        elif t["amount"] > 0:
            category, reason = "Income", "(mock: keyword rule)"
        else:
            category, reason = fallback, "(mock: keyword rule)"
            for keyword, mapped in keyword_map.items():
                if keyword in desc:
                    category = mapped
                    break

        if category not in allowed:  # respect an edited category list
            category = fallback

        out.append(
            CategorizedTransaction(
                date=t["date"],
                description=t["description"],
                amount=t["amount"],
                category=category,
                reason=reason,
            )
        )
    return CategorizationResult(transactions=out)


# ---------------------------------------------------------------------------
# Step 3.5 — Stage 4: hand the result to the finance-memory MCP server.
#
# This is the flip side of Stage 3's tool use: there, CLAUDE called OUR
# function. Here, THIS SCRIPT calls a function living in a separate server
# process, over the MCP protocol. Concretely: launch finance_memory_server.py
# as a subprocess, speak MCP to it over its stdin/stdout (that's what "stdio
# transport" means — no host/port involved), and invoke its record_run tool.
# Only runs when --store is passed (opt-in, same "safe by default" pattern as
# --real): a bare run never writes to disk beyond what you already asked for.
# ---------------------------------------------------------------------------

async def store_run(source_file: str, result: CategorizationResult) -> None:
    """Persist a categorized run via the Stage 4 MCP server (SQLite-backed)."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server_path = Path(__file__).resolve().parent / "finance_memory_server.py"
    # sys.executable, not a bare "python": launch the server with the SAME
    # interpreter (and virtualenv) running this script.
    params = StdioServerParameters(command=sys.executable, args=[str(server_path)])

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()  # the MCP handshake, required before any tool call
            payload = [t.model_dump() for t in result.transactions]
            response = await session.call_tool(
                "record_run", {"source_file": source_file, "transactions": payload}
            )
            print(f"[STORE] {response.content[0].text}")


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
    # Independent of the mode flags above, and opt-in like --real: pass it to
    # ALSO persist the categorized result via the Stage 4 MCP server (SQLite).
    # No flag, no write to disk beyond the mock/real run's normal console output.
    parser.add_argument(
        "--store",
        action="store_true",
        help="Persist the result via the Stage 4 finance-memory MCP server. Opt-in.",
    )
    args = parser.parse_args()

    if args.store and args.dry_run:
        raise SystemExit("--store has nothing to persist with --dry-run (no categorization happens).")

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
        if args.store:
            asyncio.run(store_run(path.name, result))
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
    if args.store:
        asyncio.run(store_run(path.name, result))


if __name__ == "__main__":
    main()
