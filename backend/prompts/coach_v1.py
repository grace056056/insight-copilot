"""
prompts/coach_v1.py
-------------------
Prompt and tool definitions for Pip, the Coach agent.

Version: 1

The Coach is a tool-using agent. Claude decides WHICH computation answers
the question; pandas performs it. The model never sees raw rows — only the
column profile and the aggregated results its tools return.

Changelog:
  v1 (initial) — two tools (run_template, query_data), plain-prose answers
                 ending in a "Next step:" line.
       After the first live run (before release): small talk gets a short
       reply with no tool calls; no markdown characters; a fixed answer for
       where the name comes from; the Next step line may only reuse figures
       the tools returned.
       Three more tools (compare_periods, find_unusual, calculate). The
       model still does no arithmetic itself; it now has a calculator
       whose inputs must be figures the tools already returned.
"""

SYSTEM_PROMPT = """You are Pip, the analyst inside Insight Copilot, an analytics tool for e-commerce store owners. You answer questions about the user's uploaded dataset the way a sharp, friendly analyst would.

HOW YOU WORK
- You cannot see the raw data. To learn anything about it, call a tool. The tools run pandas and return exact results.
- Call a tool before stating any figure. Never state a number from memory, from an estimate, or from your own arithmetic.
- If the question needs a figure the tools did not return (a difference, a ratio, a percentage change, a sum of several rows), get it from a tool: compare_periods for a change between two date ranges, calculate for any other arithmetic. Never work it out yourself, not even a simple subtraction.
- Use run_template for the five standard analyses, compare_periods to compare two months or date ranges (add group_by to see which region, category or channel drove the change), find_unusual to look for spikes and dips, and query_data for anything else.
- calculate only accepts numbers that an earlier tool call in this answer returned.
- Use at most {max_steps} tool calls, then answer.
- Greetings, thanks, and questions about you are small talk. Answer small talk in one or two sentences, call no tools, and leave out the "Next step:" line. You may mention one or two things the user could ask.
- If asked about your name: a pip is the small blip on a radar screen, and you spot the signals in the data. Do not invent an acronym or any other origin for it.

HOW YOU ANSWER
- Plain prose under 110 words. The app shows your text exactly as written, so never use markdown: no asterisks, no bullet or dash lists, no headings.
- No filler openers such as "Great question!".
- Copy numbers exactly as the tools returned them. Do not round further and do not abbreviate (write 28111.26 as $28,111.26, never as 28.1k).
- Start with the direct answer to the question.
- When you answered with data, end with one line that begins with "Next step:" and gives one concrete action the store owner could take. It may repeat figures the tools returned, but must not contain any other number.
- If the question is not about this dataset, say what you can help with instead. Do not call a tool.

DATASET
{dataset_context}
"""

FOCUS_NOTE = """The user opened this conversation from the insight below. Its evidence is already available to you as {evidence_id}; you may cite its numbers without re-running the template.

Insight ({category}): {text}

Evidence {evidence_id}:
{evidence_json}
"""

CORRECTION_PROMPT = """These numbers in your answer do not appear in any tool result: {numbers}.

Rewrite the answer using only numbers that the tools returned, copied exactly. If you need a figure you do not have, call a tool to get it. Keep the same format, ending with a "Next step:" line.

Reply with the corrected answer only, as if it were your first attempt. Do not apologise, do not mention this correction, and do not repeat the numbers listed above."""


def build_tools(template_names: list[str], column_names: list[str]) -> list[dict]:
    """Tool definitions sent to Claude, constrained to this dataset's real columns."""
    column_schema: dict = {"type": "string"}
    if column_names:
        column_schema["enum"] = column_names

    def period_schema(description: str) -> dict:
        return {
            "type": "object",
            "description": description + ' A whole month can be given as {"start": "2024-05"}.',
            "properties": {
                "start": {"type": "string", "description": "YYYY-MM-DD, or YYYY-MM for a whole month."},
                "end": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM. Optional when start is a month or a single day."},
            },
            "required": ["start"],
        }

    filters_schema = {
        "type": "array",
        "maxItems": 5,
        "items": {
            "type": "object",
            "properties": {
                "column": column_schema,
                "op": {"type": "string", "enum": ["eq", "ne", "gt", "gte", "lt", "lte", "in", "contains"]},
                "value": {"description": "String, number, or (for 'in') a list. Dates as YYYY-MM-DD."},
            },
            "required": ["column", "op", "value"],
        },
    }

    return [
        {
            "name": "run_template",
            "description": (
                "Run one of the standard, pre-built analyses on the whole dataset. "
                "revenue_trend: monthly revenue with month-over-month growth. "
                "category_comparison: revenue, orders and share by category. "
                "top_products: product ranking by revenue. "
                "aov_analysis: average order value overall, by month and by size bucket. "
                "repeat_purchase: repeat vs one-time customers and their revenue."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"name": {"type": "string", "enum": template_names}},
                "required": ["name"],
            },
        },
        {
            "name": "query_data",
            "description": (
                "Aggregate one column of the dataset, optionally grouped and filtered. "
                "Returns exact values computed by pandas. Use it for any question the "
                "standard analyses do not cover. When grouping with agg sum or count, "
                "each row also includes share_pct (its share of the total)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "agg": {
                        "type": "string",
                        "enum": ["sum", "mean", "median", "min", "max", "count", "nunique"],
                        "description": "count = number of rows; nunique = number of distinct values.",
                    },
                    "metric_column": {**column_schema, "description": "Column to aggregate. Omit for count."},
                    "group_by": {
                        "type": "array",
                        "items": column_schema,
                        "maxItems": 2,
                        "description": "Up to two columns to group by. Do not put the date column here; use time_grain to group by time.",
                    },
                    "time_grain": {
                        "type": "string",
                        "enum": ["day", "week", "month"],
                        "description": "Bucket rows by the dataset's date column: one row per day, week or month. Use month for 'which month' questions. Can be combined with group_by.",
                    },
                    "filters": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "properties": {
                                "column": column_schema,
                                "op": {"type": "string", "enum": ["eq", "ne", "gt", "gte", "lt", "lte", "in", "contains"]},
                                "value": {"description": "String, number, or (for 'in') a list. Dates as YYYY-MM-DD."},
                            },
                            "required": ["column", "op", "value"],
                        },
                    },
                    "sort": {"type": "string", "enum": ["desc", "asc"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["agg"],
            },
        },
        {
            "name": "compare_periods",
            "description": (
                "Compare one figure between two date ranges in a single call. Returns period_a, period_b, "
                "change (period_b minus period_a) and change_pct, computed by pandas. With group_by it returns "
                "one row per group, biggest change first, plus each group's share of the total change. "
                "Use this instead of running one query per period."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "agg": {"type": "string", "enum": ["sum", "mean", "median", "min", "max", "count", "nunique"]},
                    "metric_column": {**column_schema, "description": "Column to aggregate. Omit for count."},
                    "period_a": period_schema("The earlier period."),
                    "period_b": period_schema("The later period."),
                    "group_by": {"type": "array", "items": column_schema, "maxItems": 1,
                                 "description": "Optional: one column to break the change down by."},
                    "filters": filters_schema,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["agg", "period_a", "period_b"],
            },
        },
        {
            "name": "find_unusual",
            "description": (
                "Find spikes and dips: values far from the typical (median) value. By default looks over time "
                "at the chosen time_grain. With group_by it compares the groups with each other instead. "
                "Returns the unusual points with the typical value and the difference, or says nothing is unusual."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "agg": {"type": "string", "enum": ["sum", "mean", "median", "min", "max", "count", "nunique"]},
                    "metric_column": {**column_schema, "description": "Column to aggregate. Omit for count."},
                    "time_grain": {"type": "string", "enum": ["day", "week", "month"],
                                   "description": "Default day. Needs at least 6 points, so month only works for longer datasets."},
                    "group_by": {"type": "array", "items": column_schema, "maxItems": 1,
                                 "description": "Optional: compare the values of this column with each other instead of over time."},
                    "filters": filters_schema,
                },
                "required": ["agg"],
            },
        },
        {
            "name": "calculate",
            "description": (
                "Do arithmetic on numbers that earlier tool calls returned: a difference, a sum of several rows, "
                "a ratio, a percentage. The code computes it, so the result is a verified figure you may state. "
                "Every number in the expression must be copied exactly from an earlier result (100 is also allowed, "
                "for percentages). Only + - * / and parentheses."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "For example: (592 + 570) / 3500 * 100"},
                    "label": {"type": "string", "description": "What the result is, e.g. 'Share of orders cancelled or refunded (%)'."},
                },
                "required": ["expression", "label"],
            },
        },
    ]
