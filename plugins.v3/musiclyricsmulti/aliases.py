"""
艺人别名库适配层：对外保持原有 :class:`AliasStore` 接口，内部全部转到
``shared_aliases``（与 MusicTagGuard 共用的 SQLite 库）。

- 数据库默认 ``/config/music_artist_aliases.db``（env ``MUSICTAGGUARD_ALIAS_DB``
  可覆盖），不再读写插件 data 里的 JSON；启动时调用一次
  :func:`shared_aliases.migrate_from_lyrics` 幂等导入旧结构；
- 别名来源优先级、归一化、7 天缓存、每小时预算、MB 查询全部复用共享库实现；
- 任何共享库/网络异常都静默降级（返回空结果或日志），不影响歌词主流程。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import shared_aliases as shared
from .log import logger
from .match import iter_artist_ids, iter_artist_names

#: 旧版插件 data 中保存别名库的键名（仅用于首次迁移）
DATA_KEY = "artist_aliases"

#: 别名来源优先级（数值越大越优先）
SOURCE_PRIORITY: Dict[str, int] = dict(shared.SOURCE_PRIORITY)

#: 每个进程每小时最多查询次数（默认值，可由插件配置覆盖）
DEFAULT_MB_BUDGET = shared.DEFAULT_MB_BUDGET
_MB_WINDOW_SECONDS = shared._MB_WINDOW_SECONDS
_MB_TIMEOUT_SECONDS = shared._MB_DEFAULT_TIMEOUT

#: 同一艺人的 MB 结果缓存天数
_MB_CHECK_DAYS = 7
_MB_CHECK_SECONDS = _MB_CHECK_DAYS * 24 * 3600

#: 统计信息存于共享库 meta 表的键前缀
_STATS_PREFIX = "lyrics_stats:"

#: 进程级预算计数（多个插件实例共享，符合「每进程每小时」语义）
_MB_BUDGET_LOCK = threading.Lock()
_MB_QUERY_TIMES: List[float] = []


def _mb_budget_available(limit: int) -> bool:
    """判断当前小时窗口内是否还有 MB 查询额度。"""
    if limit <= 0:
        return False
    now = time.time()
    with _MB_BUDGET_LOCK:
        while _MB_QUERY_TIMES and now - _MB_QUERY_TIMES[0] >= _MB_WINDOW_SECONDS:
            _MB_QUERY_TIMES.pop(0)
        return len(_MB_QUERY_TIMES) < limit


def _mb_record_query() -> None:
    """记录一次已发出的 MB 查询。"""
    with _MB_BUDGET_LOCK:
        _MB_QUERY_TIMES.append(time.time())


def _reset_mb_budget_for_tests() -> None:
    """清空进程级预算计数（仅供测试）。"""
    with _MB_BUDGET_LOCK:
        _MB_QUERY_TIMES.clear()


def _default_fetch_json(
    url: str,
    params: Dict[str, Any],
    timeout: float,
    headers: Dict[str, str],
) -> Any:
    """默认 HTTP 实现：用 httpx 同步 GET 并解析 JSON。"""
    import httpx

    response = httpx.get(
        url,
        params=params,
        timeout=timeout,
        headers=headers,
        follow_redirects=True,
    )
    response.raise_for_status()
    return response.json()


#: 可注入的 HTTP 函数签名：``(url, params, timeout, headers) -> JSON``
FetchJson = Callable[[str, Dict[str, Any], float, Dict[str, str]], Any]


def _empty_stats() -> Dict[str, Any]:
    """返回一份空的艺人统计结构。"""
    return {"queries": 0, "artist_hits": 0, "artist_misses": 0, "last_seen_at": None}


def _alias_key(value: object) -> str:
    """别名的归一化去重键；空名称返回空串。"""
    return shared.normalize(value).strip(shared._EDGE_PUNCT)


def _priority(source: Any) -> int:
    return SOURCE_PRIORITY.get(str(source or ""), 0)


class AliasStore:
    """
    艺人别名库读写与 MusicBrainz 采集（共享 SQLite 适配层）。

    :param get_data: 读取插件 data 的回调，签名 ``get_data(key) -> Any``
        （仅用于启动时一次性导入旧 JSON，之后不再读写）
    :param save_data: 写入插件 data 的回调，保留签名兼容但不再使用
    :param budget: 每进程每小时 MB 查询预算
    :param fetch_json: 可注入的 HTTP 实现，便于离线测试
    :param clock: 可注入的时钟，返回 Unix 秒
    """

    def __init__(
        self,
        get_data: Callable[[str], Any],
        save_data: Callable[[str, Any], Any],
        *,
        budget: int = DEFAULT_MB_BUDGET,
        fetch_json: Optional[FetchJson] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._get_data = get_data
        self._save_data = save_data
        self._budget = max(int(budget), 0)
        self._fetch_json: FetchJson = fetch_json or _default_fetch_json
        self._clock = clock or time.time
        self._lock = threading.Lock()
        # None 表示使用 shared_aliases 模块当前配置的库路径
        self._path: Optional[str] = None
        self._migrate_legacy_data()

    # ------------------------------------------------------------------ #
    # 配置 / 迁移
    # ------------------------------------------------------------------ #
    def set_budget(self, budget: int) -> None:
        """更新每小时 MB 查询预算。"""
        self._budget = max(int(budget), 0)

    def _migrate_legacy_data(self) -> None:
        """启动时把插件 data 里的旧 JSON 别名幂等导入共享库。"""
        try:
            data = self._get_data(DATA_KEY)
        except Exception as error:
            logger.debug(f"【多源歌词】读取旧别名数据失败：{error}")
            return
        if not isinstance(data, dict):
            return
        try:
            imported = shared.migrate_from_lyrics(data, path=self._path)
        except Exception as error:  # 迁移失败不影响插件启动
            logger.debug(f"【多源歌词】旧别名迁移失败：{error}")
            return
        if imported:
            logger.debug(
                f"【多源歌词】已把 {imported} 条旧别名导入共享库：{shared.db_path()}"
            )

    # ------------------------------------------------------------------ #
    # 底层工具
    # ------------------------------------------------------------------ #
    def _fetch(self, url: str, params: Dict[str, Any], timeout: float) -> Any:
        """把 4 参数的 HTTP 实现适配为共享库的 3 参数签名。"""
        headers = {
            "User-Agent": shared.MB_USER_AGENT,
            "Accept": "application/json",
        }
        return self._fetch_json(url, params, timeout, headers)

    def _budget_ok(self, label: str) -> bool:
        """预算检查 + 统一的 debug 日志。"""
        if _mb_budget_available(self._budget):
            return True
        logger.debug(
            f"【多源歌词】MusicBrainz 每小时预算 {self._budget} 次已用尽，跳过 {label}"
        )
        return False

    def _is_fresh(self, checked_at: Any) -> bool:
        """时间戳是否仍在 7 天缓存窗口内。"""
        if not checked_at:
            return False
        try:
            elapsed = self._clock() - float(checked_at)
        except (TypeError, ValueError):
            return False
        return elapsed < _MB_CHECK_SECONDS

    def _load_stats(self, artist_id: int) -> Dict[str, Any]:
        """从共享库 meta 表读取某艺人的统计（缺失时返回零值）。"""
        stats = _empty_stats()
        try:
            connection = shared.conn(self._path)
        except Exception:
            return stats
        try:
            row = connection.execute(
                "SELECT value FROM meta WHERE key=?",
                (f"{_STATS_PREFIX}{artist_id}",),
            ).fetchone()
        except Exception:
            row = None
        finally:
            try:
                connection.close()
            except Exception:
                pass
        if row is None or not row["value"]:
            return stats
        try:
            data = json.loads(row["value"])
        except (TypeError, ValueError):
            return stats
        if isinstance(data, dict):
            for key in stats:
                stats[key] = data.get(key, stats[key])
        return stats

    def _save_stats(self, artist_id: int, stats: Dict[str, Any]) -> None:
        """把某艺人的统计写回共享库 meta 表。"""
        payload = json.dumps(stats, ensure_ascii=False)
        try:
            connection = shared.conn(self._path)
        except Exception as error:
            logger.debug(f"【多源歌词】保存别名统计失败：{error}")
            return
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"{_STATS_PREFIX}{artist_id}", payload),
            )
            connection.execute("COMMIT")
        except Exception as error:
            try:
                connection.execute("ROLLBACK")
            except Exception:
                pass
            logger.debug(f"【多源歌词】保存别名统计失败：{error}")
        finally:
            try:
                connection.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # 读取接口
    # ------------------------------------------------------------------ #
    def artist_alias_names(self, artist: object) -> Tuple[str, ...]:
        """返回某艺人全部别名（按来源优先级排序，按归一化去重）。"""
        return tuple(
            value
            for source_values in self.aliases_by_source(artist).values()
            for value in source_values
        )

    def aliases_by_source(self, artist: object) -> Dict[str, List[str]]:
        """按来源分组返回别名，顺序遵循 manual > mp > musicbrainz。"""
        record = shared.lookup(artist, path=self._path)
        if record is None:
            return {}
        grouped: Dict[str, List[str]] = {}
        seen: set = set()
        for entry in sorted(
            record.alias_entries, key=lambda item: -_priority(item.get("source"))
        ):
            key = _alias_key(entry.get("value"))
            if not key or key in seen:
                continue
            seen.add(key)
            grouped.setdefault(str(entry.get("source") or ""), []).append(
                str(entry.get("value"))
            )
        return grouped

    def get_record(self, artist: object) -> Optional[Dict[str, Any]]:
        """返回 API 用的单条艺人记录；不存在时返回 None。"""
        record = shared.lookup(artist, path=self._path)
        if record is None:
            return None
        return self._serialize(record)

    def list_records(self) -> List[Dict[str, Any]]:
        """返回 API 用的全部艺人记录，按主名排序。"""
        records = [self._serialize(record) for record in shared.list_records(path=self._path)]
        records.sort(key=lambda item: item["artist"].casefold())
        return records

    def _serialize(self, record: shared.ArtistRecord) -> Dict[str, Any]:
        """把共享库记录投影为原有 API 返回结构。"""
        aliases = [entry["value"] for entry in record.alias_entries]
        sources: List[str] = []
        for entry in record.alias_entries:
            source = str(entry.get("source") or "")
            if source and source not in sources:
                sources.append(source)
        return {
            "artist": record.primary_name,
            "alias_count": len(aliases),
            "aliases": aliases,
            # 前端需要逐条展示来源与添加时间；aliases 保持纯字符串以兼容旧调用方。
            "alias_entries": [
                {
                    "value": entry["value"],
                    "source": entry.get("source") or "",
                    "added_at": entry.get("added_at"),
                }
                for entry in record.alias_entries
            ],
            "sources": sources,
            "mb_artist_id": record.mb_artist_id or "",
            "updated_at": record.updated_at,
            "mb_checked_at": record.mb_checked_at,
            "stats": self._load_stats(record.id),
        }

    def should_check(self, artist: object) -> bool:
        """判断是否需要向 MB 查询：无记录或 mb_checked_at 超过 7 天。"""
        record = shared.lookup(artist, path=self._path)
        if record is None:
            return True
        return not self._is_fresh(record.mb_checked_at)

    # ------------------------------------------------------------------ #
    # 手工维护
    # ------------------------------------------------------------------ #
    def add_alias(self, artist: str, alias: str, source: str = "manual") -> Dict[str, Any]:
        """新增别名；艺人不存在时自动创建记录。"""
        artist = str(artist or "").strip()
        alias = str(alias or "").strip()
        if not artist or not alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        before = shared.lookup(artist, path=self._path)
        if not shared.add_alias(artist, alias, source, path=self._path):
            return {"success": False, "message": "别名写入失败"}
        after = shared.lookup(artist, path=self._path) or shared.lookup(alias, path=self._path)
        added, changed = self._diff(before, after)
        if not added and not changed:
            return {"success": True, "message": "别名已存在", "added": 0, "changed": 0}
        logger.debug(f"【多源歌词】新增别名 {artist} ← {alias}（{source}）")
        return {"success": True, "message": "已新增别名", "added": added, "changed": changed}

    def update_alias(self, artist: str, old_alias: str, new_alias: str) -> Dict[str, Any]:
        """修改别名值（来源标记为 manual，保留 added_at）。"""
        artist = str(artist or "").strip()
        old_alias = str(old_alias or "").strip()
        new_alias = str(new_alias or "").strip()
        if not artist or not old_alias or not new_alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        record = shared.lookup(artist, path=self._path)
        if record is None:
            return {"success": False, "message": "艺人不存在"}
        old_key = _alias_key(old_alias)
        if not any(_alias_key(entry["value"]) == old_key for entry in record.alias_entries):
            return {"success": False, "message": "别名不存在"}
        if not shared.update_alias(artist, old_alias, new_alias, path=self._path):
            return {"success": False, "message": "别名不存在"}
        return {"success": True, "message": "已修改别名", "added": 0, "changed": 1}

    def delete_alias(self, artist: str, alias: str) -> Dict[str, Any]:
        """删除单个别名（保留艺人记录与统计）。"""
        artist = str(artist or "").strip()
        alias = str(alias or "").strip()
        if not artist or not alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        if shared.lookup(artist, path=self._path) is None:
            return {"success": False, "message": "艺人不存在"}
        if not shared.remove_alias(artist, alias, path=self._path):
            return {"success": False, "message": "别名不存在"}
        return {"success": True, "message": "已删除别名"}

    def delete_artist(self, artist: str) -> Dict[str, Any]:
        """删除整条艺人记录（含别名与统计）。"""
        artist = str(artist or "").strip()
        if not artist:
            return {"success": False, "message": "艺人名不能为空"}
        if not shared.delete_artist(artist, path=self._path):
            return {"success": False, "message": "艺人不存在"}
        return {"success": True, "message": "已删除该艺人"}

    @staticmethod
    def _diff(
        before: Optional[shared.ArtistRecord],
        after: Optional[shared.ArtistRecord],
    ) -> Tuple[int, int]:
        """比较两次记录，返回 ``(新增别名数, 来源升级数)``。"""
        if after is None:
            return 0, 0
        before_map = {
            entry["norm"]: entry.get("source") for entry in (before.alias_entries if before else [])
        }
        added = 0
        changed = 0
        for entry in after.alias_entries:
            norm = entry["norm"]
            if norm not in before_map:
                added += 1
            elif _priority(entry.get("source")) > _priority(before_map[norm]):
                changed += 1
        return added, changed

    # ------------------------------------------------------------------ #
    # 统计
    # ------------------------------------------------------------------ #
    def record_stats(self, artist: str, *, hit: bool, miss: bool = False) -> None:
        """累加某艺人的查询/命中/未命中统计（只更新已存在的记录）。"""
        artist = str(artist or "").strip()
        if not artist:
            return
        record = shared.lookup(artist, path=self._path)
        if record is None:
            return
        stats = self._load_stats(record.id)
        stats["queries"] = int(stats.get("queries") or 0) + 1
        if hit:
            stats["artist_hits"] = int(stats.get("artist_hits") or 0) + 1
        if miss:
            stats["artist_misses"] = int(stats.get("artist_misses") or 0) + 1
        stats["last_seen_at"] = int(self._clock())
        self._save_stats(record.id, stats)

    # ------------------------------------------------------------------ #
    # MusicBrainz 采集
    # ------------------------------------------------------------------ #
    def collect_for_music(self, music: Any) -> Tuple[str, ...]:
        """
        按当前歌曲采集艺人别名，遵循「ID 优先、名字兜底」策略：

        a. ``music.artist_ids`` 存在时，逐个按 MB artist id 直查 name + aliases；
        b. 没有可用 id（或全部失败）时，用 :func:`shared.resolve_artist` 以名字
           查询——内部已包含 recording 锚点与 alias 兜底。

        7 天缓存读共享库 ``artists.mb_checked_at``；单次失败静默。
        返回本次涉及艺人当前的全部别名（按归一化去重）。
        """
        names = iter_artist_names(getattr(music, "artists", None))
        if not names:
            album_artist = str(getattr(music, "album_artist", None) or "").strip()
            if album_artist:
                names = (album_artist,)
        artist_ids = iter_artist_ids(getattr(music, "artist_ids", None))
        title = str(getattr(music, "title", None) or "").strip()

        # a. 按 artist id 直查：单个 id 失败不影响其它 id
        handled = False
        for mbid in artist_ids:
            try:
                if self._mb_id_recently_checked(mbid):
                    handled = True
                    continue
                if not self._budget_ok(mbid):
                    continue
                _mb_record_query()
                if shared.resolve_by_id(
                    mbid,
                    path=self._path,
                    fetch_json=self._fetch,
                    timeout=_MB_TIMEOUT_SECONDS,
                ) is not None:
                    handled = True
            except Exception as error:  # 任何异常都只影响这一个 id
                logger.debug(f"【多源歌词】MusicBrainz 按 id 采集失败 {mbid}：{error}")
        if handled:
            return self._music_alias_union(names)

        # b. 名字兜底：共享库内部先查本地，再走 artist/alias + recording 锚点
        for name in names:
            try:
                record = shared.lookup(name, path=self._path)
                if record is not None and not self.should_check(name):
                    continue  # 7 天缓存内，无需重新查询
                if not self._budget_ok(name):
                    continue
                _mb_record_query()
                if record is not None and record.mb_artist_id:
                    shared.resolve_by_id(
                        record.mb_artist_id,
                        path=self._path,
                        fetch_json=self._fetch,
                        timeout=_MB_TIMEOUT_SECONDS,
                    )
                else:
                    shared.resolve_artist(
                        name,
                        title_hint=title,
                        timeout=_MB_TIMEOUT_SECONDS,
                        path=self._path,
                        fetch_json=self._fetch,
                        budget=self._budget,
                    )
            except Exception as error:  # 单艺人失败不影响其它艺人
                logger.debug(f"【多源歌词】MusicBrainz 名字采集失败 {name}：{error}")
        return self._music_alias_union(names)

    def _music_alias_union(self, names: Iterable[str]) -> Tuple[str, ...]:
        """合并若干艺人名对应的全部别名，按归一化去重。"""
        merged: List[str] = []
        seen: set = set()
        for name in names:
            for value in self.artist_alias_names(name):
                key = _alias_key(value)
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(value)
        return tuple(merged)

    def _mb_id_recently_checked(self, mbid: str) -> bool:
        """判断某 MB artist id 是否仍在 7 天缓存窗口内。"""
        mbid = str(mbid or "").strip()
        if not mbid:
            return False
        for record in shared.list_records(path=self._path):
            if str(record.mb_artist_id or "") != mbid:
                continue
            return self._is_fresh(record.mb_checked_at)
        return False

    def collect_from_mb(
        self,
        artist: str,
        *,
        force: bool = False,
    ) -> Tuple[str, ...]:
        """
        按需向 MusicBrainz 采集别名并落库，返回该艺人当前全部别名。

        - ``force=False`` 时遵守 7 天缓存与每小时预算；
        - 任何网络/解析失败都静默返回已有别名，不抛出异常。
        """
        artist = str(artist or "").strip()
        if not artist:
            return ()
        if not force and not self.should_check(artist):
            return self.artist_alias_names(artist)
        if not self._budget_ok(artist):
            return self.artist_alias_names(artist)

        record = shared.lookup(artist, path=self._path)
        _mb_record_query()
        resolved = None
        try:
            if record is not None and record.mb_artist_id:
                resolved = shared.resolve_by_id(
                    record.mb_artist_id,
                    path=self._path,
                    fetch_json=self._fetch,
                    timeout=_MB_TIMEOUT_SECONDS,
                )
            else:
                resolved = shared.resolve_artist(
                    artist,
                    timeout=_MB_TIMEOUT_SECONDS,
                    path=self._path,
                    fetch_json=self._fetch,
                    budget=self._budget,
                )
        except Exception as error:  # 失败静默，不阻断歌词流程
            logger.debug(f"【多源歌词】MusicBrainz 采集失败（{error.__class__.__name__}）：{error}")
        if resolved is None:
            logger.debug(f"【多源歌词】MusicBrainz 未获得可用结果：{artist}")
        return self.artist_alias_names(artist)

    def refresh_from_mb(self, artist: str) -> Dict[str, Any]:
        """
        手动新增/刷新艺人：先建档，再尽力向 MusicBrainz 采集别名。

        手动添加不能被 MB 阻塞——建档成功即视为成功；采集失败（busy/网络/
        预算用尽/未命中）只降低提示文案，仍返回 ``success=True``，稍后可再刷新。
        任何异常都不外抛。
        """
        artist = str(artist or "").strip()
        if not artist:
            return {"success": False, "message": "艺人名不能为空"}

        before = shared.lookup(artist, path=self._path)
        # 先确保记录存在：已存在则原样保留（别名/来源不受影响）
        ensured = shared.upsert(artist, None, [], "manual", path=self._path)
        record = shared.lookup(artist, path=self._path) or ensured
        if record is None:
            return {"success": False, "message": "艺人记录写入失败"}

        budget_blocked = not _mb_budget_available(self._budget)
        if not budget_blocked:
            try:
                _mb_record_query()
                if record.mb_artist_id:
                    shared.resolve_by_id(
                        record.mb_artist_id,
                        path=self._path,
                        fetch_json=self._fetch,
                        timeout=_MB_TIMEOUT_SECONDS,
                    )
                else:
                    shared.resolve_artist(
                        artist,
                        timeout=_MB_TIMEOUT_SECONDS,
                        path=self._path,
                        fetch_json=self._fetch,
                        budget=self._budget,
                        skip_local=True,
                    )
            except Exception as error:  # 采集失败不阻断建档
                logger.debug(
                    f"【多源歌词】MusicBrainz 采集失败（{error.__class__.__name__}）：{error}"
                )

        after = shared.lookup(artist, path=self._path) or record
        collected = len(after.alias_entries)
        if collected:
            added, changed = self._diff(before, after)
            return {
                "success": True,
                "collected": collected,
                "message": f"已采集 {collected} 个别名",
                "added": added,
                "changed": changed,
                "aliases": [entry["value"] for entry in after.alias_entries],
                "record": self._serialize(after),
            }

        if budget_blocked or self._shared_budget_exhausted():
            message = (
                f"已创建艺人「{artist}」；MusicBrainz 已达每小时上限，"
                "稍后可点「刷新」重新采集"
            )
        else:
            message = (
                f"已创建艺人「{artist}」；MusicBrainz 暂时不可用（或已达每小时上限），"
                "稍后可点「刷新」重新采集"
            )
        return {
            "success": True,
            "collected": 0,
            "message": message,
            "record": self._serialize(after),
        }

    def _shared_budget_exhausted(self) -> bool:
        """共享库 meta 中的 MB 每小时额度是否已用尽。"""
        try:
            connection = shared.conn(self._path)
        except Exception:
            return False
        try:
            window = int(time.time() // _MB_WINDOW_SECONDS)
            row = connection.execute(
                "SELECT value FROM meta WHERE key=?", (f"mb_budget:{window}",)
            ).fetchone()
            if row is None or row["value"] is None:
                return False
            return int(row["value"]) >= self._budget
        except Exception:
            return False
        finally:
            try:
                connection.close()
            except Exception:
                pass
