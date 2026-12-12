"""
多源歌词插件（MoviePilot v3）。

聚合网易云、QQ 音乐、酷狗三个歌词源：
- ``music_lyrics`` 返回最可信的一条，用于短路内置 LRCLIB；
- ``music_lyrics_candidates`` 每个源返回一条候选，交给宿主 LyricsChain 择优。

刮削开始后，可按配置在本地媒体库副本里删除音频内嵌的「逐字歌词」标签：
以本插件刚为该曲返回的同步歌词记录为安全判据，不再要求同目录已有
``.lrc``（开启 ``extra_first_enabled`` 时旁挂歌词会被 OpenlistMover 秒级移走）。

同步实现（宿主插件接口是同步的），歌词请求只读网络；艺人别名只读宿主
``musicartistalias`` 表，仅页面手工操作时写入该表。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.domain.context import MusicLyrics  # type: ignore
from app.sdk.logging import logger  # type: ignore
from app.sdk.plugin import _PluginBase  # type: ignore

try:  # 宿主事件总线；旧宿主缺少 TransferComplete 时清理功能自动停用
    from app.schemas.types import EventType  # type: ignore
    from app.sdk.events import Event, eventmanager  # type: ignore
except Exception:  # pragma: no cover - 依赖宿主版本
    EventType = None  # type: ignore
    Event = Any  # type: ignore
    eventmanager = None  # type: ignore

from .album import AlbumRef, align_album_track
from .cleanup import EmbeddedLyricsCleanup
from .embedded import build_lyrics_record, match_lyrics_record, read_audio_identity
from .mp_aliases import MpAliasStore
from .fingerprint import load_expected, verify_fingerprints
from .cache import TTLCache
from .httpclient import DeadlineExceeded, HttpClient
from .lrc import TRANSLATION_MODES, build_lyrics, is_bilingual_lyrics
from .match import (
    DURATION_FALLBACK_REASON,
    VERSION_MISMATCH_REASON,
    MatchDiagnostics,
    iter_artist_ids,
    iter_artist_names,
    normalize_artist,
    to_optional_int,
)
from .models import LyricsQuery, ProviderLyrics
from .providers import DEFAULT_SOURCES, PROVIDER_CLASSES, BaseProvider

# 单首歌全部源的总预算（秒）
_TOTAL_BUDGET_SECONDS = 25.0
# 歌词缓存：容量 500，TTL 1 小时
_LYRIC_CACHE_SIZE = 500
_LYRIC_CACHE_TTL = 60 * 60
# 查询结果缓存：宿主会先后调用 music_lyrics 与 music_lyrics_candidates，
# 用短 TTL 缓存避免同一首歌重复请求三源。
_QUERY_CACHE_SIZE = 64
_QUERY_CACHE_TTL = 60
# 专辑级兜底：曲目表缓存 1 小时；单曲专辑兜底预算独立于 25 秒单曲预算，
# 避免专辑搜索把整批刮削拖住。
_ALBUM_CACHE_SIZE = 64
_ALBUM_CACHE_TTL = 60 * 60
_ALBUM_BUDGET_SECONDS = 20.0
# L2 专辑门控：单曲层最高分达到该阈值才算「高置信」，可以跳过专辑对齐。
# 60/75 分的「时长兜底」不算高置信，不得挡住专辑层。
_HIGH_CONFIDENCE_SCORE = 80

_VALID_SOURCES = tuple(DEFAULT_SOURCES)
_SOURCE_LABELS = {
    "netease": "网易云音乐",
    "qqmusic": "QQ 音乐",
    "kugou": "酷狗音乐",
}
_TRANSLATION_LABELS = {
    "merge": "合并为一行",
    "two_lines": "同一时间戳两行",
    "original_only": "仅原文",
}
# 未命中明细里的淘汰原因简写
_MISS_REASON_LABELS = {
    "艺人未命中": "标题命中/艺人未命中",
    "标题未命中": "标题未命中",
    "时长相差超过 10 秒": "时长超差",
    VERSION_MISMATCH_REASON: "版本不符",
}

#: 整理完成事件；旧宿主没有该枚举时清理功能不注册。
_TRANSFER_COMPLETE_EVENT = getattr(EventType, "TransferComplete", None)
#: 刮削开始事件：先于实际刮削发送，用来提前登记清理任务。
_METADATA_SCRAPE_EVENT = getattr(EventType, "MetadataScrape", None)
#: 「刚拿到同步歌词」内存记录：上限 500 条、TTL 30 分钟。
_LYRICS_RECORD_LIMIT = 500
_LYRICS_RECORD_TTL = 30 * 60
#: 只对本地音乐媒体库里的这些音频扩展名执行清理。
_CLEANUP_AUDIO_EXTENSIONS = frozenset(
    {".flac", ".mp3", ".m4a", ".ape", ".wav", ".aiff", ".dsf"}
)


def music_lyrics_rank_key(item: Any) -> Tuple[int, bool, int, int]:
    """歌词候选排序键：``(quality_rank, 双语, match_score, provider_priority)``。

    同一 ``quality_rank`` 下双语优先；双语由同步歌词正文判定（见
    :func:`lrc.is_bilingual_lyrics`），不依赖源是否返回独立翻译轨。
    """
    return (
        int(getattr(item, "quality_rank", 0) or 0),
        is_bilingual_lyrics(getattr(item, "synced_lyrics", None)),
        int(getattr(item, "match_score", 0) or 0),
        int(getattr(item, "provider_priority", 0) or 0),
    )


class MusicLyricsMulti(_PluginBase):
    """
    多源歌词插件主类。

    每个源实现 ``search -> 打分 -> fetch``，插件层负责串行调度、限速、
    失败隔离、缓存与配置。
    """

    plugin_name = "多源歌词"
    plugin_desc = (
        "聚合网易云、QQ 音乐、酷狗歌词，严格匹配并支持双语合并；"
        "别名库数据来自 MP 原生 musicartistalias 表，插件只读匹配、仅页面手工写入；"
        "整理入库时只在本地媒体库副本里删除逐字内嵌歌词（可在配置中关闭）"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.5.4"
    plugin_author = "Lyzd1"
    author_url = "https://github.com/Lyzd1"
    plugin_config_prefix = "musiclyricsmulti_"
    plugin_order = 26
    auth_level = 1
    plugin_label = "音乐"

    def __init__(self) -> None:
        """初始化运行期状态；不在构造阶段发起任何网络请求。"""
        super().__init__()
        self._enabled = True
        self._sources: List[str] = list(DEFAULT_SOURCES)
        self._translation_mode = "merge"
        self._request_interval = 0.3
        self._timeout = 8
        self._max_candidates = 4

        self._lock = threading.Lock()
        self._http: Optional[HttpClient] = None
        self._providers: List[BaseProvider] = []
        self._alias_store: Optional[MpAliasStore] = None
        # 宿主未提供时长只提示一次（每个插件实例）
        self._warned_missing_duration = False
        self._lyric_cache = TTLCache(_LYRIC_CACHE_SIZE, _LYRIC_CACHE_TTL)
        self._query_cache = TTLCache(_QUERY_CACHE_SIZE, _QUERY_CACHE_TTL)
        self._album_cache = TTLCache(_ALBUM_CACHE_SIZE, _ALBUM_CACHE_TTL)
        self._fingerprint_ok = False
        self._fingerprint_detail = "尚未校验"

        # 内嵌逐字歌词清理（与歌词指纹无关，独立开关）
        self._embedded_cleanup_enabled = True
        self._embedded_cleanup_dry_run = True
        self._embedded_stable_seconds = 2.0
        self._embedded_poll_seconds = 1.0
        self._embedded_max_wait_seconds = 900.0
        self._embedded_notify = False
        # 「本插件刚为这首歌拿到过同步歌词」记录，供清理线程判定安全删除。
        self._lyrics_records: "OrderedDict[Tuple[Any, ...], Any]" = OrderedDict()
        self._cleanup = EmbeddedLyricsCleanup()
        self._cleanup.set_notifier(self._notify_embedded_cleanup)
        self._cleanup_event_registered = False
        self._metadata_scrape_event_registered = False

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """生效配置：重建 HTTP 客户端与各源 Provider，并清空查询缓存。"""
        config = config or {}
        enabled_value = config.get("enabled", True)
        if isinstance(enabled_value, str):
            self._enabled = enabled_value.strip().lower() not in ("", "false", "0", "no")
        else:
            self._enabled = enabled_value is not False

        self._sources = self._normalize_sources(config.get("enabled_sources"))
        mode = str(config.get("translation_mode") or "merge").strip()
        self._translation_mode = mode if mode in TRANSLATION_MODES else "merge"
        self._request_interval = self._normalize_float(config.get("request_interval"), 0.3, 0.0, 10.0)
        self._timeout = self._normalize_int(config.get("timeout"), 8, 1, 60)
        self._max_candidates = self._normalize_int(config.get("max_candidates"), 4, 1, 10)
        # 旧配置里的 mb_query_budget 键仍可存在，但插件已不再自动采集，一律忽略。
        self._alias_store = MpAliasStore()

        self._embedded_cleanup_enabled = self._normalize_bool(
            config.get("embedded_word_cleanup_enabled"), True
        )
        self._embedded_cleanup_dry_run = self._normalize_bool(
            config.get("embedded_word_cleanup_dry_run"), True
        )
        self._embedded_stable_seconds = self._normalize_float(
            config.get("embedded_word_stable_seconds"), 2.0, 0.5, 600.0
        )
        self._embedded_poll_seconds = self._normalize_float(
            config.get("embedded_word_poll_seconds"), 1.0, 0.5, 600.0
        )
        self._embedded_max_wait_seconds = self._normalize_float(
            config.get("embedded_word_max_wait_seconds"), 900.0, 5.0, 86400.0
        )
        self._embedded_notify = self._normalize_bool(
            config.get("embedded_word_notify"), False
        )
        self._cleanup.configure(
            enabled=self._embedded_cleanup_enabled,
            dry_run=self._embedded_cleanup_dry_run,
            stable_seconds=self._embedded_stable_seconds,
            poll_seconds=self._embedded_poll_seconds,
            max_wait_seconds=self._embedded_max_wait_seconds,
            notify=self._embedded_notify,
            lyrics_matcher=self._match_lyrics_record,
        )
        # 注册与歌词指纹校验无关：歌词源码变化不应让清理功能失效。
        # MetadataScrape 立即登记（抢在 OpenlistMover 搬走音频之前），
        # TransferComplete 只作兜底。
        self._register_metadata_scrape()
        self._register_transfer_complete()

        with self._lock:
            old_http = self._http
            self._http = HttpClient(timeout=self._timeout, interval=self._request_interval)
            self._lyric_cache = TTLCache(_LYRIC_CACHE_SIZE, _LYRIC_CACHE_TTL)
            self._query_cache = TTLCache(_QUERY_CACHE_SIZE, _QUERY_CACHE_TTL)
            self._album_cache = TTLCache(_ALBUM_CACHE_SIZE, _ALBUM_CACHE_TTL)
            self._providers = [
                PROVIDER_CLASSES[name](self._http, self._lyric_cache)
                for name in DEFAULT_SOURCES
                if name in self._sources
            ]
        if old_http is not None:
            old_http.close()

        self._verify_host_contract()

        if not self._providers:
            logger.warning("【多源歌词】未启用任何歌词源，插件将返回空结果")
        else:
            logger.debug(
                "【多源歌词】配置生效：源="
                + "/".join(self._sources)
                + f"，翻译模式={self._translation_mode}，"
                f"间隔={self._request_interval:g}s，超时={self._timeout}s，"
                f"最多候选={self._max_candidates}"
            )

    # ------------------------------------------------------------------ #
    # 宿主歌词契约指纹
    # ------------------------------------------------------------------ #
    @staticmethod
    def _host_sources() -> Dict[str, Any]:
        """取需要校验的宿主符号：数据结构 + 调用插件的两个入口。"""
        from app.chain.lyrics import LyricsChain  # type: ignore
        from app.domain.context import MusicLyrics  # type: ignore

        return {
            "MusicLyrics": MusicLyrics,
            "get_music_lyrics": LyricsChain.get_music_lyrics,
            "get_music_lyrics_candidates": LyricsChain.get_music_lyrics_candidates,
        }

    def _verify_host_contract(self) -> None:
        """校验宿主歌词契约；不一致则拒绝接管，保持 MP 原生行为。"""
        expected = load_expected(Path(__file__).with_name("source.sha256"))
        try:
            sources = self._host_sources()
            ok, _actual, detail = verify_fingerprints(
                expected, lambda name: inspect.getsource(sources[name])
            )
        except Exception as error:
            ok, detail = False, f"无法读取宿主源码（{error.__class__.__name__}: {error}）"
        self._fingerprint_ok = ok
        self._fingerprint_detail = detail or "一致"
        if ok:
            logger.info("【多源歌词】宿主歌词契约校验通过，插件接管歌词")
            return
        logger.warning(f"【多源歌词】宿主歌词源码已变化，拒绝接管：{detail}")
        self._notify_fingerprint_once(self._fingerprint_detail)

    def _notify_fingerprint_once(self, detail: str) -> None:
        """只发这一条通知；同一指纹只发一次。"""
        signature = hashlib.sha256(detail.encode("utf-8")).hexdigest()
        try:
            previous = self.get_data("fingerprint_notified")
        except Exception:
            previous = None
        if previous == signature:
            return
        try:
            self.post_message(
                title="多源歌词：MP 歌词源码已变化，插件未启用",
                text=f"{detail}\n\n已拒绝打补丁，保持 MP 原生行为。",
            )
        except Exception as error:
            logger.warning(f"【多源歌词】发送源码变化通知失败：{error}")
            return
        try:
            self.save_data("fingerprint_notified", signature)
        except Exception:
            pass

    def get_state(self) -> bool:
        """返回插件总开关状态。"""
        return self._enabled

    def stop_service(self) -> None:
        """关闭 HTTP 连接池、清理缓存并注销清理相关事件。"""
        self._unregister_metadata_scrape()
        self._unregister_transfer_complete()
        try:
            self._cleanup.cancel_all()
        except Exception as error:
            logger.debug(f"【多源歌词】取消内嵌歌词清理计时器失败：{error}")
        with self._lock:
            http = self._http
            self._http = None
            self._providers = []
            self._lyrics_records.clear()
        if http is not None:
            http.close()
        self._query_cache.clear()
        self._album_cache.clear()

    # ------------------------------------------------------------------ #
    # 内嵌逐字歌词清理
    # ------------------------------------------------------------------ #
    def _register_transfer_complete(self) -> None:
        """幂等注册 ``TransferComplete`` 处理器（先注销再注册）。"""
        event = _TRANSFER_COMPLETE_EVENT
        if event is None or eventmanager is None:
            self._cleanup_event_registered = False
            logger.debug("【多源歌词】宿主不支持 TransferComplete，跳过内嵌歌词清理注册")
            return
        try:
            eventmanager.remove_event_listener(event, self.on_transfer_complete)
        except Exception:
            pass
        try:
            eventmanager.register(event)(self.on_transfer_complete)
            self._cleanup_event_registered = True
            logger.debug("【多源歌词】已注册 TransferComplete，用于内嵌逐字歌词清理")
        except Exception as error:
            self._cleanup_event_registered = False
            logger.warning(
                f"【多源歌词】注册 TransferComplete 失败"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _unregister_transfer_complete(self) -> None:
        """注销 ``TransferComplete`` 处理器（幂等）。"""
        event = _TRANSFER_COMPLETE_EVENT
        if event is None or eventmanager is None:
            self._cleanup_event_registered = False
            return
        try:
            eventmanager.remove_event_listener(event, self.on_transfer_complete)
        except Exception as error:
            logger.debug(f"【多源歌词】注销 TransferComplete 失败：{error}")
        self._cleanup_event_registered = False

    def _register_metadata_scrape(self) -> None:
        """幂等注册 ``MetadataScrape`` 处理器（先注销再注册）。"""
        event = _METADATA_SCRAPE_EVENT
        if event is None or eventmanager is None:
            self._metadata_scrape_event_registered = False
            logger.debug("【多源歌词】宿主不支持 MetadataScrape，清理仅靠 TransferComplete 兜底")
            return
        try:
            eventmanager.remove_event_listener(event, self.on_metadata_scrape)
        except Exception:
            pass
        try:
            eventmanager.register(event)(self.on_metadata_scrape)
            self._metadata_scrape_event_registered = True
            logger.debug("【多源歌词】已注册 MetadataScrape，用于提前登记内嵌歌词清理")
        except Exception as error:
            self._metadata_scrape_event_registered = False
            logger.warning(
                f"【多源歌词】注册 MetadataScrape 失败"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _unregister_metadata_scrape(self) -> None:
        """注销 ``MetadataScrape`` 处理器（幂等）。"""
        event = _METADATA_SCRAPE_EVENT
        if event is None or eventmanager is None:
            self._metadata_scrape_event_registered = False
            return
        try:
            eventmanager.remove_event_listener(event, self.on_metadata_scrape)
        except Exception as error:
            logger.debug(f"【多源歌词】注销 MetadataScrape 失败：{error}")
        self._metadata_scrape_event_registered = False

    @staticmethod
    def _pick_member(value: Any, key: str) -> Any:
        """兼容 dict 与对象两种 payload 的成员读取。"""
        if value is None:
            return None
        if isinstance(value, dict):
            return value.get(key)
        return getattr(value, key, None)

    def _schedule_cleanup_paths(self, raw_paths: Any) -> int:
        """把一批候选路径中扩展名受支持的音频登记为清理任务。"""
        scheduled = 0
        for raw_path in raw_paths:
            if not raw_path:
                continue
            try:
                path = Path(str(raw_path))
            except Exception:
                continue
            if path.suffix.casefold() not in _CLEANUP_AUDIO_EXTENSIONS:
                continue
            self._cleanup.schedule(path, "local")
            scheduled += 1
        return scheduled

    def on_metadata_scrape(self, event: Event) -> None:
        """刮削开始回调：只解析路径并登记清理任务，立即返回。

        该事件先于实际刮削发送，此时本插件还没拿到歌词，因此这里只登记；
        后台线程会等音频稳定且 ``lyrics_matcher`` 确认同步歌词后再删除。

        payload: ``fileitem``（目标目录项，带 ``storage``）、``file_list``
        （目标音频绝对路径列表）、``meta`` / ``mediainfo`` / ``overwrite`` /
        ``file_contexts``。
        """
        try:
            if not self._enabled or not self._embedded_cleanup_enabled:
                return
            data = getattr(event, "event_data", None)
            if data is None:
                return
            fileitem = self._pick_member(data, "fileitem")
            storage = self._pick_member(fileitem, "storage")
            if storage is not None and str(storage) != "local":
                return

            file_list = self._pick_member(data, "file_list") or []
            if isinstance(file_list, str):
                file_list = [file_list]
            try:
                items = list(file_list)
            except TypeError:
                return
            candidates: List[Any] = []
            for item in items:
                candidates.append(self._pick_member(item, "path") or item)
            scheduled = self._schedule_cleanup_paths(candidates)
            if scheduled:
                logger.debug(
                    f"【多源歌词】MetadataScrape 已登记内嵌逐字歌词清理：{scheduled} 个音频"
                )
        except Exception as error:  # 事件线程内绝不抛出
            logger.warning(
                f"【多源歌词】处理 MetadataScrape 异常"
                f"（{error.__class__.__name__}）：{error}"
            )

    def on_transfer_complete(self, event: Event) -> None:
        """整理完成兜底回调：只解析路径并登记清理任务，立即返回。

        主触发已改为 ``MetadataScrape``；本回调只在宿主未发送刮削事件时兜底。
        两条路径按音频路径在 :class:`EmbeddedLyricsCleanup` 内去重，同一路径
        重复登记不会重复删除。

        该回调运行在宿主 durable outbox 工作线程内，禁止 sleep、读大文件或
        阻塞等待锁；真正的工作全部交给 :class:`EmbeddedLyricsCleanup` 的后台
        计时器线程。
        """
        try:
            if not self._enabled or not self._embedded_cleanup_enabled:
                return
            data = getattr(event, "event_data", None)
            if data is None:
                return
            transferinfo = self._pick_member(data, "transferinfo")
            if transferinfo is None:
                return
            if self._pick_member(transferinfo, "success") is False:
                return

            target_item = self._pick_member(transferinfo, "target_item")
            storage = self._pick_member(target_item, "storage")
            if storage is None:
                fileitem = self._pick_member(data, "fileitem") or self._pick_member(
                    transferinfo, "fileitem"
                )
                storage = self._pick_member(fileitem, "storage")
            if storage is not None and str(storage) != "local":
                return

            candidates: List[str] = []
            target_path = self._pick_member(target_item, "path")
            if target_path:
                candidates.append(str(target_path))
            file_list_new = self._pick_member(transferinfo, "file_list_new") or []
            if isinstance(file_list_new, str):
                file_list_new = [file_list_new]
            try:
                candidates.extend(str(item) for item in file_list_new if item)
            except TypeError:
                pass

            scheduled = self._schedule_cleanup_paths(candidates)
            if scheduled:
                logger.debug(
                    f"【多源歌词】已登记内嵌逐字歌词清理：{scheduled} 个音频"
                )
        except Exception as error:  # outbox 线程内绝不抛出
            logger.warning(
                f"【多源歌词】处理 TransferComplete 异常"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _notify_embedded_cleanup(self, text: str) -> None:
        """发送「已清理」通知（可在配置中关闭）。"""
        try:
            self.post_message(title="多源歌词：内嵌逐字歌词已清理", text=text)
        except Exception as error:
            logger.debug(f"【多源歌词】发送清理通知失败：{error}")

    def _remember_lyrics_record(self, query: Any, results: Any) -> None:
        """记录「本插件刚为这首歌拿到过同步歌词」。

        只在至少一条最终候选带同步歌词时记录；记录有界（500 条）且
        TTL 30 分钟，供清理线程按音频标签确认后再删内嵌逐字歌词。
        """
        try:
            items = list(results or [])
            if not any(
                str(getattr(item, "synced_lyrics", None) or "").strip()
                for item in items
            ):
                return
            record = build_lyrics_record(
                getattr(query, "title", ""),
                getattr(query, "artists", ()),
                getattr(query, "album", ""),
                getattr(query, "duration", None),
            )
            if not record.title:
                return
            key = (record.title, record.artists, record.album, record.duration)
            now = time.time()
            with self._lock:
                records = self._lyrics_records
                records.pop(key, None)
                records[key] = record
                cutoff = now - _LYRICS_RECORD_TTL
                while records:
                    oldest_key = next(iter(records))
                    if records[oldest_key].created_at >= cutoff:
                        break
                    records.pop(oldest_key, None)
                while len(records) > _LYRICS_RECORD_LIMIT:
                    records.popitem(last=False)
            logger.debug(f"【多源歌词】已登记同步歌词记录：{record.title}")
        except Exception as error:
            logger.debug(
                f"【多源歌词】登记同步歌词记录失败"
                f"（{error.__class__.__name__}）：{error}"
            )

    def _match_lyrics_record(self, path: Path) -> bool:
        """判断音频标签身份是否命中本插件刚登记的同步歌词记录。"""
        identity = read_audio_identity(path)
        if identity is None:
            logger.debug(f"【多源歌词】无法读取音频标签身份，暂不确认：{path.name}")
            return False
        now = time.time()
        with self._lock:
            records = list(self._lyrics_records.values())
        for record in records:
            if now - record.created_at > _LYRICS_RECORD_TTL:
                continue
            if match_lyrics_record(
                record,
                identity.title,
                identity.artists,
                identity.album,
                identity.duration,
            ):
                logger.debug(f"【多源歌词】已确认同步歌词记录：{path.name}")
                return True
        return False

    @staticmethod
    def _normalize_sources(value: Any) -> List[str]:
        """把配置中的源列表规范为受支持、去重且按默认顺序排列的列表。"""
        if value is None:
            return list(DEFAULT_SOURCES)
        if isinstance(value, str):
            raw_items = value.split(",")
        elif isinstance(value, (list, tuple, set, frozenset)):
            raw_items = list(value)
        else:
            return list(DEFAULT_SOURCES)
        selected = {str(item).strip().lower() for item in raw_items}
        return [name for name in _VALID_SOURCES if name in selected]

    @staticmethod
    def _normalize_float(value: Any, default: float, minimum: float, maximum: float) -> float:
        """把配置转成限定范围内的浮点数。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = default
        return min(max(number, minimum), maximum)

    @staticmethod
    def _normalize_int(value: Any, default: int, minimum: int, maximum: int) -> int:
        """把配置转成限定范围内的整数。"""
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            number = default
        return min(max(number, minimum), maximum)

    @staticmethod
    def _normalize_bool(value: Any, default: bool) -> bool:
        """把配置转成布尔值；无法识别时返回默认值。"""
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        return default

    # ------------------------------------------------------------------ #
    # 模块声明
    # ------------------------------------------------------------------ #
    def get_module(self) -> Dict[str, Any]:
        """向宿主模块调度器声明本插件实现的模块能力。

        MoviePilot 只调度 ``get_module()`` 返回映射中登记的方法；缺少这个声明时，
        即使插件加载成功、歌词方法可调用，刮削链也不会调用它。
        """
        return {
            "music_lyrics": self.music_lyrics,
            "music_lyrics_candidates": self.music_lyrics_candidates,
        }

    # ------------------------------------------------------------------ #
    # 宿主歌词接口
    # ------------------------------------------------------------------ #
    def music_lyrics(self, music: Any) -> Optional[MusicLyrics]:
        """
        返回当前歌曲最可信的一条歌词，用于短路内置 LRCLIB。

        :param music: MetaMusic 或 MusicInfo
        :return: 最佳候选；没有可信结果时返回 None
        """
        if not self._fingerprint_ok:
            return None
        candidates = self.music_lyrics_candidates(music)
        if not candidates:
            return None
        return max(candidates, key=music_lyrics_rank_key)

    def music_lyrics_candidates(self, music: Any) -> List[MusicLyrics]:
        """
        逐源串行探测，每个命中源返回一条候选。

        单源异常只记录日志，不影响其它源；三源全空返回空列表。

        :param music: MetaMusic 或 MusicInfo
        :return: 按匹配分降序、源优先级升序排列的候选列表
        """
        if not self._enabled or not self._fingerprint_ok:
            return []
        if not self._providers:
            return []

        query = self._build_query(music)
        if not query.title:
            logger.debug("【多源歌词】缺少歌名，跳过")
            return []

        cache_key = self._query_cache_key(query)
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            cached_results, cached_reasons = cached
            logger.debug(
                f"【多源歌词】查询缓存命中：{query.title}（{len(cached_results)} 条）"
            )
            self._remember_lyrics_record(query, cached_results)
            return list(cached_results)

        # 查询开始前：首次遇到新艺人（不在别名库且 7 天内未查过）时先采集别名。
        query = self._prefetch_artist_aliases(music, query)

        # L1 严格单曲：标题只拆括号、艺人只用主名，任何别名都不参与。
        strict_query = query.without_aliases()
        results, diagnostics, translations, reasons = self._run_providers(strict_query)
        artist_miss = diagnostics.artist_miss

        # L2 专辑：单曲层没有高置信结果时才尝试按专辑曲目表对齐。低分的时长
        # 兜底（尤其候选无专辑的误配）不能挡住专辑层。
        # 单曲层完全为空时，把 L1 淘汰的强候选取作「候选派生专辑」种子：
        # 宿主没给 total_tracks 时，仍可用候选自带的站点专辑名反查曲目表。
        album_result: Optional[MusicLyrics] = None
        if query.album and not self._has_high_confidence(results):
            album_result = self._album_fallback(
                query, diagnostics.album_seeds if not results else None
            )

        # L3 别名：严格单曲与专辑都没有结果时，才放开标题别名与艺人别名。
        alias_used = False
        if not results and album_result is None:
            (
                alias_results,
                alias_diagnostics,
                alias_translations,
                alias_reasons,
            ) = self._run_providers(query)
            if alias_results:
                results = alias_results
                translations.update(alias_translations)
                reasons.update(alias_reasons)
                diagnostics = alias_diagnostics
                alias_used = True
                artist_miss = False

        if album_result is not None:
            # 专辑对齐成功即视为更可信的证据：丢弃单曲层靠时长兜底接受的
            # 低分候选，避免它继续留在返回列表里被宿主 _select_best 选中。
            results = [
                item
                for item in results
                if reasons.get(
                    (item.provider, str(item.provider_id or "")), ""
                )
                != DURATION_FALLBACK_REASON
            ]
            results = [*results, album_result]
        results.sort(key=music_lyrics_rank_key, reverse=True)
        results = results[: self._max_candidates]
        # 最终候选确定后立即登记同步歌词记录，供内嵌逐字清理判定。
        self._remember_lyrics_record(query, results)
        # 重试后 query 可能新增别名，按最终 query 记录缓存
        self._query_cache.set(self._query_cache_key(query), (results, reasons))
        self._update_artist_stats(query, results, artist_miss)
        if results:
            best = results[0]
            best_key = (best.provider, str(best.provider_id or ""))
            bilingual = translations.get(best_key, False) or is_bilingual_lyrics(
                best.synced_lyrics
            )
            fallback = reasons.get(best_key, "") == DURATION_FALLBACK_REASON
            album_aligned = album_result is not None and best is album_result
            logger.info(
                f"【多源歌词】{query.title} → {best.provider} "
                f"{int(best.match_score)} 分"
                + (" · 时长兜底" if fallback else "")
                + (" · 别名兜底" if alias_used and not album_aligned else "")
                + (" · 专辑对齐" if album_aligned else "")
                + (" · 双语" if bilingual else "")
            )
        else:
            logger.debug(
                f"【多源歌词】{query.title} 未命中明细："
                f"{self._format_diagnostics(diagnostics)}"
            )
            logger.info(f"【多源歌词】{query.title} → 未命中")
        return list(results)

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _get_alias_store(self) -> MpAliasStore:
        """返回别名库实例（MP 原生 ``musicartistalias`` 只读匹配 + 手工维护）。"""
        if self._alias_store is None:
            self._alias_store = MpAliasStore()
        return self._alias_store

    @staticmethod
    def _dedupe_alias_names(names: Any) -> Tuple[str, ...]:
        """按音译归一化去重别名，保持输入顺序。"""
        merged: List[str] = []
        seen: List[set] = []
        for raw in names:
            text = str(raw or "").strip()
            if not text:
                continue
            keys = normalize_artist(text)
            if not keys or any(keys <= known for known in seen):
                continue
            seen.append(keys)
            merged.append(text)
        return tuple(merged)

    def _query_aliases(self, music: Any, artists: Any) -> Tuple[str, ...]:
        """合并 data 别名（manual + musicbrainz）与宿主 ``artist_aliases``。"""
        manual: List[str] = []
        musicbrainz: List[str] = []
        try:
            store = self._get_alias_store()
            for artist in artists:
                grouped = store.aliases_by_source(artist)
                manual.extend(grouped.get("manual", []))
                musicbrainz.extend(grouped.get("musicbrainz", []))
        except Exception as error:  # 别名库异常时退化为只用宿主别名
            logger.debug(f"【多源歌词】读取别名库失败（{error.__class__.__name__}）：{error}")

        host_aliases = getattr(music, "artist_aliases", None) or ()
        if isinstance(host_aliases, str):
            host_aliases = (host_aliases,)
        elif not isinstance(host_aliases, (list, tuple, set, frozenset)):
            host_aliases = ()

        # 合并顺序：manual > mp > musicbrainz
        return self._dedupe_alias_names([*manual, *host_aliases, *musicbrainz])

    def _build_query(self, music: Any) -> LyricsQuery:
        """从 MetaMusic / MusicInfo 提取并规范化查询条件（含别名合并）。"""
        title = str(getattr(music, "title", None) or "").strip()
        album_artist = str(getattr(music, "album_artist", None) or "").strip()
        artists = iter_artist_names(getattr(music, "artists", None))
        if not artists and album_artist:
            artists = (album_artist,)
        duration = self._resolve_duration(music)
        aliases = self._query_aliases(music, artists)
        return LyricsQuery(
            title=title,
            artists=tuple(artists),
            album=str(getattr(music, "album", None) or "").strip(),
            album_artist=album_artist,
            duration=duration,
            artist_aliases=aliases,
            artist_ids=iter_artist_ids(getattr(music, "artist_ids", None)),
            title_aliases=self._text_names(getattr(music, "title_aliases", None)),
            album_aliases=self._text_names(getattr(music, "album_aliases", None)),
            disc_number=to_optional_int(getattr(music, "disc_number", None)),
            track_number=to_optional_int(getattr(music, "track_number", None)),
            total_tracks=to_optional_int(getattr(music, "total_tracks", None)),
        )

    @staticmethod
    def _text_names(value: Any) -> Tuple[str, ...]:
        """把宿主的字符串/列表别名统一成去空元组。"""
        if value is None:
            return ()
        if isinstance(value, str):
            raw_items: List[Any] = [value]
        elif isinstance(value, (list, tuple, set, frozenset)):
            raw_items = list(value)
        else:
            return ()
        names: List[str] = []
        for item in raw_items:
            text = str(item or "").strip()
            if text and text not in names:
                names.append(text)
        return tuple(names)

    def _resolve_duration(self, music: Any) -> Optional[int]:
        """解析歌曲时长（整数秒）；宿主未提供时只记录一次 WARNING。

        时长兜底匹配依赖它。``MetaMusic`` / ``MusicInfo`` 的 ``duration`` 约定为
        秒，缺失时再尝试明确以秒为单位的扩展字段；文件大小、码率等无法直接换算
        成时长的字段一律不猜。

        :param music: MetaMusic / MusicInfo
        :return: 时长（秒）；无法确定时返回 None
        """
        host_duration = to_optional_int(getattr(music, "duration", None))
        duration = host_duration
        if duration is None:
            for container_name, keys in (
                ("classification_facts", ("duration", "duration_seconds")),
                # raw_data 里单位不可靠（MB length 为毫秒），只认显式秒级键
                ("raw_data", ("duration_seconds",)),
            ):
                container = getattr(music, container_name, None)
                if not isinstance(container, dict):
                    continue
                for key in keys:
                    value = to_optional_int(container.get(key))
                    # 扩展字段只接受明确的秒级值（<1 天），毫秒等不做换算
                    if value is not None and 0 < value < 86400:
                        duration = value
                        break
                if duration is not None:
                    break
        if duration is not None and duration <= 0:
            duration = None
        if host_duration is None and not self._warned_missing_duration:
            self._warned_missing_duration = True
            title = str(getattr(music, "title", None) or "") or "未知歌曲"
            if duration is None:
                logger.warning(
                    "【多源歌词】宿主未提供歌曲时长，时长兜底匹配不可用"
                    f"（后续不再提示）：{title}"
                )
            else:
                logger.warning(
                    "【多源歌词】宿主 duration 为空，已从扩展字段兜底为 "
                    f"{duration}s（后续不再提示）：{title}"
                )
        return duration

    def _query_cache_key(self, query: LyricsQuery) -> Tuple[Any, ...]:
        """构造查询缓存 key，别名集合指纹参与去重。"""
        alias_fingerprint = tuple(
            sorted(
                tuple(sorted(normalize_artist(alias)))
                for alias in query.artist_aliases
            )
        )
        return (
            query.title,
            query.artists,
            query.album,
            query.album_artist,
            query.duration,
            alias_fingerprint,
            self._translation_mode,
            tuple(provider.name for provider in self._providers),
            self._max_candidates,
        )

    def _prefetch_artist_aliases(self, music: Any, query: LyricsQuery) -> LyricsQuery:
        """别名来自 MP 原生表 ``musicartistalias``，插件不再自动采集，直接返回。"""
        return query

    def _collect_with_report(self, music: Any, artists: Any) -> None:
        """插件不再自动采集或写入别名，保留空实现以兼容旧调用路径。"""
        return None

    def _run_providers(
        self, query: LyricsQuery
    ) -> Tuple[
        List[MusicLyrics],
        MatchDiagnostics,
        Dict[Tuple[str, str], bool],
        Dict[Tuple[str, str], str],
    ]:
        """串行探测全部源，返回候选、诊断、翻译映射与命中依据映射。"""
        deadline = time.monotonic() + _TOTAL_BUDGET_SECONDS
        results: List[MusicLyrics] = []
        translations: Dict[Tuple[str, str], bool] = {}
        reasons: Dict[Tuple[str, str], str] = {}
        diagnostics = MatchDiagnostics()
        with diagnostics:
            for provider in self._providers:
                if time.monotonic() >= deadline:
                    logger.info(
                        f"【多源歌词】单歌预算 {_TOTAL_BUDGET_SECONDS:g}s 已耗尽，"
                        f"返回已有 {len(results)} 个候选"
                    )
                    break
                diagnostics.set_provider(provider.name)
                try:
                    provider_result = provider.fetch(query, deadline)
                except DeadlineExceeded:
                    logger.info(
                        f"【多源歌词】{provider.name} 因总预算耗尽中止，"
                        f"返回已有 {len(results)} 个候选"
                    )
                    break
                except Exception as error:  # 单源异常隔离，绝不影响其它源
                    diagnostics.mark_error(provider.name)
                    logger.warning(
                        f"【多源歌词】{provider.name} 异常（{error.__class__.__name__}）：{error}"
                    )
                    continue
                if not provider_result:
                    continue
                lyrics = self._to_music_lyrics(provider_result)
                if lyrics is not None:
                    results.append(lyrics)
                    key = (lyrics.provider, str(lyrics.provider_id or ""))
                    translations[key] = bool(provider_result.payload.translation_lrc)
                    reasons[key] = provider_result.match_reason
        return results, diagnostics, translations, reasons

    @staticmethod
    def _has_high_confidence(results: List[MusicLyrics]) -> bool:
        """候选里是否有达到高置信阈值的命中（≥80 分，如标题命中/专辑对齐）。"""
        return any(
            int(getattr(item, "match_score", 0) or 0) >= _HIGH_CONFIDENCE_SCORE
            for item in results
        )

    @staticmethod
    def _format_diagnostics(diagnostics: MatchDiagnostics) -> str:
        """把单曲诊断汇总为一行明细（只含各源计数，不逐条打印候选）。"""
        labels = getattr(diagnostics, "providers", {}) or {}
        parts: List[str] = []
        for name, info in labels.items():
            eligible = int(info.get("eligible") or 0)
            searched = int(info.get("searched") or 0)
            if eligible:
                parts.append(f"{name}=命中{eligible}")
                continue
            if not searched:
                parts.append(f"{name}={'请求失败' if info.get('error') else '无结果'}")
                continue
            reasons = info.get("reasons") or {}
            detail = "/".join(
                f"{_MISS_REASON_LABELS.get(reason, reason)}"
                + (f"×{count}" if int(count) > 1 else "")
                for reason, count in reasons.items()
            )
            parts.append(f"{name}={detail or '均被淘汰'}")
        return "；".join(parts) or "无诊断数据"

    # ------------------------------------------------------------------ #
    # 专辑级兜底
    # ------------------------------------------------------------------ #
    @staticmethod
    def _album_cache_key(query: LyricsQuery) -> Tuple[Any, ...]:
        """专辑缓存键：专辑名 + 艺人 + 曲目总数（同一专辑的所有曲目一致）。"""
        return (
            query.album,
            tuple(query.album_artists),
            query.total_tracks,
            tuple(query.album_aliases),
        )

    def _album_fallback(
        self,
        query: LyricsQuery,
        seeds: Optional[Dict[str, List[Any]]] = None,
    ) -> Optional[MusicLyrics]:
        """
        专辑兜底：站点专辑曲目表按「碟号+曲序 → 时长」对齐后直接取词。

        只在单曲/别名两层都未命中时调用；整张曲目表按专辑缓存 1 小时，
        同专辑后续曲目不再重复搜索。任何异常都只记日志，不阻断刮削。

        宿主未给 ``total_tracks``、且单曲层淘汰了「标题对不上但主艺人全中 +
        时长几乎相同 + 自带专辑名」的强候选时，改用该候选的**站点专辑名**
        反查曲目表（只派生一层，不递归），并要求对齐到的曲目 ``provider_id``
        与种子一致。这样既不放松专辑名准入，又能绕开 total_tracks 缺失。

        :param seeds: ``{provider_name: [Candidate, ...]}``，来自 L1 诊断
        """
        if not query.album:
            return None
        seeds = seeds or {}
        deadline = time.monotonic() + _ALBUM_BUDGET_SECONDS
        for provider in self._providers:
            try:
                provider_seeds = seeds.get(provider.name) or []
                seed = provider_seeds[0] if provider_seeds else None
                album_query = query
                expected_id = ""
                derived = False
                # 只有 total_tracks 未知时才需要派生；已知时曲目数本身就足以准入，
                # 继续走原来的专辑名检索，避免额外改变行为。
                if seed is not None and query.total_tracks is None and str(seed.album or "").strip():
                    album_query = replace(
                        query, album=str(seed.album), album_aliases=()
                    )
                    expected_id = str(seed.provider_id or "")
                    derived = True
                cache_key = self._album_cache_key(album_query)
                ref = self._album_cache.get((provider.name, cache_key))
                if ref is None:
                    ref = provider.resolve_album(album_query, deadline)
                    self._album_cache.set((provider.name, cache_key), ref or False)
                    if ref is not None:
                        logger.info(
                            f"【多源歌词】专辑解析"
                            f"{'（候选派生）' if derived else ''}："
                            f"{album_query.album} → {provider.name}"
                            f"《{ref.title}》（{ref.track_count} 首）"
                        )
                if not ref:
                    continue
                aligned = align_album_track(album_query, ref.tracks)
                if aligned is None:
                    logger.debug(
                        f"【多源歌词】{provider.name} 专辑 {ref.title} 无法对齐："
                        f"曲序={album_query.track_number} 时长={album_query.duration} "
                        f"曲目={ref.track_count}"
                    )
                    continue
                track, evidence = aligned
                # 派生专辑必须命中同一个曲目：专辑里同名/同时长的其它曲目一律拒绝。
                if expected_id and str(track.provider_id) != expected_id:
                    logger.debug(
                        f"【多源歌词】{provider.name} 派生专辑曲目不一致："
                        f"对齐到 {track.provider_id}，种子 {expected_id}，放弃"
                    )
                    continue
                result = provider.fetch_album_track(track, deadline)
                if not result:
                    continue
                lyrics = self._to_music_lyrics(result)
                if lyrics is None:
                    continue
                logger.info(
                    f"【多源歌词】专辑补齐"
                    f"{'（候选派生）' if derived else ''}：{query.title} → "
                    f"{provider.name}《{ref.title}》{track.title}｜{evidence}"
                )
                return lyrics
            except DeadlineExceeded:
                logger.info("【多源歌词】专辑兜底预算耗尽，跳过剩余源")
                break
            except Exception as error:  # 专辑兜底失败绝不能阻断刮削
                logger.warning(
                    f"【多源歌词】{provider.name} 专辑兜底异常"
                    f"（{error.__class__.__name__}）：{error}"
                )
                continue
        return None

    def _retry_with_mb_aliases(
        self,
        music: Any,
        query: LyricsQuery,
    ) -> Tuple[
        List[MusicLyrics],
        LyricsQuery,
        Optional[MatchDiagnostics],
        Dict[Tuple[str, str], bool],
        Dict[Tuple[str, str], str],
    ]:
        """艺人未命中时采集一次 MB 别名，若有新别名则重试一次匹配。

        :return: ``(候选, 查询, 重试诊断, 翻译映射, 命中依据映射)``；
            未真正重试时诊断为 None。
        """
        if not query.artists:
            return [], query, None, {}, {}
        self._collect_with_report(music, query.artists)
        updated = self._build_query(music)
        if tuple(updated.artist_aliases) == tuple(query.artist_aliases):
            logger.debug(f"【多源歌词】未获得新别名，跳过重试：{query.title}")
            return [], updated, None, {}, {}
        logger.debug(f"【多源歌词】别名更新，重试一次匹配：{query.title}")
        results, diagnostics, translations, reasons = self._run_providers(updated)
        return results, updated, diagnostics, translations, reasons

    def _update_artist_stats(
        self,
        query: LyricsQuery,
        results: List[MusicLyrics],
        artist_miss: bool,
    ) -> None:
        """每首歌为查询涉及的艺人累加查询/命中/未命中统计。"""
        if not query.artists:
            return
        hit = bool(results)
        try:
            store = self._get_alias_store()
            for artist in query.artists:
                store.record_stats(artist, hit=hit, miss=not hit and artist_miss)
        except Exception as error:
            logger.debug(f"【多源歌词】更新别名统计失败：{error}")

    def _to_music_lyrics(self, result: ProviderLyrics) -> Optional[MusicLyrics]:
        """把 Provider 结果按当前翻译模式转换为 MusicLyrics。"""
        payload = result.payload
        synced, plain = build_lyrics(
            payload.original_lrc,
            payload.translation_lrc,
            self._translation_mode,
        )
        if not synced and not plain:
            return None
        return MusicLyrics(
            provider=payload.provider,
            provider_id=payload.provider_id,
            synced_lyrics=synced,
            plain_lyrics=plain,
            match_score=int(result.match_score),
            provider_priority=int(result.provider_priority),
        )

    # ------------------------------------------------------------------ #
    # 宿主页面 / API
    # ------------------------------------------------------------------ #
    def get_api(self) -> List[Dict[str, Any]]:
        """注册别名库管理 API（均需 bear 鉴权）。"""
        return [
            {
                "path": "/aliases",
                "endpoint": self.api_aliases,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "列出全部艺人别名记录",
            },
            {
                "path": "/alias",
                "endpoint": self.api_alias,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询单个艺人的别名详情",
            },
            {
                "path": "/alias/add",
                "endpoint": self.api_alias_add,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "新增手工别名",
            },
            {
                "path": "/alias/update",
                "endpoint": self.api_alias_update,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "修改别名值",
            },
            {
                "path": "/alias/delete",
                "endpoint": self.api_alias_delete,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "删除单个别名",
            },
            {
                "path": "/alias/refresh",
                "endpoint": self.api_alias_refresh,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "返回「不再自动采集」提示（兼容旧前端）",
            },
            {
                "path": "/source",
                "endpoint": self.api_source,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "别名数据来源说明",
            },
            {
                "path": "/artist/delete",
                "endpoint": self.api_artist_delete,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "删除整条艺人别名记录",
            },
        ]

    # ------------------------------------------------------------------ #
    # 别名库 API 实现
    # ------------------------------------------------------------------ #
    @staticmethod
    def _api_args(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """把 POST body 与查询参数合并为普通字典。"""
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _pick_value(payload: Dict[str, Any], keys: List[str], fallback: str = "") -> str:
        """从 body 字典中按候选键取值。"""
        for key in keys:
            value = payload.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return fallback

    def api_aliases(self) -> Dict[str, Any]:
        """返回全部艺人别名记录，供前端表格展示。"""
        try:
            records = self._get_alias_store().list_records()
        except Exception as error:
            logger.warning(f"【多源歌词】读取别名列表失败：{error}")
            return {"artists": [], "success": False, "message": str(error)}
        return {"artists": records}

    def api_alias(self, artist: str = "") -> Dict[str, Any]:
        """返回单个艺人的别名详情。"""
        record = None
        try:
            record = self._get_alias_store().get_record(artist)
        except Exception as error:
            logger.warning(f"【多源歌词】读取别名详情失败：{error}")
        if record is None:
            return {"success": False, "message": "艺人不存在"}
        return record

    def api_alias_add(
        self,
        payload: Optional[Dict[str, Any]] = None,
        artist: str = "",
        alias: str = "",
        mb_artist_id: str = "",
    ) -> Dict[str, Any]:
        """手工新增别名；新艺人必须提供 36 位 MB 艺人 ID。"""
        data = self._api_args(payload)
        artist = self._pick_value(data, ["artist", "name"], artist)
        alias = self._pick_value(data, ["alias", "value"], alias)
        mb_artist_id = self._pick_value(
            data, ["mb_artist_id", "musicbrainz_artist_id", "mbid"], mb_artist_id
        )
        try:
            result = self._get_alias_store().add_alias(
                artist, alias, source="manual", mb_artist_id=mb_artist_id
            )
        except Exception as error:
            logger.warning(f"【多源歌词】新增别名失败：{error}")
            return {"success": False, "message": str(error)}
        if result.get("success") and artist:
            result["record"] = self._get_alias_store().get_record(artist)
        return result

    def api_alias_update(
        self,
        payload: Optional[Dict[str, Any]] = None,
        artist: str = "",
        old_alias: str = "",
        new_alias: str = "",
    ) -> Dict[str, Any]:
        """修改别名值。"""
        data = self._api_args(payload)
        artist = self._pick_value(data, ["artist", "name"], artist)
        old_alias = self._pick_value(data, ["old_alias", "alias"], old_alias)
        new_alias = self._pick_value(data, ["new_alias", "new_value"], new_alias)
        try:
            result = self._get_alias_store().update_alias(artist, old_alias, new_alias)
        except Exception as error:
            logger.warning(f"【多源歌词】修改别名失败：{error}")
            return {"success": False, "message": str(error)}
        if result.get("success"):
            result["record"] = self._get_alias_store().get_record(artist)
        return result

    def api_alias_delete(
        self,
        payload: Optional[Dict[str, Any]] = None,
        artist: str = "",
        alias: str = "",
    ) -> Dict[str, Any]:
        """删除单个别名。"""
        data = self._api_args(payload)
        artist = self._pick_value(data, ["artist", "name"], artist)
        alias = self._pick_value(data, ["alias", "value"], alias)
        try:
            result = self._get_alias_store().delete_alias(artist, alias)
        except Exception as error:
            logger.warning(f"【多源歌词】删除别名失败：{error}")
            return {"success": False, "message": str(error)}
        if result.get("success"):
            result["record"] = self._get_alias_store().get_record(artist)
        return result

    def api_alias_refresh(
        self,
        payload: Optional[Dict[str, Any]] = None,
        artist: str = "",
    ) -> Dict[str, Any]:
        """强制从 MusicBrainz 重新采集并落库。"""
        data = self._api_args(payload)
        artist = self._pick_value(data, ["artist", "name"], artist)
        try:
            return self._get_alias_store().refresh_from_mb(artist)
        except Exception as error:
            logger.warning(f"【多源歌词】刷新别名失败：{error}")
            return {"success": False, "message": str(error)}

    def api_source(self) -> Dict[str, Any]:
        """返回别名库数据来源，供页面显示提示条。"""
        return {
            "source": "moviepilot.musicartistalias",
            "readonly_auto": True,
            "editable": True,
        }

    def api_artist_delete(
        self,
        payload: Optional[Dict[str, Any]] = None,
        artist: str = "",
    ) -> Dict[str, Any]:
        """删除整条艺人记录。"""
        data = self._api_args(payload)
        artist = self._pick_value(data, ["artist", "name"], artist)
        try:
            return self._get_alias_store().delete_artist(artist)
        except Exception as error:
            logger.warning(f"【多源歌词】删除艺人失败：{error}")
            return {"success": False, "message": str(error)}

    @staticmethod
    def get_render_mode() -> Tuple[str, Optional[str]]:
        """声明插件渲染模式：存在联邦构建产物时使用 Vue 别名库页面。"""
        remote_entry = Path(__file__).parent / "dist" / "assets" / "remoteEntry.js"
        if remote_entry.is_file():
            return "vue", "dist/assets"
        return "vuetify", None

    def get_page(self) -> Optional[List[Dict[str, Any]]]:
        """vue 模式下页面由联邦组件渲染，无需额外 JSON 页面定义。"""
        return []

    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """返回 Vuetify 配置表单与默认值。"""
        source_items = [
            {"title": _SOURCE_LABELS[name], "value": name} for name in _VALID_SOURCES
        ]
        translation_items = [
            {"title": _TRANSLATION_LABELS[mode], "value": mode}
            for mode in TRANSLATION_MODES
        ]
        form = [
            {
                "component": "VForm",
                "content": [
                    {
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
                                                "聚合网易云、QQ 音乐、酷狗三个歌词源，"
                                                "逐源串行探测并向宿主提供歌词候选；"
                                                "整理入库时只在本地媒体库副本里删除逐字内嵌歌词"
                                                "（可在配置中关闭）。\n"
                                                "匹配要求标题命中且艺人对上（有艺人信息时），"
                                                "时长差超过 10 秒的候选直接淘汰。\n"
                                                "别名库数据来自 MP 原生 musicartistalias 表，"
                                                "插件只读匹配、仅页面手工写入。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                            "hint": "总开关",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 9},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "enabled_sources",
                                            "label": "启用的歌词源",
                                            "items": source_items,
                                            "multiple": True,
                                            "chips": True,
                                            "hint": "三源逐首串行探测；单源失败不影响其它源",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "translation_mode",
                                            "label": "翻译模式",
                                            "items": translation_items,
                                            "hint": "仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "request_interval",
                                            "label": "请求间隔（秒）",
                                            "type": "number",
                                            "step": 0.1,
                                            "placeholder": "0.3",
                                            "hint": "同一域名相邻请求的最小间隔",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "timeout",
                                            "label": "单请求超时（秒）",
                                            "type": "number",
                                            "placeholder": "8",
                                            "hint": "单首总预算固定 25 秒",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "max_candidates",
                                            "label": "最多候选数",
                                            "type": "number",
                                            "placeholder": "4",
                                            "hint": "每个源最多一条，超出时按匹配分截断",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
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
                                                "内嵌逐字歌词清理：刮削开始即登记任务，"
                                                "一旦确认本插件刚为这首歌返回过同步歌词，"
                                                "就删除音频内的逐字歌词标签（A2 增强 LRC，"
                                                "字前带 <mm:ss.xx>）。不再要求同目录已有 .lrc"
                                                "（开启 extra_first_enabled 时旁挂歌词会被"
                                                "OpenlistMover 秒级移走）。\n"
                                                "默认 dry-run 只记日志不改文件；确认无误后再关闭。"
                                                "只处理本地存储，云端副本需重新整理或手动处理。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "embedded_word_cleanup_enabled",
                                            "label": "清理内嵌逐字歌词",
                                            "hint": "关闭后不监听刮削/整理完成事件",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "embedded_word_cleanup_dry_run",
                                            "label": "仅试运行（dry-run）",
                                            "hint": "只记录将删除的标签，不写文件",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "embedded_word_notify",
                                            "label": "清理后通知",
                                            "hint": "每个目录合并为一条通知",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "embedded_word_stable_seconds",
                                            "label": "文件稳定等待（秒）",
                                            "type": "number",
                                            "placeholder": "2",
                                            "hint": "音频签名连续不变多久后开始检查",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "embedded_word_poll_seconds",
                                            "label": "轮询间隔（秒）",
                                            "type": "number",
                                            "placeholder": "1",
                                            "hint": "等待同步歌词记录的检查间隔",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "embedded_word_max_wait_seconds",
                                            "label": "最长等待（秒）",
                                            "type": "number",
                                            "placeholder": "900",
                                            "hint": "超时后放弃本目录；云盘搬运前完成清理",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ]
        defaults = {
            "enabled": True,
            "enabled_sources": list(DEFAULT_SOURCES),
            "translation_mode": "merge",
            "request_interval": 0.3,
            "timeout": 8,
            "max_candidates": 4,
            "embedded_word_cleanup_enabled": True,
            "embedded_word_cleanup_dry_run": True,
            "embedded_word_stable_seconds": 2,
            "embedded_word_poll_seconds": 1,
            "embedded_word_max_wait_seconds": 900,
            "embedded_word_notify": False,
        }
        return form, defaults

    @staticmethod
    def get_command() -> Optional[List[Dict[str, Any]]]:
        """不注册远程命令。"""
        return []
