# -*- coding: utf-8 -*-
"""
MusicTagGuard —— MoviePilot 音乐整理「无 MusicBrainz 身份」准入闸门（钩子模式）。

思路
====
宿主提供链式事件 ``ChainEventType.MusicIdentityResolve`` 时，插件在宿主进入
本地标签直通前接管判定：

1. 非单曲目录（不区分标签是否完整）一律参与：先做艺人名规范名解析，再以
   「专辑 + 规范艺人」联合检索 MusicBrainz；分数达标直接采用，仅低分/未命中/
   歧义才调用 LLM 在真实候选中判断；
3. 插件只回写 ``release_group_id``（以及专辑级 mediainfo 兜底），不写源文件；
   逐曲对位由宿主原生识别完成，失败时静默回落原有流程；
4. AI 超时、异常、输出不可解析、校验不通过 → 一律不提供身份并放行。

安全边界
========
- 不安装任何 monkeypatch、不校验宿主源码指纹；
- 宿主缺少 MusicIdentityResolve 事件时禁用并通知一次；
- 所有 import / 属性缺失 / 网络 / LLM 异常都被捕获，绝不让 MP 崩溃；
- dry_run 默认开启：只判定和记录，完全不影响整理结果；
- 不修改、不移动、不删除任何源文件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from app.sdk.logging import logger  # type: ignore
from app.sdk.plugin import _PluginBase  # type: ignore

try:  # 宿主通知类型；导入失败时通知降级为无 mtype
    from app.schemas.types import NotificationType  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    NotificationType = None  # type: ignore

try:  # 宿主链式事件枚举；旧宿主没有 MusicIdentityResolve 时插件禁用
    from app.schemas.types import ChainEventType  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    ChainEventType = None  # type: ignore

try:  # 宿主事件总线；缺 event_data 时处理器直接返回
    from app.sdk.events import Event, eventmanager  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    Event = Any  # type: ignore
    eventmanager = None  # type: ignore

#: 宿主新增的链式事件；存在时只注册处理器，绝不安装 monkeypatch。
_MUSIC_IDENTITY_EVENT = getattr(ChainEventType, "MusicIdentityResolve", None)
HOOK_MODE = _MUSIC_IDENTITY_EVENT is not None

from . import ai as ai_stage
from . import artist_names as artist_name_stage
from . import hostlog as host_log_patch
from .gate import (
    GateResult,
    artist_aliases_via_mb,
    gate_cache_key,
    judge_directory,
    now_text,
)

_RECENT_LIMIT = 20
_GATE_CACHE_LIMIT = 256
#: 判定规则版本：并入缓存 key，改规则后不再命中旧失败结论
_RULE_VERSION = "0.11.0"
#: AI 失败结果缓存时长（秒）：避免一次 MusicBrainz 503 长期毒化同目录
_AI_FAIL_CACHE_TTL = 300

#: 候选详情缓存：rgid → (时间戳, 曲目数, 总时长)，避免 503 后重复补全
_DETAIL_CACHE: Dict[str, Tuple[float, Optional[int], Optional[float]]] = {}
_DETAIL_CACHE_TTL = 7 * 24 * 60 * 60
_DETAIL_CACHE_LIMIT = 500


def _detail_cache_get(rgid: str) -> Optional[Tuple[Optional[int], Optional[float]]]:
    """读取详情缓存（过期即删）；未命中返回 None。"""
    entry = _DETAIL_CACHE.get(rgid)
    if not entry:
        return None
    timestamp, track_count, duration = entry
    if time.time() - float(timestamp) > _DETAIL_CACHE_TTL:
        _DETAIL_CACHE.pop(rgid, None)
        return None
    return track_count, duration


def _detail_cache_put(
    rgid: str, track_count: Optional[int], duration: Optional[float]
) -> None:
    """写入详情缓存；超过容量时淘汰最旧条目。"""
    if len(_DETAIL_CACHE) >= _DETAIL_CACHE_LIMIT:
        oldest = min(_DETAIL_CACHE, key=lambda key: _DETAIL_CACHE[key][0])
        _DETAIL_CACHE.pop(oldest, None)
    _DETAIL_CACHE[rgid] = (time.time(), track_count, duration)


#: 检索类日志/展示使用的主站与 beta 回退地址。
_MB_WS_ROOT = "https://musicbrainz.org/ws/2"
_MB_WS_ROOTS = ("https://musicbrainz.org/ws/2", "https://beta.musicbrainz.org/ws/2")
_MB_USER_AGENT = "MusicTagGuard/0.11.2 ( https://github.com/Lyzd1/MoviePilot-Plugins )"
#: MusicBrainz WS 限流：约 1 req/s。所有 WS 请求共用这个节拍，避免 busy。
_MB_MIN_INTERVAL = 1.05
_MB_RATE_LOCK = threading.Lock()
_MB_LAST_CALL = [0.0]


def _mb_throttle() -> None:
    """按全局节拍串行化 WS 请求（同一进程内跨线程共享）。"""
    with _MB_RATE_LOCK:
        wait = _MB_MIN_INTERVAL - (time.time() - _MB_LAST_CALL[0])
        if wait > 0:
            time.sleep(wait)
        _MB_LAST_CALL[0] = time.time()

#: 宿主逐首打的「使用完整音频标签整理」日志前缀（app/chain/transfer/music.py）。
_HOST_MUSIC_TAG_LOG_MARKER = "使用完整音频标签整理"

#: MusicBrainz 身份 ID 形态（与宿主 app/chain/transfer/music.py 一致）。
_MB_ID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class _HostMusicLogFilter(logging.Filter):
    """把宿主逐首的「使用完整音频标签整理」日志降为 DEBUG。

    只按文案匹配，不改动其它音乐日志；等级的可见性仍由宿主控制台过滤器
    （按当前生效等级判断 ``record.levelno``）决定，因此全局 INFO 下不再显示。
    """

    __musictagguard_host_log__ = True

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if _HOST_MUSIC_TAG_LOG_MARKER in message:
            record.levelno = logging.DEBUG
            record.levelname = "DEBUG"
        return True


def _mb_artist_ids(credits: Any) -> List[str]:
    """从 MusicBrainz artist-credit 提取 artist id 列表（去重保序）。"""
    ids: List[str] = []
    for credit in credits or []:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist") or {}
        artist_id = str(artist.get("id") or "").strip()
        if artist_id and artist_id not in ids:
            ids.append(artist_id)
    return ids


class MusicTagGuard(_PluginBase):
    """音乐整理准入闸门（钩子模式）：只注册 MusicIdentityResolve 处理器。"""

    plugin_name = "音乐整理优化"
    plugin_desc = (
        "音乐整理的无身份决策插件（钩子模式）：非单曲目录一律在线识别，"
        "先解析专辑艺术家规范名，用「专辑 + 艺人」联合检索 MusicBrainz；"
        "分数达标直接采用，仅低分/未命中/歧义才调用 LLM 在真实候选中判断；"
        "只改内存，不写源文件"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.11.2"
    plugin_author = "Lyzd1"
    author_url = "https://github.com/Lyzd1"
    plugin_config_prefix = "musictagguard_"
    plugin_order = 28
    auth_level = 1
    plugin_label = "音乐"

    def __init__(self) -> None:
        """初始化配置与运行态，不触碰宿主。"""
        super().__init__()
        self._enabled = False
        self._dry_run = True
        self._ai_enabled = True
        self._mb_state = threading.local()
        self._ai_timeout = 60.0
        self._min_confidence = 0.75
        self._notify_enabled = True
        # 单曲目录默认豁免，避免单曲被在线改名。
        self._single_track_exempt = True

        self._hook_mode = False
        self._fingerprint_state = "unknown"

        self._lock = threading.Lock()
        self._state: Dict[str, Any] = self._empty_state()

        self._gate_cache: Dict[str, GateResult] = {}
        self._ai_cache: Dict[str, Tuple[ai_stage.AIStageResult, float]] = {}
        # 记录已打过「命中判定缓存」INFO 的目录 key，同一目录只打一次避免逐文件刷屏。
        self._cache_hit_logged: Set[str] = set()
        self._alias_cache: Dict[str, List[str]] = {}
        self._logged: set = set()
        self._host_log_filter_loggers: List[logging.Logger] = []

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置并注册 MusicIdentityResolve 钩子。"""
        config = config or {}
        # 同一实例重复初始化时先注销旧钩子，避免停用后仍响应事件。
        self._deactivate_hook_mode()
        self._enabled = self._parse_bool(config.get("enabled"), False)
        self._dry_run = self._parse_bool(config.get("dry_run"), True)
        self._ai_enabled = self._parse_bool(config.get("ai_enabled"), True)
        self._notify_enabled = self._parse_bool(config.get("notify"), True)
        self._ai_timeout = self._parse_float(config.get("ai_timeout_seconds"), 60.0, 3.0, 300.0)
        self._min_confidence = self._parse_float(config.get("min_confidence"), 0.75, 0.0, 1.0)
        self._single_track_exempt = self._parse_bool(
            config.get("single_track_exempt"), True
        )

        self._state = self._load_state()
        self._gate_cache.clear()
        self._ai_cache.clear()
        self._cache_hit_logged.clear()
        self._logged.clear()
        self._remove_host_log_filter()
        self._hook_mode = False
        self._fingerprint_state = "unknown"

        if not self._enabled:
            logger.info("【音乐整理优化】插件未启用，钩子不生效")
            return

        if not HOOK_MODE:
            self._fingerprint_state = "unavailable"
            logger.warning("【音乐整理优化】宿主缺少 MusicIdentityResolve 事件，插件未启用")
            self._notify(
                "MusicTagGuard：插件未启用",
                "宿主缺少 MusicIdentityResolve 事件，插件未启用。\n"
                "请升级 MoviePilot 到提供该链式事件的版本。",
                force=True,
            )
            self._persist_state()
            return

        try:
            self._activate_hook_mode()
            self._install_host_log_filter()
        except Exception as error:  # 注册失败不影响 MP 启动
            self._hook_mode = False
            self._fingerprint_state = "unavailable"
            self._remove_host_log_filter()
            logger.warning(
                f"【音乐整理优化】钩子注册失败，闸门未启用"
                f"（{error.__class__.__name__}）：{error}"
            )
            self._notify(
                "MusicTagGuard：插件未启用",
                f"钩子注册失败（{type(error).__name__}: {error}），已保持 MP 原生行为。",
            )

        self._persist_state()

    def _deactivate_hook_mode(self) -> None:
        """注销钩子处理器（幂等）。"""
        if not self._hook_mode:
            return
        self._hook_mode = False
        try:
            if eventmanager is not None and _MUSIC_IDENTITY_EVENT is not None:
                eventmanager.remove_event_listener(
                    _MUSIC_IDENTITY_EVENT, self.on_music_identity_resolve
                )
        except Exception as error:
            logger.debug(f"【音乐整理优化】注销钩子处理器失败：{error}")

    def _activate_hook_mode(self) -> None:
        """注册 MusicIdentityResolve 处理器，不安装任何 monkeypatch。"""
        event = _MUSIC_IDENTITY_EVENT
        if event is None or eventmanager is None:
            raise RuntimeError("宿主不支持 MusicIdentityResolve 或事件总线不可用")
        # 装饰器返回原函数，这里只借它完成注册；处理器仍可被直接调用。
        eventmanager.register(event)(self.on_music_identity_resolve)
        self._hook_mode = True
        self._fingerprint_state = "hook"
        logger.info("【音乐整理优化】钩子模式已启用（MusicIdentityResolve）")

    def on_music_identity_resolve(self, event: Event) -> None:
        """在宿主进入本地标签直通前提供 MusicBrainz 身份（只回 release-group ID）。

        有手选/下载身份时宿主不会触发本事件；插件只写回 ID，逐曲对位与
        详情仍由宿主原生识别完成，对位失败时宿主静默回落原有流程。
        """
        try:
            if not self.get_state():
                return
            data = getattr(event, "event_data", None)
            if data is None:
                return
            directory_text = getattr(data, "directory", None)
            if not directory_text:
                return
            directory = Path(str(directory_text))
            if not directory.is_dir():
                return

            gate = self._judge_cached(directory)
            if self._dry_run:
                self._log_dir_once(
                    directory,
                    "hook_dry",
                    "【音乐整理优化】钩子 dry-run：仅判定，不提供身份",
                )
                return
            # 单曲目录默认豁免，避免单曲被在线改名；其余目录一律在线识别。
            if self._single_track_exempt and gate.track_count <= 1:
                return
            if not self._ai_enabled:
                reason = "AI 未启用"
                self._record(directory, "钩子未命中", reason)
                self._log_dir_once(
                    directory,
                    "hook_miss",
                    "【音乐整理优化】钩子未命中：AI 未启用，交由宿主原生流程",
                )
                return

            pending = {
                "gate": gate,
                "directory": directory,
                "file_path": getattr(data, "path", None),
            }
            # _run_ai_landing 内部按 gate_cache_key 缓存，同一目录只调一次 LLM。
            landing, failure = self._run_ai_landing(pending, None, None)
            rgid = ""
            if landing is not None and landing.applied:
                rgid = str(
                    landing.updates.get("musicbrainz_release_group_id")
                    or landing.updates.get("media_id")
                    or ""
                ).strip()
            if rgid and _MB_ID_PATTERN.match(rgid):
                data.release_group_id = rgid
                data.source = "musictagguard"
                # 专辑级字段包：宿主逐曲对位失败时用它兜底身份；异常绝不影响 ID 回写。
                data.mediainfo = None
                try:
                    data.mediainfo = self._hook_mediainfo(rgid, landing, gate)
                except Exception:
                    pass
                self._record(
                    directory,
                    "钩子身份",
                    f"提供 {rgid}（置信度 {landing.confidence:.2f}）",
                    bucket=self._adopt_bucket(landing),
                )
                self._log_dir_once(
                    directory,
                    "hook_identity",
                    f"【音乐整理优化】钩子提供身份：{rgid}"
                    f"（置信度 {landing.confidence:.2f}）",
                )
                return

            reason = failure or "AI 未产生可用身份"
            self._record(directory, "钩子未命中", reason)
            self._log_dir_once(
                directory,
                "hook_miss",
                f"【音乐整理优化】钩子未命中：{reason}，交由宿主原生流程",
            )
        except Exception as error:  # 钩子异常绝不影响宿主整理
            logger.warning(
                f"【音乐整理优化】钩子身份解析异常，交由宿主原生流程"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _hook_mediainfo(
        self, rgid: str, landing: Any, gate: GateResult
    ) -> Dict[str, Any]:
        """把 landing 的专辑级字段整理成宿主可解析的 MusicInfo dict（只填非空项）。"""
        updates = dict(getattr(landing, "updates", None) or {})
        info: Dict[str, Any] = {}
        for key in ("album", "album_artist", "year"):
            value = updates.get(key)
            if value not in (None, ""):
                info[key] = value
        artist = updates.get("artist")
        if artist not in (None, ""):
            info["artists"] = [str(artist)]
        album_type = updates.get("album_type") or getattr(gate, "album_type", None)
        if album_type not in (None, ""):
            info["album_type"] = album_type
        info["media_source"] = "musicbrainz"
        info["media_id"] = rgid
        info["music_type"] = "album"
        info["musicbrainz_release_group_id"] = (
            updates.get("musicbrainz_release_group_id") or rgid
        )
        cover_url = updates.get("cover_url")
        if cover_url not in (None, ""):
            info["cover_url"] = cover_url
        return info

    @staticmethod
    def _adopt_bucket(landing: Any) -> str:
        """按采用来源分桶：唯一候选/分数领先=直采，其余=AI采集。"""
        adopt = str(getattr(landing, "adopt_reason", "") or "").strip()
        if adopt.startswith("唯一候选") or adopt.startswith("分数领先"):
            return "auto_pick"
        return "ai_pick"

    def get_state(self) -> bool:
        """返回插件总开关。"""
        return self._enabled

    def stop_service(self) -> None:
        """插件停用时注销钩子与日志过滤器。"""
        self._remove_host_log_filter()
        self._deactivate_hook_mode()

    def _host_log_filter_targets(self) -> List[str]:
        """返回宿主音乐日志可能落到的控制台 logger 名。"""
        names = ["moviepilot"]
        module = str(getattr(type(self), "__module__", "") or "")
        parts = module.split(".")
        if len(parts) >= 3 and parts[0] == "app" and parts[1] == "plugins":
            names.append(f"plugins/{parts[2]}")
        else:
            names.append(f"plugins/{Path(__file__).resolve().parent.name}")
        return names

    def _install_host_log_filter(self) -> None:
        """安装控制台过滤器 + 文件日志包装；失败只记 warning。"""
        try:
            loggers = [logging.getLogger(name) for name in self._host_log_filter_targets()]
            for target in loggers:
                # 插件重载后旧模块的 filter 可能还挂着，先按标记清掉。
                for existing in list(target.filters):
                    if getattr(existing, "__musictagguard_host_log__", False):
                        target.removeFilter(existing)
                target.addFilter(_HostMusicLogFilter())
            self._host_log_filter_loggers = loggers
        except Exception as error:
            self._host_log_filter_loggers = []
            logger.warning(
                f"【音乐整理优化】安装宿主日志过滤器失败，保持原样"
                f"（{error.__class__.__name__}）：{error}"
            )
        # 宿主文件日志绕过 logging handler，单独包装 _write_file_log（幂等）。
        try:
            host_log_patch.install_file_log_filter()
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】安装文件日志包装失败，保持原样"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _remove_host_log_filter(self) -> None:
        """移除本插件安装的日志过滤器（幂等）。"""
        targets = list(getattr(self, "_host_log_filter_loggers", []) or [])
        for name in self._host_log_filter_targets():
            candidate = logging.getLogger(name)
            if candidate not in targets:
                targets.append(candidate)
        for target in targets:
            for existing in list(target.filters):
                if getattr(existing, "__musictagguard_host_log__", False):
                    target.removeFilter(existing)
        self._host_log_filter_loggers = []
        # 还原被包装的宿主 _write_file_log（未安装时为空操作）。
        try:
            host_log_patch.restore_file_log_filter()
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】还原文件日志包装失败"
                f"（{error.__class__.__name__}）：{error}"
            )

    @staticmethod
    def _parse_bool(value: Any, default: bool) -> bool:
        """宽松解析布尔配置。"""
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() not in ("", "false", "0", "no", "off")
        return bool(value)

    @staticmethod
    def _parse_float(value: Any, default: float, low: float, high: float) -> float:
        """解析并夹取数值配置。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    # ------------------------------------------------------------------ #
    # 艺人名解析
    # ------------------------------------------------------------------ #
    def _alias_names_for(self, artist: str) -> List[str]:
        """供 AI 候选校验补充别名集合（宿主 MusicBrainz，按名字进程内缓存）。"""
        key = str(artist or "").strip().casefold()
        if not key:
            return []
        cached = self._alias_cache.get(key)
        if cached is not None:
            return cached
        try:
            values = list(artist_aliases_via_mb(artist) or [])
        except Exception:
            values = []
        with self._lock:
            if len(self._alias_cache) >= 2000:
                self._alias_cache.clear()
            self._alias_cache[key] = values
        return values

    def _needs_canonical_artist(self, gate: GateResult) -> bool:
        """单曲豁免目录不解析规范名，其余目录一律解析。"""
        if self._single_track_exempt and gate.track_count <= 1:
            return False
        return True

    def _search_artist(self, gate: GateResult) -> Tuple[Optional[str], List[str]]:
        """返回首轮搜索用的规范艺人名与别名池；不满足条件时为 (None, [])。"""
        if not self._needs_canonical_artist(gate):
            return None, []
        raw_artist = artist_name_stage.resolve_album_artist(gate)
        if not raw_artist:
            return None, []
        canonical = artist_name_stage.resolve_canonical(raw_artist)
        if canonical is None:
            # 规范名解析失败：不阻塞整理，退回纯专辑名搜索。
            return None, []
        logger.info(
            "【音乐整理优化】专辑艺人：%s → %s（来源 %s）",
            raw_artist,
            canonical.canonical,
            canonical.source,
        )
        return canonical.canonical, self._artist_alias_pool(canonical)

    def _artist_alias_pool(self, canonical: artist_name_stage.CanonicalName) -> List[str]:
        """别名池 = 规范名 + 系统库别名 + MusicBrainz 别名（去重保序）。"""
        pool: List[str] = []

        def add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in pool:
                pool.append(text)

        add(canonical.canonical)
        for value in canonical.aliases:
            add(value)
        # 系统库：按规范名再查一次，补齐别名；失败不影响搜索。
        try:
            repo = artist_name_stage.default_repo()
            rows = repo.find_by_alias_key(artist_name_stage.alias_key(canonical.canonical))
            for row in rows or []:
                add(getattr(row, "canonical_name", None))
                add(getattr(row, "alias_name", None))
        except Exception as error:
            logger.debug(f"【音乐整理优化】读取系统别名库失败：{error}")
        # MusicBrainz：系统库已有别名时不再查 MB（避免 503 busy 拖慢整理）。
        if len(pool) <= 1 or canonical.source != "db":
            for value in self._alias_names_for(canonical.canonical):
                add(value)
        return pool

    # ------------------------------------------------------------------ #
    # 目录判定
    # ------------------------------------------------------------------ #
    @staticmethod
    def _cache_key(directory: Path) -> str:
        """目录缓存 key：并入规则版本，改规则后不再命中旧结论。"""
        return f"rules={_RULE_VERSION}:{gate_cache_key(directory)}"

    def _judge_cached(self, directory: Path) -> GateResult:
        """同一目录内容只判定一次（目录摘要变化时重新判定）。"""
        key = self._cache_key(directory)
        cached = self._gate_cache.get(key)
        if cached is not None:
            logger.debug(f"【音乐整理优化】目录判定命中缓存：{directory}")
            return cached
        result = judge_directory(directory)
        with self._lock:
            if len(self._gate_cache) >= _GATE_CACHE_LIMIT:
                self._gate_cache.clear()
            self._gate_cache[key] = result
        logger.debug(f"【音乐整理优化】目录判定：{directory} → {result.summary()}")
        return result

    # ------------------------------------------------------------------ #
    # AI 阶段
    # ------------------------------------------------------------------ #
    def _run_ai_landing(
        self,
        pending: Dict[str, Any],
        meta: Any,
        info: Any,
        seed_candidates: Optional[List["ai_stage.Candidate"]] = None,
    ) -> Tuple[Optional[ai_stage.Landing], str]:
        """按目录缓存 AI 决策，再按当前文件计算落地字段。

        ``seed_candidates`` 是宿主在线识别已经打过分、但未达阈值/存在歧义的候选；
        直接并入候选池，AI 只需要在这些真实候选里做选择，避免重复搜索。
        """
        gate: GateResult = pending["gate"]
        directory: Path = pending["directory"]
        key = self._cache_key(directory)
        stage = None
        cached = self._ai_cache.get(key)
        if cached is not None:
            cached_stage, cached_at = cached
            if cached_stage.ok or (time.time() - cached_at) <= _AI_FAIL_CACHE_TTL:
                stage = cached_stage
                rgid = ""
                if cached_stage.decision is not None:
                    rgid = cached_stage.decision.release_group_id or ""
                # 整理时逐文件调用，同一目录只在首次命中时打一条 INFO。
                if key not in self._cache_hit_logged:
                    self._cache_hit_logged.add(key)
                    logger.info(
                        f"【音乐整理优化】命中判定缓存：{cached_stage.reason}"
                        f"（{rgid or '-'}）"
                    )
        if stage is None:
            directory_facts = self._ai_directory_facts(gate)
            candidates, hint = self._collect_candidates(
                gate, seed=seed_candidates, directory_facts=directory_facts
            )
            stage = ai_stage.decide_ai(
                directory=str(directory),
                directory_facts=directory_facts,
                candidates=candidates,
                ask_llm=self._ask_llm,
                fetch_album=self._fetch_album,
                verify_rgid=self._verify_rgid,
                timeout=self._ai_timeout,
                min_confidence=self._min_confidence,
                alias_provider=self._alias_names_for,
                track_match=self._track_match_mode(),
                hint_album=hint[0] if hint else "",
                hint_artist=hint[1] if hint else "",
                hinted=bool(hint),
            )
            for item in stage.eliminated:
                logger.debug(f"【音乐整理优化】候选淘汰：{item}")
            with self._lock:
                if len(self._ai_cache) >= _GATE_CACHE_LIMIT:
                    self._ai_cache.clear()
                self._ai_cache[key] = (stage, time.time())
        if not stage.ok or stage.decision is None:
            return None, stage.reason
        file_facts = self._file_facts_for(pending["file_path"], gate)
        landing = ai_stage.build_landing(
            decision=stage.decision,
            album=stage.album,
            file_facts=file_facts,
        )
        if not landing.applied:
            return None, landing.reason
        # 记录采用来源（唯一候选直采 / 分数领先直采 / AI 挑选），供展示区分，不参与落地
        landing.adopt_reason = stage.reason or ""
        # 候选统计与 AI 清洗信息只随 landing 带到判定记录，不参与落地
        landing.candidate_total = stage.candidate_total
        landing.candidate_valid = stage.candidate_valid
        landing.hint_album = stage.hint_album
        landing.hint_artist = stage.hint_artist
        landing.hinted = stage.hinted
        landing.candidate_titles = stage.candidate_titles
        return landing, ""

    @staticmethod
    def _track_match_mode() -> str:
        """读取宿主的曲目对齐策略（MUSIC_TRACK_MATCH）。

        strict=按时长校验；ignore_duration=忽略时长；fallback_ignore_duration=
        严格失败后回落忽略时长。后两者在插件里都视为「不按时长淘汰」。
        """
        try:
            from app.runtime.settings import get_runtime_setting  # type: ignore

            raw = str(get_runtime_setting("MUSIC_TRACK_MATCH", "") or "").strip().lower()
        except Exception:
            return "strict"
        if raw in {"ignore_duration", "fallback_ignore_duration"}:
            return raw
        return "strict"

    @staticmethod
    def _directory_facts(gate: GateResult) -> Dict[str, Any]:
        """构造给 LLM 的目录事实（含全部标签艺人，供候选归属校验）。"""
        artists: List[str] = []
        for item in gate.files:
            for artist in ([item.album_artist] if item.album_artist else []) + list(item.artists):
                text = (artist or "").strip()
                if text and text not in artists:
                    artists.append(text)
        return {
            "album": gate.album,
            "album_artist": gate.album_artist,
            "artists": artists,
            "year": gate.tag_year or gate.directory_year,
            "track_count": gate.track_count,
            "duration": round(gate.total_duration, 1),
            "files": [
                {
                    "name": Path(item.path).name,
                    "title": item.title,
                    "disc": item.disc,
                    "track": item.track,
                    "duration": round(item.duration, 1) if item.duration else None,
                }
                for item in gate.files
            ],
        }

    def _ai_directory_facts(self, gate: GateResult) -> Dict[str, Any]:
        """目录事实 + 规范艺人 / 别名池，供候选排序与归属校验。"""
        facts = self._directory_facts(gate)
        artist, aliases = self._search_artist(gate)
        if artist:
            names = list(facts.get("artists") or [])
            for value in [artist, *aliases]:
                text = str(value or "").strip()
                if text and text not in names:
                    names.append(text)
            facts["artists"] = names
            facts["canonical_artist"] = artist
            if not facts.get("album_artist"):
                facts["album_artist"] = artist
        return facts

    @staticmethod
    def _file_facts_for(file_path: Any, gate: GateResult) -> Dict[str, Any]:
        """取当前文件在目录判定中的事实。"""
        name = Path(str(file_path)).name
        for item in gate.files:
            if Path(item.path).name == name:
                return {
                    "title": item.title,
                    "track": item.track,
                    "disc": item.disc,
                    "duration": item.duration,
                }
        return {}

    def _mb_is_unavailable(self) -> bool:
        """当前线程内 MusicBrainz 是否已判定不可用（503/繁忙/超时）。"""
        return bool(getattr(self._mb_state, "unavailable", False))

    def _mb_mark_unavailable(self) -> None:
        self._mb_state.unavailable = True

    def _ai_query_hint(
        self, gate: GateResult, facts: Optional[Dict[str, Any]] = None
    ) -> Optional[tuple[str, str]]:
        """预校验 0 个可用候选时，让 AI 清洗专辑名/艺人名，供第二轮检索。"""
        if not self._ai_enabled:
            return None
        facts = facts if facts is not None else self._ai_directory_facts(gate)
        prompt = ai_stage.build_query_hint_prompt(facts)
        try:
            reply = self._ask_llm(prompt, min(self._ai_timeout, 30.0))
        except Exception as error:
            logger.warning(f"【音乐整理优化】AI 清洗查询词失败：{error.__class__.__name__}: {error}")
            return None
        hint = ai_stage.parse_query_hint(reply)
        if hint:
            logger.debug(
                "【音乐整理优化】AI 清洗结果：专辑「%s」艺人「%s」",
                hint[0],
                hint[1] or "-",
            )
        return hint

    def _collect_candidates(
        self,
        gate: GateResult,
        seed: Optional[List["ai_stage.Candidate"]] = None,
        directory_facts: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[ai_stage.Candidate], Optional[tuple]]:
        """
        收集候选（合并去重，最多 8 个），返回 ``(candidates, hint)``。

        1. 先解析专辑艺术家规范名，检索词固定为「专辑各写法 + 艺人」；
        2. 宿主 ``search_music`` 与 MusicBrainz WS 都只跑带艺人的查询词；
        3. 预校验 0 个可用候选且 MB 可用时，让 AI 清洗专辑/艺人名，再按
           「清洗后的专辑 + 艺人」检索一次（只做一次，不循环）；
        4. 只有完全解析不出艺人名时，才退回纯专辑名检索。
        5. 排序时把「艺人归属匹配」的候选排到前面，再按相关度排序后截断 8。
        """
        album = (gate.album or "").strip()
        title = ""
        self._mb_state.unavailable = False
        if gate.track_count == 1 and gate.files:
            title = (gate.files[0].title or "").strip()

        directory_facts = (
            directory_facts if directory_facts is not None else self._ai_directory_facts(gate)
        )
        artist = directory_facts.get("canonical_artist")
        is_single = gate.track_count == 1
        queries = ai_stage.search_queries(album, artist=artist, title=title, is_single=is_single)

        candidates: List[ai_stage.Candidate] = []
        hint: Optional[tuple] = None
        seen: set = set()

        def add(item: "ai_stage.Candidate") -> None:
            key = item.rgid or f"{item.title}|{item.artist}"
            if key in seen:
                return
            seen.add(key)
            candidates.append(item)

        for item in seed or []:
            add(item)

        artist_text = str(artist or "").strip()
        combined = [
            query for query in queries
            if artist_text and query.casefold().endswith(f" {artist_text.casefold()}")
        ]
        # 没有解析出艺人名时才退回纯专辑名；有艺人就不再做纯专辑名兜底，
        # 直接由后面的 AI 清洗换一组「专辑 + 艺人」再检索。
        plain = [query for query in queries if query not in combined]
        searched: set = set()

        if combined:
            self._run_search_queries(combined, artist_text, add, searched)
            self._log_search_results(candidates)
            self._fill_details(candidates, gate, title)
        elif plain:
            self._run_search_queries(plain, None, add, searched)
            self._log_search_results(candidates)
            self._fill_details(candidates, gate, title)

        # 预校验 0 个可用候选：可能是标签带了版本前缀/格式说明，或同名垃圾占满。
        # MB 本身不可用（503/繁忙）时不做这一步。
        if not self._has_valid_candidates(candidates, directory_facts) and not self._mb_is_unavailable():
            logger.info("【音乐整理优化】AI 清洗触发：预校验 0 个可用候选")
            hint = self._ai_query_hint(gate, directory_facts)
            if hint:
                cleaned_album, cleaned_artist = hint
                retry_queries = ai_stage.search_queries(
                    cleaned_album,
                    artist=cleaned_artist or None,
                    title=title,
                    is_single=is_single,
                )
                retry_combined = [
                    query for query in retry_queries
                    if cleaned_artist and query.casefold().endswith(
                        f" {str(cleaned_artist).casefold()}"
                    )
                ]
                self._run_search_queries(
                    retry_combined or retry_queries,
                    cleaned_artist or None,
                    add,
                    searched=searched,
                )
                self._log_search_results(candidates)
                self._fill_details(candidates, gate, title)

        ordered = self._rank_candidates(candidates, directory_facts, gate, title)[:8]
        self._log_screening(ordered, directory_facts)
        # 只保留数量：逐条 rgid 对日常排障没有增量信息，降为 DEBUG。
        logger.info(f"【音乐整理优化】AI 候选 {len(ordered)} 个")
        logger.debug(
            "【音乐整理优化】AI 候选明细：%s",
            ", ".join(item.rgid for item in ordered),
        )
        return ordered, hint

    def _run_search_queries(
        self,
        queries: List[str],
        artist: Optional[str],
        add: Any,
        searched: Optional[set] = None,
    ) -> set:
        """执行 host 搜索与 MB WS 检索；返回已搜索过的查询词键集合。"""
        searched = searched if searched is not None else set()
        mb_seen: set = set()
        for query in queries:
            # 去重只用原文（繁简变体是真实要跑的检索词，不能被归一成一词）。
            query_key = str(query or "").strip().casefold()
            if query_key and query_key not in searched:
                searched.add(query_key)
                for item in self._search_music_candidates(query):
                    add(item)
            # 同一批查询词共用同一个艺人语义：带艺人批次全部走
            # releasegroup + artist 联合检索（组合词里的艺人尾巴由
            # _mb_ws_releasegroup_candidates 去掉），纯专辑名批次不传艺人。
            mb_artist = artist
            mb_album = query
            if mb_artist and mb_album.casefold().endswith(" " + mb_artist.casefold()):
                mb_album = mb_album[: -len(mb_artist)].strip() or mb_album
            mb_key = (
                str(mb_album or "").strip().casefold(),
                str(mb_artist or "").strip().casefold(),
            )
            if mb_key in mb_seen:
                continue
            mb_seen.add(mb_key)
            for item in self._mb_ws_releasegroup_candidates(query, mb_artist):
                add(item)
        return searched

    @staticmethod
    def _format_candidate_row(item: "ai_stage.Candidate") -> str:
        """候选单行展示：``标题 — 艺人（年份/曲目数/来源）``。"""
        year = item.year if item.year is not None else "-"
        count = item.track_count if item.track_count is not None else "-"
        return (
            f"{item.title or '-'} — {item.artist or '-'}"
            f"（{year}/{count}/{item.source or '-'}）"
        )

    def _log_search_results(self, candidates: List["ai_stage.Candidate"]) -> None:
        """检索完成日志：先展示检索结果，再进入详情补全。"""
        total = len(candidates)
        shown = "；".join(self._format_candidate_row(item) for item in candidates[:5])
        if total > 5:
            shown += f"；等 {total} 个"
        logger.info(f"【音乐整理优化】检索结果 {total} 个：{shown}" if shown
                    else f"【音乐整理优化】检索结果 {total} 个")

    def _log_screening(
        self,
        candidates: List["ai_stage.Candidate"],
        directory_facts: Dict[str, Any],
    ) -> None:
        """筛选完成日志：可用候选（ok/unknown）+ 被淘汰候选及原因摘要。"""
        usable: List["ai_stage.Candidate"] = []
        rejected: List[Tuple["ai_stage.Candidate", List[str]]] = []
        for item in candidates:
            status, reasons = ai_stage.screen_candidate(
                candidate=item,
                directory_facts=directory_facts,
                album=None,
                alias_provider=self._alias_names_for,
                track_match=self._track_match_mode(),
            )
            # 缺字段（unknown）不算不合格：与 ok 一同视为可用候选。
            if status != "reject":
                usable.append(item)
            else:
                rejected.append((item, reasons))
        shown = "；".join(
            f"{item.title or '-'} — {item.artist or '-'}（{item.rgid}）"
            for item in usable[:5]
        )
        if len(usable) > 5:
            shown += f"；等 {len(usable)} 个"
        logger.info(
            f"【音乐整理优化】可用候选 {len(usable)} 个：{shown}" if shown
            else f"【音乐整理优化】可用候选 {len(usable)} 个"
        )
        if rejected:
            summaries: List[str] = []
            for item, reasons in rejected[:3]:
                reason = "；".join(reasons)
                if len(reason) > 40:
                    reason = reason[:40] + "…"
                summaries.append(f"{item.rgid}：{reason}")
            tail = f"；等 {len(rejected)} 条" if len(rejected) > 3 else ""
            logger.info(
                f"【音乐整理优化】淘汰 {len(rejected)} 个：{'；'.join(summaries)}{tail}"
            )

    def _fill_details(
        self,
        candidates: List["ai_stage.Candidate"],
        gate: GateResult,
        title: str,
    ) -> None:
        """按标题相关度补候选详情（曲目数/总时长）：先查缓存，失败再重试两轮。

        检索结果常缺曲目数/总时长；缺字段不再判为不合格（交由三态 unknown），
        同一 rgid 的详情 7 天内复用缓存，避免 503 后反复补全。
        """
        if gate.track_count == 1 and gate.files:
            target_title = gate.files[0].title or gate.album
        else:
            target_title = gate.album

        def related_rank(item: "ai_stage.Candidate") -> float:
            left = ai_stage._to_simplified(item.title or "")
            right = ai_stage._to_simplified(target_title or "")
            if left and right and (left in right or right in left):
                return 0.0
            return 1.0 - ai_stage._title_similar(left, right)

        def missing(item: "ai_stage.Candidate") -> bool:
            return item.track_count is None or item.duration is None

        def apply_detail(
            item: "ai_stage.Candidate",
            track_count: Optional[int],
            duration: Optional[float],
        ) -> None:
            if track_count is not None:
                item.track_count = track_count
            if duration is not None:
                item.duration = duration

        def fill_from_cache(item: "ai_stage.Candidate") -> bool:
            cached = _detail_cache_get(item.rgid)
            if cached is None:
                return False
            apply_detail(item, cached[0], cached[1])
            return True

        def fetch_and_cache(item: "ai_stage.Candidate") -> bool:
            detail = self._fetch_album(item.rgid)
            if detail is None:
                return False
            track_count = detail.track_count
            duration = detail.duration or ai_stage._album_duration(detail)
            apply_detail(item, track_count, duration)
            _detail_cache_put(item.rgid, track_count, duration)
            return True

        ordered = sorted(candidates, key=related_rank)
        # 第一轮：补所有缺字段候选（上限 8），命中缓存的直接复用。
        for item in [entry for entry in ordered if missing(entry)][:8]:
            if fill_from_cache(item):
                continue
            if fetch_and_cache(item):
                # MB 约 1 req/s：连续补详情会被 busy 拒绝，留出间隔
                time.sleep(0.2)
        # 重试：仍缺字段的候选间隔 2s、4s 各再试一轮。
        for delay in (2.0, 4.0):
            pending = [entry for entry in ordered if missing(entry)][:8]
            if not pending:
                break
            time.sleep(delay)
            for item in pending:
                if fill_from_cache(item):
                    continue
                fetch_and_cache(item)

    def _has_valid_candidates(
        self,
        candidates: List["ai_stage.Candidate"],
        directory_facts: Dict[str, Any],
    ) -> bool:
        """非 AI 硬筛：是否存在未被硬不符淘汰的候选。

        缺字段（unknown）不算不合格，因此只有全部 reject 才返回 False。
        """
        for item in candidates:
            status, _reasons = ai_stage.screen_candidate(
                candidate=item,
                directory_facts=directory_facts,
                album=None,
                alias_provider=self._alias_names_for,
                track_match=self._track_match_mode(),
            )
            if status != "reject":
                return True
        return False

    def _rank_candidates(
        self,
        candidates: List["ai_stage.Candidate"],
        directory_facts: Dict[str, Any],
        gate: GateResult,
        title: str,
    ) -> List["ai_stage.Candidate"]:
        """先按艺人归属把匹配候选排前，再按标题相关度排序。"""
        if gate.track_count == 1 and gate.files:
            target_title = gate.files[0].title or gate.album
        else:
            target_title = gate.album

        def related_rank(item: "ai_stage.Candidate") -> float:
            left = ai_stage._to_simplified(item.title or "")
            right = ai_stage._to_simplified(target_title or "")
            if left and right and (left in right or right in left):
                return 0.0
            return 1.0 - ai_stage._title_similar(left, right)

        def affiliated(item: "ai_stage.Candidate") -> int:
            try:
                matched = ai_stage.artist_affiliated(
                    candidate=item,
                    album=None,
                    directory_facts=directory_facts,
                    alias_provider=self._alias_names_for,
                )
            except Exception:
                matched = False
            return 0 if matched else 1

        return sorted(candidates, key=lambda item: (affiliated(item), related_rank(item)))

    @staticmethod
    def _search_music_candidates(query: str) -> List[ai_stage.Candidate]:
        """用 MediaChain().search_music 按单个查询词检索候选。

        异常或空结果重试 1 次（间隔 2s），仍失败才返回空；日志只用 debug。
        """
        if not query:
            return []

        def search_once() -> Optional[List[ai_stage.Candidate]]:
            candidates: List[ai_stage.Candidate] = []
            try:
                from app.chain.media import MediaChain  # type: ignore
                from app.schemas.types import MUSIC_ENTITY_ALBUM  # type: ignore

                infos = MediaChain().search_music(
                    query, limit=5, music_types={MUSIC_ENTITY_ALBUM}
                )
                for item in infos or []:
                    rgid = (
                        getattr(item, "musicbrainz_release_group_id", None)
                        or getattr(item, "media_id", None)
                    )
                    if not rgid:
                        continue
                    artists = getattr(item, "artists", None) or []
                    artist = getattr(item, "artist", None) or (artists[0] if artists else None)
                    candidates.append(ai_stage.Candidate(
                        rgid=str(rgid),
                        title=getattr(item, "album", None) or getattr(item, "title", None),
                        artist=artist,
                        year=getattr(item, "year", None),
                        track_count=getattr(item, "total_tracks", None),
                        duration=getattr(item, "duration", None),
                        source="MediaChain",
                        aliases=list(getattr(item, "artist_aliases", None) or [])[:8],
                    ))
            except Exception as error:
                logger.debug(
                    f"【音乐整理优化】MediaChain 搜索失败"
                    f"（{error.__class__.__name__}）：{error}"
                )
                return None
            return candidates

        for attempt in range(2):
            result = search_once()
            if result:
                return result
            if attempt == 0:
                time.sleep(2.0)
        return []

    def _mb_ws_releasegroup_candidates(
        self, album: str, artist: Optional[str] = None
    ) -> List[ai_stage.Candidate]:
        """MusicBrainz WS release-group 查询。

        传入 ``artist`` 时按「专辑名 + 艺人」联合检索（``LILAC`` + ``IU`` 这类
        通用专辑名必须带艺人，否则会被同名专辑占满）；不传时只按专辑名。
        """
        album_text = (album or "").strip()
        artist_text = (artist or "").strip()
        # search_queries 生成的组合词是「专辑 艺人」；这里去掉艺人尾巴，
        # 改由 releasegroup + artist 两个字段分别表达。
        if artist_text and album_text.casefold().endswith(artist_text.casefold()):
            stripped = album_text[: -len(artist_text)].strip()
            if stripped:
                album_text = stripped
        if not album_text:
            return []
        escaped = album_text.replace("\\", "\\\\").replace('"', '\\"')
        query = f'releasegroup:"{escaped}"'
        if artist_text:
            escaped_artist = artist_text.replace("\\", "\\\\").replace('"', '\\"')
            query += f' AND artist:"{escaped_artist}"'
        url = f"{_MB_WS_ROOT}/release-group?" + urllib.parse.urlencode({
            "query": query,
            "fmt": "json",
            "limit": "8",
        })
        candidates: List[ai_stage.Candidate] = []
        payload = None
        failed_all = True
        for attempt in range(3):
            payload = None
            for root in _MB_WS_ROOTS:
                try:
                    candidate_url = url.replace(_MB_WS_ROOT, root, 1)
                    request = urllib.request.Request(
                        candidate_url, headers={"User-Agent": _MB_USER_AGENT}
                    )
                    _mb_throttle()
                    with urllib.request.urlopen(request, timeout=10) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("error"):
                        payload = None
                        continue
                    failed_all = False
                    if payload:
                        break
                except Exception:
                    payload = None
            if payload or not failed_all:
                break
            # busy 常持续数秒：退避后重试，避免一次 503 让整张专辑漏掉
            time.sleep(2.0 * (attempt + 1))
        if failed_all:
            # 主站与 beta 全部请求失败（503/超时）：标记 MB 不可用，
            # 后续不再做「AI 清洗名字二次检索」，直接按标签放行。
            self._mb_mark_unavailable()
            return []
        if not payload:
            return []
        try:
            for group in payload.get("release-groups") or []:
                rgid = group.get("id")
                if not rgid:
                    continue
                credits = group.get("artist-credit") or []
                credit_artist = None
                if credits and isinstance(credits[0], dict):
                    credit_artist = (
                        credits[0].get("name")
                        or (credits[0].get("artist") or {}).get("name")
                    )
                track_count = None
                releases = group.get("releases") or []
                if releases and isinstance(releases[0], dict):
                    track_count = releases[0].get("track-count")
                year = None
                match = re.match(r"(\d{4})", str(group.get("first-release-date") or ""))
                if match:
                    year = int(match.group(1))
                candidate = ai_stage.Candidate(
                    rgid=str(rgid),
                    title=group.get("title"),
                    artist=credit_artist,
                    year=year,
                    track_count=track_count,
                    source="MusicBrainzWS",
                )
                candidates.append(candidate)
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】MusicBrainz WS 搜索失败"
                f"（{error.__class__.__name__}）：{error}"
            )
        return candidates

    def _mb_ws_json(self, path: str) -> Any:
        """MusicBrainz WS GET（主站失败/繁忙时自动回退 beta，并做一次重试）。

        注意 MB 的限流/繁忙常以 HTTP 200 + ``{"error": "...busy..."}`` 表达，
        不能只看 HTTP 状态；这里显式识别 error 体并换源重试。
        """
        for attempt in range(3):
            for root in _MB_WS_ROOTS:
                url = f"{root}{path}"
                try:
                    request = urllib.request.Request(
                        url, headers={"User-Agent": _MB_USER_AGENT}
                    )
                    _mb_throttle()
                    with urllib.request.urlopen(request, timeout=12) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("error"):
                        time.sleep(1.0)
                        continue
                    if payload:
                        return payload
                except Exception:
                    continue
            time.sleep(2.0 * (attempt + 1))
        self._mb_mark_unavailable()
        return None

    def _fetch_album_ws(self, rgid: str) -> Optional[ai_stage.AlbumDetail]:
        """宿主专辑详情不可用时，直接用 WS release-group + release 组装。"""
        group = self._mb_ws_json(
            f"/release-group/{urllib.parse.quote(rgid)}"
            "?inc=artist-credits+releases&fmt=json"
        )
        if not isinstance(group, dict) or not group.get("id"):
            return None
        credits = group.get("artist-credit") or []
        credit_artist = None
        if credits and isinstance(credits[0], dict):
            credit_artist = (
                credits[0].get("name")
                or (credits[0].get("artist") or {}).get("name")
            )
        group_artist_ids = _mb_artist_ids(credits)
        releases = group.get("releases") or []
        release = releases[0] if releases and isinstance(releases[0], dict) else None
        tracks: List[ai_stage.AlbumTrack] = []
        release_id = None
        if release:
            release_id = release.get("id")
            detail = self._mb_ws_json(
                f"/release/{urllib.parse.quote(str(release_id))}"
                "?inc=recordings+artist-credits&fmt=json"
            )
            if isinstance(detail, dict):
                for media in detail.get("media") or []:
                    disc_number = media.get("position")
                    for track in media.get("tracks") or []:
                        length = track.get("length")
                        track_credits = track.get("artist-credit") or []
                        track_artist = None
                        if track_credits and isinstance(track_credits[0], dict):
                            track_artist = (
                                track_credits[0].get("name")
                                or (track_credits[0].get("artist") or {}).get("name")
                            )
                        track_artist_ids = _mb_artist_ids(track_credits) or group_artist_ids
                        tracks.append(ai_stage.AlbumTrack(
                            title=track.get("title"),
                            artist=track_artist or credit_artist,
                            artist_ids=track_artist_ids,
                            album_artist=credit_artist,
                            disc_number=disc_number,
                            track_number=track.get("position") or track.get("number"),
                            duration=(float(length) / 1000.0) if length else None,
                            musicbrainz_release_track_id=track.get("id"),
                        ))
        total = sum(item.duration or 0.0 for item in tracks) or None
        year_text = str(group.get("first-release-date") or "")
        return ai_stage.AlbumDetail(
            rgid=rgid,
            title=group.get("title"),
            artist=credit_artist,
            artist_ids=group_artist_ids,
            album_artist=credit_artist,
            year=int(year_text[:4]) if year_text[:4].isdigit() else None,
            track_count=len(tracks) or None,
            duration=total,
            musicbrainz_release_group_id=group.get("id"),
            musicbrainz_release_id=release_id,
            cover_url=None,
            tracks=tracks,
        )

    def _fetch_album(self, rgid: str) -> Optional[ai_stage.AlbumDetail]:
        """用 rgid 取专辑详情并转换为 AI 落地结构。

        先直连 WS（主站失败自动回退 beta），拿到曲目/时长后再考虑宿主详情；
        宿主 MB 模块在 503 时耗时很长，WS 回退更快且字段足够做 AI 校验。
        """
        ws_detail = self._fetch_album_ws(rgid)
        if ws_detail is not None and ws_detail.tracks:
            return ws_detail
        album = None
        try:
            from app.chain.media import MediaChain  # type: ignore
            from app.schemas.types import MediaSource  # type: ignore

            album = MediaChain().get_music_album(MediaSource.MusicBrainz, rgid)
        except Exception as error:
            logger.debug(
                f"【音乐整理优化】宿主专辑详情不可用，尝试 WS 回退"
                f"（{error.__class__.__name__}）：{rgid}"
            )
            album = None
        if album is None:
            return ws_detail
        try:
            tracks = []
            for item in getattr(album, "tracks", None) or []:
                tracks.append(ai_stage.AlbumTrack(
                    title=getattr(item, "title", None),
                    artist=getattr(item, "artist", None),
                    artist_ids=list(getattr(item, "artist_ids", None) or []),
                    album_artist=getattr(item, "album_artist", None),
                    disc_number=getattr(item, "disc_number", None),
                    track_number=getattr(item, "track_number", None),
                    duration=getattr(item, "duration", None),
                    musicbrainz_release_track_id=getattr(item, "musicbrainz_release_track_id", None),
                ))
            return ai_stage.AlbumDetail(
                rgid=rgid,
                title=getattr(album, "title", None),
                artist=getattr(album, "artist", None),
                artist_ids=list(getattr(album, "artist_ids", None) or []),
                album_artist=getattr(album, "album_artist", None),
                year=getattr(album, "year", None),
                track_count=getattr(album, "total_tracks", None) or (len(tracks) or None),
                duration=getattr(album, "duration", None),
                musicbrainz_release_group_id=getattr(album, "musicbrainz_release_group_id", None),
                tracks=tracks,
                cover_url=getattr(album, "cover_url", None),
                release_date=getattr(album, "release_date", None),
                total_discs=getattr(album, "total_discs", None),
                musicbrainz_release_id=getattr(album, "musicbrainz_release_id", None),
            )
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】获取专辑详情失败（{error.__class__.__name__}）：{error}"
            )
            return None

    def _verify_rgid(self, rgid: str) -> bool:
        """确认 rgid 在 MusicBrainz 存在。"""
        for root in _MB_WS_ROOTS:
            url = f"{root}/release-group/{urllib.parse.quote(rgid)}?fmt=json"
            try:
                request = urllib.request.Request(
                    url, headers={"User-Agent": _MB_USER_AGENT}
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("id"):
                    return True
            except Exception:
                continue
        return False

    def _ask_llm(self, prompt: str, timeout: float) -> str:
        """在独立线程里跑 asyncio.wait_for，避免阻塞宿主事件循环。"""
        result_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=1)

        def worker() -> None:
            async def call() -> Any:
                from app.agent.llm.helper import LLMHelper  # type: ignore

                llm = await LLMHelper.get_llm()
                try:
                    return await asyncio.wait_for(llm.ainvoke(prompt), timeout=timeout)
                finally:
                    close = getattr(LLMHelper, "close_llm", None)
                    if close is not None:
                        try:
                            await close(llm)
                        except Exception:
                            pass

            try:
                result_queue.put(("ok", asyncio.run(call())))
            except BaseException as error:  # 线程内任何异常都回传
                result_queue.put(("error", error))

        thread = threading.Thread(target=worker, name="MusicTagGuardLLM", daemon=True)
        thread.start()
        thread.join(timeout=timeout + 5)
        if thread.is_alive():
            raise TimeoutError(f"LLM 调用超过 {timeout:g}s")
        try:
            kind, value = result_queue.get_nowait()
        except queue.Empty as error:
            raise RuntimeError("LLM 线程无返回") from error
        if kind == "error":
            if isinstance(value, TimeoutError):
                raise TimeoutError(str(value))
            raise value
        return self._extract_llm_text(value)

    @staticmethod
    def _extract_llm_text(response: Any) -> str:
        """提取 LLM 回复文本。"""
        content = getattr(response, "content", response)
        try:
            from app.agent.llm.helper import LLMHelper  # type: ignore

            extract = getattr(LLMHelper, "extract_text_content", None)
            if extract is not None:
                return str(extract(content) or "")
        except Exception:
            pass
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(str(getattr(item, "text", item)))
            return "".join(parts)
        return str(content or "")

    # ------------------------------------------------------------------ #
    # 记录 / 通知 / 状态
    # ------------------------------------------------------------------ #
    def _record(
        self,
        directory: Path | str,
        action: str,
        detail: str,
        bucket: Optional[str] = None,
    ) -> None:
        """更新统计与最近记录。

        ``bucket`` 仅用于「钩子身份」：``auto_pick``（唯一候选/分数领先直采）
        或 ``ai_pick``（其余，含 AI 挑选/清洗后采用）。
        """
        with self._lock:
            if action == "放行":
                self._state["pass_count"] = int(self._state.get("pass_count", 0)) + 1
            elif action == "拦截":
                self._state["block_count"] = int(self._state.get("block_count", 0)) + 1
            elif action == "直采":
                self._state["auto_pick_count"] = int(self._state.get("auto_pick_count", 0)) + 1
            elif action == "AI采集":
                self._state["ai_pick_count"] = int(self._state.get("ai_pick_count", 0)) + 1
            elif action == "AI失败":
                self._state["ai_failed"] = int(self._state.get("ai_failed", 0)) + 1
            elif action == "钩子身份":
                self._state["hook_identity_count"] = int(
                    self._state.get("hook_identity_count", 0)
                ) + 1
                if bucket == "auto_pick":
                    self._state["auto_pick_count"] = int(
                        self._state.get("auto_pick_count", 0)
                    ) + 1
                elif bucket == "ai_pick":
                    self._state["ai_pick_count"] = int(
                        self._state.get("ai_pick_count", 0)
                    ) + 1
            elif action == "钩子未命中":
                self._state["hook_miss_count"] = int(
                    self._state.get("hook_miss_count", 0)
                ) + 1
                # 只有 AI 参与且失败/超时/不可解析才算 AI 失败；
                # 「AI 未启用」等正常放行不计入。
                if any(marker in detail for marker in ("AI 超时", "AI 失败", "不可解析")):
                    self._state["ai_failed"] = int(self._state.get("ai_failed", 0)) + 1
            recent = self._state.get("recent")
            if not isinstance(recent, list):
                recent = []
            now_ts = time.time()
            merged = None
            for entry in recent:
                if not isinstance(entry, dict):
                    continue
                if (
                    entry.get("dir") == str(directory)
                    and entry.get("action") == action
                    and now_ts - float(entry.get("_ts") or 0) <= 300
                ):
                    merged = entry
                    break
            if merged is not None:
                merged["_ts"] = now_ts
                merged["time"] = now_text()
                merged["count"] = int(merged.get("count") or 1) + 1
                merged["detail"] = f"{detail}（本目录 {merged['count']} 个文件）"
                recent.remove(merged)
                recent.insert(0, merged)
            else:
                recent.insert(0, {
                    "time": now_text(),
                    "_ts": now_ts,
                    "dir": str(directory),
                    "action": action,
                    "detail": f"{detail}（本目录 1 个文件）",
                    "count": 1,
                })
            self._state["recent"] = recent[:_RECENT_LIMIT]

            self._state["checked_at"] = now_text()
            self._state["fingerprint_state"] = self._fingerprint_state
            self._persist_state()

    def _log_dir_once(
        self,
        directory: Path | str,
        kind: str,
        message: str,
        level: str = "info",
    ) -> None:
        """同一目录同一类日志只打一条（整理逐文件调用，逐首刷屏无信息量）。"""
        key = (str(directory), kind)
        with self._lock:
            if key in self._logged:
                return
            if len(self._logged) >= 1000:
                self._logged.clear()
            self._logged.add(key)
        log_method = getattr(logger, level, logger.info)
        log_method(message)

    def _notify(self, title: str, text: str, force: bool = False) -> bool:
        """经插件基类发 MP 原生通知；失败只记日志并返回 False。

        ``force=True`` 用于「宿主缺少事件、插件无法启用」这类关键提示，
        即使用户关闭了常规通知也要告知一次。
        """
        if not force and not self._notify_enabled:
            return False
        try:
            if NotificationType is not None:
                self.post_message(mtype=NotificationType.Plugin, title=title, text=text)
            else:
                self.post_message(title=title, text=text)
            return True
        except Exception as error:
            logger.warning(f"【音乐整理优化】发送通知失败：{error}")
            return False

    @staticmethod
    def _empty_state() -> Dict[str, Any]:
        return {
            "pass_count": 0,
            "block_count": 0,
            "auto_pick_count": 0,
            "ai_pick_count": 0,
            # 0.7.4 及以前的 LLM 选中计数，保留仅用于升级迁移，不再展示
            "ai_success": 0,
            "ai_failed": 0,
            "hook_identity_count": 0,
            "hook_miss_count": 0,
            "fingerprint_state": "unknown",
            "fingerprint_notified": "",
            "checked_at": "",
            "recent": [],
        }

    def _load_state(self) -> Dict[str, Any]:
        try:
            saved = self.get_data("state")
        except Exception:
            saved = None
        state = self._empty_state()
        if isinstance(saved, dict):
            for key in state:
                if key in saved:
                    state[key] = saved[key]
            # 0.7.5 起「AI 选中」改称「AI采集」：旧计数迁移一次，避免升级后归零
            if "ai_pick_count" not in saved and "ai_success" in saved:
                try:
                    state["ai_pick_count"] = int(saved.get("ai_success") or 0)
                except (TypeError, ValueError):
                    state["ai_pick_count"] = 0
        if not isinstance(state.get("recent"), list):
            state["recent"] = []
        return state

    def _persist_state(self) -> None:
        try:
            self.save_data("state", self._state)
        except Exception as error:
            logger.warning(f"【音乐整理优化】保存运行状态失败：{error}")

    # ------------------------------------------------------------------ #
    # 配置表单 / 详情页
    # ------------------------------------------------------------------ #
    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """返回 Vuetify 配置表单与默认值。"""
        def switch(model: str, label: str, hint: str) -> Dict[str, Any]:
            return {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [{
                        "component": "VSwitch",
                        "props": {
                            "model": model,
                            "label": label,
                            "hint": hint,
                            "persistent-hint": True,
                        },
                    }],
                }],
            }

        def number(model: str, label: str, hint: str, step: str) -> Dict[str, Any]:
            return {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [{
                        "component": "VTextField",
                        "props": {
                            "model": model,
                            "label": label,
                            "hint": hint,
                            "persistent-hint": True,
                            "type": "number",
                            "step": step,
                        },
                    }],
                }],
            }

        rows: List[Dict[str, Any]] = [{
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "class": "mb-2",
                        "style": "white-space: pre-line;",
                        "text": (
                            "音乐整理「无 MusicBrainz 身份」决策插件（钩子模式）。\n"
                            "• 宿主提供 MusicIdentityResolve 事件时自动启用；缺少该事件时插件不生效。\n"
                            "• 非单曲目录一律在线识别：先解析专辑艺术家规范名，"
                            "用「专辑 + 艺人」联合检索；未命中/歧义再交 AI，仍失败才回落标签。"
                            "单曲目录默认豁免。\n"
                            "• 只写入内存 meta/info 与身份 ID，不修改、不移动、不删除任何音频文件。\n"
                            "• AI 超时/异常/校验不通过一律不提供身份，交宿主原生流程。\n"
                            "• 先开 dry_run 观察一轮再正式启用。"
                        ),
                    },
                }],
            }],
        }]
        rows.append(switch("enabled", "启用插件", "总开关；需宿主提供 MusicIdentityResolve 事件"))
        rows.append(switch(
            "single_track_exempt",
            "单曲目录不参与在线识别",
            "默认开启。单音轨目录仍按本地标签整理，避免单曲被在线改名",
        ))
        rows.append(switch("dry_run", "dry-run（只记录）", "默认开启；只判定与记录，不改变整理行为"))
        rows.append(switch("ai_enabled", "启用 AI 阶段", "闸门不通过且在线检索无可用候选时调用 LLM"))
        rows.append(number("ai_timeout_seconds", "AI 超时（秒）", "超时直接放行", "1"))
        rows.append(number("min_confidence", "最低置信度", "低于该值视为 AI 失败并放行", "0.05"))
        rows.append(switch("notify", "发送通知", "按目录聚合，每类事件最多一条"))
        defaults = {
            "enabled": False,
            "single_track_exempt": True,
            "dry_run": True,
            "ai_enabled": True,
            "ai_timeout_seconds": 60,
            "min_confidence": 0.75,
            "notify": True,
        }
        return [{"component": "VForm", "content": rows}], defaults

    def get_page(self) -> List[Dict[str, Any]]:
        """详情页：启用状态、模式、统计与最近 20 条记录。"""
        state = getattr(self, "_state", None)
        state = state if isinstance(state, dict) else self._empty_state()
        if getattr(self, "_hook_mode", False):
            mode_text = "钩子模式（已启用）"
        elif getattr(self, "_fingerprint_state", "") == "unavailable":
            mode_text = "宿主缺少事件（未启用）"
        else:
            mode_text = "未启用"

        stats = [
            ("放行", state.get("pass_count", 0)),
            ("拦截", state.get("block_count", 0)),
            ("直采", state.get("auto_pick_count", 0)),
            ("AI采集", state.get("ai_pick_count", 0)),
            ("AI失败", state.get("ai_failed", 0)),
            ("钩子身份", state.get("hook_identity_count", 0)),
            ("钩子未命中", state.get("hook_miss_count", 0)),
        ]
        stat_row = {
            "component": "VRow",
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 6, "md": 2},
                    "content": [{
                        "component": "VCard",
                        "props": {"variant": "tonal"},
                        "content": [{
                            "component": "VCardText",
                            "content": [
                                {"component": "div", "props": {"class": "text-caption"}, "text": label},
                                {"component": "div", "props": {"class": "text-h6"}, "text": str(value or 0)},
                            ],
                        }],
                    }],
                }
                for label, value in stats
            ],
        }

        status_card = {
            "component": "VCard",
            "props": {"class": "mb-2"},
            "content": [{
                "component": "VCardText",
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "text-subtitle-1 font-weight-medium"},
                        "text": "运行状态",
                    },
                    {"component": "div", "text": f"插件启用：{'是' if getattr(self, '_enabled', False) else '否'}"},
                    {"component": "div", "text": f"模式：{mode_text}"},
                    {"component": "div", "text": f"dry-run：{'是' if getattr(self, '_dry_run', True) else '否'}"},
                    {"component": "div", "text": f"AI：{'启用' if getattr(self, '_ai_enabled', True) else '关闭'}（超时 {getattr(self, '_ai_timeout', 60):g}s，置信度 ≥ {getattr(self, '_min_confidence', 0.75):g}）"},
                    {"component": "div", "text": f"最近检查：{state.get('checked_at') or '暂无'}"},
                ],
            }],
        }

        recent = state.get("recent")
        recent = recent if isinstance(recent, list) else []
        card_content: List[Dict[str, Any]] = [
            {
                "component": "div",
                "props": {"class": "text-subtitle-1 font-weight-medium"},
                "text": "最近 20 条判定记录",
            },
            {"component": "VDivider", "props": {"class": "my-2"}},
        ]
        if recent:
            for index, entry in enumerate(recent):
                if not isinstance(entry, dict):
                    continue
                if index:
                    card_content.append({"component": "VDivider", "props": {"class": "my-2"}})
                card_content.extend([
                    {
                        "component": "div",
                        "props": {"class": "text-caption text-medium-emphasis"},
                        "text": f"{entry.get('time', '')} · {entry.get('action', '')}",
                    },
                    {
                        "component": "div",
                        "props": {"class": "text-body-2"},
                        "text": str(entry.get("dir") or ""),
                    },
                    {
                        "component": "div",
                        "props": {"class": "text-caption"},
                        "text": str(entry.get("detail") or ""),
                    },
                ])
        else:
            card_content.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis py-1"},
                "text": "尚无记录：启用并发生音乐整理后会显示在这里。",
            })

        clear_row = {
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12, "class": "d-flex justify-end"},
                "content": [{
                    "component": "VBtn",
                    "props": {
                        "size": "small",
                        "variant": "outlined",
                        "color": "error",
                        "prepend-icon": "mdi-delete-sweep",
                    },
                    "text": "清除记录",
                    "events": {
                        "click": {
                            "api": f"plugin/{self.__class__.__name__}/clear_records",
                            "method": "post",
                        }
                    },
                }],
            }],
        }

        return [
            clear_row,
            status_card,
            stat_row,
            {
                "component": "VCard",
                "props": {"class": "mt-2"},
                "content": [{"component": "VCardText", "content": card_content}],
            },
        ]

    def clear_records(self) -> Any:
        """清空最近记录与计数统计；保留模式状态等必要信息（幂等）。"""
        with self._lock:
            state = self._empty_state()
            state["fingerprint_notified"] = self._state.get("fingerprint_notified", "")
            state["fingerprint_state"] = self._state.get(
                "fingerprint_state", self._fingerprint_state
            )
            self._state = state
            self._persist_state()
        try:
            from app import schemas  # type: ignore

            return schemas.Response(success=True, message="已清除判定记录与统计")
        except Exception:
            return {"success": True, "message": "已清除判定记录与统计"}

    def get_api(self) -> List[Dict[str, Any]]:
        """注册详情页「清除记录」按钮使用的插件 API。"""
        return [{
            "path": "/clear_records",
            "endpoint": self.clear_records,
            "methods": ["POST"],
            "auth": "bear",
            "summary": "清除 MusicTagGuard 判定记录与统计",
            "description": "清空最近记录与计数，保留模式状态",
        }]

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """无远程命令。"""
        return None
