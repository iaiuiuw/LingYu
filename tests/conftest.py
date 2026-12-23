"""会话级 conftest：避开 wechatauto 导入时对 ``sys.stdout`` 的重包装副作用。

``wechatauto/logger.py`` 在 import 时用 ``io.TextIOWrapper`` 重包 ``sys.stdout``。
pytest 捕获下该包装器被 GC 回收时会连带关掉 pytest 的捕获临时文件，之后所有用例
的 setup/teardown 都报 ``ValueError: I/O operation on closed file``（实测全套上千条
error、真实结果被淹没）。这里在会话开始前先导入它，并持有包装器引用让其在整个
运行期间不被回收；无 wechatauto 的环境直接跳过。
"""

import sys

try:
    import wechatauto.logger  # noqa: F401

    _STDOUT_KEEPALIVE = sys.stdout
except Exception:  # pragma: no cover - 没有 wechatauto 时无需处理
    _STDOUT_KEEPALIVE = None
