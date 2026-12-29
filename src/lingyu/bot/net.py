"""统一的 urllib 请求入口：让系统代理的变更立即生效。

``urllib.request.urlopen`` 复用**进程级全局 opener**，而 ``ProxyHandler`` 在
首次请求时就把系统代理快照下来。程序若在代理软件（Clash 等）开启前启动，
之后所有请求都会继续直连：国外站点（X 的 syndication 接口、TikTok 头像……）
会一直超时，即使代理随后已经打开也不会恢复。

这里在每次请求前比对一次系统代理，变了就重建 opener。代价只是读一次系统
代理配置，换来代理开关后无需重启程序即可生效。
"""

from __future__ import annotations

import threading
import urllib.request
from typing import Any

_LOCK = threading.Lock()
_SNAPSHOT: dict[str, str] | None = None


def urlopen(request: Any, timeout: float):
    """同 ``urllib.request.urlopen``，但会跟随系统代理的变化。"""
    global _SNAPSHOT
    proxies = urllib.request.getproxies()
    if proxies != _SNAPSHOT:
        with _LOCK:
            if proxies != _SNAPSHOT:
                urllib.request.install_opener(urllib.request.build_opener())
                _SNAPSHOT = proxies
    return urllib.request.urlopen(request, timeout=timeout)
