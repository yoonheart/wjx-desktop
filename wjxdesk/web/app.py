"""HTTP 边界。

两个页面路由 + 一组 JSON 接口 + 一条 SSE 流。
所有异常在这里被翻译成统一信封，不让前端看到堆栈。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from wjxdesk.domain.enums import ItemKind
from wjxdesk.domain.errors import WjxDeskError
from wjxdesk.domain.strategy import Strategy, default_strategy
from wjxdesk.protocol.proxy_probe import check as probe_proxy
from wjxdesk.runtime.gate import estimate
from wjxdesk.storage.settings import data_dir, export_dir
from wjxdesk.version import VERSION
from wjxdesk.web.envelope import err, ok
from wjxdesk.web.legacy import legacy_questions, strategy_from_legacy
from wjxdesk.web.livereload import FrontendWatcher, inject
from wjxdesk.web.state import AppContext

UPDATE_REPO_API = "https://api.github.com/repos/yoonheart/wjx-desktop/releases/latest"

_KIND_CN = {
    ItemKind.SINGLE: "单选题",
    ItemKind.MULTI: "多选题",
    ItemKind.BLANK: "填空题",
    ItemKind.SCALE: "量表题",
    ItemKind.MATRIX: "矩阵题",
    ItemKind.MATRIX_RATING: "矩阵量表",
    ItemKind.DROPDOWN: "下拉框",
    ItemKind.SLIDER: "滑块题",
    ItemKind.RANK: "排序题",
    ItemKind.UNKNOWN: "未知题型",
}


def _survey_payload(survey: Any) -> dict[str, Any]:
    return {
        "token": survey.token,
        "title": survey.title,
        "count": survey.size,
        "questions": [
            {
                "number": item.number,
                "type": _KIND_CN.get(item.kind, "未知题型"),
                "kind": item.kind.value,
                "title": item.title,
                "required": item.required,
                "options": [{"index": o.index, "label": o.label} for o in item.options],
                "rows": [{"index": r.index, "label": r.label} for r in item.rows],
                "blanks": item.effective_blanks,
                "gate": item.gate.item_number if item.gate else None,
            }
            for item in survey.items
        ],
    }


def _sse(event: Any) -> str:
    return f"event: progress\ndata: {json.dumps(event.to_wire(), ensure_ascii=False)}\n\n"


def _stop_reason(handle: Any) -> str:
    """任务停止原因（代理配置错误这类），用户手动停止时为空。"""
    runner = getattr(handle, "runner", None)
    try:
        return runner.stop_reason
    except Exception:
        return ""


def _goal_report(handle: Any) -> dict[str, Any] | None:
    """数据目标的体检报告：α / KMO / 每个变量的方向与 p 值。"""
    runner = getattr(handle, "runner", None)
    report = getattr(runner, "_goal_report", None)
    if report is None:
        return None
    try:
        return report.to_dict()
    except Exception:
        return None


def create_app(ctx: AppContext, frontend_dir: Path, *, dev_reload: bool = False) -> FastAPI:
    app = FastAPI(title="wjx-desktop", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def no_store_static(request: Request, call_next: Any) -> Any:
        """界面资源一律禁缓存。

        WebView2 会把 /static 下的 js/css 按启发式规则缓存进磁盘，改完样式后
        用户看到的可能还是旧版。这里统一加 no-store，改一次就生效。
        """
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static") or path in {"/", "/analysis"}:
            response.headers["Cache-Control"] = "no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    if frontend_dir.exists():
        app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

    # -- 页面 ---------------------------------------------------------------

    def _page(name: str, *, inject_dev: bool = True) -> Any:
        page = frontend_dir / name
        if not page.exists():
            return JSONResponse(err("前端文件缺失"))
        if dev_reload and inject_dev:
            return HTMLResponse(inject(page.read_text(encoding="utf-8")))
        return FileResponse(page)

    @app.get("/")
    async def index() -> Any:
        return _page("index.html")

    @app.get("/analysis")
    async def analysis() -> Any:
        return _page("analysis.html")

    if dev_reload:
        watcher = FrontendWatcher(frontend_dir)

        @app.get("/api/dev/events")
        async def dev_events() -> Any:
            return StreamingResponse(
                watcher.stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )

    # -- 解析与体检 ---------------------------------------------------------

    @app.get("/api/surveys/parse")
    async def parse(url: str = Query(...)) -> Any:
        try:
            survey = await ctx.platform.fetch_survey(url)
            return ok(_survey_payload(survey))
        except WjxDeskError as exc:
            return JSONResponse(err(str(exc)))
        except Exception as exc:  # 网络层异常统一兜底
            return JSONResponse(err(f"解析失败：{exc}"))

    @app.get("/api/selfcheck")
    async def selfcheck(url: str = Query(...)) -> Any:
        try:
            report = await ctx.platform.preflight(url)
            return ok(report.to_dict())
        except Exception as exc:
            return JSONResponse(err(f"体检失败：{exc}"))

    @app.post("/api/proxy/check")
    async def proxy_check(request: Request) -> Any:
        """代理链路体检：提取一次 IP，并走它请求一次外网。只读、不消耗问卷额度。"""
        try:
            body = await request.json()
        except Exception:
            body = {}
        link = str((body or {}).get("link") or "").strip()
        try:
            return ok(await probe_proxy(link))
        except Exception as exc:
            return JSONResponse(err(f"代理检查失败：{exc}"))

    # -- 任务 ---------------------------------------------------------------

    @app.post("/api/tasks")
    async def create_task(request: Request) -> Any:
        body = await request.json()
        url = str(body.get("url") or "").strip()
        if not url:
            return JSONResponse(err("问卷地址不能为空"))
        raw_strategy = body.get("strategy") or default_strategy().to_dict()
        try:
            strategy = Strategy.from_dict(raw_strategy)
            strategy.validate()
        except Exception as exc:
            return JSONResponse(err(f"配置不合法：{exc}"))
        if body.get("total"):
            strategy = Strategy.from_dict({**strategy.to_dict(), "total": int(body["total"])})
        try:
            task_id = await ctx.create_task(url, strategy, dry_run=bool(body.get("dryRun")))
            return ok({"taskId": task_id})
        except Exception as exc:
            return JSONResponse(err(f"任务启动失败：{exc}"))

    @app.get("/api/tasks/{task_id}/events")
    async def events(task_id: str) -> Any:
        handle = ctx.tasks.get(task_id)
        if handle is None:
            return JSONResponse(err("任务不存在"), status_code=404)

        async def stream():
            queue = handle.subscribe()
            try:
                if handle.last_event is not None:
                    yield _sse(handle.last_event)
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                        if handle.finished:
                            break
                        continue
                    yield _sse(event)
                    if event.state.is_terminal:
                        break
            finally:
                handle.unsubscribe(queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/tasks/{task_id}/stop")
    async def stop(task_id: str) -> Any:
        return ok("已请求停止") if ctx.stop_task(task_id) else JSONResponse(err("任务不存在"))

    @app.get("/api/tasks/{task_id}")
    async def task_detail(task_id: str) -> Any:
        handle = ctx.tasks.get(task_id)
        if handle is None:
            return JSONResponse(err("任务不存在"), status_code=404)
        return ok(
            {
                "task": handle.last_event.to_wire() if handle.last_event else None,
                "reasons": ctx.store.reason_summary(task_id),
                "records": ctx.store.records(task_id)[-200:],
                "goal": _goal_report(handle),
                "stop_reason": _stop_reason(handle),
            }
        )

    # -- 配置 ---------------------------------------------------------------

    @app.get("/api/profile")
    async def get_profile() -> Any:
        return ok(ctx.profile.to_dict())

    @app.post("/api/profile")
    async def put_profile(request: Request) -> Any:
        body = await request.json()
        try:
            strategy = Strategy.from_dict(body)
            strategy.validate()
        except Exception as exc:
            return JSONResponse(err(f"配置不合法：{exc}"))
        ctx.profile = strategy
        return ok(strategy.to_dict())

    @app.post("/api/config/export")
    async def export_config(request: Request) -> Any:
        body = await request.json()
        name = str(body.get("suggestedName") or "wjx-profile.json")
        payload = body.get("data")
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        try:
            if ctx.save_dialog is not None:
                path = await ctx.save_dialog(name, text)
                return ok({"path": path, "saved": bool(path)})
            # 无窗口（浏览器模式）：把内容交回前端，由它触发下载
            return ok({"path": "", "saved": False, "filename": name, "content": text})
        except Exception as exc:
            return JSONResponse(err(f"导出失败：{exc}"))

    @app.post("/api/config/save-text")
    async def save_text(request: Request) -> Any:
        """把一段文本（如答题表 CSV）存到用户选定的位置。"""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(err("请求体不是合法 JSON"))
        name = str(body.get("name") or "导出.csv")
        content = str(body.get("content") or "")
        if not content:
            return JSONResponse(err("没有内容可保存"))
        if ctx.save_dialog is None:
            return ok({"saved": False, "filename": name, "content": content})
        try:
            path = await ctx.save_dialog(name, content)
        except Exception as exc:
            return JSONResponse(err(f"保存失败：{exc}"))
        return ok({"saved": bool(path), "path": path or ""})

    @app.post("/api/config/import")
    async def import_config(request: Request) -> Any:
        try:
            body: dict[str, Any] = {}
            if request.headers.get("content-type", "").startswith("application/json"):
                try:
                    body = await request.json()
                except Exception:
                    body = {}

            content = body.get("content")
            if isinstance(content, str) and content.strip():
                raw = json.loads(content)
            elif ctx.open_dialog is not None:
                source = await ctx.open_dialog()
                if not source:
                    return JSONResponse(err("已取消"))
                raw = json.loads(Path(source).read_text(encoding="utf-8"))
            else:
                return JSONResponse(err("没有收到配置文件内容"))

            strategy = Strategy.from_dict(raw if isinstance(raw, dict) else {})
            strategy.validate()
            ctx.profile = strategy
            return ok(strategy.to_dict())
        except Exception as exc:
            return JSONResponse(err(f"导入失败：{exc}"))

    # -- 本地状态（替代 localStorage） ---------------------------------------

    @app.get("/api/state")
    async def get_state() -> Any:
        return ok(ctx.store.all_state())

    @app.post("/api/state")
    async def put_state(request: Request) -> Any:
        body = await request.json()
        items = body.get("items") if isinstance(body.get("items"), dict) else body
        saved = 0
        for name, value in (items or {}).items():
            if not isinstance(name, str):
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            ctx.store.set_state(name, text)
            saved += 1
        return ok({"saved": saved})

    # -- 历史 ---------------------------------------------------------------

    @app.get("/api/history")
    async def history() -> Any:
        return ok(
            [
                {"url": e.url, "title": e.title, "lastUsed": e.last_used, "runs": e.runs}
                for e in ctx.store.recent(8)
            ]
        )

    @app.get("/api/health")
    async def health() -> Any:
        return ok({"exits": ctx.pool.snapshot(), "tasks": len(ctx.tasks)})

    # -- 兼容：驱动接口已废弃，保留空壳避免旧前端报错 -------------------------

    @app.get("/api/driver/status")
    async def driver_status() -> Any:
        return ok(
            {
                "ready": True,
                "skipped": True,
                "edgeVersion": "",
                "driverVersion": "",
                "downloading": False,
                "progress": 100,
            }
        )

    @app.post("/api/driver/download")
    async def driver_download() -> Any:
        return ok({"ready": True, "skipped": True})

    @app.get("/api/driver/progress")
    async def driver_progress() -> Any:
        return ok({"ready": True, "downloading": False, "progress": 100})

    # -- 预估与导出口径 -----------------------------------------------------

    @app.get("/api/pacing/estimate")
    async def pacing_estimate(
        url: str = Query(...), total: int = 0, concurrency: int = 0
    ) -> Any:
        try:
            survey = await ctx.platform.fetch_survey(url)
            strategy = replace(
                ctx.profile,
                total=total or ctx.profile.total,
                concurrency=concurrency or ctx.profile.concurrency,
            )
            return ok(estimate(survey, strategy))
        except Exception as exc:
            return JSONResponse(err(f"预估失败：{exc}"))

    @app.get("/api/tasks/{task_id}/export")
    async def export_task(task_id: str, fmt: str = "csv") -> Any:
        if task_id not in ctx.tasks:
            return JSONResponse(err("任务不存在"), status_code=404)
        target = export_dir() / f"{task_id}.{f'csv' if fmt == 'csv' else 'json'}"
        try:
            if fmt == "csv":
                path = ctx.store.export_records_csv(task_id, target)
            else:
                path = ctx.store.export_json(task_id, target)
            return ok({"path": str(path)})
        except Exception as exc:
            return JSONResponse(err(f"导出失败：{exc}"))

    # -- 旧界面兼容（前端暂未改名时也能工作） -------------------------------

    @app.get("/api/analysis")
    async def legacy_analysis(url: str = Query(...)) -> Any:
        try:
            survey = await ctx.platform.fetch_survey(url)
            return ok(legacy_questions(survey))
        except WjxDeskError as exc:
            return JSONResponse(err(str(exc)))
        except Exception as exc:
            return JSONResponse(err(f"解析失败：{exc}"))

    @app.post("/api/brush")
    async def legacy_brush(request: Request) -> Any:
        body = await request.json()
        url = str(body.get("url") or "").strip()
        if not url:
            return JSONResponse(err("问卷地址不能为空"))
        try:
            strategy = strategy_from_legacy(body)
            task_id = await ctx.create_task(url, strategy, dry_run=bool(body.get("dryRun")))
            return ok({"taskId": task_id})
        except Exception as exc:
            return JSONResponse(err(f"任务启动失败：{exc}"))

    @app.get("/api/brush/progress/{task_id}")
    async def legacy_progress(task_id: str) -> Any:
        return await events(task_id)

    @app.post("/api/brush/stop/{task_id}")
    async def legacy_stop(task_id: str) -> Any:
        return await stop(task_id)

    # -- 桌面窗口 -----------------------------------------------------------

    @app.post("/api/desktop/raise")
    async def desktop_raise() -> Any:
        """把已有窗口带到前台（单实例：第二次双击时由新进程调用）。"""
        raised = False
        try:
            import webview as _webview

            window = _webview.windows[0] if _webview.windows else None
            if window is not None:
                for name in ("restore", "show"):
                    method = getattr(window, name, None)
                    if callable(method):
                        try:
                            method()
                            raised = True
                        except Exception:
                            continue
        except Exception:
            pass
        return ok({"raised": raised})

    @app.post("/api/desktop/close")
    async def desktop_close() -> Any:
        """关闭软件（前端关窗钩子与更新重启都会用到）。"""
        ctx.shutdown()
        threading.Timer(0.4, lambda: os._exit(0)).start()
        return ok({"closing": True})

    # -- 更新 ---------------------------------------------------------------

    update_state: dict[str, Any] = {
        "state": "idle", "received": 0, "total": 0, "path": "", "error": "",
        "started_at": 0.0,
    }
    # 正在跑的下载线程：判断「卡住的旧任务」还是「真的在下载」靠它
    update_threads: list[threading.Thread] = []

    def _friendly_error(exc: Exception) -> str:
        """把 httpx 那一长串 URL 报错压成一句人话。"""
        import httpx as _httpx

        if isinstance(exc, _httpx.HTTPStatusError):
            code = exc.response.status_code if exc.response is not None else 0
            if code in (502, 503, 504):
                return f"下载源返回 {code}（代理节点连不到 GitHub 的下载服务器，换节点或用浏览器下载）"
            return f"下载源返回 {code}"
        if isinstance(exc, _httpx.TimeoutException):
            return "连接超时（代理没响应，或直连被拦截）"
        if isinstance(exc, _httpx.ConnectError):
            return "连接失败（网络被拦截或代理不可用）"
        text = str(exc)
        return text.split(" for url")[0][:120] or type(exc).__name__

    def _download_once(url: str, target: Path, *, use_proxy: bool) -> int:
        """下载一次。返回字节数；失败抛异常。"""
        import httpx as _httpx

        options: dict[str, Any] = (
            {"proxy": _system_proxy()} if use_proxy else {"proxy": None, "trust_env": False}
        )
        done = 0
        with _httpx.Client(
            # 必须给超时：以前是 None，遇到代理卡住会永远停在 0% 且不报错
            timeout=_httpx.Timeout(connect=20.0, read=60.0, write=60.0, pool=20.0),
            follow_redirects=True,
            headers={"User-Agent": "wjx-desktop-updater", "Accept": "*/*"},
            verify=_update_ssl_context(),
            **options,
        ) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                total = int(response.headers.get("content-length") or 0)
                update_state.update(state="downloading", received=0, total=total, error="")
                with open(target, "wb") as fh:
                    for chunk in response.iter_bytes(65536):
                        fh.write(chunk)
                        done += len(chunk)
                        update_state["received"] = done
        return done

    def _update_worker(url: str, target: Path) -> None:
        """下载更新包。

        GitHub 的 release 资源在 release-assets.githubusercontent.com，
        走代理时经常被节点回 502（这是代理侧的错，不是地址错）。
        所以交替试「走系统代理」和「直连」，给 4 次机会；
        只要有一条链路通就能下完。
        """
        import time as _time

        last_error = ""
        for attempt in range(4):
            use_proxy = attempt % 2 == 0          # 0/2 走代理，1/3 直连
            update_state.update(attempt=attempt + 1, via="代理" if use_proxy else "直连")
            try:
                done = _download_once(url, target, use_proxy=use_proxy)
                update_state.update(state="done", received=done, total=max(done, 0),
                                    path=str(target), error="")
                return
            except Exception as exc:
                last_error = _friendly_error(exc)
                update_state.update(error=last_error, received=0)
                if attempt < 3:
                    _time.sleep(1.5 * (attempt + 1))
        update_state.update(state="error", error=last_error)

    @app.get("/api/update/version")
    async def update_version() -> Any:
        return ok({"current": VERSION})

    @app.get("/api/update/check")
    async def update_check() -> Any:
        import httpx as _httpx

        try:
            async with _httpx.AsyncClient(
                timeout=15.0, verify=_update_ssl_context(), proxy=_system_proxy()
            ) as client:
                response = await client.get(UPDATE_REPO_API, headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "wjx-desktop-updater",
                })
            if response.status_code != 200:
                return JSONResponse(err(f"GitHub 返回 HTTP {response.status_code}"))
            payload = response.json()
        except Exception as exc:
            payload = {"__error": str(exc)}

        if not isinstance(payload, dict) or "__error" in payload or not payload.get("tag_name"):
            # 兜底：直接访问 releases/latest 让它重定向到 /tag/vX.Y.Z，
            # 这条路只走 github.com（不走下载 CDN），国内通常能通，也不传送可执行文件。
            try:
                async with _httpx.AsyncClient(
                    timeout=15.0, verify=_update_ssl_context(), proxy=_system_proxy(),
                    follow_redirects=True,
                ) as client:
                    fallback = await client.get(
                        "https://github.com/yoonheart/wjx-desktop/releases/latest",
                        headers={"User-Agent": "wjx-desktop-updater"},
                    )
                tag = ""
                for part in str(fallback.url).split("/"):
                    if part.startswith("v") and part[1:2].isdigit():
                        tag = part
                if not tag:
                    message = (payload or {}).get("__error", "GitHub 未返回版本号")
                    return JSONResponse(err(f"检查更新失败：{message}"))
                payload = {"tag_name": tag, "body": "", "html_url": str(fallback.url), "assets": []}
            except Exception as exc:
                return JSONResponse(err(f"检查更新失败：{exc}"))

        latest = str(payload.get("tag_name") or "").lstrip("vV").strip()
        download_url = ""
        for asset in payload.get("assets") or []:
            name = str(asset.get("name") or "")
            if name.endswith(".zip"):
                if not download_url or "win64" in name:
                    download_url = str(asset.get("browser_download_url") or "")
        return ok({
            "current": VERSION,
            "latest": latest,
            "notes": str(payload.get("body") or ""),
            "html_url": str(payload.get("html_url") or ""),
            "download_url": download_url,
            "update_available": bool(_version_lt(VERSION, latest)),
        })

    @app.post("/api/update/download")
    async def update_download(request: Request) -> Any:
        body = await request.json()
        url = str(body.get("url") or "")
        prefix = "https://github.com/yoonheart/wjx-desktop/releases/download/"
        if not url.startswith(prefix):
            return JSONResponse(err("更新包地址不合法"))
        alive = any(item.is_alive() for item in update_threads)
        started_at = float(update_state.get("started_at") or 0.0)
        # 只有「线程还活着且没超时」才算正在下载；否则视为上次卡死的残留，重新开始
        if update_state.get("state") == "downloading" and alive and (time.time() - started_at < 900):
            return ok({"state": "downloading", "received": update_state["received"],
                       "total": update_state["total"]})
        target_dir = data_dir() / "update"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "wjx-desktop-update.zip"
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        update_state.update(state="downloading", received=0, total=0, path="", error="",
                            started_at=time.time())
        thread = threading.Thread(target=_update_worker, args=(url, target), daemon=True)
        update_threads.append(thread)
        thread.start()
        return ok({"state": "downloading"})

    @app.get("/api/update/progress")
    async def update_progress() -> Any:
        return ok({
            "state": update_state.get("state"),
            "received": update_state.get("received"),
            "total": update_state.get("total"),
            "error": update_state.get("error"),
            "attempt": update_state.get("attempt", 0),
            "via": update_state.get("via", ""),
        })

    @app.post("/api/update/open")
    async def update_open_browser(request: Request) -> Any:
        """用系统浏览器打开下载页。

        程序内的下载走的是「程序自己的代理设置」，浏览器走的是系统网络；
        当代理节点对 release CDN 回 502 时，这条路通常还是通的。
        """
        import webbrowser

        body = await request.json()
        url = str(body.get("url") or "")
        allowed = (
            "https://github.com/yoonheart/wjx-desktop/",
            "https://pan.baidu.com/",
        )
        if not url.startswith(allowed):
            return JSONResponse(err("地址不合法"))
        try:
            webbrowser.open(url)
        except Exception as exc:
            return JSONResponse(err(f"打开浏览器失败：{exc}"))
        return ok({"opened": url})

    @app.post("/api/update/apply")
    async def update_apply() -> Any:
        path = str(update_state.get("path") or "")
        if not path or not Path(path).exists():
            return JSONResponse(err("还没有下载完成的更新包"))
        if not getattr(sys, "frozen", False):
            return JSONResponse(err("开发模式下请在项目目录手动替换文件"))
        app_dir = Path(sys.executable).resolve().parent
        updater = Path(tempfile.gettempdir()) / "wjxdesk_updater.ps1"
        updater.write_text(_updater_script(path, str(app_dir)), encoding="utf-8-sig")
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(updater)],
                creationflags=subprocess.CREATE_NO_WINDOW,
                close_fds=True,
            )
        except Exception as exc:
            return JSONResponse(err(f"启动更新程序失败：{exc}"))
        # 给响应留出返回时间，然后整个进程退出，让 updater 接管替换与重启
        threading.Timer(1.5, lambda: os._exit(0)).start()
        return ok({"restarting": True})

    return app


def _system_proxy() -> str | None:
    """读 Windows 系统代理（Clash / v2rayN 的「系统代理」模式）。

    httpx 只看 HTTP_PROXY/HTTPS_PROXY 环境变量，双击启动的程序里通常没有，
    于是「开了梯子、浏览器能下、程序却卡死」。这里把注册表里的系统代理读出来，
    有就用它，没有就直连。
    """
    if sys.platform != "win32":
        return os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or None
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not int(enabled or 0):
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        text = str(server or "").strip()
        if not text:
            return None
        # "host:port" 或 "http=host:port;https=host:port"
        if "=" in text:
            parts = dict(item.split("=", 1) for item in text.split(";") if "=" in item)
            text = parts.get("https") or parts.get("http") or ""
        if not text:
            return None
        return text if "://" in text else "http://" + text
    except Exception:
        return None


def _update_ssl_context() -> "ssl.SSLContext":
    """更新检查用的 TLS 上下文。

    打包后的 exe 里 certifi 的 CA 包有时缺中间证书（GitHub 链上报
    CERTIFICATE_VERIFY_FAILED），这里在 certifi 之外再并入 Windows
    系统证书库，双保险。
    """
    import ssl

    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    if sys.platform == "win32":
        for store in ("CA", "ROOT"):
            try:
                for cert, _encoding, _trust in ssl.enum_certificates(store):
                    try:
                        context.load_verify_locations(cadata=cert)
                    except Exception:
                        continue
            except Exception:
                pass
    return context


def _version_lt(current: str, latest: str) -> bool:
    """版本号比较：latest 严格大于 current 才算有更新。解析失败返回 False。"""
    def parse(text: str) -> tuple[int, ...] | None:
        text = str(text or "").strip().lstrip("vV")
        if not text or not text[0].isdigit():
            return None
        try:
            return tuple(int(part) for part in text.split("."))
        except ValueError:
            return None

    left, right = parse(current), parse(latest)
    if left is None or right is None:
        return False
    return right > left


def _updater_script(zip_path: str, app_dir: str) -> str:
    """生成更新器脚本：等主进程退出 → 解压覆盖 → 重启软件。"""
    return f"""param([string]$ZipPath, [string]$AppDir)
Start-Sleep -Seconds 3
$stage = Join-Path ([IO.Path]::GetTempPath()) ('wjxdesk_update_' + [guid]::NewGuid().ToString('N'))
Expand-Archive -LiteralPath $ZipPath -DestinationPath $stage -Force
$src = Join-Path $stage '问卷星助手'
if (-not (Test-Path $src)) {{ $src = $stage }}
Copy-Item (Join-Path $src '*') -Destination $AppDir -Recurse -Force
Start-Process (Join-Path $AppDir '问卷星助手.exe')
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item $ZipPath -Force -ErrorAction SilentlyContinue
"""
