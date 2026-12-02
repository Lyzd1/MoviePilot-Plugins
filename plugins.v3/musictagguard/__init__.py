# -*- coding: utf-8 -*-
"""
MusicTagGuard —— MoviePilot 音乐整理「无 MusicBrainz 身份」准入闸门。

思路
====
宿主在音乐整理时，若文件没有 MusicBrainz 身份、但本地标签「看起来可用」，
会直接走 ``_local_music_context`` 的 ``local_tags`` 快速通道。本插件在不改
宿主任何文件的前提下 monkeypatch 该函数：

1. 先照常执行原生逻辑，仅在「即将返回 local_tags 结果」时接管；
2. 对当前文件所在目录（不递归）做封面 / 元数据 / 多碟碟号判定（不看艺人脚本）；
3. 不通过时返回 ``None``，让宿主原生的专辑目录识别先跑一次；
4. 原生识别仍没有身份，再调用 MP 已配置的 LLM 从 MusicBrainz 候选里选身份，
   只写入内存 meta/info（``media_source=musicbrainz``），**不写任何音频文件**；
5. AI 超时、异常、输出不可解析、校验不通过 → 一律放行并执行原始 local_tags，
   不做任何修改；
6. 在宿主 ``_finalize_music_group_context`` 收口处重放 AI 落地字段，避免
   本地标签的专辑证据把修正后的 album/album_artist 覆盖回旧值。

安全边界
========
- 只在源码指纹与 ``source.sha256`` 完全一致时打补丁，否则禁用并通知一次；
- 所有 import / 属性缺失 / 网络 / LLM 异常都被捕获，绝不让 MP 崩溃；
- dry_run 默认开启：只判定和记录，完全不影响整理结果；
- 不修改、不移动、不删除任何源文件。
"""

from __future__ import annotations

import asyncio
import functools
import sys
import inspect
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.logging import logger  # type: ignore
from app.sdk.plugin import _PluginBase  # type: ignore

try:  # 宿主通知类型；导入失败时通知降级为无 mtype
    from app.schemas.types import NotificationType  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    NotificationType = None  # type: ignore

try:  # 宿主链式事件枚举；旧宿主没有 MusicIdentityResolve 时保持补丁模式
    from app.schemas.types import ChainEventType  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    ChainEventType = None  # type: ignore

try:  # 宿主事件总线；缺 event_data 时处理器直接返回
    from app.sdk.events import Event, eventmanager  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    Event = Any  # type: ignore
    eventmanager = None  # type: ignore

#: 宿主新增的链式事件。存在时只回身份 ID，不再安装 monkeypatch / 校验指纹。
_MUSIC_IDENTITY_EVENT = getattr(ChainEventType, "MusicIdentityResolve", None)
HOOK_MODE = _MUSIC_IDENTITY_EVENT is not None

from . import ai as ai_stage
from . import enrich as enrich_stage
from . import hostlog as host_log_patch
from . import normalize as normalize_stage
from .enrich import Enricher, select_updates
from .gate import (
    GateResult,
    artist_aliases_via_mb,
    canonical_artist_name,
    decision_for_gate,
    gate_cache_key,
    judge_directory,
    now_text,
)
from .fingerprint import load_expected, verify_fingerprints
from .pending import PendingStore

_RECENT_LIMIT = 20
_GATE_CACHE_LIMIT = 256
_PENDING_LIMIT = 64
#: 闸门跳过 local_tags 后留给后续识别阶段的 pending 生存时间（秒）。
_PENDING_TTL = 600.0

# 当前生效的插件实例；补丁闭包通过它找到最新实例，避免插件重载后持有旧 self。
_ACTIVE: Optional["MusicTagGuard"] = None

_MB_WS_ROOT = "https://musicbrainz.org/ws/2"
#: 主站 503/超时时自动尝试 beta（同一 WS 接口，数据略有延迟）
_MB_WS_ROOTS = ("https://musicbrainz.org/ws/2", "https://beta.musicbrainz.org/ws/2")
_MB_USER_AGENT = "MusicTagGuard/0.3.0 ( https://github.com/Lyzd1/MoviePilot-Plugins )"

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
    """音乐整理准入闸门：本地标签判定 + LLM 身份补齐（只改内存）。"""

    plugin_name = "音乐整理优化"
    plugin_desc = (
        "音乐整理的无身份决策插件：默认先校验标签，不通过再在线识别与 AI；"
        "开启在线优先后先做艺人名最小清洗、再在线识别，分数达标直接用，"
        "仅低分/未命中/歧义才调用 LLM 在真实候选中判断，最后才回落完整标签；"
        "只改内存，不写源文件"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.8.2"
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
        self._enrich_enabled = True
        self._enrich_sources = ["musicbrainz", "doubanmusic"]
        self._enrich_timeout = 12.0
        self._enrich_min_track_match = 0.7
        self._enrich_ai_min_confidence = 0.5
        # 在线优先：无身份时先不接本地标签，交宿主在线识别；失败再 AI，最后才回落标签。
        self._prefer_online = False
        self._normalize_before_online = True
        self._single_track_exempt = True

        self._patch_active = False
        self._hook_mode = False
        self._album_patch_ok = False
        self._artist_name_cache: Dict[str, Optional[str]] = {}
        self._entry_dirs: set = set()
        self._watchdog_stop = threading.Event()
        self._fingerprint_state = "unknown"
        self._fingerprint_detail = ""

        self._lock = threading.Lock()
        self._state: Dict[str, Any] = self._empty_state()

        self._gate_cache: Dict[str, GateResult] = {}
        self._ai_cache: Dict[str, ai_stage.AIStageResult] = {}
        self._enrich_cache: Dict[str, Optional[enrich_stage.EnrichResult]] = {}
        self._pending = PendingStore(ttl=_PENDING_TTL, limit=_PENDING_LIMIT)
        self._logged: set = set()
        self._host_log_filter_loggers: List[logging.Logger] = []

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置、恢复状态，并在源码指纹匹配时安装补丁。"""
        config = config or {}
        # 同一实例重复初始化时先注销旧钩子，避免停用后仍响应事件。
        self._deactivate_hook_mode()
        self._enabled = self._parse_bool(config.get("enabled"), False)
        self._dry_run = self._parse_bool(config.get("dry_run"), True)
        self._ai_enabled = self._parse_bool(config.get("ai_enabled"), True)
        self._notify_enabled = self._parse_bool(config.get("notify"), True)
        self._ai_timeout = self._parse_float(config.get("ai_timeout_seconds"), 60.0, 3.0, 300.0)
        self._min_confidence = self._parse_float(config.get("min_confidence"), 0.75, 0.0, 1.0)
        self._enrich_enabled = self._parse_bool(config.get("enrich_missing_metadata"), True)
        raw_sources = config.get("enrich_sources")
        if isinstance(raw_sources, (list, tuple)):
            source_items = [str(item) for item in raw_sources]
        else:
            source_items = str(raw_sources or "musicbrainz,doubanmusic").split(",")
        self._enrich_sources = [
            item.strip().casefold() for item in source_items if item.strip()
        ] or ["musicbrainz", "doubanmusic"]
        self._enrich_timeout = self._parse_float(
            config.get("enrich_timeout_seconds"), 12.0, 3.0, 60.0
        )
        self._enrich_min_track_match = self._parse_float(
            config.get("enrich_min_track_match"), 0.7, 0.0, 1.0
        )
        self._enrich_ai_min_confidence = self._parse_float(
            config.get("enrich_ai_min_confidence"), 0.5, 0.0, 1.0
        )
        self._prefer_online = self._parse_bool(config.get("prefer_online"), False)
        self._normalize_before_online = self._parse_bool(
            config.get("normalize_before_online"), True
        )
        self._single_track_exempt = self._parse_bool(
            config.get("single_track_exempt"), True
        )

        self._state = self._load_state()
        self._gate_cache.clear()
        self._ai_cache.clear()
        self._enrich_cache.clear()
        self._artist_name_cache.clear()
        self._pending.clear()
        self._logged.clear()
        self._remove_host_log_filter()
        self._patch_active = False
        self._hook_mode = False
        self._album_patch_ok = False
        self._entry_dirs: set = set()
        self._watchdog_stop = threading.Event()

        global _ACTIVE
        if not self._enabled:
            if _ACTIVE is self:
                _ACTIVE = None
            try:
                from app.chain.transfer import music as _music_module  # type: ignore
                _music_module._musictagguard_active = None
            except Exception:
                pass
            logger.info("【音乐整理优化】插件未启用，闸门不生效")
            return

        if HOOK_MODE:
            # 宿主已提供链式事件：只注册处理器，不装补丁、不校验源码指纹。
            try:
                self._activate_hook_mode()
                self._install_host_log_filter()
            except Exception as error:  # 注册失败不影响 MP 启动
                self._hook_mode = False
                self._patch_active = False
                self._remove_host_log_filter()
                logger.warning(
                    f"【音乐整理优化】钩子注册失败，闸门未启用"
                    f"（{error.__class__.__name__}）：{error}"
                )
            self._persist_state()
            return

        try:
            if self._install_patch():
                _ACTIVE = self
                # 宿主模块上的实例指针是包装函数唯一读取来源（reload 后仍有效）。
                from app.chain.transfer import music as _music_module  # type: ignore
                _music_module._musictagguard_active = self
                self._patch_active = True
                logger.info("【音乐整理优化】闸门已启用 (源码指纹匹配)")
                self._install_host_log_filter()
                self._start_watchdog()
            else:
                if _ACTIVE is self:
                    _ACTIVE = None
                self._remove_host_log_filter()
                logger.warning("【音乐整理优化】源码指纹不匹配，闸门未启用")
        except Exception as error:  # 任何失败都不得影响 MP 启动
            if _ACTIVE is self:
                _ACTIVE = None
            self._remove_host_log_filter()
            self._patch_active = False
            self._fingerprint_state = "error"
            self._fingerprint_detail = f"{error.__class__.__name__}: {error}"
            logger.warning(f"【音乐整理优化】安装补丁失败，闸门未启用：{error}")
            self._notify(
                "MusicTagGuard：闸门未启用",
                f"安装补丁失败（{type(error).__name__}: {error}），已保持 MP 原生行为。",
            )

        self._persist_state()

    def _deactivate_hook_mode(self) -> None:
        """注销钩子处理器（幂等）；补丁模式下为空操作。"""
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
        """注册 MusicIdentityResolve 处理器（B 模式），不安装任何 monkeypatch。"""
        event = _MUSIC_IDENTITY_EVENT
        if event is None or eventmanager is None:
            raise RuntimeError("宿主不支持 MusicIdentityResolve 或事件总线不可用")
        # 装饰器返回原函数，这里只借它完成注册；处理器仍可被直接调用。
        eventmanager.register(event)(self.on_music_identity_resolve)
        self._hook_mode = True
        self._patch_active = True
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

            # 与 _patched_local 一致：dry-run 只判定不改变行为。
            gate = self._judge_cached(directory)
            if self._dry_run:
                self._log_dir_once(
                    directory,
                    "hook_dry",
                    "【音乐整理优化】钩子 dry-run：仅判定，不提供身份",
                )
                return
            # 标签合规且未开「在线优先」→ 交宿主 local_tags，不提供身份。
            if gate.passed and not self._prefer_online:
                return
            # 「在线优先」下单曲目录默认豁免，避免单曲被在线改名。
            if self._prefer_online and self._single_track_exempt and gate.track_count <= 1:
                return
            if not self._ai_enabled:
                self._record(directory, "钩子未命中", "AI 未启用")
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

    def get_state(self) -> bool:
        """返回插件总开关。"""
        return self._enabled

    def stop_service(self) -> None:
        """插件停用时让补丁直接透传原生逻辑。"""
        global _ACTIVE
        if getattr(self, "_watchdog_stop", None) is not None:
            self._watchdog_stop.set()
        if _ACTIVE is self:
            _ACTIVE = None
        self._remove_host_log_filter()
        self._deactivate_hook_mode()
        self._patch_active = False
        self._album_patch_ok = False
        self._pending.clear()

    def _host_log_filter_targets(self) -> List[str]:
        """返回宿主音乐日志可能落到的控制台 logger 名。

        宿主日志 facade 按调用栈路由：宿主代码被插件补丁包住时，日志会进入
        插件自己的 ``plugins/<id>`` logger；否则进入主日志 ``moviepilot``。
        两种都装，避免路由细节变化导致漏掉。
        """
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

    def _start_watchdog(self) -> None:
        """定期检查补丁是否仍挂在宿主模块上，丢失则自动重装。"""
        if getattr(self, "_watchdog_thread", None) and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop = threading.Event()

        def loop() -> None:
            while not self._watchdog_stop.wait(20):
                try:
                    from app.chain.transfer import music as music_module  # type: ignore
                    current = getattr(music_module, "_local_music_context", None)
                    current_finalize = getattr(music_module, "_finalize_music_group_context", None)
                    album_ok = True
                    if getattr(self, "_album_patch_ok", False):
                        try:
                            from app.chain.media import album as album_module  # type: ignore

                            album_ok = bool(
                                getattr(
                                    getattr(album_module, "_album_context_with_resource", None),
                                    "__musictagguard__",
                                    False,
                                )
                            )
                        except Exception:
                            album_ok = True
                    if not (
                        getattr(current, "__musictagguard__", False)
                        and getattr(current_finalize, "__musictagguard__", False)
                        and album_ok
                    ):
                        logger.warning("【音乐整理优化】检测到补丁丢失，自动重新安装")
                        if self._install_patch():
                            music_module._musictagguard_active = self
                            self._record(Path("/"), "补丁恢复", "监测到宿主模块重置，已自动重装")
                            self._install_host_log_filter()
                            logger.debug("【音乐整理优化】补丁已自动恢复")
                except Exception as error:
                    logger.debug(f"【音乐整理优化】看门狗检查失败：{error}")

        self._watchdog_thread = threading.Thread(
            target=loop, name="MusicTagGuardWatchdog", daemon=True
        )
        self._watchdog_thread.start()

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

    @staticmethod
    def _alias_names_for(artist: str) -> List[str]:
        """供 AI 候选校验补充别名集合（仅宿主 MusicBrainz 返回，异常按空）。"""
        try:
            return artist_aliases_via_mb(artist)
        except Exception:
            return []

    def _canonical_artist_cached(self, name: str) -> Optional[str]:
        """按名字查 MusicBrainz 规范名，进程内缓存（None 也缓存，避免反复请求）。"""
        key = normalize_stage.normalize_text(name).casefold()
        if not key:
            return None
        if key in self._artist_name_cache:
            return self._artist_name_cache[key]
        try:
            value = canonical_artist_name(name)
        except Exception:
            value = None
        with self._lock:
            if len(self._artist_name_cache) >= 2000:
                self._artist_name_cache.clear()
            self._artist_name_cache[key] = value
        return value

    def _normalize_album_query_context(self, album_meta: Any) -> None:
        """在线识别前清洗专辑查询线索里的艺人名（只改查询用的上下文）。"""
        if not (self._prefer_online and self._normalize_before_online):
            return
        if album_meta is None:
            return
        try:
            artists = list(getattr(album_meta, "artists", None) or [])
            album_artist = getattr(album_meta, "album_artist", None)
            cleaned_artists, cleaned_album_artist, changed = normalize_stage.clean_artists(
                artists, album_artist, self._canonical_artist_cached
            )
            if not changed:
                return
            album_meta.artists = cleaned_artists
            album_meta.album_artist = cleaned_album_artist
            self._log_dir_once(
                getattr(album_meta, "album", None) or "-",
                "artist_normalize",
                "【音乐整理优化】在线识别前艺人归一：%s / %s → %s / %s"
                % (
                    album_artist or "-",
                    ", ".join(artists) or "-",
                    cleaned_album_artist or "-",
                    ", ".join(cleaned_artists) or "-",
                ),
                level="debug",
            )
        except Exception as error:
            logger.debug(f"【音乐整理优化】艺人归一失败，保留原查询：{error}")

    # ------------------------------------------------------------------ #
    # 补丁安装 / 源码校验
    # ------------------------------------------------------------------ #
    def _install_album_context_patch(self, music_module: Any) -> bool:
        """安装「目录识别查询上下文」补丁，返回是否已就位。

        该函数不在指纹范围内：宿主缺少它或安装失败都不影响主功能，
        只让「识别前归一化」失效，因此失败不阻止插件启用。
        """
        try:
            from app.chain.media import album as album_module  # type: ignore

            current = getattr(album_module, "_album_context_with_resource", None)
            if current is None:
                return False
            orig_album_context = getattr(
                album_module, "_musictagguard_orig_album_context", None
            ) or current
            if not getattr(current, "__musictagguard__", False):
                @functools.wraps(orig_album_context)
                def album_context_wrapper(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                    context = orig_album_context(*args, **kwargs)
                    plugin = getattr(music_module, "_musictagguard_active", None)
                    if plugin is not None:
                        plugin._normalize_album_query_context(context)
                    return context

                setattr(album_context_wrapper, "__musictagguard__", True)
                album_module._album_context_with_resource = album_context_wrapper
            album_module._musictagguard_orig_album_context = orig_album_context
            return bool(
                getattr(
                    getattr(album_module, "_album_context_with_resource", None),
                    "__musictagguard__",
                    False,
                )
            )
        except Exception as error:
            logger.debug(f"【音乐整理优化】查询上下文补丁未安装：{error}")
            return False

    def _install_patch(self) -> bool:
        """校验源码指纹，一致则安装 monkeypatch。"""
        from app.chain.transfer import music as music_module  # type: ignore

        expected = load_expected(Path(__file__).with_name("source.sha256"))

        # 已安装过补丁时，校验必须针对原生函数，而不是包装函数。
        orig_local = getattr(music_module, "_musictagguard_orig_local", None)
        orig_recognize = getattr(music_module, "_musictagguard_orig_recognize", None)
        orig_finalize = getattr(music_module, "_musictagguard_orig_finalize", None)
        if orig_local is None:
            orig_local = music_module._local_music_context
        if orig_recognize is None:
            orig_recognize = music_module._recognize_music_batch_file
        if orig_finalize is None:
            orig_finalize = music_module._finalize_music_group_context

        targets = {
            "_local_music_context": orig_local,
            "_recognize_music_batch_file": orig_recognize,
            "_finalize_music_group_context": orig_finalize,
        }

        def get_source(name: str) -> str:
            target = targets.get(name)
            if target is None:
                raise AttributeError(name)
            return inspect.getsource(target)

        ok, actual, detail = verify_fingerprints(expected, get_source)
        self._fingerprint_state = "matched" if ok else "mismatch"
        self._fingerprint_detail = detail
        if not ok:
            logger.warning(f"【音乐整理优化】源码指纹校验失败：{detail}")
            self._notify_fingerprint_mismatch(detail, actual, expected)
            return False

        current_local = getattr(music_module, "_local_music_context", None)
        current_recognize = getattr(music_module, "_recognize_music_batch_file", None)
        current_finalize = getattr(music_module, "_finalize_music_group_context", None)
        local_patched = bool(getattr(current_local, "__musictagguard__", False))
        recognize_patched = bool(getattr(current_recognize, "__musictagguard__", False))
        finalize_patched = bool(getattr(current_finalize, "__musictagguard__", False))
        if local_patched and recognize_patched and finalize_patched:
            # 升级/重载后主补丁可能仍在内存，但查询上下文补丁会丢；
            # 这里必须补装，不能直接返回，否则「识别前归一化」永远不生效。
            self._album_patch_ok = self._install_album_context_patch(music_module)
            return True

        local_wrapper = current_local
        recognize_wrapper = current_recognize
        finalize_wrapper = current_finalize

        if not local_patched:
            @functools.wraps(orig_local)
            def local_wrapper(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                # 从宿主模块读取当前实例：插件 reload 会重建本模块，
                # 闭包里的 _ACTIVE 会停留在旧实例（旧配置），导致闸门静默失效。
                plugin = getattr(music_module, "_musictagguard_active", None)
                if plugin is None:
                    return orig_local(*args, **kwargs)
                return plugin._patched_local(orig_local, *args, **kwargs)

            setattr(local_wrapper, "__musictagguard__", True)
            music_module._local_music_context = local_wrapper

        if not recognize_patched:
            @functools.wraps(orig_recognize)
            def recognize_wrapper(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                plugin = getattr(music_module, "_musictagguard_active", None)
                if plugin is None:
                    return orig_recognize(*args, **kwargs)
                return plugin._patched_recognize(orig_recognize, *args, **kwargs)

            setattr(recognize_wrapper, "__musictagguard__", True)
            music_module._recognize_music_batch_file = recognize_wrapper

        if not finalize_patched:
            @functools.wraps(orig_finalize)
            def finalize_wrapper(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                plugin = getattr(music_module, "_musictagguard_active", None)
                if plugin is None:
                    return orig_finalize(*args, **kwargs)
                return plugin._patched_finalize(orig_finalize, *args, **kwargs)

            setattr(finalize_wrapper, "__musictagguard__", True)
            music_module._finalize_music_group_context = finalize_wrapper

        # 保存原生函数供下次校验使用。
        music_module._musictagguard_orig_local = orig_local
        music_module._musictagguard_orig_recognize = orig_recognize
        music_module._musictagguard_orig_finalize = orig_finalize
        music_module._musictagguard_installed = True

        # 可选补丁：目录识别的「查询上下文」。
        # 在线识别会重新读取文件标签，并用标签共识构造查询词；只在准入处改
        # file_meta 无法影响它，因此必须在这里对专辑级艺人做最小前置清洗。
        # 该函数不在指纹范围内（宿主改动不影响主功能），失败只记日志。
        self._album_patch_ok = self._install_album_context_patch(music_module)

        # 兼容宿主已绑定到旧模块对象的函数：filter 等模块在导入时保存了
        # resolve_music_batch_file_context 的函数对象，其 __globals__ 可能属于
        # 另一个 music 模块实例；只改 sys.modules 里那个会漏掉真实执行路径。
        patched_globals = 0
        for module in list(sys.modules.values()):
            bound = getattr(module, "resolve_music_batch_file_context", None)
            globals_dict = getattr(bound, "__globals__", None)
            if not isinstance(globals_dict, dict):
                continue
            if "_local_music_context" not in globals_dict:
                continue
            globals_dict["_local_music_context"] = local_wrapper
            globals_dict["_recognize_music_batch_file"] = recognize_wrapper
            globals_dict["_finalize_music_group_context"] = finalize_wrapper
            patched_globals += 1
        if patched_globals:
            logger.debug(f"【音乐整理优化】已同步补丁到 {patched_globals} 个旧模块命名空间")
        return True

    def _notify_fingerprint_mismatch(
        self,
        detail: str,
        actual: Dict[str, str],
        expected: Dict[str, str],
    ) -> None:
        """只在指纹变化时通知一次。"""
        signature = json.dumps(
            {"actual": actual, "expected": expected}, sort_keys=True
        )
        if self._state.get("fingerprint_notified") == signature:
            return
        sent = self._notify(
            "MusicTagGuard：MP 源码已变化，闸门未启用",
            f"{detail}\n\n已保持 MP 原生行为，未做任何修改。",
        )
        if sent:
            self._state["fingerprint_notified"] = signature
            self._persist_state()

    # ------------------------------------------------------------------ #
    # 补丁入口一：local_tags 快捷通道
    # ------------------------------------------------------------------ #
    def _patched_local(self, orig: Any, *args: Any, **kwargs: Any) -> Any:
        """先执行原生逻辑，仅在即将返回 local_tags 时做目录判定。"""
        local_ctx = orig(*args, **kwargs)  # 原生异常照常抛出，保持宿主语义
        try:
            # 诊断入口：每个目录只打一行，避免整张专辑刷 N 行。
            _fi, _fp, _fm = self._unpack_local_args(args, kwargs)
            _dir = str(Path(str(_fp or getattr(_fi, "path", ""))).parent)
            if _dir not in self._entry_dirs and len(self._entry_dirs) < 500:
                self._entry_dirs.add(_dir)
                logger.debug(
                    "【音乐整理优化】目录入口：%s（首个文件 %s，media_id=%s，status=%s）",
                    _dir,
                    Path(str(_fp or getattr(_fi, "path", ""))).name,
                    getattr(_fm, "media_id", None),
                    ((getattr(local_ctx[1], "raw_data", None) or {}).get("recognition") or {}).get("status")
                    if local_ctx else "none",
                )
            if not self._enabled or local_ctx is None:
                return local_ctx
            file_item, file_path, file_meta = self._unpack_local_args(args, kwargs)
            if file_path is None:
                file_path = getattr(file_item, "path", None)
            meta, info = local_ctx
            recognition = (getattr(info, "raw_data", None) or {}).get("recognition") or {}
            if recognition.get("status") != "local_tags":
                self._discard_pending(file_item, file_path)
                return local_ctx
            if self._has_mb_identity(meta) or self._has_mb_identity(info):
                # 已有 MB 身份时绝不能进 AI；顺手清掉同文件的残留 pending。
                self._discard_pending(file_item, file_path)
                return local_ctx

            if self._prefer_online:
                # 在线优先：无身份时不再区分标签是否完整，统一交回宿主在线识别；
                # 在线未命中 → AI（在识别补丁点接管）→ 仍失败才回落本次 local_ctx。
                online_directory = (
                    Path(str(file_path)).parent
                    if file_path
                    else Path(str(getattr(file_item, "path", ""))).parent
                )
                online_gate = self._judge_cached(online_directory)
                if self._single_track_exempt and online_gate.track_count <= 1:
                    self._discard_pending(file_item, file_path)
                    self._record(
                        online_directory,
                        "放行(单曲)",
                        "在线优先：单曲目录保留本地标签整理",
                    )
                    self._conclude_dir(online_directory, "单曲目录，保留本地标签")
                    return local_ctx
                if self._dry_run:
                    self._record(
                        online_directory,
                        "在线优先(dry-run)",
                        "将跳过 local_tags，交宿主在线识别（仅记录）",
                    )
                    self._conclude_dir(online_directory, "在线优先(dry-run)，仅记录")
                    return local_ctx
                self._remember_pending(
                    file_item, file_path, online_directory, online_gate, local_ctx, file_meta
                )
                return None

            directory = (
                Path(str(file_path)).parent
                if file_path
                else Path(str(getattr(file_item, "path", ""))).parent
            )
            gate = self._judge_cached(directory)
            action = decision_for_gate(gate, self._dry_run)
            if action == "pass":
                # 闸门通过就必须保证该文件没有残留 pending，
                # 否则后续无关整理会被旧判定带进 AI 阶段。
                self._discard_pending(file_item, file_path)
                detail = gate.summary()
                if gate.passed:
                    self._record(directory, "放行", detail)
                    self._conclude_dir(directory, "回落标签（闸门通过）")
                else:
                    self._record(directory, "拦截", "dry-run，仅记录：" + detail)
                    self._conclude_dir(directory, "回落标签（dry-run，仅记录拦截）")
                return local_ctx

            self._record(directory, "拦截", gate.summary())
            # 让原生专辑目录匹配跑一次：返回 None
            self._remember_pending(file_item, file_path, directory, gate, local_ctx, file_meta)
            return None
        except Exception as error:  # 补丁自身绝不改变宿主行为
            logger.warning(
                f"【音乐整理优化】local 判定异常，按原生结果放行"
                f"（{error.__class__.__name__}）：{error}"
            )
            return local_ctx

    @staticmethod
    def _unpack_local_args(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Tuple[Any, Any, Any]:
        """兼容位置/关键字调用，取出 file_item、file_path、file_meta。"""
        file_item = args[1] if len(args) > 1 else kwargs.get("file_item")
        file_path = args[2] if len(args) > 2 else kwargs.get("file_path")
        file_meta = args[4] if len(args) > 4 else kwargs.get("file_meta")
        return file_item, file_path, file_meta

    @staticmethod
    def _detect_move_mode(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> bool:
        """
        尽力检测本次整理是否为 move 模式。

        宿主未把 transfer_type 传进音乐识别函数，这里先看对象属性，再沿调用栈
        读取近几层局部变量（只读，失败即视为未知）。检测不到时不发警告。
        """
        owner = args[0] if args else kwargs.get("owner")
        file_item = args[1] if len(args) > 1 else kwargs.get("file_item")
        names = ("transfer_type", "requested_transfer_type", "resolved_transfer_type", "mode")
        for target in (file_item, owner):
            for name in names:
                try:
                    if str(getattr(target, name, "") or "").casefold() == "move":
                        return True
                except Exception:
                    continue
        frame = None
        try:
            frame = inspect.currentframe()
            for _ in range(8):
                frame = frame.f_back if frame is not None else None
                if frame is None:
                    break
                for name in names:
                    value = frame.f_locals.get(name)
                    if str(value or "").casefold() == "move":
                        return True
        except Exception:
            return False
        finally:
            del frame
        return False

    @staticmethod
    def _file_key(owner: Any, file_item: Any) -> Any:
        """取宿主文件键；失败时退回路径。"""
        try:
            key = owner._get_file_key(file_item)
            if key is not None:
                return key
        except Exception:
            pass
        return str(getattr(file_item, "path", "") or id(file_item))

    @staticmethod
    def _has_mb_identity(obj: Any) -> bool:
        """判断内存对象是否已有 MusicBrainz 身份。"""
        if obj is None:
            return False
        for name in ("media_id", "musicbrainz_release_id", "musicbrainz_release_group_id"):
            if getattr(obj, name, None):
                return True
        return str(getattr(obj, "media_source", "") or "").casefold() == "musicbrainz"

    @staticmethod
    def _identity_code(meta: Any, info: Any) -> str:
        """取用于日志展示的 MB 身份短码（取不到时返回 ``-``）。"""
        for obj in (meta, info):
            for name in (
                "musicbrainz_release_group_id",
                "media_id",
                "musicbrainz_release_id",
            ):
                value = getattr(obj, name, None)
                if value:
                    return str(value)[:8]
        return "-"

    def _conclude_dir(self, directory: Path | str, conclusion: str) -> None:
        """每个目录只打一条 INFO 结论，概括本次整理最终走了哪条路。"""
        self._log_dir_once(
            directory,
            "conclusion",
            f"【音乐整理优化】目录结论：{directory} → {conclusion}",
        )

    def _remember_pending(
        self,
        file_item: Any,
        file_path: Any,
        directory: Path,
        gate: GateResult,
        local_ctx: Any,
        file_meta: Any,
    ) -> None:
        """记录「已跳过 local_tags」，供原生识别后的 AI 阶段取用。

        key 含线程与文件路径，且带创建时间：一次判定只影响本次同文件识别，
        不会跨文件或跨整理复用；超时记录在取出时作废。
        """
        self._pending.remember(
            file_item,
            file_path,
            {
                "directory": directory,
                "gate": gate,
                "local_ctx": local_ctx,
                "file_meta": file_meta,
                "file_path": file_path,
            },
        )

    def _discard_pending(self, file_item: Any, file_path: Any) -> None:
        """清除当前文件可能残留的 pending。"""
        self._pending.discard(file_item, file_path)

    def _take_pending(self, file_item: Any, file_path: Any = None) -> Optional[Dict[str, Any]]:
        """取出并清除当前文件的 pending；文件不匹配或超时返回 None。"""
        return self._pending.take(file_item, file_path)

    # ------------------------------------------------------------------ #
    # 补丁入口二：原生识别之后
    # ------------------------------------------------------------------ #
    def _patched_recognize(self, orig: Any, *args: Any, **kwargs: Any) -> Any:
        """原生识别后再决定：已获身份则保留；仍无身份则进入 AI 阶段。"""
        result = orig(*args, **kwargs)
        pending: Optional[Dict[str, Any]] = None
        try:
            owner = args[0] if args else kwargs.get("owner")
            file_item = args[1] if len(args) > 1 else kwargs.get("file_item")
            file_path = args[3] if len(args) > 3 else kwargs.get("file_path")
            # 宿主此函数为关键字调用，位置 1/3 仅兜底；以 pending 记录的路径为准校验。
            pending = self._take_pending(file_item, file_path)
            if pending is None:
                return result
            if file_path is None:
                file_path = pending.get("file_path")
            meta, info = result if isinstance(result, tuple) and len(result) == 2 else (None, None)
            # 宿主遇到数据源故障/预算耗尽时不会回落标签，而是延后自动重试。
            # 此时绝不能抢跑 AI（会把一次抖动放大成一批错配），原样返回交给宿主。
            recognition = (
                (getattr(info, "raw_data", None) or {}).get("recognition") or {}
                if info is not None
                else {}
            )
            if str(recognition.get("status") or "") in {"service_error", "budget_exhausted"}:
                self._record(
                    pending["directory"],
                    "等待重试",
                    f"宿主识别返回 {recognition.get('status')}，交由 MP 自动重试",
                )
                self._conclude_dir(
                    pending["directory"],
                    f"宿主识别返回 {recognition.get('status')}，等待自动重试",
                )
                return result
            # 元数据补全：即使原生识别已拿到 MB 身份，也先补 CAA 封面/年份/碟号，
            # 因此必须放在下面 _has_mb_identity 提前返回之前。
            if meta is not None:
                try:
                    enrich_updates = self._enrich_directory(
                        pending["gate"],
                        pending["directory"],
                        meta,
                        info,
                        file_path=pending.get("file_path"),
                    )
                    if enrich_updates:
                        ai_stage.apply_updates(meta, info, enrich_updates)
                        # 后续 AI 失败分支会回退到 pending["local_ctx"]，
                        # 必须把补全结果同步进去；单曲路径 info 为 None 时，
                        # 仍对原始 local_tags 的 meta/info 补一次，避免回退丢字段。
                        if info is not None:
                            pending["local_ctx"] = (meta, info)
                        else:
                            fallback_meta, fallback_info = pending["local_ctx"]
                            ai_stage.apply_updates(fallback_meta, fallback_info, enrich_updates)
                            pending["local_ctx"] = (fallback_meta, fallback_info)
                except Exception as error:
                    logger.warning(
                        f"【音乐整理优化】元数据补全异常，保留原样"
                        f"（{error.__class__.__name__}）：{error}"
                    )
            if self._has_mb_identity(meta) or self._has_mb_identity(info):
                # 逐首调用；明细降为 DEBUG，INFO 只留每目录一条结论。
                self._log_dir_once(
                    pending["directory"],
                    "online_ok",
                    f"【音乐整理优化】在线识别已获得身份，保留：{pending['directory']}",
                    level="debug",
                )
                self._conclude_dir(
                    pending["directory"],
                    f"命中 MB（{self._identity_code(meta, info)}）",
                )
                return result
            if not self._ai_enabled:
                self._record(pending["directory"], "AI失败", "AI 未启用，已放行")
                self._conclude_dir(pending["directory"], "AI 未启用，回落标签")
                return pending["local_ctx"]

            landing, failure = self._run_ai_landing(
                pending, meta, info, seed_candidates=self._candidates_from_recognition(info)
            )
            if landing is None or not landing.applied:
                reason = failure or "AI 未产生可用身份"
                self._record(pending["directory"], "AI失败", reason + "，已放行")
                # 同一目录只打一条 INFO：这是正常放行结果，不是警告。
                self._log_dir_once(
                    pending["directory"],
                    "ai_fail",
                    f"【音乐整理优化】AI 筛选失败：{reason}，已放行",
                )
                self._conclude_dir(pending["directory"], f"AI 失败已放行（{reason}）")
                return pending["local_ctx"]

            # 单曲（discard_shared_identity=False）时宿主 _recognize_music_batch_file
            # 只返回 meta、info 为 None；必须用修正后的 meta 重建 MusicInfo，
            # 否则命名/预览仍会拿到旧的 local_tags 对象。
            meta, info = ai_stage.land_updates(
                meta,
                info,
                landing.updates,
                info_factory=lambda value: self._music_info_from_meta(owner, value),
            )
            if info is not None:
                try:
                    info.raw_data["recognition"] = {
                        "status": "musicbrainz",
                        "source": "musictagguard",
                        "confidence": landing.confidence,
                    }
                    # 收口处（_finalize_music_group_context）会再次套用本地标签
                    # 专辑证据；把落地字段保存在 raw_data，供第三补丁点重放。
                    info.raw_data["musictagguard"] = {
                        "updates": dict(landing.updates),
                        "source": "musictagguard",
                        "confidence": landing.confidence,
                    }
                except Exception:
                    pass
            target = landing.updates.get("media_id") or landing.updates.get("album") or ""
            adopt = (getattr(landing, "adopt_reason", "") or "").strip()
            action, how = self._adopt_kind(adopt, bool(getattr(landing, "hinted", False)))
            # 落地文案（如「写入 MusicBrainz 身份并对齐曲目」）恒非空，
            # 采用来源（唯一候选/分数领先/LLM）与候选过程都在 format_landing_detail 内拼接。
            detail = ai_stage.format_landing_detail(landing, target)
            self._record(pending["directory"], action, detail)
            self._log_dir_once(
                pending["directory"],
                "ai_ok",
                f"【音乐整理优化】{how}：{target}（{landing.path}，"
                f"置信度 {landing.confidence:.2f}）",
            )
            self._conclude_dir(
                pending["directory"],
                f"{how}（{landing.path}，置信度 {landing.confidence:.2f}，"
                f"目标 {target}）",
            )
            if landing.evidence:
                self._log_dir_once(
                    pending["directory"],
                    "ai_evidence",
                    f"【音乐整理优化】AI 别名证据：{landing.evidence}",
                    level="debug",
                )
            return meta, info
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】识别后处理异常，按原生结果放行"
                f"（{error.__class__.__name__}）：{error}"
            )
            if pending is not None:
                return pending["local_ctx"]
            return result

    @staticmethod
    def _adopt_kind(adopt_reason: str, hinted: bool = False) -> tuple:
        """按是否调用过 LLM 归类：唯一候选/分数领先=直采，其余=AI采集。"""
        return ai_stage.adopt_kind(adopt_reason, hinted)

    @staticmethod
    def _music_info_from_meta(owner: Any, meta: Any) -> Any:
        """按宿主能力从修正后的 meta 重建 MusicInfo（缺失时退回宿主模型）。"""
        if meta is None:
            return None
        builder = getattr(owner, "_music_info_from_meta", None)
        if callable(builder):
            return builder(meta)
        from app.domain.context import MusicInfo  # type: ignore

        return MusicInfo.from_meta(meta)

    @staticmethod
    def _musictagguard_marker(info: Any) -> Optional[Dict[str, Any]]:
        """取本次 AI 落地标记（存在 raw_data 中，可随 deepcopy 保留）。"""
        if info is None:
            return None
        raw = getattr(info, "raw_data", None)
        if not isinstance(raw, dict):
            return None
        marker = raw.get("musictagguard")
        if isinstance(marker, dict) and marker.get("updates"):
            return marker
        return None

    # ------------------------------------------------------------------ #
    # 补丁入口三：分组收口（防止本地标签证据覆盖 AI 修正）
    # ------------------------------------------------------------------ #
    def _patched_finalize(self, orig: Any, *args: Any, **kwargs: Any) -> Any:
        """
        在宿主 ``_finalize_music_group_context`` 前后重放 AI 落地字段。

        宿主收口会先套用本地标签的专辑证据，再同步 meta 与 info；若 AI 修正
        发生在识别阶段，这些本地证据会把 album/album_artist 改回旧值。
        """
        marker: Optional[Dict[str, Any]] = None
        try:
            meta = args[3] if len(args) > 3 else kwargs.get("meta")
            info = args[4] if len(args) > 4 else kwargs.get("info")
            marker = self._musictagguard_marker(info)
            if marker is not None and meta is not None and info is not None:
                # 先写一次，让宿主规范名层能按 artist_ids 直查。
                ai_stage.apply_updates(meta, info, marker.get("updates") or {})
        except Exception as error:
            logger.debug(f"【音乐整理优化】收口前置重放失败：{error}")

        meta, info = orig(*args, **kwargs)
        try:
            # 收口内部可能重建 info 并丢失 raw_data，因此沿用前置捕获的标记。
            marker = marker or self._musictagguard_marker(info)
            if marker is not None and info is not None:
                ai_stage.apply_updates(meta, info, marker.get("updates") or {})
                try:
                    info.raw_data["recognition"] = {
                        "status": "musicbrainz",
                        "source": "musictagguard",
                        "confidence": marker.get("confidence", 0.0),
                    }
                except Exception:
                    pass
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】收口重放 AI 落地字段失败，保留宿主结果"
                f"（{error.__class__.__name__}）：{error}"
            )
        # 宿主用 info.cover_url 作为整理记录的封面；AI 只写了 MB 身份，
        # 这里补一个纯拼接的 CAA 地址，避免记录有身份却显示默认音符图标。
        try:
            if info is not None:
                enrich_stage.fill_cover_url(info, self._music_cover_base())
        except Exception as error:
            logger.debug(f"【音乐整理优化】补写封面地址失败，保留原值：{error}")
        return meta, info

    @staticmethod
    def _music_cover_base() -> Optional[str]:
        """取音乐封面代理地址；未配置或读取失败时返回 None（由拼接方回落默认）。"""
        try:
            from app.runtime.settings import get_runtime_setting  # type: ignore

            return str(get_runtime_setting("MUSIC_COVER_PROXY") or "").strip() or None
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # 目录判定
    # ------------------------------------------------------------------ #
    def _judge_cached(self, directory: Path) -> GateResult:
        """同一目录内容只判定一次（目录摘要变化时重新判定）。"""
        key = gate_cache_key(directory)
        cached = self._gate_cache.get(key)
        if cached is not None:
            return cached
        result = judge_directory(directory)
        with self._lock:
            if len(self._gate_cache) >= _GATE_CACHE_LIMIT:
                self._gate_cache.clear()
            self._gate_cache[key] = result
        logger.debug(f"【音乐整理优化】目录判定：{directory} → {result.summary()}")
        return result

    @staticmethod
    def _gate_notice_text(gate: GateResult) -> str:
        """闸门缺失项通知正文。"""
        lines = [f"目录：{gate.directory}", f"结论：{gate.summary()}"]
        if gate.missing:
            lines.append(f"缺失项：{', '.join(str(item) for item in gate.missing)}")
        lines.append("已先跳过 local_tags，尝试原生专辑识别。")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # 元数据补全（封面 / 年份 / 碟号）
    # ------------------------------------------------------------------ #
    def _build_enricher(self) -> Enricher:
        """按当前配置组装注入式 Enricher。"""
        return Enricher(
            fetch_json=self._http_json,
            fetch_album_detail=self._fetch_album,
            search_music=self._search_douban_music,
            ask_llm=self._ask_llm,
            aliases=self._alias_names_for,
            cache=self._enrich_cache,
            timeout=self._enrich_timeout,
            min_track_match=self._enrich_min_track_match,
            ai_min_confidence=self._enrich_ai_min_confidence,
            sources=self._enrich_sources,
        )

    @staticmethod
    def _proxy_config() -> Any:
        """取宿主运行时代理配置（与 MusicBrainz 模块使用同一来源）。"""
        try:
            from app.runtime.settings import get_runtime_setting  # type: ignore

            return get_runtime_setting("PROXY") or None
        except Exception:
            return None

    def _http_json(self, url: str) -> Any:
        """GET JSON（MusicBrainz / TheAudioDB）：先直连，再走宿主代理；失败返回 None。"""
        headers = {"User-Agent": _MB_USER_AGENT, "Accept": "application/json"}
        proxies = self._proxy_config()
        attempts: List[Any] = [None]
        if proxies:
            attempts.append(proxies)
        for proxy in attempts:
            try:
                import requests  # type: ignore

                response = requests.get(
                    url, headers=headers, timeout=self._enrich_timeout, proxies=proxy
                )
                if response.status_code == 200:
                    return response.json()
            except Exception:
                pass
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=self._enrich_timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            return None

    @staticmethod
    def _search_douban_music(query: str) -> List[Any]:
        """按专辑+艺人检索豆瓣音乐专辑（失败返回空）。"""
        if not query:
            return []
        try:
            from app.chain.media import MediaChain  # type: ignore
            from app.schemas.types import MUSIC_ENTITY_ALBUM, MediaSource  # type: ignore

            return list(MediaChain().search_music(
                query,
                limit=5,
                media_source={MediaSource.DoubanMusic},
                music_types={MUSIC_ENTITY_ALBUM},
            ) or [])
        except Exception as error:
            logger.warning(f"【音乐整理优化】豆瓣音乐搜索失败（{error.__class__.__name__}）：{error}")
            return []

    def _enrich_directory(
        self,
        gate: GateResult,
        directory: Path,
        meta: Any,
        info: Any,
        *,
        file_path: Any = None,
    ) -> Dict[str, Any]:
        """触发条件满足时补全缺失元数据；只返回需要写入的字段，失败返回空。"""
        try:
            if not enrich_stage.needs_enrichment(gate, self._enrich_enabled):
                return {}
            path = Path(str(directory))
            result = enrich_stage.enrich_directory(
                gate,
                path,
                meta,
                info,
                enabled=True,
                enricher_factory=self._build_enricher,
            )
            if result is None or not result.updates:
                return {}

            file_path = file_path or getattr(meta, "path", None) or getattr(info, "path", None)
            file_name = Path(str(file_path)).name if file_path else None
            file_facts = None
            if file_name:
                for item in gate.files:
                    if Path(item.path).name == file_name:
                        file_facts = item
                        break
            updates = select_updates(
                result.updates,
                meta,
                info,
                file_name=file_name,
                file_facts=file_facts,
                cover_ok=gate.cover_ok,
            )
            if not updates:
                return {}

            fields = ", ".join(sorted(key for key in updates if key != "disc_numbers"))
            detail = f"{fields} 来自 {result.source}"
            if result.evidence:
                detail += f"（{result.evidence}）"
            logger.debug(f"【音乐整理优化】元数据补全：{detail}；目录 {path}")
            if self._dry_run:
                self._record(path, "补全", "dry-run，仅记录：" + detail)
                return {}
            self._record(path, "补全", detail)
            return updates
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】元数据补全流程异常，保留原样"
                f"（{error.__class__.__name__}）：{error}"
            )
            return {}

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
        key = gate_cache_key(directory)
        stage = self._ai_cache.get(key)
        if stage is None:
            directory_facts = self._directory_facts(gate)
            candidates, hint = self._collect_candidates(gate, seed=seed_candidates)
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
                self._ai_cache[key] = stage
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

    @staticmethod
    def _candidates_from_recognition(info: Any) -> List["ai_stage.Candidate"]:
        """把宿主识别返回的候选（ambiguous/below_threshold）转成 AI 候选。

        宿主在「多个发行版本分差 ≤5」和「低于阈值」时会带回候选列表，
        其中 ``score`` 是宿主自己的 0-100 打分；这里只做形态转换，
        不改动校验规则，最终仍由 AI 阶段的曲目/时长/别名校验决定。
        """
        if info is None:
            return []
        raw = getattr(info, "raw_data", None)
        recognition = (raw or {}).get("recognition") if isinstance(raw, dict) else None
        if not isinstance(recognition, dict):
            return []
        candidates: List["ai_stage.Candidate"] = []
        for item in recognition.get("candidates") or []:
            if not isinstance(item, dict):
                continue
            rgid = str(item.get("album_id") or item.get("release_id") or "").strip()
            if not rgid:
                continue
            score = item.get("score")
            try:
                score_value = float(score) if score is not None else None
            except (TypeError, ValueError):
                score_value = None
            candidates.append(
                ai_stage.Candidate(
                    rgid=rgid,
                    title=item.get("title"),
                    artist=item.get("artist"),
                    year=item.get("year"),
                    source=f"宿主候选(score={score})" if score is not None else "宿主候选",
                    score=score_value,
                )
            )
        return candidates

    def _mb_is_unavailable(self) -> bool:
        """当前线程内 MusicBrainz 是否已判定不可用（503/繁忙/超时）。"""
        return bool(getattr(self._mb_state, "unavailable", False))

    def _mb_mark_unavailable(self) -> None:
        self._mb_state.unavailable = True

    def _ai_query_hint(self, gate: GateResult) -> Optional[tuple[str, str]]:
        """首轮检索 0 候选时，让 AI 清洗专辑名/艺人名，供第二轮检索。"""
        if not self._ai_enabled:
            return None
        facts = self._directory_facts(gate)
        prompt = ai_stage.build_query_hint_prompt(facts)
        try:
            reply = self._ask_llm(prompt, min(self._ai_timeout, 30.0))
        except Exception as error:
            logger.warning(f"【音乐整理优化】AI 清洗查询词失败：{error.__class__.__name__}: {error}")
            return None
        hint = ai_stage.parse_query_hint(reply)
        if hint:
            logger.info(
                f"【音乐整理优化】首轮 0 候选，AI 清洗为：专辑「{hint[0]}」艺人「{hint[1] or '-'}」"
            )
        return hint

    def _collect_candidates(
        self, gate: GateResult, seed: Optional[List["ai_stage.Candidate"]] = None
    ) -> Tuple[List[ai_stage.Candidate], Optional[tuple]]:
        """
        收集候选（合并去重，最多 8 个），并返回首轮 0 候选时的 AI 清洗结果。

        :return: ``(candidates, hint)``；hint 为 ``(清洗专辑名, 清洗艺人名)``，
                 未触发清洗时为 None（仅供判定记录展示，不参与判定）。

        1. 宿主打分过但未采用的候选（seed）排最前，避免重复搜索；
        2. 只用专辑名调 MediaChain().search_music；
        3. 单曲目录再用曲名调一次；
        4. MusicBrainz WS ``releasegroup:"<album>"`` 补充；
        5. 绝不把可疑韩文/假名艺人拼进查询词。
        """
        album = (gate.album or "").strip()
        title = ""
        self._mb_state.unavailable = False
        if gate.track_count == 1 and gate.files:
            title = (gate.files[0].title or "").strip()

        queries = ai_stage.search_queries(
            album, title, is_single=gate.track_count == 1
        )

        candidates: List[ai_stage.Candidate] = []
        hint: Optional[tuple] = None
        seen: set = set()

        def add(item: ai_stage.Candidate) -> None:
            key = item.rgid or f"{item.title}|{item.artist}"
            if key in seen:
                return
            seen.add(key)
            candidates.append(item)

        for item in seed or []:
            add(item)

        for query in queries:
            for item in self._search_music_candidates(query):
                add(item)
        if album:
            for query in queries[:2]:
                for item in self._mb_ws_releasegroup_candidates(query):
                    add(item)

        # 首轮 0 候选：可能是标签带了版本前缀/格式说明。让 AI 只做命名清洗，
        # 再用清洗后的专辑名检索一次；MB 本身不可用（503/繁忙）时不做这一步。
        if not candidates and not self._mb_is_unavailable():
            hint = self._ai_query_hint(gate)
            if hint:
                cleaned_album, cleaned_artist = hint
                # 与首轮查询词去重，避免清洗结果与原名相同时又打一遍同样的请求
                existing = {ai_stage._text_key(q) for q in queries}
                retry_queries = ai_stage.search_queries(
                    cleaned_album, title, is_single=gate.track_count == 1
                )
                if cleaned_artist:
                    retry_queries.append(f"{cleaned_album} {cleaned_artist}")
                for query in retry_queries:
                    if ai_stage._text_key(query) in existing:
                        continue
                    existing.add(ai_stage._text_key(query))
                    for item in self._search_music_candidates(query):
                        add(item)
                # MB 直查：带清洗后的艺人一起检索，不再退回纯专辑名
                # （纯专辑名首轮已经试过了，重复一次只会浪费请求并命中同名干扰项）。
                same_album = ai_stage._text_key(cleaned_album) == ai_stage._text_key(album)
                same_artist = ai_stage._text_key(cleaned_artist) == ai_stage._text_key(
                    gate.album_artist or ""
                )
                if cleaned_album and not (same_album and (same_artist or not cleaned_artist)):
                    for item in self._mb_ws_releasegroup_candidates(
                        cleaned_album, cleaned_artist
                    ):
                        add(item)

        # WS 搜索结果常缺曲目数/总时长，预校验会因此淘汰正确候选。
        # 按「标题相关度」补详情：繁简归一后互为子串的优先，其次按相似度；
        # 正确候选的标题可能是另一种语言，按原始相似度排序会被截断漏掉。
        if gate.track_count == 1 and gate.files:
            target_title = gate.files[0].title or gate.album
        else:
            target_title = gate.album

        def _related_rank(item: "ai_stage.Candidate") -> float:
            left = ai_stage._to_simplified(item.title or "")
            right = ai_stage._to_simplified(target_title or "")
            if left and right and (left in right or right in left):
                return 0.0
            return 1.0 - ai_stage._title_similar(left, right)

        filled = 0
        for item in sorted(candidates, key=_related_rank):
            if item.track_count is not None and item.duration is not None:
                continue
            if filled >= 8:
                break
            detail = self._fetch_album(item.rgid)
            if detail is None:
                continue
            item.track_count = detail.track_count or item.track_count
            item.duration = detail.duration or item.duration
            filled += 1
            # MB 约 1 req/s：连续补详情会被 busy 拒绝，留出间隔
            time.sleep(0.2)

        # 只保留数量：逐条 rgid 对日常排障没有增量信息，降为 DEBUG。
        logger.info(f"【音乐整理优化】AI 候选 {len(candidates)} 个")
        logger.debug(
            "【音乐整理优化】AI 候选明细：%s",
            ", ".join(item.rgid for item in candidates[:8]),
        )
        return candidates[:8], hint

    @staticmethod
    def _search_music_candidates(query: str) -> List[ai_stage.Candidate]:
        """用 MediaChain().search_music 按单个查询词检索候选。"""
        if not query:
            return []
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
                candidate = ai_stage.Candidate(
                    rgid=str(rgid),
                    title=getattr(item, "album", None) or getattr(item, "title", None),
                    artist=artist,
                    year=getattr(item, "year", None),
                    track_count=getattr(item, "total_tracks", None),
                    duration=getattr(item, "duration", None),
                    source="MediaChain",
                    aliases=list(getattr(item, "artist_aliases", None) or [])[:8],
                )
                candidates.append(candidate)
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】MediaChain 搜索失败，改用 MusicBrainz WS"
                f"（{error.__class__.__name__}）：{error}"
            )
        return candidates

    def _mb_ws_releasegroup_candidates(
        self, album: str, artist: Optional[str] = None
    ) -> List[ai_stage.Candidate]:
        """MusicBrainz WS release-group 查询。

        传入 ``artist`` 时按「专辑名 + 艺人」联合检索（``LILAC`` + ``IU`` 这类
        通用专辑名必须带艺人，否则会被同名专辑占满）；不传时只按专辑名。
        """
        if not album:
            return []
        escaped = album.replace("\\", "\\\\").replace('"', '\\"')
        query = f'releasegroup:"{escaped}"'
        artist_text = (artist or "").strip()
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
        for root in _MB_WS_ROOTS:
            try:
                candidate_url = url.replace(_MB_WS_ROOT, root, 1)
                request = urllib.request.Request(
                    candidate_url, headers={"User-Agent": _MB_USER_AGENT}
                )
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
        for attempt in range(2):
            for root in _MB_WS_ROOTS:
                url = f"{root}{path}"
                try:
                    request = urllib.request.Request(
                        url, headers={"User-Agent": _MB_USER_AGENT}
                    )
                    with urllib.request.urlopen(request, timeout=12) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("error"):
                        time.sleep(1.0)
                        continue
                    if payload:
                        return payload
                except Exception:
                    continue
            time.sleep(1.0)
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
    def _record(self, directory: Path | str, action: str, detail: str) -> None:
        """更新统计与最近记录。"""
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
            elif action == "在线优先":
                self._state["online_first_count"] = int(self._state.get("online_first_count", 0)) + 1
            elif action == "在线优先(dry-run)":
                self._state["online_first_dry_count"] = int(
                    self._state.get("online_first_dry_count", 0)
                ) + 1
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

    def _notify(self, title: str, text: str) -> bool:
        """经插件基类发 MP 原生通知；失败只记日志并返回 False。"""
        if not self._notify_enabled:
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
            "online_first_count": 0,
            "online_first_dry_count": 0,
            "auto_pick_count": 0,
            "ai_pick_count": 0,
            # 0.7.4 及以前的 LLM 选中计数，保留仅用于升级迁移，不再展示
            "ai_success": 0,
            "ai_failed": 0,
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

        def text_field(model: str, label: str, hint: str) -> Dict[str, Any]:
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
                            "音乐整理的「无 MusicBrainz 身份」决策插件。默认行为：先校验封面/元数据，"
                            "不通过才交宿主在线识别，再 AI，最后回落标签。\n"
                            "开启「在线优先」后：无身份时不再区分标签是否完整，先做艺人名最小清洗，"
                            "再交宿主在线识别；分数达标直接用（不调 AI），仅低于阈值/未命中/歧义才交 AI，"
                            "AI 仍失败才回落本地标签。单曲目录默认豁免。\n"
                            "• 只写入内存 meta/info，不修改、不移动、不删除任何音频文件。\n"
                            "• AI 超时/异常/校验不通过一律放行，执行原始 local_tags，不做任何修改。\n"
                            "• 先开 dry_run 观察一轮再正式启用。\n"
                            "• move 模式下身份修正可能影响做种目录，请自行评估。"
                        ),
                    },
                }],
            }],
        }]
        rows.append(switch("enabled", "启用插件", "总开关；必须为开启且源码指纹匹配才打补丁"))
        rows.append(switch(
            "prefer_online",
            "在线优先（无身份时先在线识别）",
            "默认关闭。开启后：无身份的音乐不再直接使用完整标签，先交宿主在线识别；"
            "未命中再交 AI，仍失败才回落本地标签。单曲默认豁免",
        ))
        rows.append(switch(
            "normalize_before_online",
            "识别前归一化艺人名",
            "默认开启。只清洗括号注解串/多艺人串/可唯一确认的规范名，用于提高在线打分；"
            "不改标签、不改最终显示名（仅在「在线优先」开启时生效）",
        ))
        rows.append(switch(
            "single_track_exempt",
            "单曲目录不参与在线优先",
            "默认开启。单音轨目录仍按本地标签整理，避免单曲被在线改名",
        ))
        rows.append(switch("dry_run", "dry-run（只记录）", "默认开启；只判定与记录，不改变整理行为"))
        rows.append(switch("ai_enabled", "启用 AI 阶段", "闸门不通过且原生识别无身份时调用 LLM"))
        rows.append(number("ai_timeout_seconds", "AI 超时（秒）", "超时直接放行", "1"))
        rows.append(number("min_confidence", "最低置信度", "低于该值视为 AI 失败并放行", "0.05"))
        rows.append(switch(
            "enrich_missing_metadata",
            "补全缺失元数据",
            "非 MusicBrainz 命中时按来源顺序补封面/年份/总碟数/碟号，只补空不覆盖（默认开）",
        ))
        rows.append(text_field(
            "enrich_sources",
            "补全来源顺序",
            "逗号分隔：musicbrainz,doubanmusic,theaudiodb（默认前两个；TheAudioDB 可选放最后）",
        ))
        rows.append(number(
            "enrich_timeout_seconds",
            "补全超时（秒）",
            "单次网络请求超时，范围 3-60（默认 12）",
            "1",
        ))
        rows.append(number(
            "enrich_min_track_match",
            "补全最低曲目匹配",
            "曲目数匹配比例门槛，低于该值不采纳候选（默认 0.7）",
            "0.05",
        ))
        rows.append(number(
            "enrich_ai_min_confidence",
            "补全 AI 最低置信度",
            "候选并列时 AI 裁决的最低置信度（默认 0.5）",
            "0.05",
        ))
        rows.append(switch("notify", "发送通知", "按目录聚合，每类事件最多一条"))
        defaults = {
            "enabled": False,
            "prefer_online": False,
            "normalize_before_online": True,
            "single_track_exempt": True,
            "dry_run": True,
            "ai_enabled": True,
            "ai_timeout_seconds": 60,
            "min_confidence": 0.75,
            "enrich_missing_metadata": True,
            "enrich_sources": "musicbrainz,doubanmusic",
            "enrich_timeout_seconds": 12,
            "enrich_min_track_match": 0.7,
            "enrich_ai_min_confidence": 0.5,
            "notify": True,
        }
        return [{"component": "VForm", "content": rows}], defaults

    def get_page(self) -> List[Dict[str, Any]]:
        """详情页：启用状态、指纹状态、统计与最近 20 条记录。"""
        state = getattr(self, "_state", None)
        state = state if isinstance(state, dict) else self._empty_state()
        fingerprint_state = getattr(self, "_fingerprint_state", "unknown")
        patch_active = bool(getattr(self, "_patch_active", False))
        fingerprint_text = {
            "matched": "匹配（闸门已启用）" if patch_active else "匹配（闸门未启用）",
            "mismatch": "不匹配（闸门未启用）",
            "error": "校验异常（闸门未启用）",
            "hook": "钩子模式（已启用）" if patch_active else "钩子模式（未启用）",
            "unknown": "未知",
        }.get(fingerprint_state, fingerprint_state)

        stats = [
            ("放行", state.get("pass_count", 0)),
            ("拦截", state.get("block_count", 0)),
            ("直采", state.get("auto_pick_count", 0)),
            ("AI采集", state.get("ai_pick_count", 0)),
            ("AI失败", state.get("ai_failed", 0)),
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
                                {"component": "div", "props": {"class": "text-h6"}, "text": str(value)},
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
                    {"component": "div", "text": f"源码指纹：{fingerprint_text}"},
                    {"component": "div", "text": f"dry-run：{'是' if getattr(self, '_dry_run', True) else '否'}"},
                    {"component": "div", "text": f"AI：{'启用' if getattr(self, '_ai_enabled', True) else '关闭'}（超时 {getattr(self, '_ai_timeout', 30):g}s，置信度 ≥ {getattr(self, '_min_confidence', 0.75):g}）"},
                    {"component": "div", "text": f"元数据补全：{'开' if getattr(self, '_enrich_enabled', True) else '关'}（来源 {','.join(getattr(self, '_enrich_sources', ['musicbrainz', 'doubanmusic']))}，超时 {getattr(self, '_enrich_timeout', 12):g}s）"},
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
        """清空最近记录与计数统计；保留指纹通知去重等必要状态（幂等）。"""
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
            "description": "清空最近记录与计数，保留源码指纹状态",
        }]

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """无远程命令。"""
        return None
