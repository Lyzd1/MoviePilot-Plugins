# -*- coding: utf-8 -*-
"""
音乐整理优化插件（MoviePilot v3）。

在音乐整理完成（``AudioTransferComplete``）之后、云盘 mover 上传之前，
就地修正已落盘音频文件的标签：

1. **补齐 DATE**：源文件若带 iTunes 风格的 ``YEAR=2019-11-18`` 而无 ``DATE``，
   MoviePilot 写标签时会把 ``date`` 与 ``year`` 视作同义键，判定「已有更精确日期」
   而完全不写 ``DATE``；Emby 音乐库只认 ``DATE``，专辑年份于是显示「未知」。
   插件把 ``YEAR``（或 ``ORIGINALDATE`` / 事件里的年份兜底）原样搬到 ``DATE``，
   再删掉 ``YEAR``。
2. **本地元数据繁转简**：走本地标签通道（未匹配 MusicBrainz）时，
   宿主 ``MUSIC_METADATA_TO_SIMPLIFIED`` 不生效，繁体艺人名会在 Emby 里
   分裂成简繁两条。插件用宿主自带的 ``convert(text, "zh-hans")`` 把
   ``title`` / ``album`` / ``albumartist`` / ``artist`` 转简体。

安全边界：只改音频标签，不改文件名、不移动文件、不处理 ``.strm``/``.lrc``/
图片、不做网络请求；只处理 ``local`` 存储；保存走「同目录临时副本 + os.replace」，
失败时原文件保持不变。
"""

from __future__ import annotations

import os
import queue
import shutil
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import mutagen
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPE1, TPE2

from app.sdk.events import Event, eventmanager  # type: ignore
from app.sdk.logging import logger  # type: ignore
from app.sdk.plugin import _PluginBase  # type: ignore
from app.schemas.types import EventType  # type: ignore

try:  # 宿主自带（zhconv 封装），导入失败时插件仍可运作，只跳过繁转简
    from app.foundation.text import convert as _convert_text  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    _convert_text = None


# 允许处理的音频扩展名（大小写不敏感）
_AUDIO_EXTS = {
    ".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".wav",
    ".ape", ".dsf", ".aiff", ".aif", ".wv",
}

# 最近记录保留条数
_RECENT_LIMIT = 20

# MusicBrainz 身份键：出现任一即视为「MB 识别链路」，繁转简交给宿主处理
_MB_NEEDLES = (
    "musicbrainz albumid",
    "musicbrainz album id",
    "musicbrainz releasegroupid",
    "musicbrainz release group id",
    "musicbrainz trackid",
    "musicbrainz track id",
)

# 规范化字段名 -> 各容器原始键候选（均为小写/规范化形式）
_FIELD_KEYS: Dict[str, Tuple[str, ...]] = {
    "title": ("title", "tit2", "©nam"),
    "album": ("album", "talb", "©alb"),
    "artist": ("artist", "tpe1", "©art"),
    "albumartist": ("albumartist", "album artist", "tpe2", "aart"),
    "date": ("date", "tdrc", "©day"),
    "year": ("year", "tyer", "txxx year"),
    "originaldate": ("originaldate", "original date", "tdor"),
}

# 各容器写入时使用的原始键
_VORBIS_KEYS = {
    "title": "title",
    "album": "album",
    "artist": "artist",
    "albumartist": "albumartist",
    "date": "date",
}
_MP4_KEYS = {
    "title": "\xa9nam",
    "album": "\xa9alb",
    "artist": "\xa9ART",
    "albumartist": "aART",
    "date": "\xa9day",
}
_ID3_FRAMES = {
    "title": (TIT2, "TIT2"),
    "album": (TALB, "TALB"),
    "artist": (TPE1, "TPE1"),
    "albumartist": (TPE2, "TPE2"),
    "date": (TDRC, "TDRC"),
}


class MusicOrganizeOptimizer(_PluginBase):
    """音乐整理完成事件：修正 DATE/YEAR 与本地路线下的繁简标签。"""

    plugin_name = "音乐整理优化"
    plugin_desc = (
        "整理完成时修正音乐标签：补齐 Emby 可识别的 DATE（消除「年份未知」），"
        "并在本地元数据路线下把繁体标签转简体"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.2"
    plugin_author = "Lyzd1"
    author_url = "https://github.com/Lyzd1"
    plugin_config_prefix = "musicorganizeoptimizer_"
    plugin_order = 27
    auth_level = 1
    plugin_label = "音乐"

    def __init__(self) -> None:
        """初始化配置与运行态；不做任何宿主上下文依赖或 IO。"""
        super().__init__()
        self._enabled = True
        self._fix_year = True
        self._simplify_local = True

        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = self._empty_state()

        self._queue: "queue.Queue[Optional[Tuple[str, Optional[int]]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置并重建后台工作线程；不修改任何宿主配置。"""
        config = config or {}
        self._enabled = self._parse_bool(config.get("enabled"), True)
        self._fix_year = self._parse_bool(config.get("fix_year"), True)
        self._simplify_local = self._parse_bool(config.get("simplify_local"), True)

        # 重建运行态：停掉旧线程、换新队列，避免重载后残留任务串配置
        self._stop_worker()
        self._queue = queue.Queue()
        self._stop_event = threading.Event()
        self._state = self._load_state()

        if self._enabled:
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="MusicOrganizeOptimizer",
                daemon=True,
            )
            self._worker.start()

        logger.debug(
            f"【音乐整理优化】配置生效：启用={self._enabled}，"
            f"补DATE={self._fix_year}，繁转简={self._simplify_local}"
        )

    def get_state(self) -> bool:
        """返回插件总开关状态。"""
        return self._enabled

    def stop_service(self) -> None:
        """停止后台线程并释放队列。"""
        self._stop_worker()
        self._queue = queue.Queue()

    def _stop_worker(self) -> None:
        """置停止标志并唤醒工作线程，等待其退出。"""
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=3)
        self._worker = None

    @staticmethod
    def _parse_bool(value: Any, default: bool) -> bool:
        """宽松解析布尔配置：兼容 "false"/"0"/"no"/空串。"""
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() not in ("", "false", "0", "no", "off")
        return bool(value)

    # ------------------------------------------------------------------ #
    # 事件入口
    # ------------------------------------------------------------------ #
    @eventmanager.register(EventType.AudioTransferComplete)
    def on_audio_transfer_complete(self, event: Event) -> None:
        """音频整理完成（非主媒体音频）：交给统一入口处理。"""
        self._handle_transfer_event(event)

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event) -> None:
        """媒体整理完成：音乐音轨在宿主里被判为主要媒体文件，走的是本事件。"""
        self._handle_transfer_event(event)

    def _handle_transfer_event(self, event: Event) -> None:
        """整理完成统一入口：提取本地目标音频文件，立即投递到后台队列。"""
        if not self._enabled:
            return
        try:
            event_data = event.event_data or {}
            transfer = self._get(event_data, "transferinfo")
            if transfer is None:
                logger.debug("【音乐整理优化】事件缺少 transferinfo，跳过")
                return
            target_item = self._get(transfer, "target_item")
            storage = self._get(target_item, "storage")
            if storage and storage != "local":
                logger.info(f"【音乐整理优化】目标存储非 local（{storage}），跳过")
                return

            paths = self._extract_paths(event_data)
            if not paths:
                logger.info("【音乐整理优化】本次整理没有可处理的本地音频路径，跳过")
                return
            fallback_year = self._extract_year(event_data)
            for path in paths:
                self._queue.put((path, fallback_year))
            logger.info(
                f"【音乐整理优化】收到整理完成事件，{len(paths)} 个音频文件待检查"
            )
        except Exception as error:  # 事件回调本身绝不抛出
            logger.warning(
                f"【音乐整理优化】解析整理事件异常（{error.__class__.__name__}）：{error}"
            )

    @staticmethod
    def _get(container: Any, name: str) -> Any:
        """同时兼容 dict 与对象的字段读取。"""
        if container is None:
            return None
        if isinstance(container, dict):
            return container.get(name)
        return getattr(container, name, None)

    @classmethod
    def _extract_paths(cls, event_data: Any) -> List[str]:
        """从 transferinfo 提取目标音频路径，扩展名白名单过滤并去重。"""
        transfer = cls._get(event_data, "transferinfo")
        if transfer is None:
            return []
        file_list_new = cls._get(transfer, "file_list_new") or []
        if isinstance(file_list_new, str):
            file_list_new = [file_list_new]

        raw_paths: List[str] = []
        for item in file_list_new:
            if isinstance(item, dict):
                for key in ("path", "filepath", "target_path", "file_path"):
                    if item.get(key):
                        raw_paths.append(str(item[key]))
                        break
            elif item:
                raw_paths.append(str(item))

        if not raw_paths:
            for field in ("target_item", "target_diritem"):
                value = cls._get(cls._get(transfer, field), "path")
                if value:
                    raw_paths.append(str(value))
            value = cls._get(cls._get(event_data, "fileitem"), "path")
            if value:
                raw_paths.append(str(value))

        paths: List[str] = []
        seen = set()
        for path in raw_paths:
            normalized = path.rstrip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            if cls._is_safe_audio_path(normalized):
                paths.append(normalized)
        return paths

    @staticmethod
    def _is_safe_audio_path(path: str) -> bool:
        """只接受音频扩展名；.strm 及其变体一律拒绝。"""
        lower = path.lower()
        if lower.endswith(".strm") or "/.strm" in lower:
            return False
        return os.path.splitext(lower)[1] in _AUDIO_EXTS

    @classmethod
    def _extract_year(cls, event_data: Any) -> Optional[int]:
        """从 mediainfo / meta 里取年份做兜底，取不到返回 None。"""
        for field in ("mediainfo", "meta"):
            year = cls._get(cls._get(event_data, field), "year")
            if year is None:
                continue
            try:
                return int(str(year).strip()[:4])
            except (TypeError, ValueError):
                continue
        return None

    # ------------------------------------------------------------------ #
    # 后台队列
    # ------------------------------------------------------------------ #
    def _worker_loop(self) -> None:
        """单 worker 串行处理；单文件异常不影响后续。"""
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=1)
            except queue.Empty:
                continue
            if item is None:
                break
            path, fallback_year = item
            try:
                self._process_path(path, fallback_year)
            except Exception as error:
                logger.warning(
                    f"【音乐整理优化】处理 {path} 异常"
                    f"（{error.__class__.__name__}）：{error}"
                )
                self._record_failure(path, f"异常：{error}")

    def _process_path(self, path: str, fallback_year: Optional[int]) -> None:
        """处理单个文件并更新统计。"""
        if not self._enabled:
            return
        if not self._is_safe_audio_path(path):
            return
        if not os.path.isfile(path):
            logger.debug(f"【音乐整理优化】文件不存在，跳过：{path}")
            return

        summary = self.fix_tags_of_file(path, fallback_year=fallback_year)
        reason = summary.get("reason") or ""
        if reason.startswith("error"):
            logger.warning(f"【音乐整理优化】{path} 修改失败：{reason}")
            self._record_failure(path, reason)
            return
        changed = bool(summary.get("changed"))
        date_written = summary.get("date_written")
        year_removed = bool(summary.get("year_removed"))
        simplified = summary.get("simplified") or {}

        with self._state_lock:
            self._state["total_files"] = int(self._state.get("total_files", 0)) + 1
            if date_written:
                self._state["date_written"] = int(self._state.get("date_written", 0)) + 1
            if year_removed:
                self._state["year_removed"] = int(self._state.get("year_removed", 0)) + 1
            if simplified:
                self._state["simplified_count"] = (
                    int(self._state.get("simplified_count", 0)) + len(simplified)
                )
            if not changed and not reason:
                reason = "无需修改"
            if "convert_unavailable" in reason:
                self._state["last_error"] = "宿主繁简转换不可用，已跳过繁转简"
                logger.warning("【音乐整理优化】宿主繁简转换不可用，跳过繁转简")

            if changed:
                detail_parts: List[str] = []
                if date_written:
                    detail_parts.append(f"DATE: {date_written}")
                if year_removed:
                    detail_parts.append("YEAR: 删除")
                for field, pair in simplified.items():
                    if isinstance(pair, list):
                        detail_parts.extend(
                            f"{field}: {old} → {new}" for old, new in pair
                        )
                    else:
                        old, new = pair
                        detail_parts.append(f"{field}: {old} → {new}")
                action = "、".join(
                    [p for p in (
                        "补 DATE" if date_written else "",
                        "删 YEAR" if year_removed else "",
                        "繁转简" if simplified else "",
                    ) if p]
                ) or "已修改"
                self._append_recent(
                    path,
                    action,
                    "\n".join(detail_parts),
                )
                logger.info(
                    f"【音乐整理优化】{os.path.basename(path)}：{action}"
                    + (f"（{'; '.join(detail_parts)}）" if detail_parts else "")
                )
            elif reason and reason != "无需修改":
                logger.debug(f"【音乐整理优化】{path}：{reason}")
            self._state["checked_at"] = self._now()
            self._persist_state()

    def _record_failure(self, path: str, text: str) -> None:
        """记录一次失败。"""
        with self._state_lock:
            self._state["failed"] = int(self._state.get("failed", 0)) + 1
            self._append_recent(path, "失败", text)
            self._state["checked_at"] = self._now()
            self._persist_state()

    def _append_recent(self, path: str, action: str, detail: str) -> None:
        """追加一条最近记录，保留最近 20 条（调用方持锁）。"""
        recent = self._state.get("recent")
        if not isinstance(recent, list):
            recent = []
        recent.insert(0, {
            "time": self._now(),
            "file": path,
            "action": action,
            "detail": detail,
        })
        self._state["recent"] = recent[:_RECENT_LIMIT]

    @staticmethod
    def _now() -> str:
        """本地时间字符串。"""
        return time.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _empty_state() -> Dict[str, Any]:
        return {
            "total_files": 0,
            "date_written": 0,
            "year_removed": 0,
            "simplified_count": 0,
            "failed": 0,
            "checked_at": "",
            "recent": [],
            "last_error": "",
        }

    def _load_state(self) -> Dict[str, Any]:
        """读取持久化状态；不可用时返回空状态。"""
        try:
            saved = self.get_data("state")
        except Exception:
            saved = None
        state = self._empty_state()
        if isinstance(saved, dict):
            for key in state:
                if key in saved:
                    state[key] = saved[key]
        if not isinstance(state.get("recent"), list):
            state["recent"] = []
        return state

    def _persist_state(self) -> None:
        """持久化状态（调用方持锁）。"""
        try:
            self.save_data("state", self._state)
        except Exception as error:
            logger.warning(f"【音乐整理优化】保存运行状态失败：{error}")

    # ------------------------------------------------------------------ #
    # 核心：单文件标签修正（可独立调用，便于离线测试）
    # ------------------------------------------------------------------ #
    def fix_tags_of_file(
        self, path: str, fallback_year: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        修正单个音频文件的标签，返回摘要。

        步骤：检查 DATE/YEAR -> 写 DATE 删 YEAR -> （本地路线）繁转简；
        所有改动合并为一次保存，保存走临时副本 + os.replace。

        :param path: 音频文件绝对路径
        :param fallback_year: 事件 mediainfo 里的年份兜底
        :return: ``{"changed", "date_written", "year_removed", "simplified", "reason"}``
        """
        summary: Dict[str, Any] = {
            "changed": False,
            "date_written": None,
            "year_removed": False,
            "simplified": {},
            "reason": "",
        }
        if not path:
            summary["reason"] = "empty_path"
            return summary
        if not os.path.isfile(path):
            summary["reason"] = "missing"
            return summary
        if not self._is_safe_audio_path(path):
            summary["reason"] = "unsupported_ext"
            return summary

        ext = os.path.splitext(path)[1]
        directory = os.path.dirname(os.path.abspath(path)) or "."
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".moo_", suffix=ext)
            os.close(fd)
            shutil.copy2(path, tmp_path)

            audio = mutagen.File(tmp_path)
            if audio is None:
                summary["reason"] = "unsupported"
                return summary

            tags = audio.tags
            if tags is None:
                # 无标签块的容器：仅在有改动时再补
                pass

            # ---- 1. 年份归一 ----
            if self._fix_year:
                existing_date = self._read_field(tags, "date")
                if existing_date:
                    summary["date_written"] = None
                else:
                    value = ""
                    for field in ("year", "originaldate"):
                        values = self._read_field(tags, field)
                        if values:
                            value = str(values[0]).strip()
                            if value:
                                break
                    if not value and fallback_year is not None:
                        value = str(fallback_year)
                    if value:
                        if tags is None:
                            try:
                                audio.add_tags()
                                tags = audio.tags
                            except Exception as error:
                                raise RuntimeError(f"无法创建标签块：{error}") from error
                        self._write_field(audio, "date", [value])
                        summary["date_written"] = value
                        summary["year_removed"] = self._delete_field(
                            audio, tags, "year"
                        )

            # ---- 2. 本地元数据路线繁转简 ----
            if self._simplify_local:
                if _convert_text is None:
                    summary["reason"] = "convert_unavailable"
                elif not self._has_musicbrainz_id(tags):
                    for field in ("title", "album", "albumartist", "artist"):
                        values = self._read_field(tags, field)
                        if not values:
                            continue
                        new_values = [self._simplify_value(v) for v in values]
                        pairs = [
                            (old, new)
                            for old, new in zip(values, new_values)
                            if old != new
                        ]
                        if not pairs:
                            continue
                        if tags is None:
                            try:
                                audio.add_tags()
                                tags = audio.tags
                            except Exception as error:
                                raise RuntimeError(
                                    f"无法创建标签块：{error}"
                                ) from error
                        self._write_field(audio, field, new_values)
                        summary["simplified"][field] = (
                            pairs[0] if len(pairs) == 1 else pairs
                        )
                else:
                    logger.debug(
                        f"【音乐整理优化】{os.path.basename(path)} 含 MusicBrainz "
                        f"身份，繁转简交给宿主"
                    )

            changed = bool(
                summary["date_written"]
                or summary["year_removed"]
                or summary["simplified"]
            )
            if changed:
                audio.save()
                os.replace(tmp_path, path)
                tmp_path = None
                summary["changed"] = True
            return summary
        except Exception as error:
            summary["reason"] = f"error: {error}"
            if not summary["reason"] or summary["reason"] == "error: ":
                summary["reason"] = "error"
            return summary
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _simplify_value(value: Any) -> str:
        """调用宿主的繁简转换；异常时原样返回。"""
        text = str(value)
        if _convert_text is None:
            return text
        try:
            converted = _convert_text(text, "zh-hans")
        except Exception:
            return text
        return str(converted) if converted else text

    # ---- 标签读取 helper（大小写不敏感，兼容 Vorbis/ID3/MP4） ----
    @staticmethod
    def _normalize_key(key: Any) -> str:
        """把标签键规范成小写、空格分隔的形式，便于跨容器比较。"""
        raw = str(key).lower()
        for ch in ("_", ":", "-", "."):
            raw = raw.replace(ch, " ")
        return " ".join(raw.split())

    @classmethod
    def _key_map(cls, tags: Any) -> Dict[str, Any]:
        """返回 ``规范化键 -> 原始键``；重复时保留第一个。"""
        mapping: Dict[str, Any] = {}
        if tags is None:
            return mapping
        try:
            keys = list(tags.keys())
        except Exception:
            return mapping
        for key in keys:
            mapping.setdefault(cls._normalize_key(key), key)
        return mapping

    @classmethod
    def _field_strings(cls, tags: Any, key: Any) -> List[str]:
        """把某个键的值统一成字符串列表。"""
        if tags is None:
            return []
        try:
            value = tags[key]
        except Exception:
            return []
        if hasattr(value, "text"):  # ID3 Frame
            values = value.text
        elif isinstance(value, (list, tuple)):
            values = value
        else:
            values = [value]
        result: List[str] = []
        for item in values:
            if isinstance(item, (bytes, bytearray)):
                try:
                    item = item.decode("utf-8", "ignore")
                except Exception:
                    item = ""
            text = str(item)
            if text.strip():
                result.append(text)
        return result

    @classmethod
    def _read_field(cls, tags: Any, field: str) -> List[str]:
        """按规范化字段名读取所有值（多值字段按原顺序返回）。"""
        mapping = cls._key_map(tags)
        for candidate in _FIELD_KEYS.get(field, (field,)):
            key = mapping.get(candidate)
            if key is not None:
                values = cls._field_strings(tags, key)
                if values:
                    return values
        if field == "year":
            # MP4 的 iTunes YEAR 是自由格式原子（…:YEAR），单独兜底
            for normalized, key in mapping.items():
                if normalized == "year" or normalized.endswith(" itunes year"):
                    values = cls._field_strings(tags, key)
                    if values:
                        return values
        return []

    @classmethod
    def _has_musicbrainz_id(cls, tags: Any) -> bool:
        """标签里是否存在任一 MusicBrainz 专辑/曲目身份键。"""
        if tags is None:
            return False
        for normalized in cls._key_map(tags):
            if any(needle in normalized for needle in _MB_NEEDLES):
                return True
        return False

    # ---- 标签写入 helper ----
    @classmethod
    def _write_field(cls, audio: Any, field: str, values: List[str]) -> None:
        """按容器类型写入字段（Vorbis 列表 / ID3 Frame / MP4 原子）。"""
        values = [str(v) for v in values]
        tags = audio.tags
        if isinstance(tags, ID3):
            frame_cls, frame_id = _ID3_FRAMES[field]
            try:
                tags.delall(frame_id)
            except Exception:
                pass
            tags.add(frame_cls(encoding=3, text=values))
            return
        try:
            from mutagen.mp4 import MP4 as _MP4
        except Exception:  # pragma: no cover
            _MP4 = ()  # type: ignore
        if _MP4 and isinstance(audio, _MP4):
            audio[_MP4_KEYS[field]] = values
            return
        audio[_VORBIS_KEYS[field]] = values

    @classmethod
    def _delete_field(cls, audio: Any, tags: Any, field: str) -> bool:
        """删除某字段的所有大小写/容器变体，返回是否删掉了东西。"""
        removed = False
        if tags is None:
            return False
        if isinstance(tags, ID3):
            if field == "year":
                for frame_id in ("TYER", "TXXX:YEAR", "TXXX:Year"):
                    try:
                        if frame_id in tags:
                            tags.delall(frame_id)
                            removed = True
                    except Exception:
                        pass
            return removed
        mapping = cls._key_map(tags)
        candidates = list(_FIELD_KEYS.get(field, (field,)))
        for normalized, key in mapping.items():
            if field == "year" and (
                normalized == "year" or normalized.endswith(" itunes year")
            ):
                candidates.append(normalized)
        for candidate in candidates:
            key = mapping.get(candidate)
            if key is None:
                continue
            try:
                del tags[key]
                removed = True
            except Exception:
                pass
        return removed

    # ------------------------------------------------------------------ #
    # 页面 / 表单
    # ------------------------------------------------------------------ #
    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """返回 Vuetify 配置表单与默认值。"""
        switches = [
            ("enabled", "启用插件", "总开关；关闭后不再处理整理完成事件"),
            ("fix_year", "年份标签归一", "有 YEAR 无 DATE 时写入 DATE 并删除 YEAR"),
            (
                "simplify_local",
                "本地元数据繁转简",
                "标签里没有任何 MusicBrainz 身份时才把繁体标签转简体",
            ),
        ]
        rows: List[Dict[str, Any]] = []
        for model, label, hint in switches:
            rows.append({
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": model,
                                    "label": label,
                                    "hint": hint,
                                    "persistent-hint": True,
                                },
                            }
                        ],
                    }
                ],
            })
        rows.insert(0, {
            "component": "VRow",
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [
                        {
                            "component": "VAlert",
                            "props": {
                                "type": "info",
                                "variant": "tonal",
                                "class": "mb-2",
                                "style": "white-space: pre-line;",
                                "text": (
                                    "在音乐整理完成、云盘上传前修正已落盘的音频标签，"
                                    "只改标签，不改文件名、不移动文件，也不触碰做种目录。\n"
                                    "补齐 DATE 可消除 Emby 音乐库的「年份未知」；"
                                    "本地元数据路线下把繁体歌手/专辑名转简体，避免同一艺人分裂成两条。"
                                ),
                            },
                        }
                    ],
                }
            ],
        })
        form = [{"component": "VForm", "content": rows}]
        defaults = {
            "enabled": True,
            "fix_year": True,
            "simplify_local": True,
        }
        return form, defaults

    def get_page(self) -> List[Dict[str, Any]]:
        """返回详情页：统计卡 + 最近记录。"""
        state = self._state if isinstance(self._state, dict) else self._empty_state()
        recent = state.get("recent")
        recent = recent if isinstance(recent, list) else []

        stats = [
            ("处理文件数", state.get("total_files", 0)),
            ("补 DATE 数", state.get("date_written", 0)),
            ("删 YEAR 数", state.get("year_removed", 0)),
            ("繁转简数", state.get("simplified_count", 0)),
            ("失败数", state.get("failed", 0)),
        ]
        stat_row = {
            "component": "VRow",
            "content": [self._stat_card(label, value) for label, value in stats],
        }

        card_content: List[Dict[str, Any]] = [
            {
                "component": "div",
                "props": {"class": "text-subtitle-1 font-weight-medium"},
                "text": "最近记录",
            },
            {"component": "VDivider", "props": {"class": "my-2"}},
        ]
        if recent:
            for index, entry in enumerate(recent):
                if not isinstance(entry, dict):
                    continue
                if index:
                    card_content.append(
                        {"component": "VDivider", "props": {"class": "my-2"}}
                    )
                card_content.extend(self._recent_row(entry))
        else:
            card_content.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis py-1"},
                "text": "尚无记录：音乐整理完成并修改过标签后会显示在这里。",
            })

        page: List[Dict[str, Any]] = [
            stat_row,
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mb-2 px-3 py-2"},
                "content": card_content,
            },
        ]
        if state.get("last_error"):
            page.append({
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "class": "mb-2",
                    "text": str(state["last_error"]),
                },
            })
        if state.get("checked_at"):
            page.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis"},
                "text": f"最近处理时间：{state['checked_at']}",
            })
        return page

    @staticmethod
    def _stat_card(label: str, value: Any) -> Dict[str, Any]:
        """统计小卡片：手机一行两张，桌面一行五张。"""
        return {
            "component": "VCol",
            "props": {"cols": 6, "md": "auto"},
            "content": [
                {
                    "component": "VCard",
                    "props": {
                        "variant": "tonal",
                        "class": "text-center pa-2 mb-2",
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "text-caption"},
                            "text": str(label),
                        },
                        {
                            "component": "div",
                            "props": {"class": "text-h6"},
                            "text": str(value),
                        },
                    ],
                }
            ],
        }

    @staticmethod
    def _recent_row(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
        """单条最近记录：文件名只显示 basename，detail 逐行展示。"""
        file_path = str(entry.get("file") or "")
        basename = os.path.basename(file_path) or file_path
        detail = str(entry.get("detail") or "")
        nodes: List[Dict[str, Any]] = [
            {
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis"},
                "text": f"{entry.get('time') or ''} · {entry.get('action') or ''}",
            },
            {
                "component": "div",
                "props": {
                    "class": "text-body-2 font-monospace text-break",
                    "title": file_path,
                },
                "text": basename,
            },
        ]
        if detail:
            nodes.append({
                "component": "div",
                "props": {
                    "class": "text-caption text-break",
                    "style": "white-space: pre-line;",
                },
                "text": detail,
            })
        return nodes

    def get_api(self) -> List[Dict[str, Any]]:
        """不注册独立 API。"""
        return []

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """不注册远程命令。"""
        return []
