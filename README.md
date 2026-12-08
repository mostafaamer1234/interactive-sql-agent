# Interactive SQL Query Agent

A human-in-the-loop agent that turns plain-English questions into verified SQL. Before it writes a query, it looks at the schema, the data and a business glossary. When a request could mean two different things that would give different answers, it asks one short multiple-choice question, then builds, checks and runs the query.

```
you> Show me our top 5 customers last month
  · lookup_glossary(top customers)
  · describe_tables(customers, orders, order_items)
  · profile_column(orders)

? What should "top" mean for these customers?
  (ranking metric: Revenue and order count rank different customers first.)
  1. By revenue - gross revenue after discounts, excluding cancelled/pending orders
  2. By number of orders - count of non-cancelled orders
  Type a number, or describe what you mean. Add ! to remember (e.g. 1!).
> 1!
  · validate_sql(WITH monthly AS ( SELECT c.customer_id, …)
  · run_query(WITH monthly AS ( SELECT c.customer_id, …)

✓ Your 5 highest-revenue customers in November 2026.
Interpretation: gross revenue in the previous calendar month (2026-11-01 to 2026-11-30)
Assumptions:
  - "last month" = previous calendar month (the glossary leaves it open; most common business reading)
```

*(Illustrative transcript: the model's wording differs from run to run.)*

## Web app or terminal

**Try it in the browser:** https://mostafaamer1234.github.io/interactive-sql-agent/

There are three ways to run it, and you can switch between them in the app's left panel:

| Mode | Where it runs | What you need |
|---|---|---|
| **Browser** | Entirely in the page: SQLite runs as WebAssembly on the demo store database | Your own API key, kept in your browser |
| **Local** | `python -m sqlagent.web` on your machine, using the same UI | Your credentials and your database |
| **Terminal** | `python -m sqlagent.cli` | Your credentials |

```bash
python -m sqlagent.web                 # open http://127.0.0.1:8765
python -m sqlagent.web --db your.sqlite --glossary your_glossary.json
```

The web UI shows each step the agent takes. Clarifying questions appear as cards: click an option or press its number key, and tick *Remember this* to save the answer. Results come with the SQL, the interpretation, the assumptions and a CSV download.

## How it works

The agent follows the loop from the brief. Each step is a tool the model calls:

| Stage | Tools | Notes |
|---|---|---|
| Understand | none | the system prompt asks for metric, entities, filters, grain and time window |
| Inspect schema | `describe_tables`, `profile_column`, `search_values` | columns, keys, CHECK constraints, column comments, sample rows, enum values, date ranges, and mapping the user's words to stored values |
| Check ambiguity | `lookup_glossary` + saved preferences | the glossary settles defined terms, so the agent asks only about open ones |
| Clarify | `ask_user` | one question with 2-4 concrete options, at most 3 per request; the call waits for the user's answer; adding `!` to an answer saves it as a standing preference |
| Generate SQL | `validate_sql` | static safety rules, syntax check and the SQLite query plan, which flags full scans, `SELECT *`, `NOT IN (subquery)` and joins without `ON` |
| Verify | `run_query` | runs read-only and returns a 50-row preview; the agent checks the result makes sense |
| Finish | `submit_answer` | **rejected unless that exact SQL was run first**; returns the summary, interpretation, assumptions and confidence |

### Built in

- **Four safety layers.** (1) Static guard: one `SELECT`/`WITH` statement only, with string literals and comments stripped so a keyword inside them can't trick the check. (2) The connection opens with `mode=ro`. (3) A SQLite authorizer refuses every action except read and select, even if the guard is bypassed. (4) A time limit through a progress handler, plus a row cap.
- **Business glossary** ([glossary.json](glossary.json)): gross vs. net revenue, AOV, margin, and the order statuses that count. Terms that are truly unsettled (such as "active customer") are marked AMBIGUOUS, so the agent knows to ask about them.
- **Saved preferences**: answers you save are stored in `.sqlagent_prefs.json` and sent with every later request, so the agent doesn't ask the same question twice.
- **Follow-up questions** ("and for Europe only?") continue the same conversation. `:reset` clears it.
- **Model settings** (all in [sqlagent/llm.py](sqlagent/llm.py)): adaptive reasoning, effort `high`, strict tool schemas, a frozen system prompt with prompt caching (today's date and preferences go in the user turn so the cache keeps hitting), and automatic retry on a fallback model if a request is declined. Token use and cache reads are printed after each answer.

## Synthetic data

- **Database** ([sqlagent/seed.py](sqlagent/seed.py)): a deterministic e-commerce dataset with 400 customers, 21 products in a two-level category tree, about 1,700 orders, 4,200 order items, payments and refunds, spread over 18 months up to today. It is built to contain the traps that make questions ambiguous: six order statuses, cancelled and refunded orders, discounts and shipping, closed accounts, discontinued products, several date columns, and a few large customers, so ranking by revenue and ranking by order count give different top-5 lists.
- **Question set** ([sqlagent/synth.py](sqlagent/synth.py) → [evals/questions.jsonl](evals/questions.jsonl)): 18 labelled requests. 12 are clear and 6 are ambiguous. Each has reference SQL. Each ambiguous request also has the interpretation a simulated user picks. Dates are filled in relative to today when the eval runs.
- **Eval runner** ([sqlagent/evaluate.py](sqlagent/evaluate.py)): runs the agent against the simulated user and scores two things. **Clarification accuracy** checks that it asked on ambiguous requests and didn't ask on clear ones. **Execution accuracy** checks that its result set matches the reference result set, ignoring column names, column order and extra columns.

## Run it

Requires Python 3.10+.

```bash
pip install -r requirements.txt
```

Set your API key:

```bash
export LLM_API_KEY=...
```

Optionally set `LLM_MODEL` to choose a different model.

```bash
python -m sqlagent.cli
```

The demo database `demo.db` is built automatically the first time you run the CLI. Other ways to run it:

```bash
python -m sqlagent.cli -q "How many orders were cancelled?"
```

```bash
python -m sqlagent.cli --db path/to/your.sqlite --glossary your_glossary.json
```

```bash
python -m sqlagent.evaluate --limit 5
```

The eval calls the LLM API for every case, so it costs money. Use `--limit` or `--ids` to run only some cases.

Interactive commands: `:help`, `:schema`, `:prefs`, `:forget`, `:reset`, `:run`, `:quit`. Add `-v` to see the model's notes between tool calls.

## Tests

```bash
PYTHONPATH=.:tests python -m unittest discover -s tests -v
```

The 37 offline tests cover the guard, the sandbox (authorizer, read-only mode, time limit, row cap), introspection, every tool, and the agent loop. The loop tests use a scripted fake client to check the clarification round-trip, parallel tool calls, follow-up turns, rejection of unverified answers, nudging the model when it stops early, refusal and `max_tokens` stops, the step budget, and the request shape. They also cover the synthetic data, the eval scorer and the CLI.

## Layout

```
sqlagent/
  agent.py     agent loop + system prompt
  llm.py       model and client configuration
  tools.py     tool schemas, tool implementations, preferences
  db.py        read-only SQLite access, introspection, sandboxed execution
  guard.py     static SQL safety checks
  cli.py       interactive terminal UI
  web.py       local web server for the UI + static-site build
  seed.py      synthetic database generator
  synth.py     synthetic question set
  evaluate.py  eval runner with simulated user
glossary.json  business definitions
evals/questions.jsonl
docs/          web UI (served by GitHub Pages and by sqlagent.web)
tests/
```

To use another database engine, write a class with the same methods as `Database` (`schema_overview`, `describe`, `profile_column`, `search_values`, `validate`, `execute`) for Postgres, MySQL and so on, then change the dialect line in `agent.py`.

After changing the prompt, tools or glossary, run `python -m sqlagent.web --build-site` to refresh `docs/assets` for the browser version.
