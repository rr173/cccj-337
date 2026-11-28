"""崩溃/故障注入点。

正常运行时 ``maybe_crash`` 是空操作。测试有两种用法：

1. 进程内：``set_hook`` 挂回调，在指定点抛异常，验证事务回滚；
2. 跨进程：设置环境变量 ``SUBTITLE_CRASH_POINT=<point>``，进程走到该点时
   以 ``os._exit(77)`` 硬退出（不跑 finally/缓冲刷新），模拟服务中途被杀。
"""
from __future__ import annotations

import os
import sys

_hook = None

EXIT_CODE = 77


def set_hook(fn) -> None:
    global _hook
    _hook = fn


def reset_hook() -> None:
    global _hook
    _hook = None
    os.environ.pop("SUBTITLE_CRASH_POINT", None)


def maybe_crash(point: str) -> None:
    if os.environ.get("SUBTITLE_CRASH_POINT") == point:
        # 硬退出：模拟进程被杀，不执行任何清理
        sys.stderr.write(f"[fault-inject] hard exit at {point}\n")
        sys.stderr.flush()
        os._exit(EXIT_CODE)
    if _hook is not None:
        _hook(point)
