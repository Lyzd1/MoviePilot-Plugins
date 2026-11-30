# -*- coding: utf-8 -*-
"""
MusicTagGuard —— MoviePilot 音乐整理「无 MusicBrainz 身份」准入闸门。

思路
====
宿主在音乐整理时，若文件没有 MusicBrainz 身份、但本地标签「看起来可用」，
会直接走 ``_local_music_context`` 的 ``local_tags`` 快速通道。本插件在不改
宿主任何文件的前提下 monkeypatch 该函数：

1. 先照常执行原生逻辑，仅在「即将返回 local_tags 结果」时接管；
2. 对当前文件所在目录（不递归）做封面 / 元数据 / 艺人合规判定；
3. 不通过时返回 ``None``，让宿主原生的专辑目录识别先跑一次；
4. 原生识别仍没有身份，再调用 MP 已配置的 LLM 从 MusicBrainz 候选里选身份，
   只写入内存 meta/info（``media_source=musicbrainz``），**不写任何音频文件**；
5. AI 超时、异常、输出不可解析、校验不通过 → 一律放行并执行原始 local_tags，
   不做任何修改。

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

from . import ai as ai_stage
from . import canonical
from . import enrich as enrich_stage
from . import shared_aliases
from .enrich import Enricher, select_updates
from .gate import (
    GateResult,
    apply_artist_normalization,
    artist_normalization_enabled,
    decision_for_gate,
    gate_cache_key,
    is_collective_artist,
    judge_directory,
    now_text,
    split_artist_field,
)
from .fingerprint import UNVERIFIED_HASH, load_expected, verify_fingerprints

_RECENT_LIMIT = 20
_GATE_CACHE_LIMIT = 256
_PENDING_LIMIT = 64

# 当前生效的插件实例；补丁闭包通过它找到最新实例，避免插件重载后持有旧 self。
_ACTIVE: Optional["MusicTagGuard"] = None

_MB_WS_ROOT = "https://musicbrainz.org/ws/2"
#: 主站 503/超时时自动尝试 beta（同一 WS 接口，数据略有延迟）
_MB_WS_ROOTS = ("https://musicbrainz.org/ws/2", "https://beta.musicbrainz.org/ws/2")
_MB_USER_AGENT = "MusicTagGuard/0.3.0 ( https://github.com/Lyzd1/MoviePilot-Plugins )"


class MusicTagGuard(_PluginBase):
    """音乐整理准入闸门：本地标签判定 + LLM 身份补齐（只改内存）。"""

    plugin_name = "音乐整理优化"
    plugin_desc = (
        "音乐整理走本地标签前加一道准入闸门：封面/元数据/艺人合规校验，"
        "不合规时调用已配置的 LLM 从 MusicBrainz 候选补齐身份；"
        "并在所有整理通道把艺人统一为 MusicBrainz 规范名；只改内存，不写源文件"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.4.5"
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
        self._ai_timeout = 30.0
        self._min_confidence = 0.75
        self._notify_enabled = True
        self._normalize_artist = True
        self._canonical_artist = True
        self._canonical_all = False
        self._artist_name_policy = "zh_then_latin"
        self._alias_mb_budget = shared_aliases.DEFAULT_MB_BUDGET
        self._enrich_enabled = True
        self._enrich_sources = ["musicbrainz", "doubanmusic"]
        self._enrich_timeout = 12.0
        self._enrich_min_track_match = 0.7
        self._enrich_ai_min_confidence = 0.5

        self._patch_active = False
        self._entry_dirs: set = set()
        self._watchdog_stop = threading.Event()
        self._fingerprint_state = "unknown"
        self._fingerprint_detail = ""

        self._lock = threading.Lock()
        self._state: Dict[str, Any] = self._empty_state()

        self._gate_cache: Dict[str, GateResult] = {}
        self._ai_cache: Dict[str, ai_stage.AIStageResult] = {}
        self._enrich_cache: Dict[str, Optional[enrich_stage.EnrichResult]] = {}
        self._pending: Dict[Any, Dict[str, Any]] = {}
        self._notified: set = set()

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """读取配置、恢复状态，并在源码指纹匹配时安装补丁。"""
        config = config or {}
        self._enabled = self._parse_bool(config.get("enabled"), False)
        self._dry_run = self._parse_bool(config.get("dry_run"), True)
        self._ai_enabled = self._parse_bool(config.get("ai_enabled"), True)
        self._notify_enabled = self._parse_bool(config.get("notify"), True)
        self._ai_timeout = self._parse_float(config.get("ai_timeout_seconds"), 30.0, 3.0, 300.0)
        self._min_confidence = self._parse_float(config.get("min_confidence"), 0.75, 0.0, 1.0)
        self._normalize_artist = self._parse_bool(config.get("normalize_artist"), True)
        self._canonical_artist = self._parse_bool(config.get("canonical_artist"), True)
        self._canonical_all = self._parse_bool(config.get("canonical_all_channels"), True)
        policy = str(config.get("artist_name_fallback") or "zh_then_latin").strip().casefold()
        self._artist_name_policy = (
            policy if policy in {"zh_then_latin", "latin_then_zh", "none"} else "zh_then_latin"
        )
        self._alias_mb_budget = int(
            self._parse_float(
                config.get("alias_mb_budget"),
                shared_aliases.DEFAULT_MB_BUDGET,
                0,
                1000,
            )
        )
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
        self._init_alias_store()

        self._state = self._load_state()
        self._gate_cache.clear()
        self._ai_cache.clear()
        self._enrich_cache.clear()
        self._pending.clear()
        self._notified.clear()
        self._patch_active = False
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

        try:
            if self._install_patch():
                _ACTIVE = self
                # 宿主模块上的实例指针是包装函数唯一读取来源（reload 后仍有效）。
                from app.chain.transfer import music as _music_module  # type: ignore
                _music_module._musictagguard_active = self
                self._patch_active = True
                logger.info("【音乐整理优化】闸门已启用 (源码指纹匹配)")
                self._start_watchdog()
            else:
                if _ACTIVE is self:
                    _ACTIVE = None
                logger.warning("【音乐整理优化】源码指纹不匹配，闸门未启用")
        except Exception as error:  # 任何失败都不得影响 MP 启动
            if _ACTIVE is self:
                _ACTIVE = None
            self._patch_active = False
            self._fingerprint_state = "error"
            self._fingerprint_detail = f"{error.__class__.__name__}: {error}"
            logger.warning(f"【音乐整理优化】安装补丁失败，闸门未启用：{error}")
            self._notify_once(
                "error",
                "MusicTagGuard：闸门未启用",
                f"安装补丁失败（{type(error).__name__}: {error}），已保持 MP 原生行为。",
            )

        self._persist_state()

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
        self._patch_active = False
        self._pending.clear()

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
                    if not getattr(current, "__musictagguard__", False):
                        logger.warning("【音乐整理优化】检测到补丁丢失，自动重新安装")
                        if self._install_patch():
                            music_module._musictagguard_active = self
                            self._record(Path("/"), "补丁恢复", "监测到宿主模块重置，已自动重装")
                            logger.info("【音乐整理优化】补丁已自动恢复")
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

    # ------------------------------------------------------------------ #
    # 共享别名库
    # ------------------------------------------------------------------ #
    def _init_alias_store(self) -> None:
        """配置共享别名库路径与 MB 预算，并做一次旧版 JSON 幂等迁移。"""
        try:
            shared_aliases.configure(budget=self._alias_mb_budget)
        except Exception as error:
            logger.warning(f"【音乐整理优化】配置别名库失败：{error}")
        try:
            data = None
            try:
                # 旧版 MusicLyricsMulti 的插件 data（若已安装/有权读取）
                from app.db.oper.plugindata import PluginDataOper  # type: ignore

                data = PluginDataOper().get_data("MusicLyricsMulti", "artist_aliases")
            except Exception:
                data = None
            if isinstance(data, dict):
                imported = shared_aliases.migrate_from_lyrics(data)
                if imported:
                    logger.info(f"【音乐整理优化】已迁移旧版别名库记录 {imported} 条")
        except Exception as error:
            logger.debug(f"【音乐整理优化】别名库迁移跳过：{error}")

    @staticmethod
    def _alias_lookup(artist: Any) -> Any:
        """查共享别名库，任何异常都按未命中处理。"""
        try:
            return shared_aliases.lookup(artist)
        except Exception:
            return None

    def _alias_names_for(self, artist: str) -> List[str]:
        """供 AI 候选校验补充别名集合。"""
        record = self._alias_lookup(artist)
        return list(record.all_names()) if record is not None else []

    # ------------------------------------------------------------------ #
    # 补丁安装 / 源码校验
    # ------------------------------------------------------------------ #
    def _install_patch(self) -> bool:
        """校验源码指纹，一致则安装 monkeypatch。"""
        from app.chain.transfer import music as music_module  # type: ignore

        expected = load_expected(Path(__file__).with_name("source.sha256"))
        finalize_unverified = (
            expected.get("_finalize_music_group_context") == UNVERIFIED_HASH
        )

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
            return True
        if finalize_unverified:
            logger.warning(
                "【音乐整理优化】_finalize_music_group_context 指纹尚未生成，"
                "已跳过源码校验并安装统一层；请在 MP 容器内按 README 生成后填入 source.sha256"
            )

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
            if (
                "_finalize_music_group_context" in globals_dict
                and getattr(finalize_wrapper, "__musictagguard__", False)
            ):
                globals_dict["_finalize_music_group_context"] = finalize_wrapper
            patched_globals += 1
        if patched_globals:
            logger.info(f"【音乐整理优化】已同步补丁到 {patched_globals} 个旧模块命名空间")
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
                logger.info(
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
                return local_ctx
            if self._has_mb_identity(meta) or self._has_mb_identity(info):
                return local_ctx

            directory = (
                Path(str(file_path)).parent
                if file_path
                else Path(str(getattr(file_item, "path", ""))).parent
            )
            gate = self._judge_cached(directory)
            alias_note = ""
            if gate.normalized_artists:
                alias_note = self._handle_artist_normalization(directory, gate, meta, info)
            action = decision_for_gate(gate, self._dry_run)
            if action == "pass":
                detail = gate.summary()
                if alias_note:
                    detail += f"；别名归一化：{alias_note}"
                if gate.passed:
                    self._record(directory, "放行", detail)
                else:
                    self._record(directory, "拦截", "dry-run，仅记录：" + detail)
                    self._notify_dir_once(
                        directory,
                        "dryrun",
                        f"MusicTagGuard：闸门不通过（dry-run，仅记录）\n{gate.directory}",
                        self._gate_notice_text(gate),
                    )
                return local_ctx

            self._record(directory, "拦截", gate.summary() + (f"；别名归一化：{alias_note}" if alias_note else ""))
            self._notify_dir_once(
                directory,
                "blocked",
                f"MusicTagGuard：闸门不通过，已尝试识别/AI\n{gate.directory}",
                self._gate_notice_text(gate),
            )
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

    def _remember_pending(
        self,
        file_item: Any,
        file_path: Any,
        directory: Path,
        gate: GateResult,
        local_ctx: Any,
        file_meta: Any,
    ) -> None:
        """记录「已跳过 local_tags」，供原生识别后的 AI 阶段取用。"""
        with self._lock:
            if len(self._pending) >= _PENDING_LIMIT:
                self._pending.clear()
            self._pending[(threading.get_ident(), id(file_item))] = {
                "directory": directory,
                "gate": gate,
                "local_ctx": local_ctx,
                "file_meta": file_meta,
                "file_path": file_path,
                "created": time.time(),
            }

    def _take_pending(self, file_item: Any) -> Optional[Dict[str, Any]]:
        """取出并清除当前文件的 pending 记录。"""
        with self._lock:
            return self._pending.pop((threading.get_ident(), id(file_item)), None)

    # ------------------------------------------------------------------ #
    # 补丁入口二：原生识别之后
    # ------------------------------------------------------------------ #
    def _patched_recognize(self, orig: Any, *args: Any, **kwargs: Any) -> Any:
        """原生识别后再决定：已获身份则保留；仍无身份则进入 AI 阶段。"""
        result = orig(*args, **kwargs)
        pending: Optional[Dict[str, Any]] = None
        try:
            file_item = args[1] if len(args) > 1 else kwargs.get("file_item")
            pending = self._take_pending(file_item)
            if pending is None:
                return result
            meta, info = result if isinstance(result, tuple) and len(result) == 2 else (None, None)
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
                        # 必须把补全后的 meta/info 同步进去，否则补全结果丢失。
                        pending["local_ctx"] = (meta, info)
                except Exception as error:
                    logger.warning(
                        f"【音乐整理优化】元数据补全异常，保留原样"
                        f"（{error.__class__.__name__}）：{error}"
                    )
            if self._has_mb_identity(meta) or self._has_mb_identity(info):
                logger.info(
                    f"【音乐整理优化】原生识别已获得身份，保留："
                    f"{Path(str(pending['file_path'])).name}"
                )
                return result
            if not self._ai_enabled:
                self._record(pending["directory"], "AI失败", "AI 未启用，已放行")
                self._notify_dir_once(
                    pending["directory"],
                    "ai_failed",
                    f"MusicTagGuard：AI 未启用，已放行 local_tags\n{pending['directory']}",
                    "AI 阶段已关闭，保持原始 local_tags 行为，未做任何修改。",
                )
                return pending["local_ctx"]

            landing, failure = self._run_ai_landing(pending, meta, info)
            if landing is None or not landing.applied:
                reason = failure or "AI 未产生可用身份"
                self._record(pending["directory"], "AI失败", reason + "，已放行")
                logger.warning(f"【音乐整理优化】{reason}，已放行：{pending['directory']}")
                self._notify_dir_once(
                    pending["directory"],
                    "ai_failed",
                    f"MusicTagGuard：AI 超时/失败，已放行\n{pending['directory']}",
                    f"原因：{reason}\n已执行原始 local_tags 逻辑，未做任何修改。",
                )
                return pending["local_ctx"]

            ai_stage.apply_updates(meta, info, landing.updates)
            if info is not None:
                try:
                    info.raw_data["recognition"] = {
                        "status": "musicbrainz",
                        "source": "musictagguard",
                        "confidence": landing.confidence,
                    }
                except Exception:
                    pass
            target = landing.updates.get("media_id") or landing.updates.get("album") or ""
            self._record(
                pending["directory"],
                "AI成功",
                f"{landing.path} 路径；置信度 {landing.confidence:.2f}；目标 {target}",
            )
            logger.info(
                f"【音乐整理优化】AI 已修正（{landing.path}，置信度 "
                f"{landing.confidence:.2f}）：{pending['directory']} → {target}"
            )
            if landing.evidence:
                logger.info(f"【音乐整理优化】AI 别名证据：{landing.evidence}")
            self._notify_dir_once(
                pending["directory"],
                "ai_success",
                f"MusicTagGuard：AI 身份已修正（{landing.path}）\n{pending['directory']}",
                (
                    f"置信度：{landing.confidence:.2f}\n"
                    f"目标身份：{target}\n"
                    + (f"AI 别名证据：{landing.evidence}\n" if landing.evidence else "")
                    + f"写入字段：{', '.join(sorted(landing.updates))}\n"
                    "仅写入内存 meta/info，未写任何音频文件。"
                ),
            )
            if self._detect_move_mode(args, kwargs) and info is not None:
                self._notify_dir_once(
                    pending["directory"],
                    "move",
                    f"MusicTagGuard：move 模式风险提示\n{pending['directory']}",
                    "本次整理为 move（移动）模式，身份修正可能影响做种目录的后续校验；"
                    "插件本身不会移动或修改任何文件。",
                )
            return meta, (info if info is not None else pending["local_ctx"][1])
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】识别后处理异常，按原生结果放行"
                f"（{error.__class__.__name__}）：{error}"
            )
            if pending is not None:
                return pending["local_ctx"]
            return result

    # ------------------------------------------------------------------ #
    # 补丁入口三：最终落地（所有整理通道）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _recognition_blocked(info: Any) -> bool:
        """宿主识别是否处于阻断态（失败/被拦截时不做规范名改写）。"""
        raw = getattr(info, "raw_data", None)
        status = ""
        if isinstance(raw, dict):
            recognition = raw.get("recognition") or {}
            if isinstance(recognition, dict):
                status = str(recognition.get("status") or "")
        if not status:
            return False
        try:
            from app.chain.transfer.music import (  # type: ignore
                BLOCKING_MUSIC_RECOGNITION_STATES as states,
            )
        except Exception:
            states = None
        if states:
            try:
                return status in states
            except TypeError:
                pass
        return status.casefold() in ("failed", "blocked")

    @staticmethod
    def _finalize_directory(args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Path:
        """取本次落地文件所在目录（item.path 的父目录）。"""
        item = args[2] if len(args) > 2 else kwargs.get("item")
        path = str(getattr(item, "path", "") or "")
        return Path(path).parent if path else Path("")

    @staticmethod
    def _resolve_by_id_record(mbid: str) -> Any:
        """按 MB artist id 查规范名（共享库缓存 + 网络），异常按未命中。"""
        try:
            return shared_aliases.resolve_by_id(mbid)
        except Exception:
            return None

    @staticmethod
    def _simplify_enabled() -> bool:
        """宿主是否开启「元数据繁转简」。"""
        try:
            from app.sdk.config import settings  # type: ignore

            return bool(getattr(settings, "MUSIC_METADATA_TO_SIMPLIFIED", False))
        except Exception:
            return False

    @staticmethod
    def _simplify_value(value: str) -> str:
        """对艺人字段逐段做繁→简（保留分隔符）；失败原样返回。"""
        try:
            from app.foundation.text import convert  # type: ignore
        except Exception:
            return value
        try:
            pieces: List[str] = []
            for separator, fragment in split_artist_field(value):
                pieces.append(separator + str(convert(fragment, "zh-hans")))
            return "".join(pieces)
        except Exception:
            return value

    def _patched_finalize(self, orig: Any, *args: Any, **kwargs: Any) -> Any:
        """最终落地后统一 artist/album_artist 为 MusicBrainz 规范名。"""
        result = orig(*args, **kwargs)  # 原生异常照常抛出
        try:
            if not self._enabled or not self._canonical_all:
                return result
            if not isinstance(result, tuple) or len(result) != 2:
                return result
            meta, info = result
            if self._recognition_blocked(info):
                return result
            updates = canonical.normalize_artist_fields(
                meta,
                info,
                resolve_by_name=self._alias_lookup,
                resolve_by_id=self._resolve_by_id_record,
                is_collective=is_collective_artist,
                name_policy=self._artist_name_policy,
            )
            if not updates:
                return result

            final_updates = dict(updates)
            if self._simplify_enabled():
                for key, value in updates.items():
                    converted = self._simplify_value(value)
                    if converted and converted != value:
                        final_updates[key] = converted
            ai_stage.apply_updates(meta, info, final_updates)

            directory = self._finalize_directory(args, kwargs)
            mapping = "，".join(f"{key}: {value}" for key, value in final_updates.items())
            key_notified = (str(directory), "canonical")
            with self._lock:
                first_hit = key_notified not in self._notified
                if first_hit:
                    self._notified.add(key_notified)
            if first_hit:
                logger.info(f"【音乐整理优化】规范名统一：{mapping}；目录 {directory}")
            else:
                logger.debug(f"【音乐整理优化】规范名统一（重复目录）：{mapping}；目录 {directory}")
            return result
        except Exception as error:  # 补丁自身绝不改变宿主行为
            logger.warning(
                f"【音乐整理优化】规范名统一异常，保留原值"
                f"（{error.__class__.__name__}）：{error}"
            )
            return result

    # ------------------------------------------------------------------ #
    # 目录判定
    # ------------------------------------------------------------------ #
    def _cache_still_valid(self, cached: GateResult) -> bool:
        """缓存里的规范名映射是否仍然存在于共享库（记录被删则失效重判）。"""
        if not cached.normalized_artists:
            return True
        try:
            for primary in cached.normalized_artists.values():
                if shared_aliases.lookup(primary) is None:
                    logger.info(
                        f"【音乐整理优化】规范名记录已不存在，重新判定目录：{cached.directory}"
                    )
                    return False
        except Exception:
            # 库不可读时不阻塞整理，按缓存继续
            return True
        return True

    def _judge_cached(self, directory: Path) -> GateResult:
        """同一目录内容只判定一次（目录摘要变化、或规范名记录被删时重新判定）。"""
        key = gate_cache_key(directory)
        cached = self._gate_cache.get(key)
        if cached is not None and self._cache_still_valid(cached):
            return cached
        result = judge_directory(directory, display_policy=self._artist_name_policy)
        with self._lock:
            if len(self._gate_cache) >= _GATE_CACHE_LIMIT:
                self._gate_cache.clear()
            self._gate_cache[key] = result
        logger.info(f"【音乐整理优化】目录判定：{directory} → {result.summary()}")
        return result

    @staticmethod
    def _gate_notice_text(gate: GateResult) -> str:
        """闸门缺失项通知正文。"""
        lines = [f"目录：{gate.directory}", f"结论：{gate.summary()}"]
        if gate.missing:
            lines.append(f"缺失项：{', '.join(str(item) for item in gate.missing)}")
        if gate.normalized_artists:
            lines.append("别名归一化：" + "，".join(
                f"{src} → {dst}" for src, dst in gate.normalized_artists.items()
            ))
        lines.append("已先跳过 local_tags，尝试原生专辑识别。")
        return "\n".join(lines)

    def _handle_artist_normalization(
        self,
        directory: Path,
        gate: GateResult,
        meta: Any,
        info: Any,
    ) -> str:
        """记录别名命中，并在非 dry-run 时把内存 artist/album_artist 改为规范名。

        返回首次命中的映射文本（同一目录重复调用返回空串），由调用方并入同一条
        放行/拦截记录，避免 UI 上出现两条“同目录”记录。
        """
        with self._lock:
            first_hit = (str(directory), "alias") not in self._notified
        mapping = "，".join(
            f"{source} → {primary}（{gate.normalization_sources.get(source) or 'shared'}）"
            for source, primary in gate.normalized_artists.items()
        )
        if first_hit:
            logger.info(f"【音乐整理优化】别名归一化：{mapping}；目录 {directory}")
            with self._lock:
                self._state["alias_hits"] = int(self._state.get("alias_hits", 0)) + 1
                self._notified.add((str(directory), "alias"))
                self._persist_state()
        else:
            # 去重只用于日志/计数：同一目录再次整理时仍必须改写内存艺人字段，
            # 否则第二次整理会退回原始（可疑）艺人名，目录分裂成简繁/多语言两份。
            logger.debug(f"【音乐整理优化】别名归一化（重复目录，静默执行）：{mapping}；目录 {directory}")
        if artist_normalization_enabled(
            self._normalize_artist, self._canonical_artist, self._dry_run
        ):
            fields = {
                "artist": getattr(meta, "artist", None) or getattr(info, "artist", None),
                "album_artist": getattr(meta, "album_artist", None)
                or getattr(info, "album_artist", None),
            }
            updates = apply_artist_normalization(fields, gate.normalized_artists)
            if updates:
                ai_stage.apply_updates(meta, info, updates)
                logger.info(
                    f"【音乐整理优化】已改写内存艺人字段：{updates}；目录 {directory}"
                )
        return mapping

    # ------------------------------------------------------------------ #
    # 元数据补全（封面 / 年份 / 碟号）
    # ------------------------------------------------------------------ #
    def _build_enricher(self) -> Enricher:
        """按当前配置组装注入式 Enricher。"""
        return Enricher(
            fetch_json=self._http_json,
            fetch_album_detail=self._fetch_album,
            head_ok=self._http_head_ok,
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

    def _http_head_ok(self, url: str) -> bool:
        """HEAD 检查封面 URL 是否可用（直连优先，失败再走代理，跟随重定向）。"""
        headers = {"User-Agent": _MB_USER_AGENT}
        proxies = self._proxy_config()
        attempts: List[Any] = [None]
        if proxies:
            attempts.append(proxies)
        for proxy in attempts:
            try:
                import requests  # type: ignore

                response = requests.head(
                    url,
                    headers=headers,
                    timeout=8,
                    allow_redirects=True,
                    proxies=proxy,
                )
                if 200 <= int(response.status_code) < 300:
                    return True
            except Exception:
                pass
        try:
            request = urllib.request.Request(url, method="HEAD", headers=headers)
            with urllib.request.urlopen(request, timeout=8) as response:
                return 200 <= int(getattr(response, "status", 0)) < 300
        except Exception:
            return False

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
            logger.info(f"【音乐整理优化】元数据补全：{detail}；目录 {path}")
            if self._dry_run:
                self._record(path, "补全", "dry-run，仅记录：" + detail)
                self._notify_dir_once(
                    path,
                    "enrich",
                    f"MusicTagGuard：可补全元数据（dry-run，仅记录）\n{path}",
                    f"补到字段：{fields}\n来源：{result.source}\n"
                    + (f"证据：{result.evidence}\n" if result.evidence else "")
                    + "dry-run 下不写入内存，仅记录。",
                )
                return {}
            self._record(path, "补全", detail)
            self._notify_dir_once(
                path,
                "enrich",
                f"MusicTagGuard：已补全元数据\n{path}",
                f"补到字段：{fields}\n来源：{result.source}\n"
                + (f"证据：{result.evidence}\n" if result.evidence else "")
                + "仅写入内存 meta/info；封面由宿主 music_poster/with_cover 下载嵌入。",
            )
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
    ) -> Tuple[Optional[ai_stage.Landing], str]:
        """按目录缓存 AI 决策，再按当前文件计算落地字段。"""
        gate: GateResult = pending["gate"]
        directory: Path = pending["directory"]
        key = gate_cache_key(directory)
        stage = self._ai_cache.get(key)
        if stage is None:
            directory_facts = self._directory_facts(gate)
            candidates = self._collect_candidates(gate)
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
            )
            for item in stage.eliminated:
                logger.info(f"【音乐整理优化】候选淘汰：{item}")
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
        return landing, ""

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

    def _collect_candidates(self, gate: GateResult) -> List[ai_stage.Candidate]:
        """
        收集候选（合并去重，最多 8 个）：

        1. 只用专辑名调 MediaChain().search_music；
        2. 单曲目录再用曲名调一次；
        3. MusicBrainz WS ``releasegroup:"<album>"`` 补充；
        4. 绝不把可疑韩文/假名艺人拼进查询词。
        """
        album = (gate.album or "").strip()
        title = ""
        if gate.track_count == 1 and gate.files:
            title = (gate.files[0].title or "").strip()

        queries = ai_stage.search_queries(
            album, title, is_single=gate.track_count == 1
        )

        candidates: List[ai_stage.Candidate] = []
        seen: set = set()

        def add(item: ai_stage.Candidate) -> None:
            key = item.rgid or f"{item.title}|{item.artist}"
            if key in seen:
                return
            seen.add(key)
            candidates.append(item)

        for query in queries:
            for item in self._search_music_candidates(query):
                add(item)
        if album:
            for item in self._mb_ws_releasegroup_candidates(album):
                add(item)

        # 补齐候选艺人别名：优先共享库，供 AI 归属校验与 prompt 证据
        for item in candidates:
            if item.aliases or not item.artist:
                continue
            record = self._alias_lookup(item.artist)
            if record is not None:
                item.aliases = list(record.aliases)[:8]

        # WS 搜索结果常缺曲目数/总时长，预校验会因此淘汰正确候选；
        # 对前几个候选补一次专辑详情（宿主失败时走 WS 回退）。
        # 按与目录标题的相似度优先补详情，避免正确候选排在搜索列表后面被漏掉。
        if gate.track_count == 1 and gate.files:
            target_title = gate.files[0].title or gate.album
        else:
            target_title = gate.album
        ordered = sorted(
            candidates,
            key=lambda item: -ai_stage._title_similar(item.title, target_title),
        )
        filled = 0
        for item in ordered:
            if filled >= 5:
                break
            if item.track_count is not None and item.duration is not None:
                continue
            detail = self._fetch_album(item.rgid)
            if detail is None:
                continue
            item.track_count = detail.track_count or item.track_count
            item.duration = detail.duration or item.duration
            filled += 1

        logger.info(
            f"【音乐整理优化】AI 候选 {len(candidates)} 个："
            f"{', '.join(item.rgid for item in candidates[:8])}"
        )
        return candidates[:8]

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
                if artist and not candidate.aliases:
                    try:
                        record = shared_aliases.lookup(artist)
                    except Exception:
                        record = None
                    if record is not None:
                        candidate.aliases = list(record.aliases)[:8]
                candidates.append(candidate)
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】MediaChain 搜索失败，改用 MusicBrainz WS"
                f"（{error.__class__.__name__}）：{error}"
            )
        return candidates

    def _mb_ws_releasegroup_candidates(self, album: str) -> List[ai_stage.Candidate]:
        """MusicBrainz WS release-group 查询（只用专辑名，不拼艺人）。"""
        if not album:
            return []
        escaped = album.replace("\\", "\\\\").replace('"', '\\"')
        query = f'releasegroup:"{escaped}"'
        url = f"{_MB_WS_ROOT}/release-group?" + urllib.parse.urlencode({
            "query": query,
            "fmt": "json",
            "limit": "8",
        })
        candidates: List[ai_stage.Candidate] = []
        payload = None
        for root in _MB_WS_ROOTS:
            try:
                candidate_url = url.replace(_MB_WS_ROOT, root, 1)
                request = urllib.request.Request(
                    candidate_url, headers={"User-Agent": _MB_USER_AGENT}
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload:
                    break
            except Exception:
                payload = None
        if not payload:
            return []
        try:
            for group in payload.get("release-groups") or []:
                rgid = group.get("id")
                if not rgid:
                    continue
                credits = group.get("artist-credit") or []
                credit_artist = None
                credit_id = None
                if credits and isinstance(credits[0], dict):
                    credit_artist = (
                        credits[0].get("name")
                        or (credits[0].get("artist") or {}).get("name")
                    )
                    credit_id = (credits[0].get("artist") or {}).get("id")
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
                if credit_artist:
                    record = self._alias_lookup(credit_artist)
                    if record is None and credit_id:
                        try:
                            record = shared_aliases.lookup(credit_id)
                        except Exception:
                            record = None
                    if record is not None:
                        candidate.aliases = list(record.aliases)[:8]
                candidates.append(candidate)
        except Exception as error:
            logger.warning(
                f"【音乐整理优化】MusicBrainz WS 搜索失败"
                f"（{error.__class__.__name__}）：{error}"
            )
        return candidates

    def _mb_ws_json(self, path: str) -> Any:
        """MusicBrainz WS GET（主站失败自动回退 beta）。"""
        for root in _MB_WS_ROOTS:
            url = f"{root}{path}"
            try:
                request = urllib.request.Request(
                    url, headers={"User-Agent": _MB_USER_AGENT}
                )
                with urllib.request.urlopen(request, timeout=12) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload:
                    return payload
            except Exception:
                continue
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
                        tracks.append(ai_stage.AlbumTrack(
                            title=track.get("title"),
                            artist=track_artist or credit_artist,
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
            logger.info(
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
            elif action == "AI成功":
                self._state["ai_success"] = int(self._state.get("ai_success", 0)) + 1
            elif action == "AI失败":
                self._state["ai_failed"] = int(self._state.get("ai_failed", 0)) + 1
            elif action == "别名":
                self._state["alias_hits"] = int(self._state.get("alias_hits", 0)) + 1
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

    def _notify_dir_once(self, directory: Path, kind: str, title: str, text: str) -> None:
        """同一目录同一事件只通知一次。"""
        key = (str(directory), kind)
        with self._lock:
            if key in self._notified:
                return
            self._notified.add(key)
        self._notify(title, text)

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
            "ai_success": 0,
            "ai_failed": 0,
            "alias_hits": 0,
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
                            "在「没有 MusicBrainz 身份、准备使用本地标签整理」时加一道准入闸门："
                            "校验封面、逐曲元数据与艺人脚本；可疑跨语言艺名先查共享别名库/MB，"
                            "解析到主名即视为合规（如 우기 → YUQI）；仍不通过则让原生识别尝试，"
                            "再调用 MP 已配置的 LLM 从 MusicBrainz 候选补齐身份。\n"
                            "• 共享别名库：/config/music_artist_aliases.db（SQLite，与多源歌词共用）。\n"
                            "• 只写入内存 meta/info，不修改、不移动、不删除任何音频文件。\n"
                            "• AI 超时/异常/校验不通过一律放行，执行原始 local_tags，不做任何修改。\n"
                            "• dry_run 默认开启：只判定和记录，不改变整理结果。\n"
                            "• move 模式下身份修正可能影响做种目录，请自行评估。"
                        ),
                    },
                }],
            }],
        }]
        rows.append(switch("enabled", "启用插件", "总开关；必须为开启且源码指纹匹配才打补丁"))
        rows.append(switch("dry_run", "dry-run（只记录）", "默认开启；只判定与记录，不改变整理行为"))
        rows.append(switch("ai_enabled", "启用 AI 阶段", "闸门不通过且原生识别无身份时调用 LLM"))
        rows.append(number("ai_timeout_seconds", "AI 超时（秒）", "超时直接放行", "1"))
        rows.append(number("min_confidence", "最低置信度", "低于该值视为 AI 失败并放行", "0.05"))
        rows.append(switch(
            "normalize_artist",
            "别名归一化改写艺人",
            "可疑艺人解析到主名时，把内存 artist/album_artist 改为主名（默认开）",
        ))
        rows.append(switch(
            "canonical_artist",
            "使用 MusicBrainz 规范名改写艺人",
            "所有艺人解析到 MB 规范名时按段改写 artist/album_artist；只写规范名原文，不做繁简转换（默认开）",
        ))
        rows.append(switch(
            "canonical_all_channels",
            "统一所有通道的艺人规范名",
            "对所有整理通道（含 MB 身份/豆瓣/单曲/手动）把 artist 与 album_artist "
            "改写为 MusicBrainz 规范名，再按宿主开关转简体；合辑跳过，失败保留原名（默认开）",
        ))
        rows.append({
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12, "md": 6},
                "content": [{
                    "component": "VSelect",
                    "props": {
                        "model": "artist_name_fallback",
                        "label": "非中英规范名的显示名策略",
                        "items": [
                            {"title": "先中文，再英文", "value": "zh_then_latin"},
                            {"title": "先英文，再中文", "value": "latin_then_zh"},
                            {"title": "不兜底（保留 MB 原文）", "value": "none"},
                        ],
                        "hint": "MB 规范名是韩文/假名/西里尔时，从别名提升可读名；"
                                "规范名为汉字或拉丁字母时不受影响（默认：先中文再英文）",
                        "persistent-hint": True,
                    },
                }],
            }],
        })
        rows.append(number(
            "alias_mb_budget",
            "MusicBrainz 每小时预算",
            "跨进程共享计数；用尽后只查本地别名库（默认 30）",
            "1",
        ))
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
            "dry_run": True,
            "ai_enabled": True,
            "ai_timeout_seconds": 30,
            "min_confidence": 0.75,
            "normalize_artist": True,
            "canonical_artist": True,
            "canonical_all_channels": True,
            "artist_name_fallback": "zh_then_latin",
            "alias_mb_budget": shared_aliases.DEFAULT_MB_BUDGET,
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
            "unknown": "未知",
        }.get(fingerprint_state, fingerprint_state)

        stats = [
            ("放行", state.get("pass_count", 0)),
            ("拦截", state.get("block_count", 0)),
            ("别名命中", state.get("alias_hits", 0)),
            ("AI 成功", state.get("ai_success", 0)),
            ("AI 失败", state.get("ai_failed", 0)),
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
                    {"component": "div", "text": f"别名归一化：{'开' if getattr(self, '_normalize_artist', True) else '关'}；规范名改写：{'开' if getattr(self, '_canonical_artist', True) else '关'}；全通道统一：{'开' if getattr(self, '_canonical_all', False) else '关'}；MB 预算：{getattr(self, '_alias_mb_budget', 30)} 次/小时"},
                    {"component": "div", "text": f"元数据补全：{'开' if getattr(self, '_enrich_enabled', True) else '关'}（来源 {','.join(getattr(self, '_enrich_sources', ['musicbrainz', 'doubanmusic']))}，超时 {getattr(self, '_enrich_timeout', 12):g}s）"},
                    {"component": "div", "text": f"别名库：{shared_aliases.db_path()}"},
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

        return [
            status_card,
            stat_row,
            {
                "component": "VCard",
                "props": {"class": "mt-2"},
                "content": [{"component": "VCardText", "content": card_content}],
            },
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """无外部 API。"""
        return []

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """无远程命令。"""
        return None
