"""基于原生 asyncio 的自适应轮询、每日维护与 Big Events 自动订阅调度器。"""

from __future__ import annotations

import asyncio
import random
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import pytz

from .config import PluginConfig
from .data_manager import DataManager, EventSubscription
from .handler import UPCOMING_WINDOW_HOURS, HLTVHandler, get_event_state
from .log_compat import logger
from .models import EventCheckResult
from .parsers.common import localize_dt

ACTIVE_INTERVAL_MINUTES = 3
NEAR_IDLE_WINDOW_MINUTES = 120
NEAR_IDLE_INTERVAL_MINUTES = 30
IDLE_INTERVAL_MINUTES = 180
PRE_MATCH_WAKE_MINUTES = 10
MVP_INITIAL_WAIT_MINUTES = 15
MVP_POLL_INTERVAL_MINUTES = 10
ERROR_BACKOFF_MINUTES = (5, 15, 30, 60)


@dataclass
class _Schedule:
    next_check_at: datetime
    consecutive_errors: int = 0


class HLTVScheduler:
    def __init__(
        self,
        *,
        config: PluginConfig,
        data_manager: DataManager,
        handler: HLTVHandler,
    ) -> None:
        self._config = config
        self._tz = pytz.timezone(config.timezone)
        self._end_grace_days = max(0, config.auto_unsub_delay_days)
        self._data = data_manager
        self._handler = handler
        self._events: dict[str, _Schedule] = {}
        self._had_receivers = False
        self._round_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopped = False

    def start(self) -> None:
        if self._tasks:
            return
        self._stopped = False
        self.sync_events()
        self._had_receivers = self._data.has_enabled_groups()
        self._tasks = [
            asyncio.create_task(self._due_loop(), name="hltv_check_due"),
            asyncio.create_task(
                self._daily_maintenance_loop(), name="hltv_daily_maintenance"
            ),
            asyncio.create_task(
                self._auto_subscribe_loop(), name="hltv_auto_subscribe"
            ),
        ]
        logger.info("[HLTV] 周期检查、每日维护和自动订阅任务已启动")

    async def stop(self) -> None:
        self._stopped = True
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _due_loop(self) -> None:
        with suppress(asyncio.CancelledError):
            while not self._stopped:
                try:
                    await self.check_due_events()
                except Exception as exc:
                    logger.exception(f"[HLTV] 周期扫描任务异常: {exc}")
                await asyncio.sleep(60)

    async def _daily_maintenance_loop(self) -> None:
        """每天按配置时区 04:30 执行一次过期去重清理与完赛退订维护。"""
        with suppress(asyncio.CancelledError):
            while not self._stopped:
                now = datetime.now(self._tz)
                target = localize_dt(now.date(), time(4, 30), self._tz)
                if target <= now:
                    target = localize_dt(
                        now.date() + timedelta(days=1), time(4, 30), self._tz
                    )
                wait_seconds = max(1.0, (target - now).total_seconds())
                await asyncio.sleep(wait_seconds)
                if self._stopped:
                    break
                try:
                    await self.daily_maintenance()
                except Exception as exc:
                    logger.exception(f"[HLTV] 每日维护任务异常: {exc}")

    async def _auto_subscribe_loop(self) -> None:
        interval_seconds = max(1, self._config.auto_sub_interval_days) * 86400
        with suppress(asyncio.CancelledError):
            while not self._stopped:
                await asyncio.sleep(interval_seconds)
                if self._stopped:
                    break
                try:
                    await self.auto_subscribe_big_events()
                except Exception as exc:
                    logger.exception(f"[HLTV] 自动订阅周期任务异常: {exc}")

    def _to_aware(self, iso_ts: str) -> datetime | None:
        if not iso_ts:
            return None
        try:
            dt = datetime.fromisoformat(iso_ts)
        except ValueError:
            return None
        return dt.astimezone(self._tz) if dt.tzinfo is not None else self._tz.localize(dt)

    def sync_events(self, *, wake: bool = False) -> None:
        subscribed = self._data.get_all_subscribed_event_ids()
        now = datetime.now(self._tz)
        for event_id in list(self._events.keys() - subscribed):
            self._events.pop(event_id, None)
        for event_id in subscribed:
            if event_id not in self._events:
                self._events[event_id] = _Schedule(now)
            elif wake:
                self._events[event_id].next_check_at = now
        self._handler.cleanup_unsubscribed()

    async def check_due_events(self) -> None:
        if self._round_lock.locked():
            logger.debug("[HLTV] 上一轮检查还没结束，跳过本拍")
            return
        async with self._round_lock:
            await self._check_due_events()

    async def _check_due_events(self) -> None:
        if not self._data.has_enabled_groups():
            self._had_receivers = False
            return
        if not self._had_receivers:
            self._had_receivers = True
            if not self._data.get_all_subscribed_event_ids():
                await self.auto_subscribe_big_events()
            else:
                await self.auto_subscribe_big_events_if_due()
        self.sync_events()
        for event_id in sorted(self._events):
            schedule = self._events.get(event_id)
            if schedule is not None and schedule.next_check_at <= datetime.now(
                self._tz
            ):
                await self._check_event(event_id)

    async def _check_event(self, event_id: str) -> None:
        sub = self._data.get_subscription(event_id)
        if sub is None:
            return
        now = datetime.now(self._tz)
        schedule = self._events.setdefault(event_id, _Schedule(now))
        state = get_event_state(sub, now, self._end_grace_days)
        if state == "NOT_ONGOING":
            start_at = localize_dt(
                date.fromisoformat(sub.start_date), time.min, self._tz
            )
            schedule.next_check_at = start_at - timedelta(hours=UPCOMING_WINDOW_HOURS)
            return
        if state not in ("ONGOING", "UPCOMING"):
            schedule.next_check_at = now + timedelta(days=1)
            if state == "UNKNOWN":
                logger.warning(f"[HLTV] 赛事 {event_id} 日期无效，等待维护补全")
            return

        result = await self._handler.run_check_for_event(sub)
        sub = self._data.get_subscription(event_id)
        if sub is None:
            self.sync_events()
            return

        now = datetime.now(self._tz)
        schedule.next_check_at = self._compute_next_check_at(
            sub, result, schedule, now
        )
        logger.debug(
            f"[HLTV] 赛事 {event_id} 下次检查：{schedule.next_check_at.isoformat()}"
        )

    def _compute_next_check_at(
        self,
        sub: EventSubscription,
        result: EventCheckResult,
        schedule: _Schedule,
        now: datetime,
    ) -> datetime:
        jitter = timedelta(
            seconds=random.randint(0, max(0, self._config.scheduler_jitter_seconds))
        )
        if result.has_error:
            schedule.consecutive_errors += 1
            idx = min(schedule.consecutive_errors - 1, len(ERROR_BACKOFF_MINUTES) - 1)
            next_at = now + timedelta(minutes=ERROR_BACKOFF_MINUTES[idx]) + jitter
            if result.retry_at:
                next_at = max(
                    next_at, datetime.fromtimestamp(result.retry_at, self._tz)
                )
            return next_at

        schedule.consecutive_errors = 0

        if sub.mvp_status == "watching":
            watch_since = self._to_aware(sub.mvp_watch_since)
            if watch_since is not None:
                first_check = watch_since + timedelta(minutes=MVP_INITIAL_WAIT_MINUTES)
                base = (
                    first_check
                    if now < first_check
                    else now + timedelta(minutes=MVP_POLL_INTERVAL_MINUTES)
                )
            else:
                base = now + timedelta(minutes=MVP_POLL_INTERVAL_MINUTES)
            return base + jitter

        if result.is_active:
            return now + timedelta(minutes=ACTIVE_INTERVAL_MINUTES) + jitter

        if result.next_match_at is None:
            return now + timedelta(minutes=IDLE_INTERVAL_MINUTES) + jitter

        wake_before_match = result.next_match_at - timedelta(
            minutes=PRE_MATCH_WAKE_MINUTES
        )
        near_boundary = result.next_match_at - timedelta(
            minutes=NEAR_IDLE_WINDOW_MINUTES
        )
        if now >= near_boundary:
            target = min(
                now + timedelta(minutes=NEAR_IDLE_INTERVAL_MINUTES),
                wake_before_match,
            )
        else:
            target = min(
                now + timedelta(minutes=IDLE_INTERVAL_MINUTES),
                near_boundary,
            )
        return max(now + timedelta(minutes=1), target) + jitter

    async def daily_maintenance(self) -> None:
        refreshed_event_ids: list[str] = []
        async with self._round_lock:
            try:
                refreshed_event_ids = await self._handler.daily_maintenance()
            finally:
                self.sync_events()
                now = datetime.now(self._tz)
                for event_id in refreshed_event_ids:
                    if event_id in self._events:
                        self._events[event_id].next_check_at = now

    async def auto_subscribe_big_events_if_due(self) -> list[str]:
        """启动时按持久化的 last_auto_sub_at 判断是否到期，避免频繁重启重复刷赛事列表。"""
        last = self._data.get_last_auto_sub_at()
        if last:
            try:
                elapsed = datetime.now() - datetime.fromisoformat(last).replace(
                    tzinfo=None
                )
                if elapsed < timedelta(days=self._config.auto_sub_interval_days):
                    logger.debug(
                        f"[HLTV] 距上次自动订阅未满 {self._config.auto_sub_interval_days} 天"
                        f"（上次：{last}），跳过启动自动订阅"
                    )
                    return []
            except ValueError:
                logger.warning(
                    f"[HLTV] last_auto_sub_at 格式无效 ({last})，重新执行自动订阅"
                )
        return await self.auto_subscribe_big_events()

    async def auto_subscribe_big_events(self) -> list[str]:
        try:
            return await self._handler.auto_subscribe_big_events()
        finally:
            self.sync_events()
