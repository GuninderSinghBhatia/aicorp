# Evals

Ten golden code tasks, in rising difficulty, that measure how well the whole company
delivers. Each task in `tasks/<name>.yaml` has:

- `prompt`: the goal handed to the CEO. It names the exact module and functions, so a real
  model can meet the hidden tests.
- `budget_usd`: the company cap for that run.
- `hidden_tests`: pytest files (path -> content). They are written into the workspace only
  AFTER the run ends, in a fresh `_hidden_tests_<id>/` directory, run with the hardened
  test runner (`--noconftest`, an empty external ini), and then deleted. The team never
  sees them.
- `fake_script` (optional): the solution files and the builder's own tests. With `--fake`
  the runner turns this into a scripted company (CEO proposes one builder and briefs it;
  the builder writes the files, runs its tests and reports; the CEO declares done; the
  tester reviews). Test verdicts still come from really running pytest.

| # | Task | Module |
|---|---|---|
| 01 | fizzbuzz | `fizzbuzz.py` |
| 02 | roman numerals | `roman.py` |
| 03 | word frequency counter | `wordfreq.py` |
| 04 | todo CLI | `todo.py` |
| 05 | URL shortener | `shortener.py` |
| 06 | CSV summary + CLI | `csvsummary.py` |
| 07 | markdown subset to HTML | `md.py` |
| 08 | LRU cache | `lru.py` |
| 09 | calculator parser | `calc.py` |
| 10 | JSON config validator | `configcheck.py` |

## Run

Offline, no API keys (scripted companies, real pytest):

```
uv run aicorp eval --fake                      # all ten tasks
uv run aicorp eval --fake --task 01_fizzbuzz   # one task (repeat --task for more)
```

With real models (the API keys your providers need must be set; costs real money, up to
each task's `budget_usd`):

```
set AICORP_MODEL_STRONG=anthropic:claude-sonnet-5-5   # CEO and tester
set AICORP_MODEL_CHEAP=anthropic:claude-haiku-5-5     # everyone else
uv run aicorp eval --task 01_fizzbuzz --task 02_roman_numerals
```

Every task is auto-approved at the human gate. Run from the repo root, or pass
`--tasks-dir path/to/evals/tasks`. Results go into the `eval_results` table of the
database under `AICORP_HOME`; print them again with:

```
uv run aicorp eval-results                 # every stored result
uv run aicorp eval-results --eval-run ID   # one invocation
```

`aicorp eval` exits 0 only when every selected task passed.

## Metrics (one row per task)

| Column | Meaning |
|---|---|
| `passed` | `yes` when the run finished AND the hidden suite passed: real exit code 0, a pytest summary with at least one pass, AND the JUnit report shows tests > 0, failures = 0, errors = 0. If exit code and JUnit report disagree, the task fails. |
| `hidden_exit` | Real exit code of the hidden pytest suite (`-` if it never ran). |
| `status` | Company run status (`finished`, `failed`, `halted`), or `error` if the eval harness itself failed for that task (bad YAML, crash); other tasks still run. |
| `usd` | Dollars the run spent, from the ledger. |
| `tokens` | Input + output tokens summed over the run's `llm.call` events. |
| `wall_s` | Seconds from `Company.start` to the end of the run (hidden tests excluded). |
| `hires` | Agents hired during the run beyond the initial org (CEO, proposed roles, tester, HR), i.e. `agent.hired` events after the owner's kickoff memo. |
| `memos` | `memo.sent` events sent by agents (the owner's kickoff memo is not counted). |
| `retries` | Tester retries: tester attempts minus one. |

The totals line gives the pass rate, total dollars and total tokens; the last line gives
the eval run id (one per invocation) and the aicorp git commit, so results can be
compared across commits. Each run's full event log stays in the database as a trace.

## Limits of the hidden-test check (read before trusting a pass)

- The solution module is imported into the same pytest process as the hidden tests, so
  solution code can patch pytest, its exit code or its printed summary. As a mitigation
  the hidden suite also runs with `--junitxml=<path>` where `<path>` is a fresh temp
  directory OUTSIDE the workspace; a task only passes when the exit code (0), the summary
  line and the JUnit counts (tests > 0, failures = 0, errors = 0) all agree. A
  disagreement fails the task and is recorded as `disagree: true` on the
  `eval.hidden_tests` event. This raises the bar; it is not isolation: code that knows
  what to look for can still rewrite the report.
- Full isolation arrives with the V3 Docker sandbox (hidden tests run in a container that
  sees only a copy of the delivered files).
- In subprocess mode (V1/V2) agents with `run_shell` (builder, fixer, and anyone they hire
  with it) run commands on the host, so they can read `evals/tasks/*.yaml`, including the
  hidden tests, from disk. Treat real-model eval scores as optimistic until V3.
