"""
routers/coach.py
----------------
Endpoints for Pip, the conversational agent. ("Pip" is the product name;
the code calls it "coach", its role, to stay clear of Python's `pip`.)

  GET  /api/coach/briefing — starter questions for the loaded dataset
  POST /api/coach/ask      — answer one question, with evidence and a step trace
  POST /api/coach/investigate — Deep dive: plan, run and report on a goal

The conversation history lives in the browser and is sent with each
request, so the backend stays stateless per question.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import APIRouter, HTTPException, Request

from agent import mock_router
from agent.coach import answer_question
from agent.deep_dive import investigate
from config import settings
from models.coach import CoachBriefing, CoachReply, CoachRequest, DeepDiveReport, DeepDiveRequest
from routers.upload import get_current_data

router = APIRouter(prefix="/coach", tags=["coach"])

# Sliding-window rate limit per client IP. Only enforced when a real API key
# is set — it exists to cap spend on a public demo, and mock mode costs nothing.
_WINDOW_SECONDS = 3600
_recent_calls: dict[str, deque[float]] = defaultdict(deque)
_recent_deep_dives: dict[str, deque[float]] = defaultdict(deque)


def _check_window(calls: deque[float], limit: int, message: str) -> None:
    now = time.monotonic()
    while calls and now - calls[0] > _WINDOW_SECONDS:
        calls.popleft()
    if len(calls) >= limit:
        raise HTTPException(status_code=429, detail=message)
    calls.append(now)


def _enforce_rate_limit(client_ip: str) -> None:
    if not settings.ANTHROPIC_API_KEY:
        return
    _check_window(
        _recent_calls[client_ip],
        settings.COACH_RATE_LIMIT_PER_HOUR,
        "Pip has reached its hourly question limit for this demo. Please try again later.",
    )


def _enforce_deep_dive_limit(client_ip: str) -> None:
    """A deep dive costs several times what a question does, so it has its own, lower limit."""
    if not settings.ANTHROPIC_API_KEY:
        return
    _check_window(
        _recent_deep_dives[client_ip],
        settings.DEEP_DIVE_RATE_LIMIT_PER_HOUR,
        "Pip has reached its hourly deep-dive limit for this demo. You can still ask single questions.",
    )


def _client_ip(request: Request) -> str:
    # Behind a hosting proxy every request shares the proxy's address, so
    # prefer the original client address it forwards.
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def _mode() -> str:
    return "claude" if settings.ANTHROPIC_API_KEY else "mock"


def _require_dataset():
    current = get_current_data()
    profile, df = current.get("profile"), current.get("dataframe")
    if profile is None or df is None:
        raise HTTPException(
            status_code=400,
            detail="No dataset loaded. Upload a CSV or load the sample dataset first.",
        )
    return profile, df


@router.get("/briefing", response_model=CoachBriefing)
async def briefing():
    """Starter questions tailored to the columns this dataset actually has."""
    profile, _ = _require_dataset()
    return CoachBriefing(suggestions=mock_router.starter_suggestions(profile), mode=_mode())


@router.post("/ask", response_model=CoachReply)
async def ask(body: CoachRequest, request: Request):
    """Answer one question about the loaded dataset."""
    profile, df = _require_dataset()

    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Ask a question first.")
    if len(question) > settings.COACH_MAX_QUESTION_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"That question is too long. Keep it under {settings.COACH_MAX_QUESTION_CHARS} characters.",
        )
    body.question = question

    _enforce_rate_limit(_client_ip(request))
    return await answer_question(body, df, profile)


@router.post("/investigate", response_model=DeepDiveReport)
async def deep_dive(body: DeepDiveRequest, request: Request):
    """Deep dive: Pip plans an investigation of a goal, runs it, and reports back."""
    profile, df = _require_dataset()

    goal = body.goal.strip()
    if not goal:
        raise HTTPException(status_code=400, detail="Tell Pip what to look into first.")
    if len(goal) > settings.DEEP_DIVE_MAX_GOAL_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"That goal is too long. Keep it under {settings.DEEP_DIVE_MAX_GOAL_CHARS} characters.",
        )
    body.goal = goal

    _enforce_deep_dive_limit(_client_ip(request))
    return await investigate(body, df, profile)
