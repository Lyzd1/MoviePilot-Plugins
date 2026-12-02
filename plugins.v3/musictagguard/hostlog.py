# -*- coding: utf-8 -*-
"""丢弃宿主日志文件中的「使用完整音频标签整理」INFO 行。

宿主 ``app/runtime/log.py::LoggerManager._write_file_log`` 是 classmethod，
直接按调用栈决定写哪个日志文件，**绕过 logging handler**，因此挂在 logger
上的 ``_HostMusicLogFilter`` 只影响控制台、管不到 ``plugins/<id>.log`` 和主
日志文件。这里在不改宿主源码的前提下包装该 classmethod：仅丢弃文案匹配的
INFO 行，其它日志原样透传；DEBUG 级别不受影响。

所有包装失败、签名不符都只记 warning 并跳过，绝不破坏宿主日志系统。
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Optional

#: 宿主逐首打的「使用完整音频标签整理」日志前缀（app/chain/transfer/music.py）。
HOST_MUSIC_TAG_LOG_MARKER = "使用完整音频标签整理"

_WRAPPER_ATTR = "__musictagguard_file_log__"
_ORIG_ATTR = "__musictagguard_file_log_orig__"
_CLASSMETHOD_ATTR = "__musictagguard_file_log_classmethod__"

_logger = logging.getLogger(__name__)


def _resolve_manager(logger_manager: Optional[Any]) -> Optional[Any]:
    """未显式传入时从宿主导入 LoggerManager。"""
    if logger_manager is not None:
        return logger_manager
    try:
        from app.runtime.log import LoggerManager  # type: ignore

        return LoggerManager
    except Exception as error:  # pragma: no cover - 依赖宿主版本
        _logger.warning(
            f"【音乐整理优化】获取 LoggerManager 失败，文件日志降噪未安装"
            f"（{error.__class__.__name__}）：{error}"
        )
        return None


def _signature_ok(func: Any) -> bool:
    """参数名必须包含 level/message/logfile，避免错误版本上强行包装。"""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return {"level", "message", "logfile"}.issubset(set(params))


def install_file_log_filter(logger_manager: Optional[Any] = None) -> bool:
    """包装 ``_write_file_log``，丢弃匹配的 INFO 文件日志；幂等。

    :param logger_manager: 测试注入用；默认从 ``app.runtime.log`` 导入。
    :return: 当前已处于生效状态返回 True，跳过或失败返回 False。
    """
    manager = _resolve_manager(logger_manager)
    if manager is None:
        return False
    raw = manager.__dict__.get("_write_file_log")
    if raw is None:
        _logger.warning("【音乐整理优化】宿主 LoggerManager 缺少 _write_file_log，文件日志降噪未安装")
        return False
    is_classmethod = isinstance(raw, classmethod)
    orig_func = raw.__func__ if is_classmethod else raw
    if getattr(orig_func, _WRAPPER_ATTR, False):
        return True
    if not _signature_ok(orig_func):
        _logger.warning(
            "【音乐整理优化】_write_file_log 签名不符（缺 level/message/logfile），"
            "文件日志降噪未安装"
        )
        return False

    def _should_drop(level: Any, message: Any) -> bool:
        return str(level).upper() == "INFO" and HOST_MUSIC_TAG_LOG_MARKER in str(message)

    if is_classmethod:
        def wrapper(cls, level, message, logfile, exc_info=None):
            try:
                if _should_drop(level, message):
                    return None
            except Exception:  # 匹配异常绝不外泄，按原函数透传
                pass
            return orig_func(cls, level, message, logfile, exc_info=exc_info)
    else:
        def wrapper(level, message, logfile, exc_info=None):  # type: ignore[misc]
            try:
                if _should_drop(level, message):
                    return None
            except Exception:  # 匹配异常绝不外泄，按原函数透传
                pass
            return orig_func(level, message, logfile, exc_info=exc_info)

    setattr(wrapper, _WRAPPER_ATTR, True)
    setattr(wrapper, _ORIG_ATTR, orig_func)
    setattr(wrapper, _CLASSMETHOD_ATTR, is_classmethod)
    manager._write_file_log = classmethod(wrapper) if is_classmethod else wrapper
    return True


def restore_file_log_filter(logger_manager: Optional[Any] = None) -> bool:
    """还原原始 ``_write_file_log``；未安装或还原失败返回 False（幂等）。"""
    manager = _resolve_manager(logger_manager)
    if manager is None:
        return False
    raw = manager.__dict__.get("_write_file_log")
    if raw is None:
        return False
    func = raw.__func__ if isinstance(raw, classmethod) else raw
    orig_func = getattr(func, _ORIG_ATTR, None)
    if orig_func is None or not getattr(func, _WRAPPER_ATTR, False):
        return False
    if getattr(func, _CLASSMETHOD_ATTR, True):
        manager._write_file_log = classmethod(orig_func)
    else:
        manager._write_file_log = orig_func
    return True
