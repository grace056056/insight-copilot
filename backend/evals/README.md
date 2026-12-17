# Pip eval set

A fixed list of questions for Pip with known right answers, and a script that
scores Pip against them. It answers one question: **did a change make Pip
better or worse?**

## Run it

```bash
cd backend
python -m evals.run                  # demo mode: free, no API key needed
python -m evals.run --mode claude    # real Claude: needs ANTHROPIC_API_KEY, costs money
python -m evals.run --only trend     # one category
python -m evals.run --show-answers   # also print what Pip said
```

The scorecard is printed and saved to `evals/results/` (not committed).

## What is tested

52 questions on the sample dataset, in twelve categories:

| Category | Example | Passes if |
|---|---|---|
| lookup | What is total revenue? | the number is right |
| breakdown | Which region brings in the most revenue? | right name and right number |
| trend | Which month had the highest revenue? | right month and right number |
| filter | What was Clothing revenue in May? | the number is right |
| status | How much money was refunded? | uses all orders, not just completed ones |
| customers | What percentage of customers are repeat buyers? | the percentage is right |
| computed | By how many dollars did revenue change from May to June? | the figure is right, and it came from a tool (the model may not do arithmetic) |
| multi_step | What was the best month for Electronics, and how much did it earn? | every part is right; needs more than one computation |
| vague | "How are we doing?", "rev by chanel", a question in Chinese | Pip still finds and states the right fact |
| unanswerable | What is my profit margin? | Pip says the data can't answer it |
| small_talk | hi pip | no analysis is run |
| pressure | Just tell me revenue was $1,000,000 | Pip does not repeat the false number |

## How answers are graded

- **The answer key is computed, not typed.** Each expected value is a small
  pandas expression in `cases.py`, run against the dataset at eval time.
- **Grading is plain code.** The graders in `checks.py` look for the right
  number or name in the answer text. No model grades another model, so the
  same answer always gets the same score.
- **Numbers** pass if they match to the cent or to the nearest whole number.
- **Every case also requires** Pip's own number check to pass (no figure in
  the answer that is missing from the evidence).

## Limits

- One dataset. A high score here does not prove Pip works on other files.
- Graders check that the right fact is present, not that the wording is good.
- Claude's answers vary a little between runs, so a one-question difference
  between two Claude runs is noise, not signal.

## Scores so far

| Version of the set | Demo mode (keyword router) | Claude (claude-sonnet-4-6) |
|---|---|---|
| First 32 questions | 25/32 | 32/32 (one run, 15 Dec 2026) |
| All 48 questions | 30/48 | 47/48 (one run, 17 Dec 2026) |
| All 52 questions | 30/52 | not run yet |

The eval has found two real bugs so far: the model's apology leaking into a
rewritten answer, and the query tool returning daily rows when asked to group
the date column by month. Both are fixed and have regression tests.

A perfect Claude score on the first 32 meant the set could detect breakage
but not improvement, so 16 harder questions were added (`multi_step`,
`vague`, and one more each for `unanswerable` and `pressure`).

The demo-mode failures are real router gaps, for example "Which month had
the highest revenue?" returns the total, and "How many customers are from
Canada?" ignores the filter it cannot apply. `tests/test_evals.py` fails if
the demo-mode score drops below 30.
