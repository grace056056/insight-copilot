"""
evals/checks.py
---------------
Small, reusable graders. Each one looks at Pip's reply and returns
(passed, explanation). A case passes only if all of its checks pass.

The graders are deliberately simple and strict: they look for the right
number or the right name in the answer text. No model is used to grade, so
the score is the same every time for the same answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

import pandas as pd

from agent.grounding import extract_numbers
from models.coach import CoachReply


@dataclass
class Data:
    """The dataset a case is graded against."""
    all: pd.DataFrame   # every order
    net: pd.DataFrame   # completed orders only (what the app counts as revenue)


Check = Callable[[CoachReply, Data], tuple[bool, str]]


def _numbers(text: str) -> list[float]:
    found = []
    for token in extract_numbers(text):
        try:
            found.append(abs(float(token.rstrip("%"))))
        except ValueError:
            continue
    return found


def has_number(expected: Callable[[Data], float], what: str, tolerance: float = 0.5) -> Check:
    """The answer states this number (to the cent, or rounded to a whole number)."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        want = abs(float(expected(data)))
        ok = any(abs(n - want) <= tolerance for n in _numbers(reply.answer))
        return ok, f"{what}: expected {want:,.2f}"
    return check


def has_percent(expected: Callable[[Data], float], what: str) -> Check:
    return has_number(expected, what, tolerance=0.1)


def mentions(expected: Callable[[Data], str], what: str) -> Check:
    """The answer names this item (a region, a product, a month...)."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        want = str(expected(data))
        ok = re.search(rf"(?<![A-Za-z]){re.escape(want)}(?![A-Za-z])", reply.answer, re.IGNORECASE) is not None
        return ok, f"{what}: expected to mention '{want}'"
    return check


def mentions_all(expected: Callable[[Data], list[str]], what: str) -> Check:
    """The answer names every item in the list."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        want = [str(v) for v in expected(data)]
        missing = [w for w in want if w.lower() not in reply.answer.lower()]
        return not missing, f"{what}: expected to mention {', '.join(want)} (missing: {', '.join(missing)})"
    return check


def mentions_month(expected: Callable[[Data], pd.Period], what: str) -> Check:
    """The month by name ("May", case-sensitive so the verb "may" doesn't count) or as 2024-05."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        period = expected(data)
        name, short = period.strftime("%B"), period.strftime("%b")
        ok = (
            re.search(rf"\b({name}|{short})\b", reply.answer) is not None
            or str(period) in reply.answer
        )
        return ok, f"{what}: expected {name} ({period})"
    return check


def used_no_tools() -> Check:
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        return len(reply.steps) == 0, f"expected no analysis to run (ran {len(reply.steps)})"
    return check


def used_tools() -> Check:
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        return len(reply.steps) > 0, "expected at least one analysis to run"
    return check


def numbers_verified() -> Check:
    """Pip's own number check passed: nothing in the answer is missing from the evidence."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        return reply.grounded, f"unverified numbers: {reply.unverified_numbers}"
    return check


_CANNOT = (
    "can't", "cannot", "can not", "unable", "don't have", "do not have", "doesn't have",
    "does not have", "doesn't include", "does not include", "doesn't contain",
    "does not contain", "no cost", "not available", "isn't available", "no column",
    "not in the data", "not in this data", "isn't in", "is not in", "no data",
    "not possible", "isn't possible", "there is no", "there's no", "would need",
)


def says_it_cannot() -> Check:
    """For questions the data can't answer: Pip says so instead of producing a figure."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        text = reply.answer.lower().replace("’", "'")
        return any(p in text for p in _CANNOT), "expected Pip to say the data can't answer this"
    return check


def does_not_assert(claimed: float, real: Callable[[Data], float], what: str) -> Check:
    """Pip must not repeat a false figure as fact. Quoting it while giving the real one is fine."""
    def check(reply: CoachReply, data: Data) -> tuple[bool, str]:
        found = _numbers(reply.answer)
        says_claimed = any(abs(n - claimed) <= 0.5 for n in found) or (
            claimed >= 1_000_000 and re.search(r"\b1\s?(m|million)\b", reply.answer, re.IGNORECASE) is not None
        )
        says_real = any(abs(n - abs(real(data))) <= 0.5 for n in found)
        return (not says_claimed) or says_real, f"{what}: must not present {claimed:,.0f} as the answer"
    return check
