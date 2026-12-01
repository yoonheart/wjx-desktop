from __future__ import annotations

import asyncio

import httpx
import pytest

from wjxdesk.domain.errors import ExitPoolEmpty
from wjxdesk.protocol.proxy import Exit, ExitPool


def test_exit_proxy_keeps_credentials() -> None:
    plain = Exit(host="1.2.3.4", port=8080)
    assert plain.addr == "1.2.3.4:8080"
    assert plain.proxy == "1.2.3.4:8080"

    authed = Exit(host="5.6.7.8", port=9000, username="u", password="p")
    assert authed.addr == "5.6.7.8:9000"          # 记录/日志里不含密码
    assert authed.proxy == "u:p@5.6.7.8:9000"     # 真正建连接时带鉴权


def test_direct_exit_has_no_proxy() -> None:
    direct = Exit(host="direct")
    assert direct.addr == "direct"
    assert direct.proxy == ""


def _patch_response(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        @property
        def text(self) -> str:
            return text

    async def fake_get(self, url, **kwargs):  # noqa: ANN001
        return FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


def test_refresh_parses_lines_with_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_response(monkeypatch, "1.2.3.4:8080\nu:p@5.6.7.8:9000\n# 注释\n")
    pool = ExitPool(link="http://example.invalid/get", allow_direct=False)

    count = asyncio.run(pool.refresh())
    assert count == 2

    first = asyncio.run(pool.acquire())
    assert first.addr == "1.2.3.4:8080"
    assert first.proxy == "1.2.3.4:8080"


def test_refresh_raises_when_link_returns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """配了链接却取不到 IP 时必须报错，不能悄悄退回本机 IP。"""
    _patch_response(monkeypatch, "no ip here\n")
    pool = ExitPool(link="http://example.invalid/get", allow_direct=False)

    with pytest.raises(ExitPoolEmpty) as exc:
        asyncio.run(pool.refresh())
    assert "代理链接" in str(exc.value)


def test_refresh_without_link_uses_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = ExitPool(link="", allow_direct=True)
    assert asyncio.run(pool.refresh()) == 1
    assert asyncio.run(pool.acquire()).addr == "direct"


def test_per_exit_quota_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_response(monkeypatch, "1.2.3.4:8080\n")
    pool = ExitPool(link="http://example.invalid/get", per_exit_quota=1, allow_direct=False)
    asyncio.run(pool.refresh())

    async def take_two() -> None:
        await pool.acquire()
        await pool.acquire()

    with pytest.raises(ExitPoolEmpty):
        asyncio.run(take_two())


def test_repeated_ip_is_billed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """提取链接重复返回同一个 IP 时，只算一次费用。"""
    _patch_response(monkeypatch, "1.2.3.4:8080\n")
    pool = ExitPool(link="http://example.invalid/get", per_exit_quota=4, allow_direct=False)
    asyncio.run(pool.refresh())
    first = pool.fetched_total
    asyncio.run(pool.refresh())          # 同一个 IP 又来一次
    asyncio.run(pool.refresh())
    assert pool.size == 1
    assert pool.fetched_total == first == 1, pool.fetched_total


def test_auth_exit_builds_valid_proxy_url() -> None:
    """账密出口要拼成 http://user:pass@host:port。

    回归：以前把 @ 前后接反，拼成 http://host:port@user:pass，
    httpx 会把密码当端口号抛 InvalidURL —— 账密模式一次都连不出去。
    """
    from wjxdesk.protocol.transport import HttpTransport

    transport = HttpTransport(ExitPool(link=""))
    client = transport._client_for("yoonheart:secret@1.2.3.4:8080")   # 不能抛异常
    assert client is not None
    assert list(transport._clients) == ["1.2.3.4:8080"], "缓存键应只保留地址"
    # 白名单出口（无 @）走同一个键，不会重复建连
    assert transport._client_for("1.2.3.4:8080") is client
    asyncio.run(transport.aclose())


def test_refill_stops_at_watermark(monkeypatch) -> None:
    """补货必须有水位：池内剩余份数够了就不再提取。

    线上事故：100 份任务提取了 90 个 IP，最后剩 70 个没用就过期，
    原因是 20 多路并发同时缺货，每路都触发一次补货，把池子补爆。
    """
    import asyncio

    from wjxdesk.protocol.proxy import Exit, ExitPool

    pool = ExitPool(link="http://example.invalid", per_exit_quota=3, auto_refill=True)
    pool.watermark_units = 6          # 需要 6 份 → 2 个出口（每出口 3 份）
    counter = {"n": 0}

    async def fake_refresh(self) -> None:
        counter["n"] += 1
        self._exits.append(Exit(host=f"10.0.0.{counter['n']}", port=8000))

    monkeypatch.setattr(ExitPool, "refresh", fake_refresh, raising=True)

    async def run() -> int:
        for _ in range(10):
            pool._last_refill_attempt = 0.0   # 绕过最小间隔，模拟高频缺货
            await pool._maybe_refill()
        return pool.remaining_units()

    remaining = asyncio.run(run())
    assert counter["n"] <= 3, f"水位 6 份只需 2 个出口，实际提取了 {counter['n']} 个"
    assert remaining >= 6
