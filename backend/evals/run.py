"""
evals/run.py
------------
Ask Pip every question in evals/cases.py and score the answers.

    python -m evals.run                  # demo mode (keyword router, free)
    python -m evals.run --mode claude    # real Claude calls (needs ANTHROPIC_API_KEY, costs money)
    python -m evals.run --only trend     # one category
    python -m evals.run --show-answers   # print each answer, not just pass/fail

Writes a scorecard to evals/results/ (git-ignored).

Column roles always come from the rule-based classifier, even in Claude
mode. That keeps the dataset profile identical between runs, so a change in
the score reflects a change in Pip, not in the classifier.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.coach import answer_question  # noqa: E402
from config import settings  # noqa: E402
from evals.cases import CASES, Case  # noqa: E402
from evals.checks import Data  # noqa: E402
from models.coach import CoachRequest  # noqa: E402
from services.profiler import profile_csv  # noqa: E402
from services.semantic import classify_columns  # noqa: E402

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE = os.path.join(BACKEND, "data", "sample_ecommerce.csv")
RESULTS = os.path.join(BACKEND, "evals", "results")


@dataclass
class CaseResult:
    id: str
    category: str
    question: str
    passed: bool
    failed_checks: list[str]
    answer: str
    steps: int
    numbers_verified: bool
    answered_by: str          # "claude" or "mock" — "mock" in a Claude run means Pip fell back
    seconds: float


@dataclass
class Scorecard:
    mode: str
    model: str | None
    ran_at: str
    passed: int
    total: int
    by_category: dict[str, tuple[int, int]]
    numbers_verified: int
    fell_back: int
    avg_steps: float
    input_tokens: int
    output_tokens: int
    results: list[CaseResult] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.passed / self.total if self.total else 0.0


class TokenCounter:
    """Wraps the Anthropic client so the run can report how many tokens it used."""

    def __init__(self, client):
        self._client = client
        self.input_tokens = 0
        self.output_tokens = 0
        self.messages = self

    def create(self, **kwargs):
        response = self._client.messages.create(**kwargs)
        usage = getattr(response, "usage", None)
        if usage is not None:
            self.input_tokens += getattr(usage, "input_tokens", 0) or 0
            self.output_tokens += getattr(usage, "output_tokens", 0) or 0
        return response


def load_dataset():
    """Profile the sample dataset the same way the app does, with rule-based column roles."""
    with open(SAMPLE, "rb") as f:
        profile, df = profile_csv(f.read(), "sample_ecommerce.csv")
    key, settings.ANTHROPIC_API_KEY = settings.ANTHROPIC_API_KEY, ""
    try:
        profile = asyncio.run(classify_columns(profile))
    finally:
        settings.ANTHROPIC_API_KEY = key
    return profile, df


def grade(case: Case, reply, data: Data) -> list[str]:
    """Run every check; return the explanations of the ones that failed."""
    failed = []
    for check in case.checks:
        try:
            ok, why = check(reply, data)
        except Exception as e:  # a broken check must not look like a pass
            ok, why = False, f"check crashed: {e}"
        if not ok:
            failed.append(why)
    return failed


def run(mode: str = "mock", only: str | None = None, client=None, cases: list[Case] | None = None) -> Scorecard:
    profile, df = load_dataset()
    data = Data(all=df, net=df[df["order_status"] == "Completed"])
    cases = [c for c in (cases or CASES) if only in (None, c.category)]

    counter = None
    saved_key = settings.ANTHROPIC_API_KEY
    if mode == "mock":
        settings.ANTHROPIC_API_KEY = ""
    elif client is None:
        if not settings.ANTHROPIC_API_KEY:
            raise SystemExit("Claude mode needs ANTHROPIC_API_KEY in backend/.env")
        import anthropic
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)
    if client is not None:
        counter = client = TokenCounter(client)

    results: list[CaseResult] = []
    try:
        for case in cases:
            started = time.time()
            reply = asyncio.run(answer_question(CoachRequest(question=case.question), df, profile, client))
            failed = grade(case, reply, data)
            results.append(CaseResult(
                id=case.id, category=case.category, question=case.question,
                passed=not failed, failed_checks=failed, answer=reply.answer,
                steps=len(reply.steps), numbers_verified=reply.grounded,
                answered_by=reply.mode, seconds=round(time.time() - started, 2),
            ))
    finally:
        settings.ANTHROPIC_API_KEY = saved_key

    by_category: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        by_category[r.category][0] += r.passed
        by_category[r.category][1] += 1

    return Scorecard(
        mode=mode,
        model=settings.ANTHROPIC_MODEL if mode == "claude" else None,
        ran_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        passed=sum(r.passed for r in results),
        total=len(results),
        by_category={k: (v[0], v[1]) for k, v in by_category.items()},
        numbers_verified=sum(r.numbers_verified for r in results),
        fell_back=sum(1 for r in results if mode == "claude" and r.answered_by != "claude"),
        avg_steps=round(sum(r.steps for r in results) / len(results), 2) if results else 0.0,
        input_tokens=counter.input_tokens if counter else 0,
        output_tokens=counter.output_tokens if counter else 0,
        results=results,
    )


def to_markdown(card: Scorecard, show_answers: bool = False) -> str:
    lines = [
        f"# Pip eval: {card.passed}/{card.total} passed ({card.accuracy:.0%})",
        "",
        f"- Mode: {card.mode}" + (f" ({card.model})" if card.model else " (keyword router, no API calls)"),
        f"- Run at: {card.ran_at}",
        f"- Answers that passed Pip's own number check: {card.numbers_verified}/{card.total}",
        f"- Average analyses per question: {card.avg_steps}",
    ]
    if card.mode == "claude":
        lines.append(f"- Tokens: {card.input_tokens:,} in, {card.output_tokens:,} out")
        if card.fell_back:
            lines.append(f"- WARNING: {card.fell_back} question(s) fell back to the keyword router (Claude call failed)")
    lines += ["", "| Category | Passed |", "|---|---|"]
    lines += [f"| {cat} | {p}/{t} |" for cat, (p, t) in card.by_category.items()]
    lines += ["", "| Result | Case | Question | Why it failed |", "|---|---|---|---|"]
    for r in card.results:
        lines.append(f"| {'pass' if r.passed else 'FAIL'} | {r.id} | {r.question} | {'; '.join(r.failed_checks)} |")
    if show_answers:
        lines += ["", "## Answers", ""]
        for r in card.results:
            lines += [f"**{r.id}** ({'pass' if r.passed else 'FAIL'}): {r.answer}", ""]
    return "\n".join(lines)


def save(card: Scorecard) -> str:
    os.makedirs(RESULTS, exist_ok=True)
    stem = os.path.join(RESULTS, f"{card.mode}-latest")
    with open(stem + ".json", "w") as f:
        json.dump(asdict(card), f, indent=2)
    with open(stem + ".md", "w") as f:
        f.write(to_markdown(card, show_answers=True))
    return stem + ".md"


def main() -> None:
    parser = argparse.ArgumentParser(description="Score Pip against the eval set.")
    parser.add_argument("--mode", choices=["mock", "claude"], default="mock")
    parser.add_argument("--only", help="run one category, e.g. trend")
    parser.add_argument("--show-answers", action="store_true")
    args = parser.parse_args()

    card = run(mode=args.mode, only=args.only)
    print(to_markdown(card, show_answers=args.show_answers))
    print(f"\nSaved to {save(card)}")


if __name__ == "__main__":
    main()
