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

32 questions on the sample dataset, in eight categories:

| Category | Example | Passes if |
|---|---|---|
| lookup | What is total revenue? | the number is right |
| breakdown | Which region brings in the most revenue? | right name and right number |
| trend | Which month had the highest revenue? | right month and right number |
| filter | What was Clothing revenue in May? | the number is right |
| status | How much money was refunded? | uses all orders, not just completed ones |
| customers | What percentage of customers are repeat buyers? | the percentage is right |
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

## Baseline

Demo mode (keyword router): **25/32** when the set was written. The failures
are real router gaps, for example "Which month had the highest revenue?"
returns the total, and "How many customers are from Canada?" ignores the
filter it cannot apply. `tests/test_evals.py` fails if this score drops.
