"""ForexFactory economic calendar & Exness HMR news blackout detection."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .schemas import CalendarEvent

logger = logging.getLogger(__name__)

FOREX_FACTORY_WEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


class CalendarFeeds:
    """Fetches and caches USD economic calendar events for HMR blackout windows."""

    def __init__(self, cache_path: Path | None = None) -> None:
        self.cache_path = cache_path
        self._calendar_cache: list[CalendarEvent] = []
        self._calendar_fetched_at: float = 0.0
        self._calendar_fetched_unix: float = 0.0
        self._calendar_ttl_sec: float = 900.0
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_path is None or not self.cache_path.exists():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            events = [CalendarEvent.model_validate(item) for item in raw.get("events", [])]
            if events:
                self._calendar_cache = events
                self._calendar_fetched_unix = float(raw.get("fetched_at_unix", 0.0))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ignoring corrupt calendar cache %s: %s", self.cache_path, exc)

    def _save_cache(self, events: list[CalendarEvent], fetched_unix: float) -> None:
        if self.cache_path is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_path.with_suffix(f".tmp.{os.getpid()}")
            payload = json.dumps(
                {
                    "fetched_at_unix": fetched_unix,
                    "events": [e.model_dump(mode="json") for e in events],
                },
                ensure_ascii=False,
            )
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self.cache_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed saving calendar cache: %s", exc)

    def is_stale(self, max_age_hours: float = 24.0) -> bool:
        if self._calendar_fetched_unix <= 0.0:
            return True
        return (time.time() - self._calendar_fetched_unix) > max_age_hours * 3600.0

    async def fetch_economic_calendar(self, force: bool = False) -> list[CalendarEvent]:
        now_ts = time.monotonic()
        if not force and self._calendar_cache and (now_ts - self._calendar_fetched_at) < self._calendar_ttl_sec:
            return self._calendar_cache

        events: list[CalendarEvent] = []
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                resp = await client.get(
                    FOREX_FACTORY_WEEK_URL,
                    headers={"User-Agent": "BrandNew-LearningX/1.0"},
                )
                resp.raise_for_status()
                raw_items = resp.json()

            for item in raw_items:
                country = str(item.get("country", "")).upper()
                impact = str(item.get("impact", "")).capitalize()
                if country not in {"USD", "ALL"}:
                    continue
                if impact != "High":
                    continue
                raw_date = str(item.get("date", "")).strip()
                if not raw_date:
                    continue
                try:
                    dt = datetime.fromisoformat(raw_date).astimezone(timezone.utc)
                except ValueError:
                    continue
                events.append(
                    CalendarEvent(
                        title=str(item.get("title", "Unknown Event")).strip(),
                        country=country,
                        impact=impact,
                        event_time_utc=dt,
                        forecast=str(item.get("forecast", "") or "").strip(),
                        previous=str(item.get("previous", "") or "").strip(),
                    )
                )

            events.sort(key=lambda e: e.event_time_utc)
            self._calendar_cache = events
            self._calendar_fetched_at = now_ts
            self._calendar_fetched_unix = time.time()
            self._save_cache(events, self._calendar_fetched_unix)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed fetching ForexFactory calendar: %s", exc)
            return self._calendar_cache
        return events

    def get_hmr_blackout(
        self,
        now_utc: datetime | None = None,
        pre_minutes: int = 15,
        post_minutes: int = 10,
    ) -> tuple[int, str]:
        """Return (blackout_until_unix, reason) if inside a High-impact USD news window."""
        dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        for event in self._calendar_cache:
            if event.impact != "High":
                continue
            start = event.event_time_utc - timedelta(minutes=pre_minutes)
            end = event.event_time_utc + timedelta(minutes=post_minutes)
            if start <= dt <= end:
                return int(end.timestamp()), f"Exness HMR News: {event.title} ({event.country})"
        return 0, ""
