# aiRampUp — Learning to build AI apps with Claude

A hands-on project for ramping up on LLM application development. We build **one
small backend app** — a personal-finance expense categorizer — and grow it in
stages, learning one core concept at a time.

**The app:** you export a statement from your bank (CSV / XLSX), run the tool, and
it uses Claude to categorize every transaction and summarize your spending.
Backend only, no frontend.

## Learning roadmap

| Stage | Concept | What changes |
|-------|---------|--------------|
| **1. Single LLM call** ✅ | API calls, prompting, **structured output** | One call: transactions in → categories out. *Your code* is in control. |
| **2. Instructions** ✅ | **Instructions** — the editable "how to behave" layer | System prompt lives in `instructions.md`; edit it to change behavior, no code. |
| **3. Tools** ✅ | **Tool use** — Claude calls *your* functions | `lookup_category_rule` lets Claude consult your personal rules (`rules.json`) mid-request — "Claude acts". |
| **4. MCP** | **MCP** — serve tools/data from a reusable *server*, not inside your app | A stateful "finance-memory" MCP server (SQLite) stores categorized runs and answers spending questions across statements; the *same* server can plug into other clients (e.g. Claude Desktop). |
| **5. Agent** | **Agents** — an LLM in a loop that decides what to do | Claude drives the whole flow itself. |
| **6. Skills** | **Skills** — packaged, reusable expertise | Bundle the categorization know-how as a loadable skill (loaded on demand). |

**Four building blocks, side by side** (the core thing to internalize):

| Concept | What it is | Always in context? |
|---|---|---|
| **Instructions** | Guidance on *how* to behave | Yes — sent every call |
| **Tools** | Actions the model can *take* | Definitions yes; used when needed |
| **Skills** | Expertise loaded *on demand* | No — pulled in only when relevant |
| **Agent** | The *loop* that ties it all together | — |

**Where MCP fits (Stage 4):** MCP is *not* a fifth building block — it's a standard
way to **deliver** tools and data from a separate, reusable server instead of
embedding them in your app. Our Stage 3 tool lived inside `categorize.py`; the MCP
stage moves a richer capability (persistent spending history) into a standalone
server that this app *and* other clients can share.

> **Workflow vs. agent (the key idea):** In Stage 1, *your code* decides every
> step — Claude only fills in categories. That is a **workflow**, not an agent.
> An **agent** (Stage 3) is an LLM in a loop where *the model* decides which
> actions to take. Start with the simplest thing that works; reach for an agent
> only when the task genuinely needs open-ended decision-making.

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Add your API key (needed only to actually call Claude, not to build)
#    Copy the example and paste your key from https://console.anthropic.com
cp .env.example .env      # then edit .env
```

> Your Claude Code subscription is separate from an **Anthropic API key**. Apps
> that call Claude programmatically need an API key, billed per use. Categorizing
> one statement costs a fraction of a cent.

## Run

**Safe by default:** a bare run never calls Claude and never costs money — it uses
an offline mock. You must pass `--real` to make an actual (paid) API call.

```bash
# MOCK (default) — fake categorization, runs the full pipeline offline, free:
python src/categorize.py

# Parse + print only, no categorization (free):
python src/categorize.py --dry-run

# REAL Claude call — needs your API key in .env, costs a fraction of a cent:
python src/categorize.py --real

# Your own export (add --real to actually categorize it):
python src/categorize.py --real path/to/your_statement.xlsx
```

Your statement file needs three columns: **Date, Description, Amount**
(positive = money in, negative = money out). See `data/sample_statement.csv`.

## Project layout

```
aiRampUp/
├── README.md                    # this file
├── requirements.txt             # Python dependencies
├── .env.example                 # template for your API key (copy to .env)
├── instructions.md              # Stage 2: the editable instructions layer (system prompt)
├── rules.json                   # Stage 3: your personal category rules (the tool's data)
├── data/
│   └── sample_statement.csv     # synthetic test data (fake transactions)
└── src/
    └── categorize.py            # the categorizer (Stages 1-3)
```
