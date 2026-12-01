"""运行时上下文：把存储、协议、任务注册表装配在一起。

web 层只与这个对象交互，不直接碰协议细节。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from wjxdesk.domain.strategy import Strategy
from wjxdesk.domain.task import ProgressEvent, UnitRecord
from wjxdesk.protocol.proxy import ExitPool
from wjxdesk.protocol.registry import load as load_platform
from wjxdesk.protocol.transport import HttpTransport
from wjxdesk.runtime.pacing import Pacer
from wjxdesk.runtime.runner import TaskRunner
from wjxdesk.storage.db import Store

logger = logging.getLogger(__name__)

# 解析结果缓存有效期：一小时内开刷不再重新抓页面。
# 抓页面是「直连」，网络抖一下就整批起不来；既然解析时已经拿到结构，
# 就没必要再赌一次。
SURVEY_CACHE_TTL_S = 3600.0

# 各档位的份间间隔（秒）。auto 时按问卷是否开启智能验证自动选：
# 没开验证就全速，开了就放慢，避免整批被人机校验打回。
PACING_GAPS = {"fast": 0.3, "standard": 3.0, "careful": 10.0}


def resolve_gap(pacing: Any, survey: Any) -> float:
    mode = str(getattr(pacing, "mode", "auto") or "auto").strip().lower()
    if mode in PACING_GAPS:
        return PACING_GAPS[mode]
    captcha = str((getattr(survey, "extra", {}) or {}).get("captcha_type", "0") or "0")
    # 有验证也只是"稍微慢一点"，不需要几秒级的冷却；
    # 真正的风险来自同一出口连发太多，那个由每出口配额控制。
    return PACING_GAPS["fast"] if captcha in ("0", "") else 1.2

SaveDialog = Callable[[str, str], Awaitable[str]]
OpenDialog = Callable[[], Awaitable[str]]


@dataclass
class TaskHandle:
    task_id: str
    runner: TaskRunner
    task: asyncio.Task | None = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    last_event: ProgressEvent | None = None
    finished: bool = False
    created_at: float = field(default_factory=time.time)
    title: str = ""
    url: str = ""

    def publish(self, event: ProgressEvent) -> None:
        self.last_event = event
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=64)
        self.subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self.subscribers:
            self.subscribers.remove(queue)


@dataclass
class AppContext:
    store: Store
    profile: Strategy
    exit_link: str = ""
    save_dialog: SaveDialog | None = None
    open_dialog: OpenDialog | None = None
    tasks: dict[str, TaskHandle] = field(default_factory=dict)
    # URL -> (Survey, 抓取时间)；只放内存，重启即失效
    _surveys: dict[str, tuple[Any, float]] = field(default_factory=dict)
    _survey_ttl_s: float = SURVEY_CACHE_TTL_S
    _pool: ExitPool | None = None
    _transport: HttpTransport | None = None

    # -- 装配 ---------------------------------------------------------------

    @property
    def pool(self) -> ExitPool:
        if self._pool is None:
            self._pool = ExitPool(
                link=self.exit_link,
                per_exit_quota=self.profile.pacing.per_exit_quota,
                cooldown_s=self.profile.pacing.cooldown_s,
            )
        return self._pool

    @property
    def transport(self) -> HttpTransport:
        if self._transport is None:
            bundle_manifest = load_platform("wjx", None).manifest
            self._transport = HttpTransport(
                self.pool, ua_profiles=bundle_manifest.device_profiles
            )
        return self._transport

    def bundle(self) -> Any:
        return load_platform("wjx", self.transport)

    @property
    def platform(self) -> Any:
        return self.bundle()

    # -- 问卷结构缓存 -------------------------------------------------------

    async def survey_for(
        self, url: str, *, refresh: bool = False, allow_stale: bool = True
    ) -> Any:
        """拿到问卷结构：优先复用解析时抓到的结果。

        - 未过期（默认 1 小时）且没要求刷新 → 直接用缓存，不联网；
        - 过期或要求刷新 → 重新抓；抓失败时若允许降级，退回旧缓存，
          否则把异常抛给调用方（解析入口需要如实报错）。
        """
        now = time.time()
        cached = self._surveys.get(url)
        fresh = cached is not None and (now - cached[1]) < self._survey_ttl_s
        if cached is not None and fresh and not refresh:
            return cached[0]

        try:
            survey = await self.platform.fetch_survey(url)
        except Exception as exc:
            if cached is not None and allow_stale:
                age = int(now - cached[1])
                logger.warning(
                    "页面重新抓取失败（%s），改用 %d 秒前的解析结果继续：%s",
                    type(exc).__name__, age, exc,
                )
                return cached[0]
            raise

        self._surveys[url] = (survey, time.time())
        return survey

    # -- 任务 ---------------------------------------------------------------

    async def create_task(
        self, url: str, strategy: Strategy, *, dry_run: bool = False
    ) -> str:
        platform = self.platform
        # 用解析时的缓存：开刷前不再重新抓一次页面，
        # 网络抖一下也不会让整批起不来；超过有效期才自动重抓。
        started = time.perf_counter()
        survey = await self.survey_for(url)
        fetch_ms = (time.perf_counter() - started) * 1000
        gap = resolve_gap(strategy.pacing, survey)
        if abs(gap - float(strategy.pacing.median_gap_s)) > 0.01:
            strategy = replace(
                strategy, pacing=replace(strategy.pacing, median_gap_s=gap)
            )
            logger.info("节奏：%s（份间间隔 %.1fs）", strategy.pacing.mode, gap)
        task_id = uuid.uuid4().hex[:12]

        # 每个任务独立一个出口池：配额与冷却不跨任务累计，
        # 且代理链接来自本次表单（channel.exit_link），不再依赖启动参数。
        pool = ExitPool(
            link=strategy.channel.exit_link,
            per_exit_quota=strategy.pacing.per_exit_quota,
            cooldown_s=strategy.pacing.cooldown_s,
            allow_direct=not strategy.channel.exit_link,
        )
        # 不在这里同步拉 IP：runner 内部有并发预取，页面能立刻进到进度界面

        transport = HttpTransport(pool, ua_profiles=platform.manifest.device_profiles)
        bundle = load_platform("wjx", transport)

        runner = TaskRunner(
            task_id=task_id,
            bundle=bundle,
            survey=survey,
            strategy=strategy,
            pool=pool,
            pacer=Pacer(strategy.pacing, seed=strategy.resolved_seed()),
            dry_run=dry_run,
        )
        handle = TaskHandle(task_id=task_id, runner=runner, url=url, title=survey.title)
        runner.on_event = handle.publish
        runner.on_record = lambda record: self._persist_record(task_id, record)
        self.tasks[task_id] = handle
        self.store.create_task(task_id, url, survey.title, strategy.total)
        self.store.touch_history(url, survey.title)

        async def _run() -> None:
            try:
                result = await runner.run()
                self.store.finish_task(task_id, result.state.value)
                handle.finished = True
            except Exception:
                self.store.finish_task(task_id, "FAILED")
                handle.finished = True
                raise
            finally:
                await transport.aclose()

        handle.task = asyncio.create_task(_run())
        logger.info(
            "准备耗时 %.0fms（问卷结构 %.0fms，%d 题）",
            (time.perf_counter() - started) * 1000,
            fetch_ms,
            survey.size,
        )
        return task_id

    def stop_task(self, task_id: str) -> bool:
        handle = self.tasks.get(task_id)
        if handle is None:
            return False
        handle.runner.request_stop()
        return True

    def shutdown(self) -> None:
        for handle in self.tasks.values():
            handle.runner.request_stop()
        if self._transport is not None:
            asyncio.get_event_loop().create_task(self._transport.aclose())

    def _persist_record(self, task_id: str, record: UnitRecord) -> None:
        self.store.add_records(task_id, [record.to_dict()])


def default_paths(data_root: Path) -> dict[str, Path]:
    return {
        "db": data_root / "wjxdesk.db",
        "export": data_root / "export",
    }
