"""HLTV 比赛检查、订阅维护与推送执行逻辑。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Literal

import pytz

from .client import HLTVClient, HLTVFetchError
from .config import PluginConfig
from .data_manager import DataManager, EventSubscription, GroupData
from .log_compat import get_exc_desc, logger
from .models import (
    EventCheckResult,
    EventMatchesMeta,
    EventMatchesPage,
    EventMvp,
    MapStats,
    MatchInfo,
    MatchStats,
    ResultInfo,
)
from .parsers.common import localize_dt
from .render import HLTVRenderer

UPCOMING_WINDOW_HOURS = 72
OVERDUE_THRESHOLD_MINUTES = 30
ACTIVE_LEAD_MINUTES = 15
# 前场严重拖堂时，挂在 matches 页上已过开赛点（含 TBD）但在 3 小时内的比赛仍保持活跃态。
STALE_OVERDUE_HOURS = 3
MAP_COOLDOWN_MINUTES = 20
ACTIVE_MATCH_EXPIRE_HOURS = 8
MVP_WATCH_HOURS = 3
EventState = Literal["ONGOING", "UPCOMING", "NOT_ONGOING", "ENDED", "UNKNOWN"]

GroupSender = Callable[[GroupData, str | None, bytes], Awaitable[None]]


@dataclass
class CompletedMapResult:
    """BO3/BO5 中已结束、尚未决出整场胜负的单图推送。"""

    match: MatchInfo
    map_index: int
    map_name: str
    notification_id: str
    score1_after_map: int
    score2_after_map: int
    single_map_stats: MatchStats


def get_event_state(
    sub: EventSubscription | None, now: datetime, end_grace_days: int
) -> EventState:
    if sub is None:
        return "UNKNOWN"
    try:
        start = date.fromisoformat(sub.start_date)
        end = date.fromisoformat(sub.end_date)
    except ValueError:
        return "UNKNOWN"
    if end < start:
        return "UNKNOWN"
    tz = now.tzinfo
    start_at = localize_dt(start, time.min, tz)
    expires_at = localize_dt(
        end + timedelta(days=end_grace_days + 1), time.min, tz
    )
    if now >= expires_at:
        return "ENDED"
    if now >= start_at:
        return "ONGOING"
    if now >= start_at - timedelta(hours=UPCOMING_WINDOW_HOURS):
        return "UPCOMING"
    return "NOT_ONGOING"


def _is_final_round_score(score1: int, score2: int) -> bool:
    """CS2 MR12 打到 13，加时每段 MR3（16、19…）且领先至少 2 分。"""
    winner = max(score1, score2)
    loser = min(score1, score2)
    if winner == 13:
        return loser <= 11
    if winner >= 16 and (winner - 16) % 3 == 0:
        return winner - loser >= 2
    return False


def _score_pair(score1: str, score2: str) -> tuple[int, int] | None:
    if not (score1.isdigit() and score2.isdigit()):
        return None
    return int(score1), int(score2)


def _is_map_finished(map_info: MapStats) -> bool:
    pair = _score_pair(map_info.score_team1, map_info.score_team2)
    return pair is not None and _is_final_round_score(*pair)


def has_complete_map_details(stats: MatchStats, map_info: MapStats) -> bool:
    players = stats.map_stats_details.get(map_info.map_name, [])
    return {"team1", "team2"} <= {player.team for player in players}


def get_result_stats_push_block_reason(
    result: ResultInfo, stats: MatchStats
) -> str | None:
    """结果页先出比分，match 页的单图比分和选手数据会晚几分钟；没同步完就等下一轮。"""
    score = (int(result.score1), int(result.score2))
    if max(score) > 5:
        if not _is_final_round_score(*score):
            return f"BO1 回合比分未达到终局: score={result.score1}-{result.score2}"
        expected_maps = 1
    else:
        expected_maps = sum(score)
    if expected_maps == 0:
        return None

    if _score_pair(stats.score1, stats.score2) != score:
        return (
            "stats 总比分未同步到结果页: "
            f"result={result.score1}-{result.score2}, stats={stats.score1}-{stats.score2}"
        )
    played = [m for m in stats.maps if m.score_team1 != "-" and m.score_team2 != "-"]
    if len(played) != expected_maps:
        return (
            f"stats 未更新完整: expected_maps={expected_maps}, played_maps={len(played)}"
        )
    unfinished = [
        f"{m.map_name}({m.score_team1}-{m.score_team2})"
        for m in played
        if not _is_map_finished(m)
    ]
    if unfinished:
        return f"单图比分未达到终局: unfinished_maps={unfinished}"
    only = played[0]
    if expected_maps == 1 and _score_pair(only.score_team1, only.score_team2) != score:
        return (
            "BO1 单图比分未同步到结果页: "
            f"result={result.score1}-{result.score2}, "
            f"map={only.score_team1}-{only.score_team2}"
        )
    incomplete = [m.map_name for m in played if not has_complete_map_details(stats, m)]
    if incomplete:
        return f"单图数据未更新完整: incomplete_map_details={incomplete}"
    return None


def build_completed_map_results(
    match: MatchInfo, stats: MatchStats
) -> list[CompletedMapResult]:
    if not match.maps.isdigit():
        return []
    maps_needed = int(match.maps) // 2 + 1
    score1_after_map = 0
    score2_after_map = 0
    candidates: list[CompletedMapResult] = []

    for map_index, map_info in enumerate(stats.maps, start=1):
        if not _is_map_finished(map_info):
            continue
        if int(map_info.score_team1) > int(map_info.score_team2):
            score1_after_map += 1
        else:
            score2_after_map += 1
        if (
            not has_complete_map_details(stats, map_info)
            or max(score1_after_map, score2_after_map) >= maps_needed
        ):
            continue

        stable_map_id = map_info.stats_id or f"{map_index}:{map_info.map_name}"
        candidates.append(
            CompletedMapResult(
                match=match,
                map_index=map_index,
                map_name=map_info.map_name,
                notification_id=f"{match.id}:{stable_map_id}",
                score1_after_map=score1_after_map,
                score2_after_map=score2_after_map,
                single_map_stats=replace(
                    stats,
                    score1=str(score1_after_map),
                    score2=str(score2_after_map),
                    maps=[map_info],
                    players=[],
                    map_stats_details={
                        map_info.map_name: stats.map_stats_details[map_info.map_name]
                    },
                    team1_vrs=None,
                    team2_vrs=None,
                ),
            )
        )

    return candidates


class HLTVHandler:
    def __init__(
        self,
        *,
        config: PluginConfig,
        data_manager: DataManager,
        client: HLTVClient,
        renderer: HLTVRenderer,
        send_to_group: GroupSender,
        has_active_platform: Callable[[], bool],
    ) -> None:
        self._config = config
        self._tz = pytz.timezone(config.timezone)
        self._end_grace_days = config.auto_unsub_delay_days
        self._data = data_manager
        self._client = client
        self._renderer = renderer
        self._send_to_group = send_to_group
        self._has_active_platform = has_active_platform
        self._initialized_events: set[str] = set()
        self._unavailable_matches: set[str] = set()
        self._active_matches: dict[str, set[str]] = self._data.get_active_matches()
        self._active_first_seen: dict[str, datetime] = {}
        self._next_map_check_at: dict[str, datetime] = {}

    def active_subscriptions(self) -> list[EventSubscription]:
        """只抓进行中或 UPCOMING_WINDOW_HOURS 内开赛的赛事。"""
        now = datetime.now(self._tz)
        return [
            sub
            for sub in self._data.get_subscribed_events()
            if get_event_state(sub, now, self._end_grace_days)
            in ("ONGOING", "UPCOMING")
        ]

    def cleanup_unsubscribed(self) -> None:
        subscribed = self._data.get_all_subscribed_event_ids()
        self._initialized_events.intersection_update(subscribed)
        self._unavailable_matches.intersection_update(subscribed)
        for event_id in list(self._active_matches):
            if event_id not in subscribed:
                self._active_matches.pop(event_id, None)
                with suppress(OSError):
                    self._data.remove_active_matches(event_id)
        tracked = {mid for mids in self._active_matches.values() for mid in mids}
        for mid in list(self._next_map_check_at):
            if mid not in tracked:
                self._next_map_check_at.pop(mid, None)
        for mid in list(self._active_first_seen):
            if mid not in tracked:
                self._active_first_seen.pop(mid, None)

    def _to_aware(self, iso_ts: str) -> datetime | None:
        if not iso_ts:
            return None
        try:
            dt = datetime.fromisoformat(iso_ts)
        except ValueError:
            return None
        return dt.astimezone(self._tz) if dt.tzinfo is not None else self._tz.localize(dt)

    def _sync_active_matches(self, event_id: str) -> None:
        with suppress(OSError):
            self._data.set_active_matches(
                event_id, self._active_matches.get(event_id, set())
            )

    def _prune_active_matches(
        self, event_id: str, live_ids: set[str], now: datetime
    ) -> set[str]:
        active = self._active_matches.get(event_id)
        if not active:
            return set()
        expire_delta = timedelta(hours=ACTIVE_MATCH_EXPIRE_HOURS)
        for mid in list(active):
            if self._data.is_notified("results", mid):
                active.discard(mid)
                self._next_map_check_at.pop(mid, None)
                self._active_first_seen.pop(mid, None)
                continue
            if mid in live_ids:
                self._active_first_seen.setdefault(mid, now)
                continue
            started_iso = self._data.get_notified_at("starts", mid)
            ref_time = self._to_aware(started_iso) if started_iso else None
            if ref_time is None:
                ref_time = self._active_first_seen.setdefault(mid, now)
            if now - ref_time > expire_delta:
                active.discard(mid)
                self._next_map_check_at.pop(mid, None)
                self._active_first_seen.pop(mid, None)
                logger.debug(
                    f"[HLTV] 待出结果比赛超时清理: event={event_id}, match={mid}"
                )
        if not active:
            self._active_matches.pop(event_id, None)
            return set()
        return active

    def _should_fetch_results(
        self, active: set[str], live_ids: set[str], now: datetime
    ) -> bool:
        cooldown = timedelta(minutes=MAP_COOLDOWN_MINUTES)
        for mid in active:
            # 已下播/不在直播列表时立刻查结果（覆盖速推/退赛/重启期间完赛）
            if mid not in live_ids:
                return True
            started_iso = self._data.get_notified_at("starts", mid)
            started_at = self._to_aware(started_iso) if started_iso else None
            if started_at is None or now - started_at >= cooldown:
                return True
        return False

    async def run_check_for_event(self, sub: EventSubscription) -> EventCheckResult:
        """执行单个赛事的一轮检查。"""
        result = EventCheckResult()
        event_id = sub.event_id
        if not self._has_active_platform():
            logger.debug(f"[HLTV] 尚未检测到已就绪的消息平台实例，跳过本轮推送 (event={event_id})")
            result.has_error = True
            return result

        try:
            if sub.mvp_status == "watching":
                await self.check_event_mvp(sub)
                return result

            now = datetime.now(self._tz)
            if event_id not in self._initialized_events:
                await self.initialize_event_results_as_notified(event_id)
            snapshot = await self._client.get_event_matches(event_id)
            self._note_matches_availability(event_id, snapshot.meta)
            live_ids = {h.match_id for h in snapshot.hints if h.is_live}
            for match in self._due_reminders(event_id, snapshot, result, now):
                if await self.send_match_reminder(sub, match):
                    self._active_matches.setdefault(event_id, set()).add(match.id)
                    self._active_first_seen.setdefault(match.id, now)
            if self._data.has_any_map_result_push_groups(
                event_id, default=self._config.enable_map_result_push
            ):
                await self._check_completed_maps(sub, snapshot, now)

            active = self._prune_active_matches(event_id, live_ids, now)
            if self._should_fetch_results(active, live_ids, now):
                results = await self._client.get_event_results(
                    event_id, max_results=5
                )
                for r in results:
                    if self._data.is_notified("results", r.id):
                        continue
                    if await self.send_match_result(sub, r, check=result):
                        active.discard(r.id)
                        self._next_map_check_at.pop(r.id, None)
                        self._active_first_seen.pop(r.id, None)
                    else:
                        # stats 尚未同步完或广播失败，保留活跃态确保下轮 3 分钟重试
                        self._active_matches.setdefault(event_id, set()).add(r.id)
                        self._active_first_seen.setdefault(r.id, now)
            if self._prune_active_matches(event_id, live_ids, now):
                result.is_active = True
        except HLTVFetchError as e:
            result.retry_at = e.retry_at
            result.has_error = True
            logger.debug(f"[HLTV] 本轮停止(event={event_id}): {e}")
        except Exception as e:
            result.has_error = True
            logger.exception(f"[HLTV] 检查失败(event={event_id}): {e}")
        finally:
            self._sync_active_matches(event_id)

        return result

    def _note_matches_availability(self, event_id: str, meta: EventMatchesMeta) -> None:
        if meta.is_unavailable and event_id not in self._unavailable_matches:
            self._unavailable_matches.add(event_id)
            logger.warning(
                f"[HLTV] 赛事 {event_id} matches 页面不可用: "
                f"reason={meta.unavailable_reason}, final_url={meta.final_url}"
            )
        elif not meta.is_unavailable and event_id in self._unavailable_matches:
            self._unavailable_matches.discard(event_id)
            logger.info(f"[HLTV] 赛事 {event_id} matches 页面恢复")

    def _due_reminders(
        self,
        event_id: str,
        snapshot: EventMatchesPage,
        check: EventCheckResult,
        now: datetime,
    ) -> list[MatchInfo]:
        """顺带算出调度用的活跃态与最近开赛时间，并登记直播中的比赛。"""
        lead_sec = ACTIVE_LEAD_MINUTES * 60
        overdue_watch_sec = STALE_OVERDUE_HOURS * 3600
        upcoming_times: list[datetime] = []
        for h in snapshot.hints:
            if h.is_live:
                check.is_active = True
                if not self._data.is_notified("results", h.match_id):
                    self._active_matches.setdefault(event_id, set()).add(h.match_id)
                    self._active_first_seen.setdefault(h.match_id, now)
                continue
            if self._data.is_notified("results", h.match_id):
                continue
            if h.start_time is None:
                if not h.is_tbd:
                    check.is_active = True
                continue
            seconds_until = (h.start_time - now).total_seconds()
            if seconds_until > 0:
                upcoming_times.append(h.start_time)
                if seconds_until <= lead_sec:
                    check.is_active = True
            elif -seconds_until <= overdue_watch_sec:
                check.is_active = True
        check.next_match_at = min(upcoming_times, default=None)

        due = [
            match
            for match in snapshot.matches
            if not self._data.is_notified("starts", match.id)
            and (
                match.is_live
                or match.start_time is None
                or 0
                < (now - match.start_time).total_seconds()
                <= OVERDUE_THRESHOLD_MINUTES * 60
            )
        ]
        for match in due:
            logger.debug(
                f"[HLTV] 开赛提醒触发: match_id={match.id}, live={match.is_live}"
            )
        return due

    async def _check_completed_maps(
        self,
        sub: EventSubscription,
        snapshot: EventMatchesPage,
        now: datetime,
    ) -> None:
        """带 20 分钟物理冷却窗的 BO3/BO5 单图探测，避免每图前半段空扫。"""
        cooldown = timedelta(minutes=MAP_COOLDOWN_MINUTES)
        for match in snapshot.matches:
            if not match.is_live or match.maps not in {"3", "5"}:
                continue
            next_at = self._next_map_check_at.get(match.id)
            if next_at is None:
                started_iso = self._data.get_notified_at("starts", match.id)
                base = (self._to_aware(started_iso) if started_iso else None) or now
                next_at = base + cooldown
                self._next_map_check_at[match.id] = next_at
            if now < next_at:
                continue

            stats = await self._client.get_match_stats(
                match.id,
                team1=match.team1,
                team2=match.team2,
                event_title=sub.event_title,
            )
            sent_any = False
            for candidate in build_completed_map_results(match, stats):
                if self._data.is_notified("map_results", candidate.notification_id):
                    continue
                if await self.send_completed_map_result(sub.event_id, candidate):
                    sent_any = True
            if sent_any:
                # 推完一张非决胜图后跳过图间休息与下一图前半段空扫
                self._next_map_check_at[match.id] = now + cooldown

    async def initialize_event_results_as_notified(self, event_id: str) -> None:
        """首次检查和订阅进行中赛事时调用：把当前已有结果先标记为已推送，避免推历史结果。"""
        results = await self._client.get_event_results(event_id, max_results=10)
        self._mark_existing_results(event_id, results)

    def _mark_existing_results(self, event_id: str, results: list[ResultInfo]) -> None:
        # 跳过持久化恢复的活跃比赛，避免 Bot 重启期间刚好打完的比赛被误标为历史已推送
        tracked_active = self._active_matches.get(event_id, set())
        count = 0
        for r in results:
            if r.id in tracked_active:
                continue
            if not self._data.is_notified("results", r.id):
                self._data.mark_notified("results", r.id)
                count += 1
        self._initialized_events.add(event_id)
        logger.debug(
            f"[HLTV] 订阅初始化：已标记 {count} 条现有结果为已推送 (event {event_id})"
        )

    async def _try_refresh_subscription_meta(self, event_id: str) -> bool:
        try:
            info = await self._client.get_event_info(event_id)
        except Exception as e:
            logger.warning(f"[HLTV] 补全赛事元信息失败(event={event_id}): {e}")
            return False
        self._data.update_subscription_meta(
            event_id,
            event_title=info.title,
            start_date=info.start_date,
            end_date=info.end_date,
        )
        return True

    async def daily_maintenance(self) -> list[str]:
        """清过期去重；已结束的赛事补发漏掉的赛果，全部发完后自动退订。返回本次补全日期的赛事 ID。"""
        refreshed_event_ids: list[str] = []
        cleaned = self._data.cleanup_notified_state(self._config.notified_ttl_days)
        if cleaned:
            logger.info(f"[HLTV] 已清理 {cleaned} 条过期去重记录")
        if not self._data.has_enabled_groups():
            return refreshed_event_ids

        for event_id in sorted(self._data.get_all_subscribed_event_ids()):
            try:
                sub = self._data.get_subscription(event_id)
                state = get_event_state(
                    sub, datetime.now(self._tz), self._end_grace_days
                )
                if state == "UNKNOWN":
                    if not await self._try_refresh_subscription_meta(event_id):
                        continue
                    refreshed_event_ids.append(event_id)
                    sub = self._data.get_subscription(event_id)
                    state = get_event_state(
                        sub, datetime.now(self._tz), self._end_grace_days
                    )
                if state != "ENDED":
                    if state == "UNKNOWN":
                        logger.warning(f"[HLTV] 赛事 {event_id} 日期仍无效，保留订阅")
                    continue

                if not self._has_active_platform():
                    continue
                results = await self._client.get_event_results(
                    event_id,
                    max_results=10,
                    force_refresh=True,
                )
                if not results:
                    logger.info(f"[HLTV] 延后退订 {event_id}：没有可确认的赛果")
                    continue
                if event_id not in self._initialized_events:
                    self._mark_existing_results(event_id, results)
                assert sub is not None
                for result in results:
                    if not self._data.is_notified("results", result.id):
                        await self.send_match_result(sub, result)
                if all(self._data.is_notified("results", r.id) for r in results):
                    if self._data.unsubscribe_event(event_id):
                        logger.info(f"[HLTV] 已自动退订 {event_id} {sub.event_title}")
            except HLTVFetchError as e:
                logger.info(f"[HLTV] 延后维护赛事 {event_id}：{e}")
                break
            except Exception as e:
                logger.exception(f"[HLTV] 维护赛事 {event_id} 失败，保留订阅：{e}")
        return refreshed_event_ids

    async def auto_subscribe_big_events(self) -> list[str]:
        """抓取 /events，订阅尚未订阅的 big events。"""
        if not self._data.has_enabled_groups():
            return []
        try:
            events = await self._client.get_big_events()
        except HLTVFetchError as e:
            logger.info(f"[HLTV] 自动订阅跳过: {e}")
            return []
        except Exception as e:
            logger.exception(f"[HLTV] 自动订阅失败: {e}")
            return []

        added = [
            f"#{event.id} {event.title}"
            for event in events
            if self._data.subscribe_event(
                EventSubscription(
                    event_id=event.id,
                    event_title=event.title,
                    start_date=event.start_date,
                    end_date=event.end_date,
                )
            )
        ]
        self._data.mark_auto_sub_done()
        logger.info(
            "[HLTV] 自动订阅完成: " + (", ".join(added) if added else "无新赛事")
        )
        return added

    async def _broadcast(
        self,
        event_id: str,
        *,
        text: str | None,
        image_bytes: bytes,
        desc: str,
        groups: list[GroupData] | None = None,
    ) -> bool:
        """发到目标群；有一个群成功就算推送过，全失败留给下轮重试。"""
        target_groups = (
            self._data.get_enabled_groups_by_event(event_id)
            if groups is None
            else groups
        )
        if not target_groups:
            return False
        sent = False
        for group in target_groups:
            try:
                await self._send_to_group(group, text, image_bytes)
                sent = True
                logger.info(f"[HLTV] 已发送{desc}到群 {group.group_id}")
            except Exception as e:
                logger.warning(
                    f"[HLTV] 发送{desc}到群 {group.group_id} 失败: {get_exc_desc(e)}"
                )
        if not sent:
            logger.info(f"[HLTV] {desc}没有发送成功，不标记为已推送，下轮将重试")
        return sent

    async def send_match_reminder(
        self, sub: EventSubscription, match: MatchInfo
    ) -> bool:
        try:
            stats = await self._client.get_match_stats(
                match.id,
                team1=match.team1,
                team2=match.team2,
                event_title=sub.event_title,
            )
        except HLTVFetchError as e:
            # 详情页若因网络超时暂不可达，直接用赛程卡片现有队名与队标降级发送，确保开赛提醒绝不延误
            logger.warning(
                f"[HLTV] 比赛提醒拉取详情页失败 ({e.reason})，使用基础对阵信息准时播报 match={match.id}"
            )
            stats = MatchStats(
                match_id=match.id,
                team1=match.team1,
                team2=match.team2,
                score1="0",
                score2="0",
                status="LIVE",
                maps=[],
                players=[],
                event=sub.event_title,
                team1_logo=match.team1_logo,
                team2_logo=match.team2_logo,
                is_grand_final=match.is_grand_final,
                is_third_place=match.is_third_place,
            )
        try:
            img = await self._renderer.render_reminder(match, stats, sub.event_title)
        except Exception as e:
            logger.exception(f"[HLTV] 渲染比赛提醒 {match.id} 失败，下轮将重试: {e}")
            return False
        if await self._broadcast(
            sub.event_id,
            text=None,
            image_bytes=img,
            desc=f"比赛提醒 {match.team1} vs {match.team2}",
        ):
            self._data.mark_notified("starts", match.id)
            return True
        return False

    async def send_match_result(
        self,
        sub: EventSubscription,
        result: ResultInfo,
        *,
        check: EventCheckResult | None = None,
    ) -> bool:
        try:
            stats = await self._client.get_match_stats(
                result.id,
                team1=result.team1,
                team2=result.team2,
                event_title=sub.event_title,
            )
            if block_reason := get_result_stats_push_block_reason(result, stats):
                logger.info(
                    f"[HLTV] match {result.id} stats 未准备好：{block_reason}，跳过本次推送等待下次轮询"
                )
                return False
            score_line = f"{result.team1} {result.score1}:{result.score2} {result.team2}"
            img = await self._renderer.render_stats(stats)
            text = f"🏁 比赛已结束\n{score_line}\n\n"
        except HLTVFetchError:
            raise
        except Exception as e:
            if check is not None:
                check.has_error = True
            logger.exception(f"[HLTV] 处理比赛结果 {result.id} 失败: {e}")
            return False

        desc = f"比赛结果 {result.team1} vs {result.team2}"
        if not await self._broadcast(
            sub.event_id, text=text, image_bytes=img, desc=desc
        ):
            return False
        self._data.mark_notified("results", result.id)
        current = self._data.get_subscription(sub.event_id)
        if stats.is_grand_final and current is not None and not current.mvp_status:
            self._data.set_mvp_status(sub.event_id, "watching")
            logger.info(f"[HLTV] 决赛已推送，开始等待 MVP (event={sub.event_id})")
        return True

    async def check_event_mvp(self, sub: EventSubscription) -> None:
        try:
            since = datetime.fromisoformat(sub.mvp_watch_since).replace(tzinfo=None)
        except ValueError:
            since = datetime.now()
        watched = datetime.now() - since
        if watched > timedelta(hours=MVP_WATCH_HOURS):
            self._data.set_mvp_status(sub.event_id, "expired")
            logger.info(
                f"[HLTV] 决赛后 {MVP_WATCH_HOURS} 小时未见 MVP，停止等待 (event={sub.event_id})"
            )
            return
        info = await self._client.get_event_info(
            sub.event_id, sub.event_title, max_age=120
        )
        if info.mvp is not None:
            await self.send_event_mvp(sub, info.mvp)

    async def send_event_mvp(
        self, sub: EventSubscription, mvp: EventMvp
    ) -> None:
        try:
            img = await self._renderer.render_mvp(sub.event_title, mvp)
        except Exception as e:
            logger.exception(
                f"[HLTV] 渲染赛事 MVP {sub.event_id} 失败，下轮将重试: {e}"
            )
            return
        text = f"🏆 {sub.event_title} MVP：{mvp.nickname}\n\n"
        desc = f"赛事 MVP {sub.event_title} {mvp.nickname}"
        if await self._broadcast(sub.event_id, text=text, image_bytes=img, desc=desc):
            self._data.set_mvp_status(sub.event_id, "pushed")

    async def send_completed_map_result(
        self, event_id: str, completed: CompletedMapResult
    ) -> bool:
        target_groups = self._data.get_map_result_groups_by_event(
            event_id, default=self._config.enable_map_result_push
        )
        if not target_groups:
            return False
        match = completed.match
        score_line = (
            f"{match.team1} {completed.score1_after_map}:"
            f"{completed.score2_after_map} {match.team2}"
        )
        try:
            img = await self._renderer.render_stats(completed.single_map_stats)
        except Exception as e:
            logger.exception(
                f"[HLTV] 渲染单图结果 {completed.notification_id} 失败: {e}"
            )
            return False
        text = f"🗺️ 地图已结束 · BO{match.maps} 图{completed.map_index}\n{score_line}\n\n"
        desc = f"单图结果 {match.team1} vs {match.team2} {completed.map_name}"
        if await self._broadcast(
            event_id,
            text=text,
            image_bytes=img,
            desc=desc,
            groups=target_groups,
        ):
            self._data.mark_notified("map_results", completed.notification_id)
            return True
        return False
