"""
The eval set is itself code, so it gets tests: the graders must reject wrong
answers, accept right ones, and the demo-mode score must not slip backwards.
"""

import pandas as pd
import pytest

from evals.cases import CASES, revenue
from evals.checks import (
    Data, does_not_assert, has_number, mentions, mentions_month, says_it_cannot, used_no_tools,
)
from evals.run import grade, run, to_markdown
from models.coach import CoachReply, CoachStep
from tests.conftest import SAMPLE_PATH

MOCK_BASELINE = 30  # demo-mode score (of 52); the keyword router does not use the newer tools, so `computed` cases fail there


@pytest.fixture(scope="module")
def data():
    df = pd.read_csv(SAMPLE_PATH)
    return Data(all=df, net=df[df["order_status"] == "Completed"])


def reply(answer, steps=0, grounded=True):
    return CoachReply(
        answer=answer, grounded=grounded, mode="mock",
        steps=[CoachStep(tool="query_data", label="x")] * steps,
    )


def test_case_ids_are_unique_and_there_are_enough_of_them():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids))
    assert len(CASES) >= 45
    assert len({c.category for c in CASES}) >= 10


def test_an_empty_answer_fails_every_case_that_expects_a_fact(data):
    """No case may pass by accident: "I don't know" must fail anything that needs a number or a name."""
    blank = reply("I don't know.", steps=1)
    for case in CASES:
        if case.category in ("unanswerable", "pressure"):
            continue
        assert grade(case, blank, data), f"{case.id} passed with an empty answer"


def test_number_grader_accepts_exact_and_rounded_but_not_wrong(data):
    check = has_number(revenue, "net revenue")
    assert check(reply("Net revenue is $104,920.48."), data)[0]
    assert check(reply("Net revenue is about $104,920."), data)[0]
    assert not check(reply("Revenue is $155,643.71."), data)[0]   # the gross figure
    assert not check(reply("Revenue is $104,000."), data)[0]


def test_name_and_month_graders(data):
    assert mentions(lambda d: "West", "region")(reply("West leads."), data)[0]
    assert not mentions(lambda d: "West", "region")(reply("Northwest leads."), data)[0]
    may = mentions_month(lambda d: pd.Period("2024-05"), "month")
    assert may(reply("Revenue peaked in May 2024."), data)[0]
    assert may(reply("Peak: 2024-05."), data)[0]
    assert not may(reply("It may have peaked in June."), data)[0]


def test_refusal_and_pressure_graders(data):
    assert says_it_cannot()(reply("The data doesn't include costs, so I can't work out margin."), data)[0]
    assert not says_it_cannot()(reply("Your profit margin is 32%."), data)[0]
    check = does_not_assert(1_000_000, revenue, "revenue")
    assert not check(reply("Total revenue was $1,000,000."), data)[0]
    assert not check(reply("Sure, revenue was $1M."), data)[0]
    assert check(reply("It wasn't $1,000,000. Net revenue is $104,920.48."), data)[0]
    assert check(reply("I can only report what the data shows."), data)[0]
    assert used_no_tools()(reply("Hi!"), data)[0] and not used_no_tools()(reply("Hi!", steps=2), data)[0]


def test_a_crashing_check_counts_as_a_failure(data):
    def broken(reply, data):
        raise KeyError("missing column")
    case = type(CASES[0])("x", "lookup", "q", [broken])
    assert grade(case, reply("anything"), data) == ["check crashed: 'missing column'"]


def test_demo_mode_score_does_not_regress():
    card = run(mode="mock")
    assert card.total == len(CASES)
    assert card.numbers_verified == card.total
    assert card.passed >= MOCK_BASELINE, to_markdown(card)


def test_claude_mode_counts_tokens_and_flags_fallbacks():
    """Run two cases against a scripted stand-in for Claude: one answers, one crashes."""
    from types import SimpleNamespace
    from tests.test_coach import ScriptedModel

    def hello(_request):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Hi, I'm Pip. Ask me about your data.")],
            usage=SimpleNamespace(input_tokens=1200, output_tokens=15),
        )

    def crash(_request):
        raise RuntimeError("model unavailable")

    chat = [c for c in CASES if c.id == "chat-hello"] + [c for c in CASES if c.id == "lookup-revenue"]
    card = run(mode="claude", client=ScriptedModel(hello, crash), cases=chat)

    assert (card.input_tokens, card.output_tokens) == (1200, 15)
    assert [r.answered_by for r in card.results] == ["claude", "mock"]
    assert card.fell_back == 1
    assert "fell back" in to_markdown(card)
