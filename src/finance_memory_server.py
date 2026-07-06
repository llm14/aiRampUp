"""
Stage 4 — The finance-memory MCP server.

Everything through Stage 3 lived INSIDE categorize.py: functions like
lookup_category_rule() could only ever be called by that one script, in that
one process, and remembered nothing between runs.

This file is a different kind of thing: a standalone MCP SERVER. It exposes
TOOLS (record_run, spending_summary, list_runs) over the Model Context
Protocol, backed by persistent storage (SQLite). Any MCP CLIENT can connect to
it and use those same tools — categorize.py is one such client (see
store_run() there), but so could Claude Desktop, or any other MCP-aware app,
all sharing the same finance_memory.db. That reuse-across-processes is the
entire point of MCP; a plain Python function can't offer it.

Concepts this file teaches:
  - An MCP SERVER: a process that advertises tools via the protocol instead of
    exposing plain functions. Built here with FastMCP, the official SDK's
    decorator-based API (`@mcp.tool()` turns a typed Python function into a
    protocol-visible tool, schema included) — no manual JSON-RPC plumbing.
  - STDIO transport: this server communicates over stdin/stdout, not a network
    port. Its client launches it as a subprocess. Nothing here is reachable
    over a network — that's a deliberate simplicity choice for a local tool.
  - Statefulness: unlike Stage 3's tool, this server has real persistent state
    (SQLite) that outlives any single process, which is what makes "answer
    spending questions across statements" possible at all.

Run it directly to sanity-check the schema/tools without a client:
    python src/finance_memory_server.py
(It will sit waiting for an MCP client to speak to it over stdio — that's
correct; use Ctrl+C to stop. Normally a client launches it for you, as
categorize.py's --store flag does.)
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

# The persistent store. One file, no server process, no container — see the
# design discussion for why SQLite fits a single-user local tool like this.
# Resolved relative to this file so it works no matter the working directory.
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "finance_memory.db"

mcp = FastMCP("finance-memory")


# ---------------------------------------------------------------------------
# Storage — plain sqlite3 (stdlib), no ORM. The schema is small enough that
# raw SQL stays more readable than an abstraction over it.
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    """Open the database, creating the schema on first use."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            run_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL REFERENCES runs(id),
            date TEXT NOT NULL,
            description TEXT NOT NULL,
            amount REAL NOT NULL,
            category TEXT NOT NULL,
            reason TEXT
        )
        """
    )
    return conn


# ---------------------------------------------------------------------------
# Tools. Each @mcp.tool() function's type hints and docstring become the
# schema and description an MCP client sees when it asks this server "what
# can you do?" — that discovery is part of the protocol, not something we
# write by hand.
# ---------------------------------------------------------------------------

class TransactionIn(BaseModel):
    """One already-categorized transaction, as produced by categorize.py."""
    date: str
    description: str
    amount: float
    category: str
    reason: str = ""


@mcp.tool()
def record_run(source_file: str, transactions: list[TransactionIn]) -> str:
    """Persist one categorized statement run so it can be queried later,
    across statements and across processes."""
    conn = _connect()
    try:
        run_at = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO runs (source_file, run_at) VALUES (?, ?)",
            (source_file, run_at),
        )
        run_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO transactions (run_id, date, description, amount, category, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (run_id, t.date, t.description, t.amount, t.category, t.reason)
                for t in transactions
            ],
        )
        conn.commit()
        return f"stored run {run_id} ({len(transactions)} transactions) from {source_file}"
    finally:
        conn.close()


@mcp.tool()
def spending_summary(
    category: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Total spending by category across ALL stored runs, optionally filtered
    by category and/or a date range (dates as stored, e.g. YYYY-MM-DD)."""
    conn = _connect()
    try:
        clauses = []
        params: list = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if start_date:
            clauses.append("date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("date <= ?")
            params.append(end_date)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        rows = conn.execute(
            f"""
            SELECT category, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count
            FROM transactions
            {where}
            GROUP BY category
            ORDER BY total
            """,
            params,
        ).fetchall()

        by_category = [
            {"category": r[0], "total": r[1], "count": r[2]} for r in rows
        ]
        return {
            "filters": {"category": category, "start_date": start_date, "end_date": end_date},
            "by_category": by_category,
            "total_in": round(sum(r["total"] for r in by_category if r["total"] > 0), 2),
            "total_out": round(sum(r["total"] for r in by_category if r["total"] < 0), 2),
        }
    finally:
        conn.close()


@mcp.tool()
def list_runs() -> list[dict]:
    """List every stored run: source file, when it was stored, and how many
    transactions it contains."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT r.id, r.source_file, r.run_at, COUNT(t.id) AS n
            FROM runs r
            LEFT JOIN transactions t ON t.run_id = r.id
            GROUP BY r.id
            ORDER BY r.run_at
            """
        ).fetchall()
        return [
            {"run_id": r[0], "source_file": r[1], "run_at": r[2], "transactions": r[3]}
            for r in rows
        ]
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run()  # stdio transport: waits for a client to connect over stdin/stdout
