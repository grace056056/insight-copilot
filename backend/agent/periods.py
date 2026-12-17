"""
agent/periods.py
----------------
Three more tools for Pip. Like query_data, each one takes a small validated
spec and returns Evidence computed by pandas or plain arithmetic.

  compare_periods — one metric in two date ranges, with change and % change
  find_unusual    — points that sit far from the typical value
  calculate       — arithmetic on numbers earlier tools returned

Why these three: Pip is not allowed to do arithmetic itself, because a
number the model works out in its head cannot be checked. Before these
tools existed that rule had a cost. Pip could show May and June side by
side but could not state the difference, and comparing two months by region
took a dozen separate queries. Now the code does the subtraction, so the
result is a verified number like any other.

Interview talking point:
  "My number check forbids the model from computing anything. The eval
  showed the cost of that: answers that stopped short of the obvious next
  figure, and one where the model added buckets itself and got flagged.
  The fix was not to relax the check but to give the model a calculator
  tool whose inputs must themselves be verified numbers."
"""

from __future__ import annotations

import ast
import operator
import re

import pandas as pd

from agent.query import QueryError, _clean_row, _date_column, _filter_mask, _NUMERIC_AGGS, _scalar
from analysis.revenue_basis import net_basis
from models.coach import Agg, CalcSpec, CompareSpec, OutlierSpec, Period
from models.schemas import ChartType, DataProfile, Evidence

MIN_POINTS_FOR_UNUSUAL = 6
UNUSUAL_THRESHOLD = 3.0      # how many "typical deviations" away counts as unusual
MAX_UNUSUAL_ROWS = 10


# ---------------------------------------------------------------------------
# Shared preparation: validate columns, apply net basis and filters
# ---------------------------------------------------------------------------

def _prepare(df: pd.DataFrame, profile: DataProfile, agg: Agg, metric_column, group_by, filters):
    """Return (rows to use, the metric series name, a note about excluded orders)."""
    columns = list(df.columns)

    def require(col: str) -> str:
        if col not in df.columns:
            raise QueryError(f"Unknown column '{col}'. Available columns: {', '.join(columns)}")
        return col

    if agg != Agg.COUNT and not metric_column:
        raise QueryError(f"agg '{agg.value}' needs a metric_column.")
    if metric_column:
        require(metric_column)
        if agg in _NUMERIC_AGGS and pd.to_numeric(df[metric_column], errors="coerce").notna().sum() == 0:
            raise QueryError(f"Column '{metric_column}' is not numeric, so it cannot be used with '{agg.value}'.")
    for g in group_by:
        require(g)

    basis = net_basis(df, profile)
    asks_about_status = basis.status_column in group_by or any(f.column == basis.status_column for f in filters)
    work, note = df, ""
    if basis.applied and not asks_about_status:
        work, note = basis.df, basis.note()
    for f in filters:
        work = work[_filter_mask(work, require(f.column), f)]
    return work, note


def _measure(rows: pd.DataFrame, agg: Agg, metric_column: str | None) -> float:
    if agg == Agg.COUNT:
        return float(len(rows))
    series = rows[metric_column]
    if agg in _NUMERIC_AGGS:
        series = pd.to_numeric(series, errors="coerce")
    return _scalar(series, agg.value)


def _metric_name(agg: Agg, metric_column: str | None) -> str:
    return "Number of rows" if agg == Agg.COUNT else f"{agg.value.capitalize()} of {metric_column}"


# ---------------------------------------------------------------------------
# compare_periods
# ---------------------------------------------------------------------------

def _resolve(period: Period) -> tuple[pd.Timestamp, pd.Timestamp, str]:
    """Turn "2024-05" or a pair of dates into (first day, last day, label)."""
    def parse(text: str, end: bool) -> pd.Timestamp:
        text = text.strip()
        if re.fullmatch(r"\d{4}-\d{1,2}", text):
            month = pd.Period(text, freq="M")
            return (month.end_time if end else month.start_time).normalize()
        stamp = pd.to_datetime(text, errors="coerce")
        if pd.isna(stamp):
            raise QueryError(f"Cannot read '{text}' as a date. Use YYYY-MM-DD, or YYYY-MM for a whole month.")
        return stamp.normalize()

    start = parse(period.start, end=False)
    end = parse(period.end or period.start, end=True)
    if end < start:
        raise QueryError(f"Period ends ({end.date()}) before it starts ({start.date()}).")
    whole_month = start.day == 1 and end == (start + pd.offsets.MonthEnd(0)).normalize()
    label = start.strftime("%Y-%m") if whole_month else f"{start.date()} to {end.date()}"
    return start, end, label


def compare_periods(df: pd.DataFrame, profile: DataProfile, spec: CompareSpec) -> Evidence:
    work, note = _prepare(df, profile, spec.agg, spec.metric_column, spec.group_by, spec.filters)
    dates = pd.to_datetime(work[_date_column(profile, df)], errors="coerce")

    a_start, a_end, a_label = _resolve(spec.period_a)
    b_start, b_end, b_label = _resolve(spec.period_b)
    in_a = work[(dates >= a_start) & (dates <= a_end)]
    in_b = work[(dates >= b_start) & (dates <= b_end)]
    if len(in_a) == 0 and len(in_b) == 0:
        raise QueryError(f"No rows fall in either period ({a_label}, {b_label}). Check the dataset's date range.")

    def row(label: dict, a_rows: pd.DataFrame, b_rows: pd.DataFrame) -> dict:
        a, b = _measure(a_rows, spec.agg, spec.metric_column), _measure(b_rows, spec.agg, spec.metric_column)
        a, b = (0.0 if pd.isna(a) else a), (0.0 if pd.isna(b) else b)
        change = b - a
        return {
            **label,
            "period_a": round(a, 2),
            "period_b": round(b, 2),
            "change": round(change, 2),
            "change_pct": round(change / a * 100, 1) if a else None,
        }

    if not spec.group_by:
        data = [row({}, in_a, in_b)]
        chart, x_key = ChartType.METRIC, "change"
    else:
        group = spec.group_by[0]
        names = sorted(set(in_a[group].astype(str)) | set(in_b[group].astype(str)))
        data = [
            row({group: name}, in_a[in_a[group].astype(str) == name], in_b[in_b[group].astype(str) == name])
            for name in names
        ]
        # Totals add up across groups only for sums and counts, so only then is a share meaningful.
        if spec.agg in (Agg.SUM, Agg.COUNT):
            total_change = sum(r["change"] for r in data)
            if total_change:
                for r in data:
                    r["share_of_change_pct"] = round(r["change"] / total_change * 100, 1)
        data.sort(key=lambda r: abs(r["change"]), reverse=True)
        data = data[: spec.limit]
        chart, x_key = ChartType.BAR, group

    by = f" by {spec.group_by[0]}" if spec.group_by else ""
    return Evidence(
        template_used="compare_periods",
        description=(
            f"{_metric_name(spec.agg, spec.metric_column)}{by}: period_a is {a_label}, period_b is {b_label}. "
            f"change = period_b - period_a. Computed by pandas over {len(in_a):,} and {len(in_b):,} rows." + note
        ),
        data=[_clean_row(r) for r in data],
        chart_type=chart,
        x_key=x_key,
        y_key="change",
        group_key=None,
        highlight=None,
    )


# ---------------------------------------------------------------------------
# find_unusual
# ---------------------------------------------------------------------------

def find_unusual(df: pd.DataFrame, profile: DataProfile, spec: OutlierSpec) -> Evidence:
    """Flag points far from the typical value.

    "Typical" is the median, and distance is measured in median absolute
    deviations (MAD). Unlike the mean and standard deviation, these are not
    dragged around by the very outliers we are looking for.
    """
    work, note = _prepare(df, profile, spec.agg, spec.metric_column, spec.group_by, spec.filters)

    if spec.group_by:
        key_name = spec.group_by[0]
        keys = work[key_name].astype(str)
        scope = f"across {key_name} values"
    else:
        key_name = spec.time_grain
        dates = pd.to_datetime(work[_date_column(profile, df)], errors="coerce")
        freq = {"day": "D", "week": "W", "month": "M"}[spec.time_grain]
        periods = dates.dt.to_period(freq)
        if spec.time_grain == "week" and dates.notna().any():
            # A week cut off by the start or end of the data would look unusually low.
            first, last = dates.min(), dates.max()
            partial = (periods.dt.start_time < first.normalize()) | (periods.dt.end_time.dt.normalize() > last.normalize())
            work, periods = work[~partial], periods[~partial]
        keys = periods.astype(str).where(periods.notna())
        scope = f"by {spec.time_grain}"

    if spec.agg == Agg.COUNT:
        values = work.groupby(keys).size().astype(float)
    else:
        series = work[spec.metric_column]
        if spec.agg in _NUMERIC_AGGS:
            series = pd.to_numeric(series, errors="coerce")
        values = series.groupby(keys).agg(spec.agg.value).astype(float)
    values = values.dropna()

    if len(values) < MIN_POINTS_FOR_UNUSUAL:
        raise QueryError(
            f"Only {len(values)} points {scope}; at least {MIN_POINTS_FOR_UNUSUAL} are needed to say what is unusual. "
            "Try a finer time_grain."
        )

    typical = float(values.median())
    spread = float((values - typical).abs().median()) * 1.4826   # scaled so it is comparable to a standard deviation
    low, high = typical - UNUSUAL_THRESHOLD * spread, typical + UNUSUAL_THRESHOLD * spread

    flagged = values[(values < low) | (values > high)] if spread > 0 else values.iloc[0:0]
    flagged = flagged.reindex((flagged - typical).abs().sort_values(ascending=False).index).head(MAX_UNUSUAL_ROWS)
    data = [
        {
            key_name: str(key),
            "value": round(float(v), 2),
            "typical": round(typical, 2),
            "difference": round(float(v) - typical, 2),
            "direction": "high" if v > typical else "low",
        }
        for key, v in flagged.items()
    ]
    found = f"{len(data)} unusual" if data else "Nothing unusual"
    return Evidence(
        template_used="find_unusual",
        description=(
            f"{_metric_name(spec.agg, spec.metric_column)} {scope}: {found} among {len(values):,} points. "
            f"Typical value (median) is {typical:,.2f}; the normal range is {max(low, 0) if values.min() >= 0 else low:,.2f} "
            f"to {high:,.2f}. Computed by pandas." + note
        ),
        data=data,
        chart_type=ChartType.BAR,
        x_key=key_name,
        y_key="value",
        group_key=None,
        highlight=None,
    )


# ---------------------------------------------------------------------------
# calculate
# ---------------------------------------------------------------------------

_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_ALWAYS_ALLOWED = 100     # needed to turn a ratio into a percentage


def _evaluate(node: ast.AST) -> float:
    """Walk the parsed expression. Only numbers and + - * / are allowed."""
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        left, right = _evaluate(node.left), _evaluate(node.right)
        if isinstance(node.op, ast.Div) and right == 0:
            raise QueryError("Cannot divide by zero.")
        return _OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _evaluate(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    raise QueryError("Only numbers, parentheses and + - * / are allowed in an expression.")


def calculate(spec: CalcSpec, known_numbers: set[float]) -> Evidence:
    """Evaluate arithmetic whose every input is a number an earlier tool returned.

    The expression is parsed, never executed: the model's text goes through
    Python's parser and a small walker that accepts numbers and four
    operators and rejects everything else (names, calls, attributes).
    """
    cleaned = re.sub(r"[$,%\s]", "", spec.expression).replace("×", "*").replace("÷", "/").replace("−", "-")
    if not cleaned:
        raise QueryError("The expression is empty.")

    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        raise QueryError(f"Could not read '{spec.expression}' as arithmetic.")

    # Stricter than the answer check: no number is waved through for being small.
    # Otherwise 9 * 9 * 9 would turn three "harmless" digits into a verified 729.
    literals = [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool)]
    known = {abs(k) for k in known_numbers}
    unknown = [str(v) for v in literals if v != _ALWAYS_ALLOWED and not any(abs(v - k) <= 0.005 for k in known)]
    if unknown:
        raise QueryError(
            f"These numbers are not in any earlier tool result: {', '.join(unknown)}. "
            "Use only figures a tool returned, copied exactly, or run a tool to get them first."
        )
    result = round(_evaluate(tree), 2)

    label = " ".join(spec.label.split())
    return Evidence(
        template_used="calculate",
        description=f"{label}: {spec.expression.strip()} = {result:,.2f}. Arithmetic done in code on figures from earlier results.",
        data=[{"calculation": label, "expression": spec.expression.strip(), "result": result}],
        chart_type=ChartType.METRIC,
        x_key="calculation",
        y_key="result",
        group_key=None,
        highlight=None,
    )
