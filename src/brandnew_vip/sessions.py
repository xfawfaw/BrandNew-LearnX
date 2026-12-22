"""XAUUSD session, rollover, Friday late guard, and weekend market-closed filter (UTC)."""

from __future__ import annotations

from datetime import datetime, time, timezone

from .schemas import SessionStatus


def evaluate_session(
    now_utc: datetime | None = None,
    block_rollover_and_weekend: bool = True,
    block_friday_late: bool = True,
) -> SessionStatus:
    """Evaluate UTC clock against XAUUSD closure, rollover, and Friday late guards."""
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    weekday = dt.weekday()  # Mon=0 .. Sun=6
    t = dt.time()

    if weekday == 5:
        return SessionStatus(
            session_name="WEEKEND_CLOSED",
            market_open=False,
            blocked=block_rollover_and_weekend,
            reason="Weekend market closed (Saturday).",
        )
    if weekday == 6 and t < time(22, 0):
        return SessionStatus(
            session_name="WEEKEND_CLOSED",
            market_open=False,
            blocked=block_rollover_and_weekend,
            reason="Weekend market closed (Sunday pre-open).",
        )
    if weekday == 4 and t >= time(21, 55):
        return SessionStatus(
            session_name="WEEKEND_CLOSED",
            market_open=False,
            blocked=block_rollover_and_weekend,
            reason="Weekend market closed (Friday close).",
        )

    if weekday == 4 and t >= time(15, 0):
        return SessionStatus(
            session_name="FRIDAY_LATE_GUARD",
            market_open=True,
            blocked=block_friday_late,
            reason="Blocked: Friday >= 15:00 UTC (22:00 WIB) pre-weekend guard.",
        )

    if time(21, 0) <= t < time(23, 0):
        return SessionStatus(
            session_name="DAILY_ROLLOVER",
            market_open=True,
            blocked=block_rollover_and_weekend,
            reason="Blocked: Daily rollover spread-widening window (21:00-23:00 UTC).",
        )

    if time(7, 0) <= t < time(11, 0):
        return SessionStatus(
            session_name="LONDON_SESSION",
            market_open=True,
            blocked=False,
            reason="Active London session (07:00-11:00 UTC).",
        )
    if time(12, 0) <= t < time(19, 0):
        return SessionStatus(
            session_name="NY_OVERLAP",
            market_open=True,
            blocked=False,
            reason="Active NY / London-NY overlap (12:00-19:00 UTC).",
        )
    return SessionStatus(
        session_name="OPEN_NORMAL",
        market_open=True,
        blocked=False,
        reason="Market open (outside rollover/weekend blocks).",
    )
