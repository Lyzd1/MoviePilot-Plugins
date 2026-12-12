"""
整理完成后的内嵌逐字歌词清理调度器。

``TransferComplete`` 由宿主在 durable outbox 工作线程内**同步**调用，处理器必须
立即返回。因此这里只登记「哪个目录、哪些音频」，用一个按父目录聚合、
1 秒去抖的 daemon ``Timer`` 把真正的等待与文件操作放到后台线程：

1. 等音频文件签名（ino/size/mtime_ns）连续稳定若干秒；
2. 用 ``lyrics_matcher`` 确认本插件刚为这首歌拿到过同步歌词；
3. 若同目录此刻仍有同名 ``.lrc`` 且它本身是逐字格式，则放弃（说明宿主把
   A2 抄进了旁挂歌词）；``.lrc`` 不存在不再等待；
4. 调用 :func:`embedded.remove_word_level_tags` 删除内嵌逐字歌词。

所有回调都吞掉异常；轮询 / 未命中只记 DEBUG，失败与权限问题记 WARNING
（同目录同错误去重），等待超时记一条 INFO。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

try:  # 宿主日志；脱离宿主时降级为标准库
    from app.sdk.logging import logger  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主环境
    import logging

    logger = logging.getLogger("musiclyricsmulti.cleanup")  # type: ignore

from .embedded import (
    audio_signature,
    detect_word_level_text,
    find_line_level_sidecar,
    remove_word_level_tags,
)

#: 事件合并去抖时长（秒）
_DEBOUNCE_SECONDS = 1.0


class EmbeddedLyricsCleanup:
    """按目录聚合的内嵌逐字歌词清理调度器。"""

    def __init__(self) -> None:
        """初始化空的调度状态，不启动任何线程。"""
        self._enabled = True
        self._dry_run = True
        self._stable_seconds = 2.0
        self._poll_seconds = 1.0
        self._max_wait_seconds = 900.0
        self._notify = False
        self._lyrics_matcher: Optional[Callable[[Path], bool]] = None

        self._lock = threading.Lock()
        self._timers: Dict[str, threading.Timer] = {}
        self._generations: Dict[str, int] = {}
        self._pending: Dict[str, Dict[str, str]] = {}
        self._started: Dict[str, Optional[float]] = {}
        self._stable: Dict[str, Tuple[Tuple[int, int, int], float]] = {}
        self._done: Dict[str, Tuple[int, int, int]] = {}
        self._logged_missing: Set[str] = set()
        self._logged_errors: Set[Tuple[str, str]] = set()
        self._notifier: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------------ #
    # 配置 / 生命周期
    # ------------------------------------------------------------------ #
    def configure(
        self,
        enabled: bool = True,
        dry_run: bool = True,
        stable_seconds: float = 2.0,
        poll_seconds: float = 1.0,
        max_wait_seconds: float = 900.0,
        notify: bool = False,
        lyrics_matcher: Optional[Callable[[Path], bool]] = None,
    ) -> None:
        """更新配置；重新配置时取消所有旧计时器。

        ``lyrics_matcher`` 接收音频路径，返回本插件是否刚为这首歌拿到过同步
        歌词。为 None 时永远无法确认，不会删除任何标签。
        """
        self.cancel_all()
        with self._lock:
            self._enabled = bool(enabled)
            self._dry_run = bool(dry_run)
            self._stable_seconds = max(0.0, float(stable_seconds))
            self._poll_seconds = max(0.5, float(poll_seconds))
            self._max_wait_seconds = max(self._poll_seconds, float(max_wait_seconds))
            self._notify = bool(notify)
            self._lyrics_matcher = lyrics_matcher

    def set_notifier(self, notifier: Optional[Callable[[str], None]]) -> None:
        """注入成功通知回调（接收一行文本）。"""
        self._notifier = notifier

    def cancel_all(self) -> None:
        """取消全部计时器并清空调度状态。"""
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            self._generations.clear()
            self._pending.clear()
            self._started.clear()
            self._stable.clear()
            self._done.clear()
            self._logged_missing.clear()
            self._logged_errors.clear()
        for timer in timers:
            try:
                timer.cancel()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # 事件入口（必须在 outbox 线程内立即返回）
    # ------------------------------------------------------------------ #
    def schedule(self, audio_path: Path, storage: str = "local") -> None:
        """登记一个待清理音频；1 秒内同一目录的事件合并为一个计时器。"""
        if not self._enabled:
            return
        if storage is not None and str(storage) != "local":
            return
        try:
            path = Path(audio_path)
            directory = str(path.parent)
        except Exception as error:
            logger.debug(f"【多源歌词】清理任务路径无效（{type(error).__name__}）：{error}")
            return

        with self._lock:
            self._pending.setdefault(directory, {})[str(path)] = str(storage or "local")
            self._started[directory] = None
            generation = self._generations.get(directory, 0) + 1
            self._generations[directory] = generation
            old_timer = self._timers.pop(directory, None)

        if old_timer is not None:
            try:
                old_timer.cancel()
            except Exception:
                pass
        timer = threading.Timer(
            _DEBOUNCE_SECONDS, self._run_dir, args=[directory, generation]
        )
        timer.daemon = True
        with self._lock:
            # 计时器创建期间可能又来了新事件；发生代际变化时让新计时器接管。
            if self._generations.get(directory) == generation:
                self._timers[directory] = timer
            else:
                timer = None  # type: ignore[assignment]
        if timer is not None:
            timer.start()

    # ------------------------------------------------------------------ #
    # 后台执行
    # ------------------------------------------------------------------ #
    def _run_dir(self, directory: str, generation: int) -> None:
        """等待目录内音频稳定并确认同步歌词记录后执行清理。"""
        notify_lines: List[str] = []
        try:
            with self._lock:
                if self._started.get(directory) is None:
                    self._started[directory] = time.monotonic()
            while True:
                with self._lock:
                    if self._generations.get(directory) != generation or not self._enabled:
                        return
                    targets = dict(self._pending.get(directory, {}))
                    started = self._started.get(directory) or time.monotonic()
                if not targets:
                    return
                now = time.monotonic()
                if now - started > self._max_wait_seconds:
                    logger.info(
                        "【多源歌词】未确认同步歌词，跳过删除："
                        f"{directory}（等待 {self._max_wait_seconds:g} 秒）"
                    )
                    with self._lock:
                        self._pending.pop(directory, None)
                    return

                for path_text in list(targets):
                    self._process_one(directory, Path(path_text), notify_lines)

                with self._lock:
                    if not self._pending.get(directory):
                        self._pending.pop(directory, None)
                        if self._timers.get(directory) is not None:
                            # 当前计时器就是自己，保留引用直到回调结束
                            pass
                if notify_lines:
                    if self._notify:
                        self._flush_notify(notify_lines)
                    notify_lines = []
                time.sleep(self._poll_seconds)
        except Exception as error:  # 绝不让后台线程异常冒泡
            logger.warning(
                f"【多源歌词】内嵌逐字歌词清理线程异常"
                f"（{error.__class__.__name__}）：{error}"
            )
        finally:
            with self._lock:
                if self._generations.get(directory) == generation:
                    self._timers.pop(directory, None)

    def _process_one(
        self, directory: str, path: Path, notify_lines: List[str]
    ) -> None:
        """处理单个音频文件；未就绪时保持 pending，就绪后结束该文件。"""
        path_text = str(path)
        if not path.exists():
            if directory not in self._logged_missing:
                self._logged_missing.add(directory)
                logger.info(
                    "【多源歌词】音频已不在本地，云端副本可能仍含逐字歌词："
                    f"{path}"
                )
            self._forget(directory, path_text)
            return

        try:
            signature = audio_signature(path)
        except OSError as error:
            self._warn_once(
                directory,
                f"读取文件状态失败：{error.__class__.__name__}: {error}",
            )
            self._forget(directory, path_text)
            return

        with self._lock:
            if self._done.get(path_text) == signature:
                self._forget_locked(directory, path_text)
                return
            stable = self._stable.get(path_text)

        now = time.monotonic()
        if stable is None or stable[0] != signature:
            with self._lock:
                self._stable[path_text] = (signature, now)
            logger.debug(f"【多源歌词】等待音频稳定：{path.name}")
            return
        if now - stable[1] < self._stable_seconds:
            logger.debug(f"【多源歌词】音频仍在变化窗口内：{path.name}")
            return

        with self._lock:
            lyrics_matcher = self._lyrics_matcher
        if lyrics_matcher is None:
            logger.debug(f"【多源歌词】未配置同步歌词判据，等待：{path.name}")
            return
        try:
            matched = bool(lyrics_matcher(path))
        except Exception as error:
            self._warn_once(
                directory,
                f"匹配同步歌词记录失败：{error.__class__.__name__}: {error}",
            )
            return
        if not matched:
            logger.debug(f"【多源歌词】尚未确认同步歌词，等待：{path.name}")
            return

        # .lrc 不存在不再等待（OpenlistMover 会在秒级移走旁挂歌词）；只有
        # 同名 .lrc 此刻存在且本身就是逐字格式时，才说明宿主把 A2 抄进了
        # 旁挂歌词，删除内嵌会丢歌词，放弃本文件。
        sidecar, _note = find_line_level_sidecar(path)
        if sidecar is not None:
            try:
                text = self._read_sidecar(sidecar)
            except OSError as error:
                self._warn_once(
                    directory,
                    f"读取旁挂歌词失败：{error.__class__.__name__}: {error}",
                )
                return
            if detect_word_level_text(text):
                logger.info(
                    "【多源歌词】同目录 .lrc 本身是逐字格式，跳过删除："
                    f"{sidecar.name}"
                )
                self._forget(directory, path_text)
                return

        result = remove_word_level_tags(path, dry_run=self._dry_run)
        if not result.ok:
            self._warn_once(directory, f"删除内嵌逐字歌词失败：{result.error}")
            self._forget(directory, path_text)
            return

        if result.changed:
            removed = "、".join(dict.fromkeys(result.removed)) or "歌词标签"
            prefix = "dry-run " if result.dry_run else ""
            sidecar_note = f"；旁挂 {sidecar.name}" if sidecar is not None else ""
            logger.info(
                f"【多源歌词】{prefix}已删除内嵌逐字歌词：{path}"
                f"（{removed}；已确认同步歌词{sidecar_note}）"
            )
            notify_lines.append(f"{path.name}（{removed}）")
        else:
            logger.debug(f"【多源歌词】无逐字歌词标签，跳过：{path.name}")

        try:
            final_signature = audio_signature(path)
        except OSError:
            final_signature = signature
        with self._lock:
            self._done[path_text] = final_signature
        self._forget(directory, path_text)

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _forget(self, directory: str, path_text: str) -> None:
        """移除单个待处理文件。"""
        with self._lock:
            self._forget_locked(directory, path_text)

    def _forget_locked(self, directory: str, path_text: str) -> None:
        """持锁移除单个待处理文件及其稳定签名。"""
        self._pending.get(directory, {}).pop(path_text, None)
        self._stable.pop(path_text, None)

    def _warn_once(self, directory: str, message: str) -> None:
        """同目录同错误只记一条 WARNING。"""
        key = (directory, message)
        with self._lock:
            if key in self._logged_errors:
                return
            self._logged_errors.add(key)
        logger.warning(f"【多源歌词】{message}")

    @staticmethod
    def _read_sidecar(path: Path) -> str:
        """读取旁挂歌词，兼容 UTF-8 BOM 与常见中文编码。"""
        data = path.read_bytes()
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="ignore")

    def _flush_notify(self, lines: List[str]) -> None:
        """把本目录成功清理的文件合并成一条通知。"""
        notifier = self._notifier
        if notifier is None:
            return
        text = "内嵌逐字歌词已清理（已确认同步歌词）：\n" + "\n".join(lines)
        try:
            notifier(text)
        except Exception as error:
            logger.debug(f"【多源歌词】发送清理通知失败：{error}")
