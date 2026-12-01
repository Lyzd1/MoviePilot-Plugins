"""
艺人别名库适配层（MoviePilot 原生 PostgreSQL 表 ``musicartistalias``）。

设计取舍：

- **只读自动匹配**：歌词流程通过 :meth:`MpAliasStore.artist_alias_names` /
  :meth:`aliases_by_source` 读取 MP 原生别名表，绝不自动写入；
- **仅页面手工写入**：新增、修改、删除只在用户于插件页面操作时发生，写入目标
  始终是宿主的 ``musicartistalias`` 一张表；
- **fail-open**：所有宿主模块 import 都延迟到函数内部，失败或查表异常时降级为
  “无别名”，歌词主流程照旧；
- ``alias_key`` 一律复用宿主 ``music_artist_alias_key()``；拿不到时使用等价本地
  实现（小写、去空白、去标点）并在日志注明降级。

``__init__.py`` 只依赖本模块对外暴露的 :class:`MpAliasStore`，方法签名与此前的
``aliases.AliasStore`` 保持一致。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .log import logger
from .match import iter_artist_names

#: MusicBrainz 艺人 UUID 的严格格式
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: 别名来源归类：宿主可能为空的语言/类型视为手工录入
_MANUAL = "manual"
_MUSICBRAINZ = "musicbrainz"

#: 宿主不可用的 warning 只打一次
_HOST_WARNING_EMITTED = False
_FALLBACK_KEY_WARNED = False

#: 空统计结构，保持旧 API 字段
_EMPTY_STATS: Dict[str, Any] = {
    "queries": 0,
    "artist_hits": 0,
    "artist_misses": 0,
    "last_seen_at": None,
}


class _HostUnavailable(RuntimeError):
    """宿主模块或事务执行器不可用（不影响插件加载）。"""


def _fallback_alias_key(value: Any) -> str:
    """
    宿主 ``music_artist_alias_key`` 不可用时的等价实现。

    与宿主保持一致的最小语义：NFKC + casefold、去掉空白与标点。繁简转换在此
    降级实现中省略，调用方已在日志中注明。
    """
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    chars: List[str] = []
    for char in text:
        if char.isspace():
            continue
        if unicodedata.category(char).startswith(("P", "Z")):
            continue
        chars.append(char)
    return "".join(chars)


def _warn_fallback_key() -> None:
    """只在首次降级时记录一条 warning。"""
    global _FALLBACK_KEY_WARNED
    if _FALLBACK_KEY_WARNED:
        return
    _FALLBACK_KEY_WARNED = True
    logger.warning(
        "【多源歌词】无法加载宿主 music_artist_alias_key，已降级为本地别名键"
        "（小写、去空白、去标点，不做繁简转换）"
    )


def _warn_host_unavailable(error: Exception) -> None:
    """只在首次失败时记录一条 warning，之后静默。"""
    global _HOST_WARNING_EMITTED
    if _HOST_WARNING_EMITTED:
        return
    _HOST_WARNING_EMITTED = True
    logger.warning(
        "【多源歌词】宿主别名表不可用，别名匹配降级为无别名"
        f"（{error.__class__.__name__}: {error}）"
    )


def _field(row: Any, name: str) -> Any:
    """同时兼容 ORM 对象与 dict 的行字段读取。"""
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _text(row: Any, name: str) -> str:
    """读取行字段并转为去首尾空白的字符串。"""
    return str(_field(row, name) or "").strip()


class _HostBridge:
    """
    所有对宿主模块的访问都收敛到这里，且 import 全部延迟到方法内部。

    宿主不可用时抛出 :class:`_HostUnavailable`；``alias_key`` 例外，会降级为
    本地实现以保证只读匹配仍能工作。
    """

    def _import(self, module: str, name: str) -> Any:
        try:
            return __import__(module, fromlist=[name]).__dict__[name]
        except (ImportError, AttributeError, KeyError) as error:
            raise _HostUnavailable(str(error)) from error

    def alias_key(self, value: Any) -> str:
        """复用宿主归一化函数；不可用时降级并告警一次。"""
        try:
            key_fn = self._import(
                "app.application.music.artistnames", "music_artist_alias_key"
            )
        except _HostUnavailable:
            _warn_fallback_key()
            return _fallback_alias_key(value)
        try:
            return str(key_fn(value) or "")
        except Exception:
            _warn_fallback_key()
            return _fallback_alias_key(value)

    #: 读取列，只取只读展示需要的字段
    _ROW_COLUMNS = (
        "musicbrainz_artist_id",
        "canonical_name",
        "alias_name",
        "alias_key",
        "alias_locale",
        "alias_type",
        "alias_primary",
        "display_name",
    )

    def _select_rows(self, *clauses: Any) -> List[Dict[str, Any]]:
        """
        在同一个短事务内完成查询并把行物化为 dict。

        必须在会话内物化：``run_sync_transaction`` 提交后会过期实例，
        把 ORM 对象带出会话再读属性会抛 ``DetachedInstanceError``。
        """
        run_sync_transaction = self._import("app.db.uow", "run_sync_transaction")
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        select = self._import("sqlalchemy", "select")

        def query(session: Any) -> List[Dict[str, Any]]:
            statement = select(model)
            for clause in clauses:
                statement = statement.where(clause)
            rows = session.execute(statement).scalars().all()
            return [{name: getattr(row, name, None) for name in self._ROW_COLUMNS} for row in rows]

        return list(run_sync_transaction(query))

    def all_rows(self) -> List[Dict[str, Any]]:
        """全表查询（按宿主模型 select），供分组展示与一致性校验。"""
        return self._select_rows()

    def find_by_alias_key(self, alias_key: str) -> List[Dict[str, Any]]:
        """按宿主 ``alias_key`` 精确查全部候选（可能多个艺人）。"""
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        return self._select_rows(model.alias_key == alias_key)

    def find_by_artist_id(self, artist_id: str) -> List[Dict[str, Any]]:
        """按 MusicBrainz 艺人 UUID 查该艺人的全部行。"""
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        return self._select_rows(model.musicbrainz_artist_id == artist_id)

    def insert_alias(
        self,
        artist_id: str,
        canonical_name: str,
        alias_name: str,
        alias_key: str,
    ) -> None:
        """``pg_insert ... on_conflict_do_update`` 写入一行别名。"""
        run_sync_transaction = self._import("app.db.uow", "run_sync_transaction")
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        pg_insert = self._import("sqlalchemy.dialects.postgresql", "insert")

        statement = pg_insert(model).values(
            musicbrainz_artist_id=artist_id,
            canonical_name=canonical_name,
            alias_name=alias_name,
            alias_key=alias_key,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["musicbrainz_artist_id", "alias_key"],
            set_={
                "alias_name": statement.excluded.alias_name,
                "canonical_name": statement.excluded.canonical_name,
            },
        )
        run_sync_transaction(lambda session: session.execute(statement))

    def update_alias(
        self,
        artist_id: str,
        old_key: str,
        new_alias: str,
        new_key: str,
    ) -> int:
        """按 ``(artist_id, old_key)`` 修改别名值与键，返回受影响行数。"""
        run_sync_transaction = self._import("app.db.uow", "run_sync_transaction")
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        update = self._import("sqlalchemy", "update")

        statement = (
            update(model)
            .where(
                model.musicbrainz_artist_id == artist_id,
                model.alias_key == old_key,
            )
            .values(alias_name=new_alias, alias_key=new_key)
        )

        def execute(session: Any) -> int:
            return int(session.execute(statement).rowcount or 0)

        return int(run_sync_transaction(execute))

    def delete_alias(self, artist_id: str, alias_key: str) -> int:
        """按 ``(artist_id, alias_key)`` 删除一行，返回受影响行数。"""
        run_sync_transaction = self._import("app.db.uow", "run_sync_transaction")
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        delete = self._import("sqlalchemy", "delete")

        statement = delete(model).where(
            model.musicbrainz_artist_id == artist_id,
            model.alias_key == alias_key,
        )

        def execute(session: Any) -> int:
            return int(session.execute(statement).rowcount or 0)

        return int(run_sync_transaction(execute))

    def delete_artist(self, artist_id: str) -> int:
        """删除某 MusicBrainz 艺人的全部行，返回受影响行数。"""
        run_sync_transaction = self._import("app.db.uow", "run_sync_transaction")
        model = self._import("app.db.models.musicartistalias", "MusicArtistAlias")
        delete = self._import("sqlalchemy", "delete")

        statement = delete(model).where(model.musicbrainz_artist_id == artist_id)

        def execute(session: Any) -> int:
            return int(session.execute(statement).rowcount or 0)

        return int(run_sync_transaction(execute))


class MpAliasStore:
    """
    ``musicartistalias`` 的只读匹配 + 页面手工维护适配层。

    :param bridge: 可注入的宿主桥接实现（测试用）；默认使用 :class:`_HostBridge`
    """

    def __init__(self, bridge: Any = None) -> None:
        self._bridge = bridge or _HostBridge()
        self._budget = 0

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _key(self, value: Any) -> str:
        """统一的别名键（宿主函数 / 本地降级）。"""
        try:
            return self._bridge.alias_key(value)
        except Exception:
            _warn_fallback_key()
            return _fallback_alias_key(value)

    def _all_rows(self) -> List[Any]:
        """全表查询；宿主不可用或异常时返回空列表（fail-open）。"""
        try:
            return list(self._bridge.all_rows() or [])
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return []
        except Exception as error:
            logger.debug(f"【多源歌词】读取 musicartistalias 失败：{error}")
            return []

    def _canonical_rows(self, artist: str) -> List[Any]:
        """按规范名（忽略大小写/标点）取某艺人的全部行。"""
        target = self._key(artist)
        if not target:
            return []
        return [row for row in self._all_rows() if self._key(_field(row, "canonical_name")) == target]

    def _rows_by_artist_id(self, artist_id: str) -> List[Any]:
        """按艺人 UUID 取全部行，优先走宿主 oper。"""
        try:
            rows = list(self._bridge.find_by_artist_id(artist_id) or [])
            if rows:
                return rows
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return []
        except Exception as error:
            logger.debug(f"【多源歌词】按艺人 ID 读取别名失败：{error}")
        # oper 不可用或空结果时回退到全表过滤，保证分组完整
        return [row for row in self._all_rows() if _text(row, "musicbrainz_artist_id") == artist_id]

    def _find_by_alias_key(self, alias_key: str) -> List[Any]:
        """按别名键查候选；异常时降级为空。"""
        try:
            return list(self._bridge.find_by_alias_key(alias_key) or [])
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return []
        except Exception as error:
            logger.debug(f"【多源歌词】按别名键读取失败：{error}")
            return []

    @staticmethod
    def _group_ids(rows: Sequence[Any]) -> List[str]:
        """提取去重后的艺人 UUID（保留出现顺序）。"""
        ids: List[str] = []
        for row in rows:
            artist_id = _text(row, "musicbrainz_artist_id")
            if artist_id and artist_id not in ids:
                ids.append(artist_id)
        return ids

    def _unique_canonical_id(self, rows: Sequence[Any]) -> Optional[str]:
        """多个不同 canonical 视为歧义 → None；唯一时返回 UUID。"""
        ids = self._group_ids(rows)
        if len(ids) != 1:
            return None
        return ids[0]

    @staticmethod
    def _source_of(row: Any) -> str:
        """语言与类型都为空视为手工录入，其余归 MusicBrainz。"""
        if _field(row, "alias_type") is None and _field(row, "alias_locale") is None:
            return _MANUAL
        return _MUSICBRAINZ

    def _serialize_group(self, rows: Sequence[Any], artist_id: str) -> Dict[str, Any]:
        """把同一艺人的行投影为前端沿用的记录结构（键名保持不变）。"""
        ordered = sorted(
            rows,
            key=lambda row: (
                _text(row, "canonical_name").casefold(),
                _text(row, "alias_name").casefold(),
            ),
        )
        canonical = ""
        entries: List[Dict[str, Any]] = []
        sources: List[str] = []
        for row in ordered:
            if not canonical:
                canonical = _text(row, "canonical_name")
            value = _text(row, "alias_name")
            # 宿主唯一约束保证同一艺人的 alias_key 不重复，这里只跳过空值。
            if not value:
                continue
            source = self._source_of(row)
            if source not in sources:
                sources.append(source)
            entries.append(
                {
                    "value": value,
                    "source": source,
                    # 宿主表没有 added_at，保留键名以兼容前端。
                    "added_at": None,
                    "locale": _field(row, "alias_locale"),
                    "type": _field(row, "alias_type"),
                    "primary": _field(row, "alias_primary"),
                    "display_name": _field(row, "display_name"),
                    "mb_artist_id": artist_id,
                }
            )
        return {
            "artist": canonical,
            "alias_count": len(entries),
            "aliases": [entry["value"] for entry in entries],
            "alias_entries": entries,
            "sources": sources,
            "mb_artist_id": artist_id or "",
            "updated_at": None,
            "mb_checked_at": None,
            "stats": dict(_EMPTY_STATS),
        }

    # ------------------------------------------------------------------ #
    # 读取接口（歌词匹配只读）
    # ------------------------------------------------------------------ #
    def artist_alias_names(self, artist: object) -> Tuple[str, ...]:
        """返回某艺人全部名称（含规范名）；歧义或无记录时返回空。"""
        text = str(artist or "").strip()
        if not text:
            return ()
        matches = self._find_by_alias_key(self._key(text))
        if not matches:
            return ()
        artist_id = self._unique_canonical_id(matches)
        if not artist_id:
            return ()
        rows = self._rows_by_artist_id(artist_id) or matches
        names: List[str] = []
        seen: set = set()
        for row in rows:
            for value in (_text(row, "canonical_name"), _text(row, "alias_name")):
                key = self._key(value)
                if value and key and key not in seen:
                    seen.add(key)
                    names.append(value)
        return tuple(names)

    def aliases_by_source(self, artist: object) -> Dict[str, List[str]]:
        """按来源分组返回别名，便于 ``_query_aliases`` 合并（只读）。"""
        text = str(artist or "").strip()
        if not text:
            return {}
        matches = self._find_by_alias_key(self._key(text))
        if not matches:
            return {}
        artist_id = self._unique_canonical_id(matches)
        if not artist_id:
            return {}
        rows = self._rows_by_artist_id(artist_id) or matches
        grouped: Dict[str, List[str]] = {_MUSICBRAINZ: [], _MANUAL: []}
        for row in rows:
            value = _text(row, "alias_name")
            if not value:
                continue
            grouped[self._source_of(row)].append(value)
        return grouped

    def get_record(self, artist: object) -> Optional[Dict[str, Any]]:
        """返回单个艺人记录（先按规范名，再按别名唯一归属）；不存在返回 None。"""
        text = str(artist or "").strip()
        if not text:
            return None
        rows = self._canonical_rows(text)
        artist_id = self._unique_canonical_id(rows) if rows else None
        if not artist_id:
            matches = self._find_by_alias_key(self._key(text))
            artist_id = self._unique_canonical_id(matches)
            if not artist_id:
                return None
            rows = self._rows_by_artist_id(artist_id) or matches
        return self._serialize_group(rows, artist_id)

    def list_records(self) -> List[Dict[str, Any]]:
        """全表查询后按艺人分组返回，供页面完整展示。"""
        rows = self._all_rows()
        if not rows:
            return []
        ordered = sorted(
            rows,
            key=lambda row: (
                _text(row, "canonical_name").casefold(),
                _text(row, "alias_name").casefold(),
            ),
        )
        groups: Dict[str, List[Any]] = {}
        order: List[str] = []
        for row in ordered:
            artist_id = _text(row, "musicbrainz_artist_id")
            if not artist_id:
                continue
            if artist_id not in groups:
                groups[artist_id] = []
                order.append(artist_id)
            groups[artist_id].append(row)
        return [self._serialize_group(groups[artist_id], artist_id) for artist_id in order]

    def should_check(self, artist: object) -> bool:
        """插件不再自动采集：始终返回 False。"""
        return False

    # ------------------------------------------------------------------ #
    # 页面手工维护（仅用户操作触发）
    # ------------------------------------------------------------------ #
    def add_alias(
        self,
        artist: str,
        alias: str,
        source: str = "manual",
        mb_artist_id: str = "",
    ) -> Dict[str, Any]:
        """手工新增别名；仅写入 ``musicartistalias``。"""
        canonical = str(artist or "").strip()
        value = str(alias or "").strip()
        provided_id = str(mb_artist_id or "").strip()
        if not canonical or not value:
            return {"success": False, "message": "艺人名与别名不能为空"}
        alias_key = self._key(value)
        if not alias_key:
            return {"success": False, "message": "别名无法生成有效匹配键"}

        rows = self._canonical_rows(canonical)
        ids = self._group_ids(rows)
        if len(ids) > 1:
            return {
                "success": False,
                "message": "同名规范名对应多个 MusicBrainz 艺人 ID，请先清理冲突行",
            }
        if ids:
            artist_id = ids[0]
            if provided_id and provided_id.lower() != artist_id.lower():
                return {
                    "success": False,
                    "message": f"规范名「{canonical}」已绑定艺人 ID {artist_id}，与填写的 ID 不一致",
                }
        else:
            if not provided_id:
                return {
                    "success": False,
                    "message": "新艺人必须填写 36 位 MusicBrainz 艺人 ID",
                }
            if not _UUID_RE.match(provided_id):
                return {
                    "success": False,
                    "message": "MusicBrainz 艺人 ID 必须是 36 位 UUID",
                }
            artist_id = provided_id

        # 同一 alias_key 只允许一个艺人（与宿主唯一约束语义一致）
        for row in self._find_by_alias_key(alias_key):
            other_id = _text(row, "musicbrainz_artist_id")
            if other_id and other_id.lower() != artist_id.lower():
                return {
                    "success": False,
                    "message": f"别名键已被艺人「{_text(row, 'canonical_name')}」占用",
                }

        existing = any(
            _text(row, "musicbrainz_artist_id").lower() == artist_id.lower()
            and _text(row, "alias_key") == alias_key
            for row in rows
        )
        try:
            self._bridge.insert_alias(artist_id, canonical, value, alias_key)
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return {"success": False, "message": "宿主别名表不可用，无法写入"}
        except Exception as error:
            logger.warning(f"【多源歌词】写入别名失败：{error}")
            return {"success": False, "message": f"写入别名失败：{error}"}
        logger.info(f"【多源歌词】手工写入别名：{canonical} ← {value}")
        return {
            "success": True,
            "message": "别名已存在，已更新规范名" if existing else "已新增别名",
            "added": 0 if existing else 1,
            "changed": 1 if existing else 0,
        }

    def update_alias(self, artist: str, old_alias: str, new_alias: str) -> Dict[str, Any]:
        """手工修改别名的值（重算 alias_key），冲突时拒绝。"""
        canonical = str(artist or "").strip()
        old_value = str(old_alias or "").strip()
        new_value = str(new_alias or "").strip()
        if not canonical or not old_value or not new_value:
            return {"success": False, "message": "艺人名与别名不能为空"}
        rows = self._canonical_rows(canonical)
        artist_id = self._unique_canonical_id(rows) if rows else None
        if not artist_id:
            return {"success": False, "message": "艺人不存在或规范名存在歧义"}
        old_key = self._key(old_value)
        new_key = self._key(new_value)
        if not any(_text(row, "alias_key") == old_key for row in rows):
            return {"success": False, "message": "别名不存在"}
        if new_key != old_key:
            same_artist_conflict = any(
                _text(row, "alias_key") == new_key for row in rows
            )
            if same_artist_conflict:
                return {"success": False, "message": "该别名已存在"}
            for row in self._find_by_alias_key(new_key):
                other_id = _text(row, "musicbrainz_artist_id")
                if other_id and other_id.lower() != artist_id.lower():
                    return {
                        "success": False,
                        "message": f"别名键已被艺人「{_text(row, 'canonical_name')}」占用",
                    }
        try:
            changed = int(self._bridge.update_alias(artist_id, old_key, new_value, new_key) or 0)
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return {"success": False, "message": "宿主别名表不可用，无法修改"}
        except Exception as error:
            logger.warning(f"【多源歌词】修改别名失败：{error}")
            return {"success": False, "message": f"修改别名失败：{error}"}
        if not changed:
            return {"success": False, "message": "别名不存在"}
        logger.info(f"【多源歌词】手工修改别名：{canonical} {old_value} → {new_value}")
        return {"success": True, "message": "已修改别名", "added": 0, "changed": 1}

    def delete_alias(self, artist: str, alias: str) -> Dict[str, Any]:
        """手工删除单个别名行。"""
        canonical = str(artist or "").strip()
        value = str(alias or "").strip()
        if not canonical or not value:
            return {"success": False, "message": "艺人名与别名不能为空"}
        rows = self._canonical_rows(canonical)
        artist_id = self._unique_canonical_id(rows) if rows else None
        if not artist_id:
            return {"success": False, "message": "艺人不存在或规范名存在歧义"}
        try:
            changed = int(self._bridge.delete_alias(artist_id, self._key(value)) or 0)
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return {"success": False, "message": "宿主别名表不可用，无法删除"}
        except Exception as error:
            logger.warning(f"【多源歌词】删除别名失败：{error}")
            return {"success": False, "message": f"删除别名失败：{error}"}
        if not changed:
            return {"success": False, "message": "别名不存在"}
        logger.info(f"【多源歌词】手工删除别名：{canonical} ← {value}")
        return {"success": True, "message": "已删除别名"}

    def delete_artist(self, artist: str) -> Dict[str, Any]:
        """手工删除某艺人在该表中的全部行。"""
        canonical = str(artist or "").strip()
        if not canonical:
            return {"success": False, "message": "艺人名不能为空"}
        rows = self._canonical_rows(canonical)
        artist_id = self._unique_canonical_id(rows) if rows else None
        if not artist_id:
            return {"success": False, "message": "艺人不存在或规范名存在歧义"}
        try:
            changed = int(self._bridge.delete_artist(artist_id) or 0)
        except _HostUnavailable as error:
            _warn_host_unavailable(error)
            return {"success": False, "message": "宿主别名表不可用，无法删除"}
        except Exception as error:
            logger.warning(f"【多源歌词】删除艺人失败：{error}")
            return {"success": False, "message": f"删除艺人失败：{error}"}
        if not changed:
            return {"success": False, "message": "艺人不存在"}
        logger.info(f"【多源歌词】手工删除艺人全部别名：{canonical}（{changed} 行）")
        return {"success": True, "message": f"已删除该艺人全部别名（{changed} 行）"}

    # ------------------------------------------------------------------ #
    # 自动采集 / 统计：全部停用，仅为保持旧调用签名
    # ------------------------------------------------------------------ #
    def set_budget(self, budget: int) -> None:
        """插件不再向 MusicBrainz 采集，预算参数保留但忽略。"""
        self._budget = 0

    def record_stats(self, artist: str, *, hit: bool, miss: bool = False) -> None:
        """插件不再写统计（宿主表无统计列）。"""
        return None

    def collect_from_mb(self, artist: str, *, force: bool = False) -> Tuple[str, ...]:
        """停用自动采集：返回空别名集合。"""
        return ()

    def refresh_from_mb(self, artist: str) -> Dict[str, Any]:
        """保持接口存在，明确告知不再自动采集。"""
        return {
            "success": False,
            "message": "插件不再自动向 MusicBrainz 采集别名；如需新增请手工添加",
            "collected": 0,
        }

    def collect_for_music(self, music: Any) -> Tuple[str, ...]:
        """只读版本：仅做表内别名匹配合并，不发起任何写入。"""
        names = iter_artist_names(getattr(music, "artists", None))
        if not names:
            album_artist = str(getattr(music, "album_artist", None) or "").strip()
            if album_artist:
                names = (album_artist,)
        merged: List[str] = []
        seen: set = set()
        for name in names:
            for value in self.artist_alias_names(name):
                key = self._key(value)
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(value)
        return tuple(merged)
