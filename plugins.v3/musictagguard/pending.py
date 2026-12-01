# -*- coding: utf-8 -*-
"""
MusicTagGuard pending 记录（纯逻辑，便于离线测试）。

闸门跳过 ``local_tags`` 后，需要把判定上下文交给同一次调用的原生识别阶段
（``_recognize_music_batch_file``）之后的 AI 阶段。记录必须严格对应「本线程 +
本文件」：

- 取出即清；
- 超过 TTL（默认 10 分钟）作废；
- 绝不会被另一个文件的整理复用。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

DEFAULT_PENDING_TTL = 600.0
DEFAULT_PENDING_LIMIT = 64

Key = Tuple[int, str]


def file_key(file_item: Any, file_path: Any) -> str:
    """pending 的文件标识：优先真实路径，缺失时退回对象 id。"""
    raw = file_path if file_path is not None else getattr(file_item, "path", None)
    return str(raw) if raw else f"id:{id(file_item)}"


class PendingStore:
    """按（线程, 文件路径）保存一次性待处理记录。"""

    def __init__(
        self,
        *,
        ttl: float = DEFAULT_PENDING_TTL,
        limit: int = DEFAULT_PENDING_LIMIT,
        clock: Callable[[], float] = time.time,
        thread_id: Optional[Callable[[], int]] = None,
    ) -> None:
        self._ttl = float(ttl)
        self._limit = int(limit)
        self._clock = clock
        self._thread_id = thread_id or threading.get_ident
        self._items: Dict[Key, Dict[str, Any]] = {}
        self._lock = threading.RLock()

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired()
            return len(self._items)

    def _key(self, file_item: Any, file_path: Any) -> Key:
        return (self._thread_id(), file_key(file_item, file_path))

    def _purge_expired(self) -> None:
        now = self._clock()
        expired = [
            key for key, value in self._items.items()
            if now - float(value.get("created") or 0.0) > self._ttl
        ]
        for key in expired:
            self._items.pop(key, None)

    def remember(self, file_item: Any, file_path: Any, payload: Dict[str, Any]) -> Key:
        """记录一条 pending（覆盖同 key 的旧记录）。"""
        key = self._key(file_item, file_path)
        with self._lock:
            self._purge_expired()
            if len(self._items) >= self._limit:
                self._items.clear()
            record = dict(payload)
            record.setdefault("file_path", file_path)
            record["created"] = self._clock()
            self._items[key] = record
            return key

    def discard(self, file_item: Any, file_path: Any) -> None:
        """删除同 key 的 pending（用于闸门通过时清残留）。"""
        key = self._key(file_item, file_path)
        with self._lock:
            self._purge_expired()
            self._items.pop(key, None)

    def take(self, file_item: Any, file_path: Any = None) -> Optional[Dict[str, Any]]:
        """取出并清除当前文件的 pending；文件不匹配或已超时返回 None。"""
        key = self._key(file_item, file_path)
        with self._lock:
            self._purge_expired()
            payload = self._items.pop(key, None)
            if payload is None:
                return None
            want = file_key(file_item, file_path)
            got = file_key(file_item, payload.get("file_path"))
            if want != got:
                return None
            return payload

    def clear(self) -> None:
        """清空全部记录（插件重载/停用）。"""
        with self._lock:
            self._items.clear()
