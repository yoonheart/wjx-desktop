"""系统网络环境：把「这台机器实际怎么上网」告诉 httpx。

httpx 只认 HTTP_PROXY / HTTPS_PROXY 环境变量，而双击启动的桌面程序里通常
没有这些变量。于是出现「浏览器能打开、程序连不上」的割裂——尤其是用户
开了 Clash / v2rayN 的「系统代理」模式时。这里读 Windows 注册表里的
系统代理设置，让程序跟浏览器走同一条路。
"""

from __future__ import annotations

import os
import sys


def system_proxy() -> str | None:
    """返回可用的系统代理地址（http://host:port），没有则返回 None。"""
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
        # 可能是 "host:port"，也可能是 "http=h:p;https=h:p"
        if "=" in text:
            parts = dict(item.split("=", 1) for item in text.split(";") if "=" in item)
            text = parts.get("https") or parts.get("http") or ""
        if not text:
            return None
        return text if "://" in text else "http://" + text
    except Exception:
        return None


def friendly_network_error(exc: object) -> str:
    """把 httpx 的底层异常（或已格式化的错误串）翻译成用户看得懂的一句。"""
    if isinstance(exc, str):
        name, text = "", exc
    else:
        name, text = type(exc).__name__, str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return "证书校验失败（代理软件在做 HTTPS 解密，请在代理里关掉解密，或导入其根证书）"
    if name in {"ConnectError", "ConnectTimeout"} or "All connection attempts failed" in text:
        if system_proxy():
            return "连不上问卷星（已尝试系统代理；请确认代理是否可用，或先关掉代理再试）"
        return "连不上问卷星（检查网络；若开着代理软件，请打开它的系统代理或用 TUN 模式）"
    if name in {"ReadTimeout", "WriteTimeout", "PoolTimeout"}:
        return "连接超时（网络不稳或被限速，稍后重试）"
    if name == "ProxyError":
        return "代理拒绝连接（代理已失效或账号密码不对）"
    return text[:160] or name
