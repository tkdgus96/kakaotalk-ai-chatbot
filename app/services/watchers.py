"""Background loop for features that act on their own schedule.

- MapleStory notices: every 10 minutes
- MapleStory events ending soon: daily at 10:00 KST
- Owner's weekly bosses: Wednesday 21:00 KST (before the Thursday reset)
- Stock condition alerts: every 5 minutes
- Rain condition alerts: each alert's own hour
- Patch notes after a deploy: checked every 10 minutes
- Meso prices from gamebit: stored every 10 minutes (candle chart history)
- Stale personal Nexon keys and old key links: purged daily at 04:00
- Weekly room report (`!방리포트 켜기`): Monday 10:00
"""

from __future__ import annotations

import asyncio
import time

from app.boss.utils.week import now_kst
from app.dependencies import logger
from app.services import condition_alerts, maple_keys, maple_watch, patch_notes, room_stats
from app.tools import meso

TICK_SECONDS = 60
NOTICE_EVERY = 600
STOCK_EVERY = 300
PATCH_EVERY = 600
MESO_EVERY = 600
PURGE_HOUR = 4
EVENT_HOUR = 10
BOSS_WEEKDAY, BOSS_HOUR = 2, 21  # Wednesday 21:00


class FeatureWatcher:
    def __init__(self):
        self._running = False
        self._last: dict[str, float] = {}
        self._done_on: dict[str, str] = {}

    def _once_a_day(self, name: str, day: str) -> bool:
        if self._done_on.get(name) == day:
            return False
        self._done_on[name] = day
        return True

    def _due(self, name: str, every: float) -> bool:
        now = time.monotonic()
        if now - self._last.get(name, 0.0) < every:
            return False
        self._last[name] = now
        return True

    async def _step(self, name: str, coro) -> None:
        try:
            await coro
        except Exception as e:
            logger.exception("watcher %s failed: %s", name, e)

    async def tick(self) -> None:
        now = now_kst()
        if self._due("notice", NOTICE_EVERY):
            await self._step("notice", maple_watch.poll_notices())
        day = now.date().isoformat()
        if now.hour >= EVENT_HOUR and self._once_a_day("events", day):
            await self._step("events", maple_watch.post_ending_events(now))
        if now.weekday() == BOSS_WEEKDAY and now.hour >= BOSS_HOUR and self._once_a_day("bosses", day):
            await self._step("bosses", maple_watch.remind_my_bosses(now))
        if self._due("stock", STOCK_EVERY):
            await self._step("stock", condition_alerts.check_stock_alerts(now))
        await self._step("rain", condition_alerts.check_rain_alerts(now))
        if now.hour >= PURGE_HOUR and self._once_a_day("purge_keys", day):
            await self._step("purge_keys", asyncio.to_thread(maple_keys.purge_stale, now))
        if (now.weekday() == room_stats.REPORT_WEEKDAY and now.hour >= room_stats.REPORT_HOUR
                and self._once_a_day("weekly_report", day)):
            await self._step("weekly_report", room_stats.post_weekly_reports(now))
        if self._due("patch", PATCH_EVERY):
            await self._step("patch", patch_notes.maybe_announce(now))
        if self._due("meso", MESO_EVERY):
            await self._step("meso", meso.refresh())

    async def run_forever(self) -> None:
        self._running = True
        await asyncio.sleep(20)
        while self._running:
            await self.tick()
            await asyncio.sleep(TICK_SECONDS)

    def stop(self) -> None:
        self._running = False
