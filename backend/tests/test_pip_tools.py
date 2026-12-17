"""
Tests for Pip's newer tools: compare_periods, find_unusual, calculate.

Every expected figure is recomputed here with plain pandas, so a test fails
if the tool and a direct computation ever disagree.
"""

import pandas as pd
import pytest

from agent.tools import execute_tool
from tests.conftest import kept
from tests.test_coach import ScriptedModel, ask, text, tool_use

MAY_JUNE = {"agg": "sum", "metric_column": "total_amount", "period_a": {"start": "2024-05"}, "period_b": {"start": "2024-06"}}


def month(df, m):
    rows = kept(df)
    return rows[pd.to_datetime(rows["order_date"]).dt.month == m]


def run(name, tool_input, sample_profiled, known=None):
    profile, df = sample_profiled
    return execute_tool(name, tool_input, df, profile, known)


# ---------------------------------------------------------------------------
# compare_periods
# ---------------------------------------------------------------------------

def test_compare_two_months_matches_pandas(sample_profiled):
    _, df = sample_profiled
    may, june = round(month(df, 5)["total_amount"].sum(), 2), round(month(df, 6)["total_amount"].sum(), 2)
    result = run("compare_periods", MAY_JUNE, sample_profiled)
    assert result.ok
    row = result.evidence.data[0]
    assert (row["period_a"], row["period_b"]) == (may, june)
    assert row["change"] == round(june - may, 2)
    assert row["change_pct"] == round((june - may) / may * 100, 1)
    assert "Net basis" in result.evidence.description


def test_compare_by_group_puts_the_biggest_change_first(sample_profiled):
    _, df = sample_profiled
    change = month(df, 6).groupby("region")["total_amount"].sum() - month(df, 5).groupby("region")["total_amount"].sum()
    result = run("compare_periods", {**MAY_JUNE, "group_by": ["region"]}, sample_profiled)
    rows = result.evidence.data
    assert rows[0]["region"] == change.abs().idxmax()
    assert rows[0]["change"] == round(change[rows[0]["region"]], 2)
    assert {r["region"] for r in rows} == set(change.index)
    # shares of the total change add up to 100
    assert round(sum(r["share_of_change_pct"] for r in rows)) == 100


def test_compare_accepts_explicit_date_ranges_and_counts(sample_profiled):
    _, df = sample_profiled
    dates = pd.to_datetime(kept(df)["order_date"])
    q1 = int(((dates >= "2024-01-01") & (dates <= "2024-03-31")).sum())
    q2 = int(((dates >= "2024-04-01") & (dates <= "2024-06-30")).sum())
    result = run("compare_periods", {
        "agg": "count",
        "period_a": {"start": "2024-01-01", "end": "2024-03-31"},
        "period_b": {"start": "2024-04-01", "end": "2024-06-30"},
    }, sample_profiled)
    row = result.evidence.data[0]
    assert (row["period_a"], row["period_b"], row["change"]) == (q1, q2, q2 - q1)


def test_compare_filtering_on_status_sees_all_orders(sample_profiled):
    _, df = sample_profiled
    refunded = df[df["order_status"] == "Refunded"]
    may = refunded[pd.to_datetime(refunded["order_date"]).dt.month == 5]
    result = run("compare_periods", {
        **MAY_JUNE, "agg": "count", "metric_column": None,
        "filters": [{"column": "order_status", "op": "eq", "value": "Refunded"}],
    }, sample_profiled)
    assert result.evidence.data[0]["period_a"] == len(may)
    assert "Net basis" not in result.evidence.description


@pytest.mark.parametrize("bad, message", [
    ({**MAY_JUNE, "period_a": {"start": "2023-05"}, "period_b": {"start": "2023-06"}}, "No rows fall in either period"),
    ({**MAY_JUNE, "period_a": {"start": "last month"}}, "Cannot read 'last month' as a date"),
    ({**MAY_JUNE, "period_a": {"start": "2024-05-20", "end": "2024-05-01"}}, "before it starts"),
    ({**MAY_JUNE, "metric_column": "revenue"}, "Unknown column 'revenue'"),
    ({**MAY_JUNE, "metric_column": "region"}, "not numeric"),
    ({"agg": "sum", "metric_column": "total_amount", "period_a": {"start": "2024-05"}}, "period_b"),
    ({**MAY_JUNE, "group_by": ["region", "channel"]}, "group_by"),
])
def test_compare_explains_a_bad_request_instead_of_crashing(sample_profiled, bad, message):
    result = run("compare_periods", bad, sample_profiled)
    assert not result.ok and message in result.error


# ---------------------------------------------------------------------------
# find_unusual
# ---------------------------------------------------------------------------

def test_unusual_days_are_real_days_far_from_the_median(sample_profiled):
    _, df = sample_profiled
    daily = kept(df).groupby("order_date")["total_amount"].sum()
    result = run("find_unusual", {"agg": "sum", "metric_column": "total_amount"}, sample_profiled)
    rows = result.evidence.data
    assert rows, "the sample data has a few standout days"
    assert rows[0]["day"] == str(daily.idxmax())[:10] and rows[0]["value"] == round(daily.max(), 2)
    for row in rows:
        assert row["value"] == round(daily[row["day"]], 2)
        assert row["typical"] == round(daily.median(), 2)
        assert row["difference"] == round(row["value"] - row["typical"], 2)


def test_unusual_says_so_when_nothing_stands_out(sample_profiled):
    result = run("find_unusual", {"agg": "sum", "metric_column": "total_amount", "time_grain": "week"}, sample_profiled)
    assert result.ok and result.evidence.data == []
    assert "Nothing unusual" in result.evidence.description


def test_unusual_across_groups_finds_the_biggest_customer(sample_profiled):
    _, df = sample_profiled
    spend = kept(df).groupby("customer_id")["total_amount"].sum()
    result = run("find_unusual", {"agg": "sum", "metric_column": "total_amount", "group_by": ["customer_id"]}, sample_profiled)
    assert result.evidence.data[0]["customer_id"] == spend.idxmax()
    assert result.evidence.data[0]["value"] == round(spend.max(), 2)


def test_unusual_needs_enough_points(sample_profiled):
    result = run("find_unusual", {"agg": "sum", "metric_column": "total_amount", "group_by": ["region"]}, sample_profiled)
    assert not result.ok and "at least 6" in result.error


def test_unusual_handles_identical_values():
    """When every point is the same there is no spread, so nothing can be unusual (and nothing divides by zero)."""
    from models.schemas import ColumnProfile, DataProfile, DType, SemanticRole
    from services.profiler import profile_csv
    import asyncio
    from services.semantic import classify_columns

    lines = ["order_id,order_date,total_amount"] + [f"O{i},2024-01-{i:02d},10" for i in range(1, 11)]
    profile, df = profile_csv("\n".join(lines).encode(), "flat.csv")
    profile = asyncio.run(classify_columns(profile))
    result = execute_tool("find_unusual", {"agg": "sum", "metric_column": "total_amount"}, df, profile)
    assert result.ok and result.evidence.data == []


# ---------------------------------------------------------------------------
# calculate
# ---------------------------------------------------------------------------

def test_calculate_does_the_arithmetic_in_code(sample_profiled):
    result = run("calculate", {"expression": "(592 + 570) / 3500 * 100", "label": "Share lost (%)"},
                 sample_profiled, known={592.0, 570.0, 3500.0})
    assert result.ok and result.evidence.data[0]["result"] == 33.2


def test_calculate_reads_money_formatting(sample_profiled):
    result = run("calculate", {"expression": "$18,435.79 − $16,475.27", "label": "Drop"},
                 sample_profiled, known={18435.79, 16475.27})
    assert result.ok and result.evidence.data[0]["result"] == 1960.52


@pytest.mark.parametrize("expression, known, message", [
    ("18435.79 - 999", {18435.79}, "not in any earlier tool result: 999"),       # an invented input
    ("592 + 570", set(), "not in any earlier tool result"),                      # nothing gathered yet
    ("9 * 9 * 9", {592.0}, "not in any earlier tool result: 9, 9, 9"),           # small numbers get no free pass
    ("__import__('os').system('ls')", set(), "Only numbers"),                    # not arithmetic
    ("592 ** 570", {592.0, 570.0}, "Only numbers"),                              # operator not allowed
    ("abs(592)", {592.0}, "Only numbers"),
    ("592 / (570 - 570)", {592.0, 570.0}, "divide by zero"),
    ("592 +", {592.0}, "Could not read"),
    ("   ", set(), "empty"),
])
def test_calculate_refuses_anything_it_should_not_run(sample_profiled, expression, known, message):
    result = run("calculate", {"expression": expression, "label": "x"}, sample_profiled, known=known)
    assert not result.ok and message in result.error


# ---------------------------------------------------------------------------
# Inside the agent loop
# ---------------------------------------------------------------------------

def test_agent_can_state_a_difference_it_got_from_the_calculator(sample_profiled):
    """Query two months, subtract with the calculator, and the result passes the number check."""
    profile, df = sample_profiled
    may, june = round(month(df, 5)["total_amount"].sum(), 2), round(month(df, 6)["total_amount"].sum(), 2)
    drop = round(may - june, 2)
    model = ScriptedModel(
        tool_use("query_data", {"agg": "sum", "metric_column": "total_amount", "time_grain": "month"}),
        tool_use("calculate", {"expression": f"{may} - {june}", "label": "May to June drop"}, call_id="call_2"),
        text(f"Revenue fell by ${drop:,.2f} from May to June."),
    )
    reply = ask("How many dollars did revenue drop from May to June?", df, profile, client=model)
    assert reply.grounded and [s.ok for s in reply.steps] == [True, True]
    assert [e.id for e in reply.evidence] == ["E1", "E2"]


def test_agent_calculator_rejects_a_number_no_tool_returned(sample_profiled):
    """The model cannot launder an invented figure through the calculator."""
    profile, df = sample_profiled
    model = ScriptedModel(
        tool_use("query_data", {"agg": "sum", "metric_column": "total_amount"}),
        tool_use("calculate", {"expression": "104920.48 - 77777.77", "label": "Made up"}, call_id="call_2"),
        text("I could not compute that."),
    )
    reply = ask("What is revenue minus last year's?", df, profile, client=model)
    assert [s.ok for s in reply.steps] == [True, False]
    error = model.requests[2]["messages"][-1]["content"][0]
    assert error["is_error"] and "77777.77" in error["content"]


def test_agent_answer_from_compare_periods_is_grounded(sample_profiled):
    profile, df = sample_profiled
    change = month(df, 6).groupby("region")["total_amount"].sum() - month(df, 5).groupby("region")["total_amount"].sum()
    model = ScriptedModel(
        tool_use("compare_periods", {**MAY_JUNE, "group_by": ["region"]}),
        text(f"West lost the most: ${abs(change['West']):,.2f} less in June than in May."),
    )
    reply = ask("Which region lost the most from May to June?", df, profile, client=model)
    assert reply.grounded and len(reply.evidence) == 1


def test_all_five_tools_are_offered_to_the_model(sample_profiled):
    profile, df = sample_profiled
    model = ScriptedModel(text("Hi, I'm Pip."))
    ask("hello", df, profile, client=model)
    names = [t["name"] for t in model.requests[0]["tools"]]
    assert names == ["run_template", "query_data", "compare_periods", "find_unusual", "calculate"]
