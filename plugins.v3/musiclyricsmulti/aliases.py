"""
艺人别名库：持久化存储、合并规则与 MusicBrainz 自动采集。

数据由插件 data 保存（``get_data`` / ``save_data`` 回调），结构见 DESIGN_ALIAS.md::

    {
      "YUQI": {
        "mb_artist_id": "…",
        "updated_at": 1764403000,
        "mb_checked_at": 1764403000,
        "aliases": [{"value": "宋雨琦", "source": "musicbrainz", "added_at": …}],
        "stats": {"queries": 0, "artist_hits": 0, "artist_misses": 0,
                  "last_seen_at": 1764403000}
      }
    }

- key 为主名，查找时按 :func:`match.normalize_artist` 归一化比较；
- 同一别名按归一化去重，``source`` 优先级 manual > mp > musicbrainz；
- 所有读-改-写都在实例锁内一次完成，避免并发覆盖；
- MusicBrainz 失败一律静默降级为空，不影响歌词主流程。
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .log import logger
from .match import normalize_artist

#: 插件 data 中保存别名库的键名
DATA_KEY = "artist_aliases"

#: 别名来源优先级（数值越大越优先）
SOURCE_PRIORITY: Dict[str, int] = {"manual": 3, "mp": 2, "musicbrainz": 1}

#: MusicBrainz 查询地址与固定参数
_MB_ARTIST_URL = "https://musicbrainz.org/ws/2/artist"
_MB_TIMEOUT_SECONDS = 5.0
_MB_LIMIT = 5
_MB_USER_AGENT = (
    "MusicLyricsMulti/1.3.0 (https://github.com/Lyzd1/MoviePilot-Plugins)"
)

#: 每个进程每小时最多查询次数（默认值，可由插件配置覆盖）
DEFAULT_MB_BUDGET = 30
_MB_WINDOW_SECONDS = 3600
#: 同一艺人的 MB 结果缓存天数
_MB_CHECK_DAYS = 7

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


def _alias_key(value: object) -> Tuple[str, ...]:
    """别名的归一化去重键；空名称返回空元组。"""
    return tuple(sorted(normalize_artist(value)))


def _names_compatible(left: str, right: str) -> bool:
    """两个归一化名称是否相等或互相包含。"""
    if not left or not right:
        return False
    return left == right or left in right or right in left


def _sets_compatible(left: Iterable[str], right: Iterable[str]) -> bool:
    """两个归一化名称集合是否存在可匹配项。"""
    return any(_names_compatible(a, b) for a in left for b in right)


def _empty_stats() -> Dict[str, Any]:
    """返回一份空的艺人统计结构。"""
    return {"queries": 0, "artist_hits": 0, "artist_misses": 0, "last_seen_at": None}


def _ensure_record(record: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """把单条艺人记录规范为完整结构，容忍历史/残缺数据。"""
    if not isinstance(record, dict):
        record = {}
    aliases = record.get("aliases")
    if not isinstance(aliases, list):
        aliases = []
    cleaned_aliases: List[Dict[str, Any]] = []
    for entry in aliases:
        if not isinstance(entry, dict):
            continue
        value = str(entry.get("value") or "").strip()
        if not value:
            continue
        cleaned_aliases.append(
            {
                "value": value,
                "source": str(entry.get("source") or "manual"),
                "added_at": entry.get("added_at") or now or int(time.time()),
            }
        )
    stats = record.get("stats")
    if not isinstance(stats, dict):
        stats = {}
    for key, default in _empty_stats().items():
        stats.setdefault(key, default)
    return {
        "mb_artist_id": str(record.get("mb_artist_id") or ""),
        "updated_at": record.get("updated_at"),
        "mb_checked_at": record.get("mb_checked_at"),
        "aliases": cleaned_aliases,
        "stats": stats,
    }


def _merge_entries(
    existing: List[Dict[str, Any]],
    incoming: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    按「归一化去重 + 来源优先级」合并别名条目。

    :return: ``(合并结果, 新增数量, 覆盖数量)``
    """
    by_key: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    order: List[Tuple[str, ...]] = []
    for entry in existing:
        key = _alias_key(entry.get("value"))
        if not key:
            continue
        if key not in by_key:
            order.append(key)
        by_key[key] = entry

    added = 0
    changed = 0
    for entry in incoming:
        key = _alias_key(entry.get("value"))
        if not key:
            continue
        current = by_key.get(key)
        if current is None:
            by_key[key] = entry
            order.append(key)
            added += 1
            continue
        new_priority = SOURCE_PRIORITY.get(str(entry.get("source")), 0)
        old_priority = SOURCE_PRIORITY.get(str(current.get("source")), 0)
        if new_priority > old_priority:
            by_key[key] = entry
            changed += 1
    return [by_key[key] for key in order], added, changed


class AliasStore:
    """
    艺人别名库的读写与 MusicBrainz 采集。

    :param get_data: 读取插件 data 的回调，签名 ``get_data(key) -> Any``
    :param save_data: 写入插件 data 的回调，签名 ``save_data(key, value)``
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

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    def set_budget(self, budget: int) -> None:
        """更新每小时 MB 查询预算。"""
        self._budget = max(int(budget), 0)

    # ------------------------------------------------------------------ #
    # 底层读写
    # ------------------------------------------------------------------ #
    def _read(self) -> Dict[str, Any]:
        """读取并深拷贝别名库，异常时降级为空库。"""
        try:
            data = self._get_data(DATA_KEY)
        except Exception as error:  # 任何存储异常都不应阻断歌词流程
            logger.debug(f"【多源歌词】读取别名库失败：{error}")
            return {}
        if not isinstance(data, dict):
            return {}
        return copy.deepcopy(data)

    def _write(self, store: Dict[str, Any]) -> None:
        """写回别名库，异常时仅记录日志。"""
        try:
            self._save_data(DATA_KEY, store)
        except Exception as error:
            logger.warning(f"【多源歌词】保存别名库失败：{error}")

    @staticmethod
    def _find_key(store: Dict[str, Any], artist: object) -> Optional[str]:
        """按归一化比较查找记录 key（先比主名，再比已有别名值）。"""
        keys = normalize_artist(artist)
        if not keys:
            return None
        for key in store:
            if _sets_compatible(keys, normalize_artist(key)):
                return key
        for key, record in store.items():
            if not isinstance(record, dict):
                continue
            for entry in record.get("aliases") or []:
                if not isinstance(entry, dict):
                    continue
                if _sets_compatible(keys, normalize_artist(entry.get("value"))):
                    return key
        return None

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
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return {}
            record = _ensure_record(store.get(key), int(self._clock()))
        grouped: Dict[str, List[str]] = {}
        seen: Dict[str, str] = {}
        for entry in sorted(
            record["aliases"],
            key=lambda item: -SOURCE_PRIORITY.get(str(item.get("source")), 0),
        ):
            dedupe_key = _alias_key(entry["value"])
            if not dedupe_key or dedupe_key in seen:
                continue
            seen[dedupe_key] = entry["source"]
            grouped.setdefault(entry["source"], []).append(entry["value"])
        return grouped

    def get_record(self, artist: object) -> Optional[Dict[str, Any]]:
        """返回 API 用的单条艺人记录；不存在时返回 None。"""
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return None
            record = _ensure_record(store.get(key), int(self._clock()))
        return self._serialize(key, record)

    def list_records(self) -> List[Dict[str, Any]]:
        """返回 API 用的全部艺人记录，按主名排序。"""
        with self._lock:
            store = self._read()
            now = int(self._clock())
            records = [
                self._serialize(key, _ensure_record(record, now))
                for key, record in store.items()
            ]
        records.sort(key=lambda item: item["artist"].casefold())
        return records

    @staticmethod
    def _serialize(key: str, record: Dict[str, Any]) -> Dict[str, Any]:
        """把内部记录投影为 API 返回结构。"""
        aliases = [entry["value"] for entry in record["aliases"]]
        sources: List[str] = []
        for entry in record["aliases"]:
            source = str(entry.get("source") or "")
            if source and source not in sources:
                sources.append(source)
        return {
            "artist": key,
            "alias_count": len(aliases),
            "aliases": aliases,
            # 前端需要逐条展示来源与添加时间；aliases 保持纯字符串以兼容旧调用方。
            "alias_entries": [
                {
                    "value": entry["value"],
                    "source": entry.get("source") or "",
                    "added_at": entry.get("added_at"),
                }
                for entry in record["aliases"]
            ],
            "sources": sources,
            "mb_artist_id": record.get("mb_artist_id") or "",
            "updated_at": record.get("updated_at"),
            "mb_checked_at": record.get("mb_checked_at"),
            "stats": record.get("stats") or _empty_stats(),
        }

    def should_check(self, artist: object) -> bool:
        """判断是否需要向 MB 查询：无记录或 mb_checked_at 超过 7 天。"""
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return True
            checked = store[key].get("mb_checked_at") if isinstance(store[key], dict) else None
        if not checked:
            return True
        try:
            elapsed = self._clock() - float(checked)
        except (TypeError, ValueError):
            return True
        return elapsed >= _MB_CHECK_DAYS * 24 * 3600

    # ------------------------------------------------------------------ #
    # 手工维护
    # ------------------------------------------------------------------ #
    def add_alias(self, artist: str, alias: str, source: str = "manual") -> Dict[str, Any]:
        """新增别名；艺人不存在时自动创建记录。"""
        artist = str(artist or "").strip()
        alias = str(alias or "").strip()
        if not artist or not alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        now = int(self._clock())
        entry = {"value": alias, "source": source, "added_at": now}
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist) or artist
            record = _ensure_record(store.get(key), now)
            merged, added, changed = _merge_entries(record["aliases"], [entry])
            if not added and not changed:
                return {"success": True, "message": "别名已存在", "added": 0, "changed": 0}
            record["aliases"] = merged
            record["updated_at"] = now
            store[key] = record
            self._write(store)
        logger.debug(f"【多源歌词】新增别名 {artist} ← {alias}（{source}）")
        return {"success": True, "message": "已新增别名", "added": added, "changed": changed}

    def update_alias(self, artist: str, old_alias: str, new_alias: str) -> Dict[str, Any]:
        """修改别名值（来源标记为 manual，保留 added_at）。"""
        artist = str(artist or "").strip()
        old_alias = str(old_alias or "").strip()
        new_alias = str(new_alias or "").strip()
        if not artist or not old_alias or not new_alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        now = int(self._clock())
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return {"success": False, "message": "艺人不存在"}
            record = _ensure_record(store.get(key), now)
            old_key = _alias_key(old_alias)
            target: Optional[Dict[str, Any]] = None
            remaining: List[Dict[str, Any]] = []
            for entry in record["aliases"]:
                if target is None and _alias_key(entry["value"]) == old_key:
                    target = entry
                else:
                    remaining.append(entry)
            if target is None:
                return {"success": False, "message": "别名不存在"}
            new_entry = {
                "value": new_alias,
                "source": "manual",
                "added_at": target.get("added_at") or now,
            }
            merged, added, changed = _merge_entries(remaining, [new_entry])
            record["aliases"] = merged
            record["updated_at"] = now
            store[key] = record
            self._write(store)
        return {
            "success": True,
            "message": "已修改别名",
            "added": added,
            "changed": changed,
        }

    def delete_alias(self, artist: str, alias: str) -> Dict[str, Any]:
        """删除单个别名（保留艺人记录与统计）。"""
        artist = str(artist or "").strip()
        alias = str(alias or "").strip()
        if not artist or not alias:
            return {"success": False, "message": "艺人名与别名不能为空"}
        now = int(self._clock())
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return {"success": False, "message": "艺人不存在"}
            record = _ensure_record(store.get(key), now)
            target_key = _alias_key(alias)
            remaining = [
                entry
                for entry in record["aliases"]
                if _alias_key(entry["value"]) != target_key
            ]
            if len(remaining) == len(record["aliases"]):
                return {"success": False, "message": "别名不存在"}
            record["aliases"] = remaining
            record["updated_at"] = now
            store[key] = record
            self._write(store)
        return {"success": True, "message": "已删除别名"}

    def delete_artist(self, artist: str) -> Dict[str, Any]:
        """删除整条艺人记录（含别名与统计）。"""
        artist = str(artist or "").strip()
        if not artist:
            return {"success": False, "message": "艺人名不能为空"}
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return {"success": False, "message": "艺人不存在"}
            store.pop(key, None)
            self._write(store)
        return {"success": True, "message": "已删除该艺人"}

    # ------------------------------------------------------------------ #
    # 统计
    # ------------------------------------------------------------------ #
    def record_stats(self, artist: str, *, hit: bool, miss: bool = False) -> None:
        """累加某艺人的查询/命中/未命中统计。

        只更新别名库中已存在的艺人记录：避免为每首正常命中的歌都创建空记录，
        把别名面板的「艺人数」撑大。
        """
        artist = str(artist or "").strip()
        if not artist:
            return
        now = int(self._clock())
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return
            record = _ensure_record(store.get(key), now)
            stats = record["stats"]
            stats["queries"] = int(stats.get("queries") or 0) + 1
            if hit:
                stats["artist_hits"] = int(stats.get("artist_hits") or 0) + 1
            if miss:
                stats["artist_misses"] = int(stats.get("artist_misses") or 0) + 1
            stats["last_seen_at"] = now
            record["stats"] = stats
            store[key] = record
            self._write(store)

    # ------------------------------------------------------------------ #
    # MusicBrainz 采集
    # ------------------------------------------------------------------ #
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
        aliases, _, _, _ = self._collect(artist, force=force)
        return aliases

    def refresh_from_mb(self, artist: str) -> Dict[str, Any]:
        """强制重新采集（仍受每小时预算约束），返回新增/变更数量。"""
        artist = str(artist or "").strip()
        if not artist:
            return {"success": False, "message": "艺人名不能为空"}
        aliases, added, changed, queried = self._collect(artist, force=True)
        record = self.get_record(artist)
        if not queried and record is None:
            return {"success": False, "message": "MusicBrainz 查询失败或预算已用尽"}
        return {
            "success": True,
            "message": "已从 MusicBrainz 刷新",
            "added": added,
            "changed": changed,
            "aliases": list(aliases),
            "record": record,
        }

    def _collect(
        self,
        artist: str,
        *,
        force: bool,
    ) -> Tuple[Tuple[str, ...], int, int, bool]:
        """采集实现，返回``(别名, 新增数, 覆盖数, 是否真的发起查询)``。"""
        artist = str(artist or "").strip()
        if not artist:
            return (), 0, 0, False

        if not force and not self.should_check(artist):
            return self.artist_alias_names(artist), 0, 0, False

        if not _mb_budget_available(self._budget):
            logger.debug(
                f"【多源歌词】MusicBrainz 每小时预算 {self._budget} 次已用尽，跳过 {artist}"
            )
            return self.artist_alias_names(artist), 0, 0, False

        payload = self._query_mb(artist)
        if payload is None:
            return self.artist_alias_names(artist), 0, 0, True

        candidate = self._pick_candidate(payload, artist)
        if candidate is None:
            logger.info(
                f"【多源歌词】MusicBrainz 未找到可信匹配，不落库：{artist}"
            )
            self._mark_checked(artist)
            return self.artist_alias_names(artist), 0, 0, True

        added, changed = self._apply_candidate(artist, candidate)
        return self.artist_alias_names(artist), added, changed, True

    def _query_mb(self, artist: str) -> Optional[Any]:
        """发出一次 MB 查询；失败或预算不足时返回 None。"""
        params = {
            "query": f'artist:"{artist}"',
            "fmt": "json",
            "limit": str(_MB_LIMIT),
        }
        headers = {"User-Agent": _MB_USER_AGENT, "Accept": "application/json"}
        _mb_record_query()
        try:
            return self._fetch_json(
                _MB_ARTIST_URL, params, _MB_TIMEOUT_SECONDS, headers
            )
        except Exception as error:  # 失败静默，不阻断歌词流程
            logger.debug(
                f"【多源歌词】MusicBrainz 查询失败（{error.__class__.__name__}）：{error}"
            )
            return None

    @staticmethod
    def _pick_candidate(payload: Any, artist: str) -> Optional[Dict[str, Any]]:
        """选取 score 最高且名称可信的 MB 候选。"""
        if not isinstance(payload, dict):
            return None
        artists = payload.get("artists")
        if not isinstance(artists, list) or not artists:
            return None
        valid = [item for item in artists if isinstance(item, dict)]
        if not valid:
            return None
        best = max(valid, key=lambda item: item.get("score") or 0)
        query_keys = normalize_artist(artist)
        names = [best.get("name")]
        for alias in best.get("aliases") or []:
            if isinstance(alias, dict):
                names.append(alias.get("name"))
        for name in names:
            if _sets_compatible(query_keys, normalize_artist(name)):
                return best
        return None

    def _mark_checked(self, artist: str) -> None:
        """不确定匹配时只更新时间戳，避免短期内重复请求。"""
        now = int(self._clock())
        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                return
            record = _ensure_record(store.get(key), now)
            record["mb_checked_at"] = now
            store[key] = record
            self._write(store)

    def _apply_candidate(
        self,
        artist: str,
        candidate: Dict[str, Any],
    ) -> Tuple[int, int]:
        """把 MB 候选落库，返回``(新增数, 覆盖数)``。"""
        now = int(self._clock())
        main_name = str(candidate.get("name") or artist).strip() or artist
        main_keys = normalize_artist(main_name)
        incoming: List[Dict[str, Any]] = []
        seen: set = set()
        for alias in candidate.get("aliases") or []:
            if not isinstance(alias, dict):
                continue
            value = str(alias.get("name") or "").strip()
            key = _alias_key(value)
            if not key or key in seen:
                continue
            # 去掉与主名相同的写法
            if set(key) <= main_keys or set(key) <= normalize_artist(artist):
                continue
            seen.add(key)
            incoming.append({"value": value, "source": "musicbrainz", "added_at": now})

        with self._lock:
            store = self._read()
            key = self._find_key(store, artist)
            if key is None:
                key = self._find_key(store, main_name) or main_name or artist
            record = _ensure_record(store.get(key), now)
            merged, added, changed = _merge_entries(record["aliases"], incoming)
            record["aliases"] = merged
            record["mb_artist_id"] = str(candidate.get("id") or "") or record.get(
                "mb_artist_id", ""
            )
            record["mb_checked_at"] = now
            record["updated_at"] = now
            store[key] = record
            self._write(store)
        logger.info(
            f"【多源歌词】MusicBrainz 采集完成：{artist} → {main_name}，"
            f"别名 +{added} / 覆盖 {changed}"
        )
        return added, changed
