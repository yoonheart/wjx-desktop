"""问卷结构缓存：解析一次，开刷不再重复抓页面。

背景：开刷时会再抓一次问卷页，那一步是直连，网络抖一下就整批起不来
（ConnectError: All connection attempts failed）。解析时已经拿到了结构，
一小时内直接复用即可。
"""

from __future__ import annotations

import asyncio

import pytest

from wjxdesk.web.state import AppContext


class FakePlatform:
    """假的平台层：只关心被调用了多少次。"""

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def fetch_survey(self, url: str) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError("模拟网络不通")
        return f"survey-{self.calls}"


@pytest.fixture()
def ctx_and_platform(monkeypatch: pytest.MonkeyPatch):
    ctx = AppContext(store=None, profile=None)  # type: ignore[arg-type]
    fake = FakePlatform()
    monkeypatch.setattr(type(ctx), "platform", property(lambda self: fake))
    return ctx, fake


def test_second_call_uses_cache(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    first = asyncio.run(ctx.survey_for("https://v.wjx.cn/vm/a.aspx"))
    second = asyncio.run(ctx.survey_for("https://v.wjx.cn/vm/a.aspx"))
    assert fake.calls == 1, "一小时内第二次取不该再抓页面"
    assert first is second


def test_refresh_forces_new_fetch(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    asyncio.run(ctx.survey_for("u"))
    refreshed = asyncio.run(ctx.survey_for("u", refresh=True))
    assert fake.calls == 2
    assert refreshed == "survey-2"


def test_expired_cache_refetches(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    ctx._survey_ttl_s = 0.0
    asyncio.run(ctx.survey_for("u"))
    asyncio.run(ctx.survey_for("u"))
    assert fake.calls == 2


def test_network_failure_falls_back_to_cache(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    cached = asyncio.run(ctx.survey_for("u"))
    fake.fail = True
    got = asyncio.run(ctx.survey_for("u", refresh=True))
    assert got is cached, "抓取失败时应退回上次的解析结果，而不是让任务起不来"


def test_parse_endpoint_still_reports_failure(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    asyncio.run(ctx.survey_for("u"))
    fake.fail = True
    with pytest.raises(RuntimeError):
        asyncio.run(ctx.survey_for("u", refresh=True, allow_stale=False))


def test_no_cache_and_no_network_raises(ctx_and_platform) -> None:
    ctx, fake = ctx_and_platform
    fake.fail = True
    with pytest.raises(RuntimeError):
        asyncio.run(ctx.survey_for("fresh-url"))
