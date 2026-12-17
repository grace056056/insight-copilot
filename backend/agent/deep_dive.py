"""
agent/deep_dive.py
------------------
Deep dive: the user gives Pip a goal instead of a question, and Pip runs a
whole investigation.

    goal
      → PLAN     Claude writes 2-6 questions            (validated by the backend)
      → EXECUTE  each question goes through normal Pip  (pandas computes, numbers checked)
      → REVIEW   Claude may add up to 2 follow-ups      (the "adjust to what you found" step)
      → REPORT   Claude writes it up                    (every number checked again)

This is the plan-and-execute agent pattern. The difference from a normal
Pip question is who decides the steps: in a question, the user does, one at
a time; here, the agent does.

What keeps it safe:
  - The plan is data, not code. It is a list of questions, and each one runs
    through the same two validated tools as any other Pip question.
  - A hard budget of model calls for the whole investigation. When it runs
    out, Pip stops and reports what it has.
  - The report is checked against the evidence from every step. Unverified
    numbers get one rewrite; if any remain, the report is flagged.
  - Any failure of the plan, review or report call falls back to a fixed
    plan or a plain summary. A deep dive never returns an error page.

Interview talking point:
  "A single-question agent only needs a loop. An agent that pursues a goal
  needs a plan, a budget, and a way to change the plan when a result is
  surprising. I kept the planner away from the data entirely: it can only
  propose questions, and each question is answered by the tool-restricted
  agent I already had."
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

import pandas as pd

from agent.coach import _mock_answer, _plain_text, _profile_numbers, answer_question_sync
from agent.grounding import collect_evidence_numbers, find_unverified
from agent.tools import dataset_context, evidence_for_model, runnable_template_names
from config import settings
from models.coach import (
    CoachEvidence, CoachRequest, DeepDiveReport, DeepDiveRequest, Finding, PlanStep,
)
from models.schemas import DataProfile, SemanticRole

logger = logging.getLogger(__name__)

MIN_PLAN_STEPS = 2
MAX_QUESTION_CHARS = 300
EVIDENCE_ROWS_FOR_REPORT = 12


class BudgetedClient:
    """Counts model calls so one deep dive cannot run past its budget."""

    def __init__(self, client, limit: int):
        self._client = client
        self.limit = limit
        self.calls = 0
        self.errors = 0
        self.messages = self

    @property
    def spent(self) -> bool:
        return self.calls >= self.limit

    def create(self, **kwargs):
        self.calls += 1
        try:
            return self._client.messages.create(**kwargs)
        except Exception:
            self.errors += 1
            raise

    @property
    def never_worked(self) -> bool:
        """Every call failed (bad key, no credit, outage): the run was really demo mode."""
        return self.calls > 0 and self.errors == self.calls


async def investigate(
    request: DeepDiveRequest,
    df: pd.DataFrame,
    profile: DataProfile,
    client=None,
) -> DeepDiveReport:
    """Run one deep dive. `client` lets tests inject a scripted model.

    The Anthropic SDK is synchronous and a deep dive makes many calls, so the
    whole run happens in a worker thread to keep the server responsive.
    """
    return await asyncio.to_thread(_investigate, request, df, profile, client)


def _investigate(request: DeepDiveRequest, df: pd.DataFrame, profile: DataProfile, client) -> DeepDiveReport:
    use_claude = client is not None or bool(settings.ANTHROPIC_API_KEY)
    if not use_claude:
        return _run(request.goal, df, profile, client=None)

    if client is None:
        import anthropic
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=60.0)
    try:
        return _run(request.goal, df, profile, BudgetedClient(client, settings.DEEP_DIVE_MAX_MODEL_CALLS))
    except Exception as e:
        logger.error("Deep dive failed (%s) — falling back to demo mode", e)
        return _run(request.goal, df, profile, client=None)


# ---------------------------------------------------------------------------
# The investigation
# ---------------------------------------------------------------------------

def _run(goal: str, df: pd.DataFrame, profile: DataProfile, client: BudgetedClient | None) -> DeepDiveReport:
    plan = _plan(goal, df, profile, client)
    findings: list[Finding] = []
    evidence: list[CoachEvidence] = []
    stopped_early = False

    def execute(steps: list[PlanStep]) -> None:
        nonlocal stopped_early
        for step in steps:
            if client is not None and client.spent:
                stopped_early = True
                return
            findings.append(_execute_step(step, df, profile, client, evidence))

    execute(plan)

    if client is not None and not client.spent:
        follow_ups = _review(goal, plan, findings, profile, client)
        plan += follow_ups
        execute(follow_ups)

    useful = [f for f in findings if f.ok]
    report = _write_report(goal, useful, evidence, profile, client)

    return DeepDiveReport(
        goal=goal,
        plan=plan,
        findings=findings,
        evidence=evidence,
        model_calls=client.calls if client else 0,
        stopped_early=stopped_early,
        mode="claude" if client is not None and not client.never_worked else "mock",
        **report,
    )


def _execute_step(
    step: PlanStep,
    df: pd.DataFrame,
    profile: DataProfile,
    client: BudgetedClient | None,
    evidence: list[CoachEvidence],
) -> Finding:
    """Answer one planned question with the normal Pip agent and file its evidence."""
    if client is None:
        reply = _mock_answer(CoachRequest(question=step.question), df, profile)
    else:
        reply = answer_question_sync(CoachRequest(question=step.question), df, profile, client)

    # Each Pip reply numbers its evidence from E1. Renumber so ids are unique across the report.
    ids = []
    for item in reply.evidence:
        new_id = f"E{len(evidence) + 1}"
        evidence.append(CoachEvidence(id=new_id, title=item.title, evidence=item.evidence))
        ids.append(new_id)

    return Finding(
        step_id=step.id,
        question=step.question,
        answer=reply.answer,
        evidence_ids=ids,
        ok=bool(ids),
        grounded=reply.grounded,
    )


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

def _plan(goal: str, df: pd.DataFrame, profile: DataProfile, client: BudgetedClient | None) -> list[PlanStep]:
    if client is not None:
        from prompts.deep_dive_v1 import PLAN_SYSTEM, PLAN_USER
        raw = _ask_json(
            client,
            PLAN_SYSTEM.format(
                dataset_context=dataset_context(profile, df),
                template_names=", ".join(runnable_template_names(profile)) or "none",
                min_steps=MIN_PLAN_STEPS,
                max_steps=settings.DEEP_DIVE_MAX_PLAN_STEPS,
            ),
            PLAN_USER.format(goal=goal),
        )
        steps = _valid_steps(raw.get("steps") if raw else None, settings.DEEP_DIVE_MAX_PLAN_STEPS, origin="plan")
        if len(steps) >= MIN_PLAN_STEPS:
            return steps
        logger.warning("Planner returned no usable plan — using the default plan")
    return _default_plan(profile)


def _valid_steps(raw, limit: int, origin: str, start_id: int = 1, seen: set[str] | None = None) -> list[PlanStep]:
    """Keep only well-formed, non-duplicate questions, up to the limit.

    The model's plan is treated as untrusted input: anything that is not a
    short question string is dropped rather than passed along.
    """
    seen = set(seen or ())
    steps: list[PlanStep] = []
    if not isinstance(raw, list):
        return steps
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str):
            continue
        question = " ".join(item["question"].split())[:MAX_QUESTION_CHARS]
        key = question.lower().rstrip("?. ")
        if not key or key in seen:
            continue
        seen.add(key)
        why = item.get("why") if isinstance(item.get("why"), str) else ""
        steps.append(PlanStep(id=start_id + len(steps), question=question, why=" ".join(why.split())[:200], origin=origin))
        if len(steps) == limit:
            break
    return steps


def _default_plan(profile: DataProfile) -> list[PlanStep]:
    """A sensible fixed investigation, built from the columns this dataset has.

    Used in demo mode and whenever the planner's reply can't be used. Every
    question is phrased so the keyword router can answer it without Claude.
    """
    def column(role: SemanticRole) -> str | None:
        return next((c.name for c in profile.columns if c.semantic_role == role), None)

    has = {role: column(role) for role in (
        SemanticRole.REVENUE, SemanticRole.DATE, SemanticRole.CATEGORY,
        SemanticRole.REGION, SemanticRole.CUSTOMER_ID, SemanticRole.STATUS,
    )}
    candidates = [
        (SemanticRole.REVENUE, None, "What is total revenue?", "Sets the baseline for everything else"),
        (SemanticRole.REVENUE, SemanticRole.DATE, "How did revenue change month by month?", "Shows when revenue rose or fell"),
        (SemanticRole.REVENUE, SemanticRole.CATEGORY, "Which category has the lowest revenue?", "Shows which categories lead and trail"),
        (SemanticRole.REVENUE, SemanticRole.REGION, "Which region brings in the most revenue?", "Shows where sales come from"),
        (SemanticRole.REVENUE, SemanticRole.CUSTOMER_ID, "What percentage of customers are repeat buyers?", "Shows how much depends on returning customers"),
        (SemanticRole.REVENUE, SemanticRole.STATUS, "How much money was refunded?", "Shows revenue lost after the sale"),
    ]
    questions = [
        {"question": q, "why": why}
        for first, second, q, why in candidates
        if has[first] and (second is None or has[second])
    ]
    if not questions:
        questions = [{"question": "How many orders are there?", "why": "The dataset has no revenue column to analyze"}]
    return _valid_steps(questions, settings.DEEP_DIVE_MAX_PLAN_STEPS, origin="plan")


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def _review(goal: str, plan: list[PlanStep], findings: list[Finding], profile: DataProfile, client: BudgetedClient) -> list[PlanStep]:
    """Let the model add follow-up questions after seeing the first results."""
    if settings.DEEP_DIVE_MAX_FOLLOW_UPS <= 0 or not any(f.ok for f in findings):
        return []
    from prompts.deep_dive_v1 import REVIEW_SYSTEM
    raw = _ask_json(
        client,
        REVIEW_SYSTEM.format(
            goal=goal,
            findings="\n".join(f"- Q: {f.question}\n  A: {f.answer}" for f in findings if f.ok),
            max_follow_ups=settings.DEEP_DIVE_MAX_FOLLOW_UPS,
            column_names=", ".join(c.name for c in profile.columns),
        ),
        "Review the findings and reply with the JSON.",
    )
    asked = {s.question.lower().rstrip("?. ") for s in plan}
    return _valid_steps(
        raw.get("follow_ups") if raw else None,
        settings.DEEP_DIVE_MAX_FOLLOW_UPS,
        origin="follow_up",
        start_id=len(plan) + 1,
        seen=asked,
    )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _write_report(
    goal: str,
    findings: list[Finding],
    evidence: list[CoachEvidence],
    profile: DataProfile,
    client: BudgetedClient | None,
) -> dict:
    if not findings:
        return {
            "headline": "I couldn't find anything in this data that answers that goal.",
            "summary": "None of the steps I tried produced a result. Try a goal about revenue, orders, customers or products.",
            "recommendation": None,
            "limits": None,
            "grounded": True,
            "unverified_numbers": [],
        }

    known = (
        collect_evidence_numbers([[e.evidence.data, e.evidence.description, len(e.evidence.data)] for e in evidence])
        | _profile_numbers(profile)
    )

    def check(report: dict) -> list[str]:
        text = " ".join(str(report.get(k) or "") for k in ("headline", "summary", "recommendation", "limits"))
        return find_unverified(text, known, goal)

    if client is not None and not client.spent:
        from prompts.deep_dive_v1 import REPORT_CORRECTION, REPORT_SYSTEM
        by_id = {e.id: e for e in evidence}
        blocks = []
        for f in findings:
            data = [
                {"evidence_id": i, **evidence_for_model(by_id[i].evidence)}
                for i in f.evidence_ids
            ]
            for d in data:
                d["data"] = d.get("data", [])[:EVIDENCE_ROWS_FOR_REPORT]
            blocks.append(
                f"Step {f.step_id} [{', '.join(f.evidence_ids)}]\nQ: {f.question}\nA: {f.answer}\n"
                f"Data: {json.dumps(data, default=str)}"
            )
        system = REPORT_SYSTEM.format(goal=goal, findings="\n\n".join(blocks))
        messages = [{"role": "user", "content": "Write the report as JSON."}]

        report = _clean_report(_ask_json(client, system, messages=messages))
        if report:
            unverified = check(report)
            if unverified and not client.spent:
                messages += [
                    {"role": "assistant", "content": json.dumps(report)},
                    {"role": "user", "content": REPORT_CORRECTION.format(numbers=", ".join(unverified))},
                ]
                rewritten = _clean_report(_ask_json(client, system, messages=messages))
                if rewritten:
                    report = rewritten
                    unverified = check(report)
            return {**report, "grounded": not unverified, "unverified_numbers": unverified}
        logger.warning("Report writer returned nothing usable — assembling the report from the findings")

    # Demo mode, or the writer failed: put the findings together as they are.
    # Each finding already passed its own number check when the step ran.
    # One finding per line; the panel keeps the line breaks.
    count = len(findings)
    report = {
        "headline": f"Pip ran {count} {'analysis' if count == 1 else 'analyses'} for this goal. Here is what each one found.",
        "summary": "\n".join(f.answer for f in findings),
        "recommendation": None,
        "limits": "This lists what was computed. It does not explain why the numbers moved.",
    }
    unverified = check(report)
    return {**report, "grounded": not unverified, "unverified_numbers": unverified}


def _clean_report(raw: dict | None) -> dict | None:
    """Accept the report only if it has a headline and a summary as text."""
    if not raw or not isinstance(raw.get("headline"), str) or not isinstance(raw.get("summary"), str):
        return None
    if not raw["headline"].strip() or not raw["summary"].strip():
        return None

    def text(key: str) -> str | None:
        value = raw.get(key)
        return _plain_text(value) or None if isinstance(value, str) else None

    return {
        "headline": text("headline"),
        "summary": text("summary"),
        "recommendation": text("recommendation"),
        "limits": text("limits"),
    }


# ---------------------------------------------------------------------------
# Model call helper
# ---------------------------------------------------------------------------

def _ask_json(client: BudgetedClient, system: str, user: str | None = None, messages: list[dict] | None = None) -> dict | None:
    """One model call that must return a JSON object. Anything else becomes None.

    Returning None (instead of raising) lets each caller choose its own
    fallback: a default plan, no follow-ups, or a plain summary.
    """
    if client.spent:
        return None
    try:
        response = client.create(
            model=settings.ANTHROPIC_MODEL,
            max_tokens=settings.DEEP_DIVE_MAX_TOKENS,
            system=system,
            messages=messages or [{"role": "user", "content": user}],
        )
        raw = "".join(b.text for b in response.content if b.type == "text").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception as e:
        logger.warning("Deep dive model call did not return usable JSON: %s", e)
        return None
