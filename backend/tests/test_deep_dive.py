"""
Deep dive: Pip is given a goal, plans an investigation, runs it, and reports.

The model is scripted, so these tests pin down what the *backend* guarantees
whatever the model says: the plan is validated, the budget is enforced, the
report's numbers are checked, and every failure degrades instead of erroring.
"""

import asyncio
import json

import pytest

from agent import deep_dive
from agent.deep_dive import _default_plan, _valid_steps, investigate
from config import settings
from models.coach import DeepDiveRequest
from tests.conftest import kept
from tests.test_coach import ScriptedModel, text, tool_use

GOAL = "Why is the West region doing well?"
BY_REGION = {"agg": "sum", "metric_column": "total_amount", "group_by": ["region"]}
BY_CHANNEL_WEST = {
    "agg": "sum", "metric_column": "total_amount", "group_by": ["channel"],
    "filters": [{"column": "region", "op": "eq", "value": "West"}],
}
BY_CATEGORY = {"agg": "sum", "metric_column": "total_amount", "group_by": ["category"]}


def as_json(payload):
    return text(json.dumps(payload))


def plan(*questions):
    return as_json({"steps": [{"question": q, "why": "because"} for q in questions]})


def run(model, sample_profiled, goal=GOAL):
    profile, df = sample_profiled
    return asyncio.run(investigate(DeepDiveRequest(goal=goal), df, profile, client=model))


@pytest.fixture
def figures(sample_profiled):
    _, df = sample_profiled
    net = kept(df)
    west = net[net["region"] == "West"]
    return {
        "west": round(west["total_amount"].sum(), 2),
        "west_website": round(west[west["channel"] == "Website"]["total_amount"].sum(), 2),
        "clothing": round(net[net["category"] == "Clothing"]["total_amount"].sum(), 2),
    }


def full_script(figures, report, follow_ups=()):
    """Plan two steps, answer them, review, answer any follow-ups, then report."""
    steps = [
        plan("Which region earns the most revenue?", "Which channel earns the most in the West region?"),
        tool_use("query_data", BY_REGION),
        text(f"West leads with ${figures['west']:,.2f}."),
        tool_use("query_data", BY_CHANNEL_WEST),
        text(f"In the West, Website earns ${figures['west_website']:,.2f}."),
        as_json({"follow_ups": [{"question": q, "why": "dig deeper"} for q in follow_ups]}),
    ]
    for _ in follow_ups:
        steps += [tool_use("query_data", BY_CATEGORY), text(f"Clothing earns ${figures['clothing']:,.2f}.")]
    return steps + list(report)


def good_report(figures):
    return as_json({
        "headline": f"West leads at ${figures['west']:,.2f}, driven by its Website sales.",
        "summary": f"West earns ${figures['west']:,.2f}. Website brings in ${figures['west_website']:,.2f} of that.",
        "recommendation": "Put more of the marketing budget into the West website.",
        "limits": "The data does not show why West customers prefer the website.",
    })


# ---------------------------------------------------------------------------
# The whole loop
# ---------------------------------------------------------------------------

def test_plan_execute_review_report(sample_profiled, figures):
    model = ScriptedModel(*full_script(
        figures, [good_report(figures)], follow_ups=["Which category earns the most?"],
    ))
    report = run(model, sample_profiled)

    assert [(s.id, s.origin) for s in report.plan] == [(1, "plan"), (2, "plan"), (3, "follow_up")]
    assert [f.ok for f in report.findings] == [True, True, True]
    assert [e.id for e in report.evidence] == ["E1", "E2", "E3"]            # unique across steps
    assert [f.evidence_ids for f in report.findings] == [["E1"], ["E2"], ["E3"]]
    assert f"{figures['west']:,.2f}" in report.headline
    assert report.grounded and report.unverified_numbers == []
    assert report.mode == "claude" and not report.stopped_early
    assert report.model_calls == 9                                           # 1 plan + 3x2 steps + 1 review + 1 report


def test_planner_never_sees_raw_rows_and_is_told_the_goal(sample_profiled, figures):
    model = ScriptedModel(*full_script(figures, [good_report(figures)]))
    run(model, sample_profiled)
    planning_call = model.requests[0]
    assert GOAL in planning_call["messages"][0]["content"]
    assert "ORD-" not in planning_call["system"] and "CUST-" not in planning_call["system"]
    assert "tools" not in planning_call                                      # the planner cannot run anything


# ---------------------------------------------------------------------------
# The plan is untrusted input
# ---------------------------------------------------------------------------

def test_plan_validation_drops_junk_and_duplicates_and_caps_length():
    raw = [
        {"question": "  Which region   earns the most? ", "why": "start broad"},
        {"question": "which region earns the most"},          # duplicate, different case and punctuation
        {"question": ""},
        {"question": 42},
        "not a dict",
        {"why": "no question"},
        {"question": "x" * 1000},
        {"question": "Fourth?"}, {"question": "Fifth?"},
    ]
    steps = _valid_steps(raw, limit=3, origin="plan")
    assert [s.question for s in steps][:1] == ["Which region earns the most?"]
    assert len(steps) == 3 and [s.id for s in steps] == [1, 2, 3]
    assert len(steps[1].question) == 300                      # over-long questions are cut, not trusted
    assert _valid_steps("nonsense", 3, "plan") == [] and _valid_steps(None, 3, "plan") == []


@pytest.mark.parametrize("bad_plan", [
    text("Sure! Here is my plan: first look at regions..."),   # not JSON
    as_json({"steps": []}),                                     # empty
    as_json({"steps": [{"question": "Only one step?"}]}),       # too short to be an investigation
    as_json(["a", "list"]),                                     # wrong shape
])
def test_unusable_plan_falls_back_to_the_default_plan(monkeypatch, sample_profiled, figures, bad_plan):
    monkeypatch.setattr(settings, "DEEP_DIVE_MAX_PLAN_STEPS", 2)
    profile, _ = sample_profiled
    model = ScriptedModel(
        bad_plan,
        tool_use("query_data", BY_REGION), text(f"West leads with ${figures['west']:,.2f}."),
        tool_use("query_data", BY_REGION), text(f"West leads with ${figures['west']:,.2f}."),
        as_json({"follow_ups": []}),
        good_report({**figures, "west_website": figures["west"]}),
    )
    report = run(model, sample_profiled)
    assert [s.question for s in report.plan] == [s.question for s in _default_plan(profile)]
    assert report.mode == "claude" and report.grounded


def test_follow_ups_cannot_repeat_a_question_or_exceed_the_limit(sample_profiled, figures):
    script = full_script(figures, [good_report(figures)], follow_ups=["Which category earns the most?"])
    script[5] = as_json({"follow_ups": [
        {"question": "which region earns the most revenue"},    # already asked
        {"question": "Which category earns the most?"},
        {"question": "Second new one?"}, {"question": "Third new one?"},
    ]})
    # two follow-ups are allowed, so the script needs answers for both
    script[8:8] = [tool_use("query_data", BY_CATEGORY), text(f"Clothing earns ${figures['clothing']:,.2f}.")]
    report = run(ScriptedModel(*script), sample_profiled)
    follow_ups = [s.question for s in report.plan if s.origin == "follow_up"]
    assert follow_ups == ["Which category earns the most?", "Second new one?"]


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------

def test_budget_stops_the_investigation_and_reports_what_it_has(monkeypatch, sample_profiled, figures):
    monkeypatch.setattr(settings, "DEEP_DIVE_MAX_MODEL_CALLS", 3)   # plan + one full step
    model = ScriptedModel(*full_script(figures, [good_report(figures)]))
    report = run(model, sample_profiled)

    assert report.model_calls == 3 and report.stopped_early
    assert len(report.findings) == 1                                 # second step never ran
    assert f"{figures['west']:,.2f}" in report.summary               # assembled from the finding, no writer call
    assert report.grounded


# ---------------------------------------------------------------------------
# The report's numbers are checked
# ---------------------------------------------------------------------------

def bad_report():
    return as_json({
        "headline": "West earned $999,999.99, far ahead of everyone.",
        "summary": "West is 73.5% bigger than the next region.",
        "recommendation": "Invest more in West.", "limits": "None.",
    })


def test_invented_number_in_the_report_gets_one_rewrite(sample_profiled, figures):
    model = ScriptedModel(*full_script(figures, [bad_report(), good_report(figures)]))
    report = run(model, sample_profiled)
    correction = model.requests[-1]["messages"][-1]["content"]
    assert "999999.99" in correction and "73.5" in correction
    assert report.grounded and "999,999.99" not in report.headline


def test_report_is_flagged_when_the_rewrite_still_has_invented_numbers(sample_profiled, figures):
    model = ScriptedModel(*full_script(figures, [bad_report(), bad_report()]))
    report = run(model, sample_profiled)
    assert not report.grounded
    assert "999999.99" in report.unverified_numbers


@pytest.mark.parametrize("garbage", [text("I think West is great."), as_json({"headline": "", "summary": 7})])
def test_unusable_report_is_replaced_by_the_findings_themselves(sample_profiled, figures, garbage):
    report = run(ScriptedModel(*full_script(figures, [garbage])), sample_profiled)
    assert f"{figures['west']:,.2f}" in report.summary and f"{figures['west_website']:,.2f}" in report.summary
    assert report.grounded and report.recommendation is None


# ---------------------------------------------------------------------------
# Failure and demo mode
# ---------------------------------------------------------------------------

def test_a_model_that_always_fails_still_produces_a_report_and_says_it_was_demo_mode(sample_profiled):
    class Down:
        def __init__(self):
            self.messages = self
        def create(self, **kwargs):
            raise RuntimeError("no credit")

    report = run(Down(), sample_profiled, goal="How is the store doing?")
    assert report.mode == "mock"
    assert sum(f.ok for f in report.findings) >= 4 and report.grounded


def test_demo_mode_runs_end_to_end_through_the_api(client):
    client.get("/api/sample-dataset")
    r = client.post("/api/coach/investigate", json={"goal": "How is the store doing?"})
    assert r.status_code == 200
    report = r.json()
    assert report["mode"] == "mock" and report["model_calls"] == 0
    assert len(report["plan"]) == 6 and all(f["ok"] for f in report["findings"])
    ids = [e["id"] for e in report["evidence"]]
    assert len(ids) == len(set(ids)) == 6
    assert report["grounded"] and "$104,920.48" in report["summary"]


def test_default_plan_only_asks_about_columns_the_dataset_has(sample_profiled):
    from models.schemas import SemanticRole
    profile, _ = sample_profiled
    trimmed = profile.model_copy(deep=True)
    for col in trimmed.columns:
        if col.semantic_role in (SemanticRole.REGION, SemanticRole.STATUS):
            col.semantic_role = SemanticRole.OTHER
    questions = " ".join(s.question for s in _default_plan(trimmed)).lower()
    assert "region" not in questions and "refunded" not in questions and "revenue" in questions


@pytest.mark.parametrize("goal, status", [("", 400), ("   ", 400), ("x" * 301, 400)])
def test_goal_is_validated(client, goal, status):
    client.get("/api/sample-dataset")
    assert client.post("/api/coach/investigate", json={"goal": goal}).status_code == status


def test_deep_dive_needs_a_dataset(client):
    assert client.post("/api/coach/investigate", json={"goal": "How is the store doing?"}).status_code == 400


def test_deep_dives_have_their_own_hourly_limit(client, monkeypatch):
    import routers.coach as coach_router

    client.get("/api/sample-dataset")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(coach_router, "investigate", lambda body, df, profile: _done(deep_dive._run(body.goal, df, profile, client=None)))
    coach_router._recent_deep_dives.clear()

    codes = [client.post("/api/coach/investigate", json={"goal": "How is the store doing?"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    # ordinary questions are a separate allowance (mock mode here, so just check it isn't blocked)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    assert client.post("/api/coach/ask", json={"question": "What is total revenue?"}).status_code == 200


async def _done(value):
    return value
