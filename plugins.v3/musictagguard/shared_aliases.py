# -*- coding: utf-8 -*-
"""
共享艺人别名库（SQLite，多进程并发安全）。

本模块只依赖标准库，可原样复制给 MusicLyricsMulti 使用同一个数据库文件
``/config/music_artist_aliases.db``（可通过环境变量 ``MUSICTAGGUARD_ALIAS_DB``
覆盖，主要供测试/验证使用）。

设计要点
========
- SQLite WAL + ``busy_timeout=5000``：两个插件进程可同时读写；
- 每个写操作一个 ``BEGIN IMMEDIATE`` 事务，事务内完成「查重 + 插入/更新」，
  唯一约束兜底，绝不做读-改-写式的整库覆盖；
- 同一别名按 ``norm`` 去重；来源优先级 ``manual(3) > mp(2) > musicbrainz(1)``，
  只升不降、永不删除；
- 读失败/库损坏一律返回空结果并记 warning，不影响整理主流程。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("musictagguard.shared_aliases")

#: 共享库默认路径（容器内持久化目录；不要放插件 data，避免卸载丢失）
DEFAULT_DB_PATH = "/config/music_artist_aliases.db"

#: 别名来源优先级（数值越大越优先）
SOURCE_PRIORITY: Dict[str, int] = {"manual": 3, "mp": 2, "musicbrainz": 1}
VALID_SOURCES = tuple(SOURCE_PRIORITY)

#: 每小时 MusicBrainz 查询预算默认值（跨进程共享，存于 meta 表）
DEFAULT_MB_BUDGET = 30
_MB_WINDOW_SECONDS = 3600

MB_WS_ROOT = "https://musicbrainz.org/ws/2"
MB_USER_AGENT = "MusicTagGuard/0.3.0 ( https://github.com/Lyzd1/MoviePilot-Plugins )"
_MB_DEFAULT_TIMEOUT = 5.0
#: 503/超时退避：1s/2s/4s，最多重试 3 次
_MB_RETRY_DELAYS = (1.0, 2.0, 4.0)
#: 按 MB id 直查的本地缓存有效期（mb_checked_at 在 7 天内直接复用）
_MB_CACHE_SECONDS = 7 * 24 * 3600

#: 迁移标记（导入 musiclyricsmulti 旧版 JSON 后写 meta）
MIGRATION_META_KEY = "migrated_from_lyrics"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artists (
  id INTEGER PRIMARY KEY,
  mb_artist_id TEXT UNIQUE,
  primary_name TEXT NOT NULL,
  primary_norm TEXT NOT NULL,
  mb_checked_at INTEGER,
  updated_at INTEGER NOT NULL,
  UNIQUE(primary_norm)
);
CREATE TABLE IF NOT EXISTS aliases (
  id INTEGER PRIMARY KEY,
  artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
  value TEXT NOT NULL,
  norm TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('manual','mp','musicbrainz')),
  added_at INTEGER NOT NULL,
  UNIQUE(artist_id, norm)
);
CREATE INDEX IF NOT EXISTS idx_aliases_norm ON aliases(norm);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# --------------------------------------------------------------------------- #
# 可配置的模块级状态（测试/验证用 configure 覆盖）
# --------------------------------------------------------------------------- #
_db_path: str = os.environ.get("MUSICTAGGUARD_ALIAS_DB") or DEFAULT_DB_PATH
_mb_budget: int = DEFAULT_MB_BUDGET
_fetch_json_impl: Optional[Callable[[str, Dict[str, Any], float], Any]] = None
_sleep: Callable[[float], None] = time.sleep

_schema_lock = threading.Lock()
_schema_ready: Set[str] = set()


def configure(
    *,
    path: Optional[str] = None,
    budget: Optional[int] = None,
    fetch_json: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
) -> None:
    """覆盖数据库路径 / MB 预算 / HTTP 实现（测试与宿主接线共用）。"""
    global _db_path, _mb_budget, _fetch_json_impl
    if path:
        _db_path = str(path)
    if budget is not None:
        _mb_budget = max(0, int(budget))
    if fetch_json is not None:
        _fetch_json_impl = fetch_json


def db_path() -> str:
    """当前数据库路径。"""
    return _db_path


# --------------------------------------------------------------------------- #
# 归一化 / 括号拆分
# --------------------------------------------------------------------------- #
_ZERO_WIDTH_RE = re.compile(r"[​-‏⁠﻿]")
_WS_RE = re.compile(r"\s+")
#: 只匹配最内层、不含任何括号的括号内容，循环提取即可处理嵌套
_INNER_BRACKET_RE = re.compile(r"[\(（\[【]([^\(\)（）\[\]【】]*)[\)）\]】]")
_ANY_BRACKET_RE = re.compile(r"[\(（\[【\)）\]】]")
_EDGE_PUNCT = " \t-_·・,，;；:：/&+'\""


def normalize(value: object) -> str:
    """
    归一化比较键：NFKC（全半角统一）、casefold（小写）、压缩空白。

    不剥离括号内容——括号拆分交给 :func:`name_keys`。
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _WS_RE.sub(" ", text).strip()
    return text.casefold()


def _bracket_parts(text: str) -> List[str]:
    """返回「括号外文本」及所有层级括号内容的原始片段。"""
    parts: List[str] = []
    working = text or ""
    while True:
        match = _INNER_BRACKET_RE.search(working)
        if not match:
            break
        parts.append(match.group(1))
        working = working[: match.start()] + " " + working[match.end():]
    parts.append(_ANY_BRACKET_RE.sub(" ", working))
    return parts


def name_keys(value: object) -> Set[str]:
    """
    把艺人/别名拆成可比较的整名集合：括号拆成多个候选名 + normalize。

    ``YUQI (宋雨琦)`` → ``{"yuqi", "宋雨琦"}``；
    ``우기 ((여자)아이들)`` → ``{"우기", "여자", "아이들"}``。
    比较时必须用集合交集（整名相等），禁止子串包含。
    """
    text = str(value or "").strip()
    if not text:
        return set()
    keys: Set[str] = set()
    for part in _bracket_parts(text):
        key = normalize(part).strip(_EDGE_PUNCT)
        if key:
            keys.add(key)
    # 括号外文本已在 _bracket_parts 中作为最后一项加入；不再额外添加
    # 「含括号整串」的键，避免 yuqi(宋雨琦) 这类无法与其他写法相等的键。
    return keys


# --------------------------------------------------------------------------- #
# 显示名脚本兜底
# --------------------------------------------------------------------------- #
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def has_han(text: object) -> bool:
    """是否含汉字（含扩展 A / 兼容区）。"""
    return bool(_HAN_RE.search(str(text or "")))


def script_of(text: object) -> str:
    """粗分文字脚本：han / latin / other（韩文、假名、西里尔等都归 other）。"""
    value = str(text or "")
    if has_han(value):
        return "han"
    letters = [char for char in value if char.isalpha()]
    if letters and all(
        unicodedata.name(char, "").startswith("LATIN") for char in letters
    ):
        return "latin"
    return "other"


def _zh_alias_key(value: str) -> tuple:
    """中文别名排序：无括号优先、更短优先、字典序稳定。"""
    return (1 if _ANY_BRACKET_RE.search(value) else 0, len(value), value)


def _latin_alias_key(value: str) -> tuple:
    """拉丁别名排序：带空格（更接近正式拼写）优先、更短优先、字典序稳定。"""
    return (0 if " " in value.strip() else 1, len(value), value)


def display_name(record: Optional["ArtistRecord"], policy: str = "zh_then_latin") -> str:
    """
    按脚本兜底规则计算显示名（纯函数、确定性、不落库）。

    - 规范名是汉字/拉丁 → 原样返回（汉字后续由宿主繁→简）；
    - 规范名是韩文/假名/西里尔等 → 按 ``policy`` 从别名里提升：
      ``zh_then_latin``（默认，先中文后拉丁）/ ``latin_then_zh`` / ``none``；
    - 没有可用别名 → 保留规范名。
    """
    if record is None:
        return ""
    primary = str(getattr(record, "primary_name", "") or "").strip()
    if not primary:
        return ""
    mode = str(policy or "zh_then_latin").strip().casefold()
    if mode not in {"zh_then_latin", "latin_then_zh"}:
        return primary
    if script_of(primary) in {"han", "latin"}:
        return primary

    aliases = [
        str(item).strip()
        for item in (getattr(record, "aliases", None) or [])
        if str(item or "").strip() and str(item).strip() != primary
    ]
    zh_candidates = [item for item in aliases if has_han(item)]
    latin_candidates = [
        item for item in aliases
        if script_of(item) == "latin" and len(item.strip()) >= 2
    ]
    groups = (
        [(zh_candidates, _zh_alias_key), (latin_candidates, _latin_alias_key)]
        if mode == "zh_then_latin"
        else [(latin_candidates, _latin_alias_key), (zh_candidates, _zh_alias_key)]
    )
    for candidates, key in groups:
        if candidates:
            return sorted(candidates, key=key)[0]
    return primary


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class ArtistRecord:
    """共享库中的一条艺人记录。"""

    id: int
    primary_name: str
    primary_norm: str
    mb_artist_id: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    alias_entries: List[Dict[str, Any]] = field(default_factory=list)
    mb_checked_at: Optional[int] = None
    updated_at: int = 0
    matched_source: str = ""

    @property
    def name_keys(self) -> Set[str]:
        """主名与全部别名的整名归一化集合。"""
        keys = set(name_keys(self.primary_name))
        for alias in self.aliases:
            keys |= name_keys(alias)
        return keys

    def all_names(self) -> List[str]:
        """主名 + 别名（保序去重）。"""
        names: List[str] = []
        for name in [self.primary_name] + list(self.aliases):
            if name and name not in names:
                names.append(name)
        return names


# --------------------------------------------------------------------------- #
# 连接 / 建表
# --------------------------------------------------------------------------- #
def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


def _exec_with_retry(
    connection: sqlite3.Connection,
    statement: str,
    *,
    attempts: int = 8,
) -> Any:
    """执行 PRAGMA/DDL，遇到 database is locked 短暂退避重试。"""
    last: Optional[sqlite3.OperationalError] = None
    for index in range(attempts):
        try:
            return connection.execute(statement) if statement.startswith("PRAGMA") else connection.executescript(statement)
        except sqlite3.OperationalError as error:
            last = error
            if "locked" not in str(error).lower() or index == attempts - 1:
                raise
            time.sleep(0.05 * (index + 1))
    if last is not None:
        raise last
    return None


def _init_schema(connection: sqlite3.Connection, path: str) -> None:
    key = os.path.abspath(path)
    with _schema_lock:
        if key in _schema_ready:
            return
        _exec_with_retry(connection, _SCHEMA)
        _schema_ready.add(key)


def conn(path: Optional[str] = None) -> sqlite3.Connection:
    """打开共享库连接并设置 PRAGMA（库不存在时自动建表）。"""
    target = path or _db_path
    _ensure_parent(target)
    connection = sqlite3.connect(target, timeout=5.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    # 先设置 busy_timeout，确保后续 PRAGMA/DDL 遇到并发写入时等待而不是立刻报错
    connection.execute("PRAGMA busy_timeout=5000")
    _exec_with_retry(connection, "PRAGMA journal_mode=WAL")
    _exec_with_retry(connection, "PRAGMA synchronous=NORMAL")
    _exec_with_retry(connection, "PRAGMA foreign_keys=ON")
    _init_schema(connection, target)
    return connection


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _priority(source: Any) -> int:
    return SOURCE_PRIORITY.get(str(source or ""), 0)


def _coerce_source(source: Any) -> str:
    value = str(source or "").strip().lower()
    return value if value in SOURCE_PRIORITY else "musicbrainz"


def _row_to_record(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    match_keys: Optional[Set[str]] = None,
) -> ArtistRecord:
    entries = connection.execute(
        "SELECT value, norm, source, added_at FROM aliases WHERE artist_id=? ORDER BY id",
        (row["id"],),
    ).fetchall()
    aliases = [str(item["value"]) for item in entries]
    alias_entries = [
        {
            "value": str(item["value"]),
            "norm": str(item["norm"]),
            "source": str(item["source"]),
            "added_at": item["added_at"],
        }
        for item in entries
    ]
    matched_source = ""
    if match_keys:
        best_priority = 0
        for item in entries:
            if item["norm"] in match_keys:
                priority = _priority(item["source"])
                if priority > best_priority:
                    best_priority = priority
                    matched_source = str(item["source"])
    return ArtistRecord(
        id=int(row["id"]),
        primary_name=str(row["primary_name"]),
        primary_norm=str(row["primary_norm"]),
        mb_artist_id=(str(row["mb_artist_id"]) if row["mb_artist_id"] else None),
        aliases=aliases,
        alias_entries=alias_entries,
        mb_checked_at=row["mb_checked_at"],
        updated_at=int(row["updated_at"] or 0),
        matched_source=matched_source,
    )


def _pick_artist_row(
    connection: sqlite3.Connection,
    rows: Sequence[sqlite3.Row],
    match_keys: Set[str],
) -> sqlite3.Row:
    """多命中时优先 aliases 表中来源优先级更高的记录（manual > mp > musicbrainz）。"""
    best_row = rows[0]
    best_priority = -1
    for row in rows:
        priority = 0
        for item in connection.execute(
            "SELECT norm, source FROM aliases WHERE artist_id=?", (row["id"],)
        ):
            if item["norm"] in match_keys:
                priority = max(priority, _priority(item["source"]))
        if priority > best_priority:
            best_priority = priority
            best_row = row
    return best_row


def lookup_by_mb_id(
    mb_artist_id: object, *, path: Optional[str] = None
) -> Optional[ArtistRecord]:
    """
    按 MusicBrainz artist id 查本地共享库（不访问网络）。

    任何错误都返回 ``None`` 并记 warning，绝不抛异常。
    """
    mbid = str(mb_artist_id or "").strip()
    if not mbid:
        return None
    try:
        connection = conn(path)
    except Exception as error:  # 读失败不影响整理
        logger.warning(f"打开别名库失败，按未命中处理：{error}")
        return None
    try:
        row = connection.execute(
            "SELECT * FROM artists WHERE mb_artist_id=? ORDER BY id LIMIT 1",
            (mbid,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_record(connection, row)
    except Exception as error:
        logger.warning(f"读取别名库失败，按未命中处理：{error}")
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def lookup(name: object, *, path: Optional[str] = None) -> Optional[ArtistRecord]:
    """
    查共享库：先精确匹配 artists.primary_norm，再匹配 aliases.norm。

    任何错误都返回 ``None`` 并记 warning，绝不抛异常。
    """
    keys = name_keys(name)
    if not keys:
        return None
    try:
        connection = conn(path)
    except Exception as error:  # 读失败不影响整理
        logger.warning(f"打开别名库失败，按未命中处理：{error}")
        return None
    try:
        placeholders = ",".join("?" for _ in keys)
        params = sorted(keys)
        rows = connection.execute(
            f"SELECT * FROM artists WHERE primary_norm IN ({placeholders}) ORDER BY id",
            params,
        ).fetchall()
        if rows:
            row = rows[0] if len(rows) == 1 else _pick_artist_row(connection, rows, keys)
            return _row_to_record(connection, row, keys)
        rows = connection.execute(
            "SELECT DISTINCT a.* FROM aliases al JOIN artists a ON a.id = al.artist_id "
            f"WHERE al.norm IN ({placeholders}) ORDER BY a.id",
            params,
        ).fetchall()
        if not rows:
            return None
        row = rows[0] if len(rows) == 1 else _pick_artist_row(connection, rows, keys)
        return _row_to_record(connection, row, keys)
    except Exception as error:
        logger.warning(f"读取别名库失败，按未命中处理：{error}")
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def _insert_alias(
    connection: sqlite3.Connection,
    artist_id: int,
    value: str,
    norm: str,
    source: str,
    now: int,
) -> None:
    """插入别名；已存在时仅在新来源优先级更高时覆盖 source，绝不删除。"""
    connection.execute(
        """
        INSERT INTO aliases(artist_id, value, norm, source, added_at)
        VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(artist_id, norm) DO UPDATE SET
          source = CASE
            WHEN (CASE excluded.source
                    WHEN 'manual' THEN 3 WHEN 'mp' THEN 2 ELSE 1 END)
               > (CASE aliases.source
                    WHEN 'manual' THEN 3 WHEN 'mp' THEN 2 ELSE 1 END)
            THEN excluded.source
            ELSE aliases.source
          END
        """,
        (artist_id, value, norm, source, now),
    )


def _upsert_once(
    connection: sqlite3.Connection,
    primary: str,
    primary_norm: str,
    mb_artist_id: Optional[str],
    alias_values: List[str],
    source: str,
    now: int,
) -> int:
    row = None
    if mb_artist_id:
        row = connection.execute(
            "SELECT * FROM artists WHERE mb_artist_id=?", (str(mb_artist_id),)
        ).fetchone()
    if row is None:
        row = connection.execute(
            "SELECT * FROM artists WHERE primary_norm=?", (primary_norm,)
        ).fetchone()

    if row is None:
        connection.execute(
            "INSERT INTO artists(mb_artist_id, primary_name, primary_norm, mb_checked_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (
                str(mb_artist_id) if mb_artist_id else None,
                primary,
                primary_norm,
                now if source == "musicbrainz" else None,
                now,
            ),
        )
        artist_id = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
    else:
        artist_id = int(row["id"])
        assignments = []
        params: List[Any] = []
        if mb_artist_id and not row["mb_artist_id"]:
            assignments.append("mb_artist_id=?")
            params.append(str(mb_artist_id))
        if source == "musicbrainz":
            assignments.append("mb_checked_at=?")
            params.append(now)
        assignments.append("updated_at=?")
        params.append(now)
        connection.execute(
            f"UPDATE artists SET {', '.join(assignments)} WHERE id=?",
            params + [artist_id],
        )
        # 主名写法变化时保留旧主名可查（作为别名），绝不丢名
        if primary_norm != str(row["primary_norm"]):
            alias_values = list(alias_values) + [primary]

    for value in alias_values:
        norm = normalize(value).strip(_EDGE_PUNCT)
        if not norm:
            continue
        _insert_alias(connection, artist_id, str(value).strip(), norm, source, now)
    return artist_id


def upsert(
    primary: str,
    mb_artist_id: Optional[str] = None,
    aliases: Optional[Iterable[str]] = None,
    source: str = "musicbrainz",
    *,
    path: Optional[str] = None,
) -> Optional[ArtistRecord]:
    """
    单事务合并一条艺人记录（查重 + 插入/更新）。

    归属顺序：``mb_artist_id`` → ``primary_norm`` → 新建。来源优先级只升不降。
    任何错误返回 ``None`` 并记 warning。
    """
    primary = str(primary or "").strip()
    primary_norm = normalize(primary).strip(_EDGE_PUNCT)
    if not primary or not primary_norm:
        return None
    if isinstance(aliases, str):
        alias_values = [aliases]
    else:
        alias_values = [str(item).strip() for item in (aliases or []) if str(item or "").strip()]
    source = _coerce_source(source)
    now = int(time.time())

    try:
        connection = conn(path)
    except Exception as error:
        logger.warning(f"打开别名库失败，跳过写入：{error}")
        return None

    try:
        artist_id = None
        for attempt in range(5):
            try:
                connection.execute("BEGIN IMMEDIATE")
                artist_id = _upsert_once(
                    connection, primary, primary_norm, mb_artist_id, alias_values, source, now
                )
                connection.execute("COMMIT")
                break
            except sqlite3.OperationalError as error:
                try:
                    connection.execute("ROLLBACK")
                except Exception:
                    pass
                # 并发写共用一个 WAL 库：遇到 locked 短暂退避后重试整个事务
                if "locked" in str(error).lower() and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        row = connection.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
        return _row_to_record(connection, row) if row is not None else None
    except sqlite3.IntegrityError as error:
        try:
            connection.execute("ROLLBACK")
        except Exception:
            pass
        logger.warning(f"别名写入唯一约束冲突，按已有记录返回：{error}")
        return lookup(primary, path=path)
    except Exception as error:
        try:
            connection.execute("ROLLBACK")
        except Exception:
            pass
        logger.warning(f"写入别名库失败：{error}")
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 每小时 MB 预算（meta 表，跨进程共享）
# --------------------------------------------------------------------------- #
def _take_budget(limit: int, path: Optional[str]) -> bool:
    """在小时窗口内原子取一个 MB 查询额度；额度不足返回 False。"""
    if limit <= 0:
        return False
    window = int(time.time() // _MB_WINDOW_SECONDS)
    key = f"mb_budget:{window}"
    try:
        connection = conn(path)
    except Exception as error:
        logger.warning(f"打开别名库失败，MB 预算按用尽处理：{error}")
        return False
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        try:
            current = int(row["value"]) if row and row["value"] is not None else 0
        except (TypeError, ValueError):
            current = 0
        if current >= limit:
            connection.execute("COMMIT")
            return False
        if row is None:
            connection.execute("INSERT INTO meta(key, value) VALUES(?, ?)", (key, str(current + 1)))
        else:
            connection.execute("UPDATE meta SET value=? WHERE key=?", (str(current + 1), key))
        connection.execute("COMMIT")
        return True
    except Exception as error:
        try:
            connection.execute("ROLLBACK")
        except Exception:
            pass
        logger.warning(f"MB 预算计数失败，按用尽处理：{error}")
        return False
    finally:
        try:
            connection.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# MusicBrainz
# --------------------------------------------------------------------------- #
def _default_fetch_json(url: str, params: Dict[str, Any], timeout: float) -> Any:
    full_url = url + ("?" + urllib.parse.urlencode(params) if params else "")
    request = urllib.request.Request(
        full_url,
        headers={"User-Agent": MB_USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_with_retry(
    url: str,
    params: Dict[str, Any],
    timeout: float,
    fetch_json: Optional[Callable[[str, Dict[str, Any], float], Any]],
) -> Tuple[Optional[Any], str]:
    """GET JSON；503/超时按 1s/2s/4s 退避重试，最多 3 次。"""
    fetcher = fetch_json or _fetch_json_impl or _default_fetch_json
    last_error: Optional[BaseException] = None
    for attempt in range(len(_MB_RETRY_DELAYS) + 1):
        try:
            return fetcher(url, params, timeout), ""
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code != 503:
                return None, f"HTTP {error.code}"
        except (socket.timeout, TimeoutError) as error:
            last_error = error
        except urllib.error.URLError as error:
            last_error = error
            reason = getattr(error, "reason", None)
            if not isinstance(reason, (socket.timeout, TimeoutError, ConnectionError)):
                # 非超时类网络错误不重试
                return None, f"{type(error).__name__}: {error}"
        except Exception as error:
            return None, f"{type(error).__name__}: {error}"
        if attempt < len(_MB_RETRY_DELAYS):
            try:
                _sleep(_MB_RETRY_DELAYS[attempt])
            except Exception:
                pass
    return None, f"重试仍失败：{type(last_error).__name__ if last_error else '未知'}: {last_error}"


def _escape(value: str) -> str:
    """Lucene 查询字符串转义（MusicBrainz WS 使用 Lucene 语法）。"""
    return str(value or "").replace("\\", "\\\\").replace('"', '\\"')


def _clean_aliases(primary: str, aliases: Iterable[Any]) -> List[str]:
    """过滤空别名、去重，并去掉与主名完全相同的写法。"""
    primary_norm = normalize(primary).strip(_EDGE_PUNCT)
    seen: Set[str] = set()
    result: List[str] = []
    for item in aliases:
        value = str(item or "").strip()
        if not value:
            continue
        norm = normalize(value).strip(_EDGE_PUNCT)
        if not norm or norm == primary_norm or norm in seen:
            continue
        seen.add(norm)
        result.append(value)
    return result


def _candidate_from_artist_payload(payload: Any, query: str) -> Optional[Dict[str, Any]]:
    """从 artist 搜索结果中取 score 最高且整名相等的候选。"""
    if not isinstance(payload, dict):
        return None
    artists = [item for item in payload.get("artists") or [] if isinstance(item, dict)]
    if not artists:
        return None
    query_keys = name_keys(query)
    if not query_keys:
        return None
    best = max(artists, key=lambda item: item.get("score") or 0)
    alias_items = [item for item in best.get("aliases") or [] if isinstance(item, dict)]
    alias_values = [str(item.get("name") or "") for item in alias_items]
    # 整名相等校验（集合交集即整名相等，禁止子串包含）
    names = [best.get("name")] + alias_values
    if not any(name_keys(name) & query_keys for name in names):
        return None
    primary = str(best.get("name") or "").strip() or query
    return {
        "id": best.get("id"),
        "name": primary,
        "aliases": _clean_aliases(primary, alias_values),
        "mb_checked_at": int(time.time()),
    }


def _resolve_by_recording(
    query: str,
    title_hint: str,
    timeout: float,
    *,
    path: Optional[str],
    fetch_json: Optional[Callable[[str, Dict[str, Any], float], Any]],
    budget: int,
) -> Optional[Dict[str, Any]]:
    """用 recording 查询定位 artist-credit，再拉该艺人 aliases。"""
    if not _take_budget(budget, path):
        return None
    params = {
        "query": f'recording:"{_escape(title_hint)}" AND artist:"{_escape(query)}"',
        "fmt": "json",
        "limit": "5",
    }
    payload, error = _fetch_with_retry(f"{MB_WS_ROOT}/recording", params, timeout, fetch_json)
    if payload is None:
        logger.info(f"MusicBrainz recording 查询失败（{query}/{title_hint}）：{error}")
        return None
    recordings = [item for item in payload.get("recordings") or [] if isinstance(item, dict)]
    if not recordings:
        return None
    best = max(recordings, key=lambda item: item.get("score") or 0)
    artist_id = None
    credit_name = ""
    for credit in best.get("artist-credit") or []:
        if isinstance(credit, dict) and isinstance(credit.get("artist"), dict):
            artist_id = credit["artist"].get("id")
            credit_name = str(credit["artist"].get("name") or "")
            if artist_id:
                break
    if not artist_id:
        return None

    if not _take_budget(budget, path):
        return None
    artist_params = {"inc": "aliases", "fmt": "json"}
    artist_payload, error = _fetch_with_retry(
        f"{MB_WS_ROOT}/artist/{urllib.parse.quote(str(artist_id))}",
        artist_params,
        timeout,
        fetch_json,
    )
    if not artist_payload:
        logger.info(f"MusicBrainz 艺人详情查询失败（{artist_id}）：{error}")
        return None
    alias_items = [item for item in artist_payload.get("aliases") or [] if isinstance(item, dict)]
    alias_values = [str(item.get("name") or "") for item in alias_items]
    names = [artist_payload.get("name") or credit_name] + alias_values
    query_keys = name_keys(query)
    if not any(name_keys(name) & query_keys for name in names):
        return None
    primary = str(artist_payload.get("name") or credit_name or query).strip() or query
    return {
        "id": artist_id,
        "name": primary,
        "aliases": _clean_aliases(primary, alias_values),
        "mb_checked_at": int(time.time()),
    }


def _query_variants(query: str) -> List[str]:
    """
    生成 MB 查询用的写法候选：优先括号外主名，再退回原始写法。

    例如 ``우기 ((여자)아이들)`` → ``["우기", "우기 ((여자)아이들)"]``；
    MusicBrainz 的别名是 ``우기``，直接拿带团体注释的整串去查通常匹配不到。
    """
    variants: List[str] = []
    parts = _bracket_parts(query)
    if parts:
        outer = parts[-1].strip()
        if outer and outer != query:
            variants.append(outer)
    if query not in variants:
        variants.append(query)
    return variants


def resolve_artist(
    name: str,
    title_hint: Optional[str] = None,
    timeout: float = _MB_DEFAULT_TIMEOUT,
    *,
    path: Optional[str] = None,
    fetch_json: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
    budget: Optional[int] = None,
) -> Optional[ArtistRecord]:
    """
    把任意写法的艺人名解析为共享库中的主名记录。

    顺序：本地共享库 → MB ``alias:"x" OR artist:"x"`` → （给了 title_hint 时）
    MB recording 查 artist-credit 再拉 aliases。命中后以 musicbrainz 来源写入共享库。

    预算用尽只查本地；503/超时退避重试；任何失败返回 ``None``。
    """
    query = str(name or "").strip()
    if not query:
        return None

    record = lookup(query, path=path)
    if record is not None:
        return record

    limit = _mb_budget if budget is None else max(0, int(budget))
    candidate = None
    matched_query = query
    last_error = ""
    for variant in _query_variants(query):
        if not _take_budget(limit, path):
            logger.info(f"MusicBrainz 每小时预算已用尽，仅查本地：{query}")
            break
        params = {
            "query": f'alias:"{_escape(variant)}" OR artist:"{_escape(variant)}"',
            "fmt": "json",
            "limit": "5",
        }
        payload, error = _fetch_with_retry(f"{MB_WS_ROOT}/artist", params, timeout, fetch_json)
        candidate = _candidate_from_artist_payload(payload, variant) if payload is not None else None
        if candidate is not None:
            matched_query = variant
            break
        if error:
            last_error = error
    if candidate is None and last_error:
        logger.info(f"MusicBrainz artist 查询失败（{query}）：{last_error}")

    if candidate is None and (title_hint or "").strip():
        candidate = _resolve_by_recording(
            matched_query,
            str(title_hint).strip(),
            timeout,
            path=path,
            fetch_json=fetch_json,
            budget=limit,
        )

    if candidate is None:
        return None

    record = upsert(
        candidate["name"],
        candidate.get("id"),
        candidate.get("aliases") or [],
        "musicbrainz",
        path=path,
    )
    if record is not None and not record.matched_source:
        record.matched_source = "musicbrainz"
    return record


# --------------------------------------------------------------------------- #
# 旧版 JSON 迁移（幂等）
# --------------------------------------------------------------------------- #
def _read_migration_flag(path: Optional[str]) -> bool:
    try:
        connection = conn(path)
    except Exception:
        return False
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key=?", (MIGRATION_META_KEY,)
        ).fetchone()
        return bool(row and str(row["value"]) == "1")
    except Exception:
        return False
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _write_migration_flag(path: Optional[str]) -> None:
    try:
        connection = conn(path)
    except Exception as error:
        logger.warning(f"写入迁移标记失败：{error}")
        return
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (MIGRATION_META_KEY, "1"),
        )
        connection.execute("COMMIT")
    except Exception as error:
        try:
            connection.execute("ROLLBACK")
        except Exception:
            pass
        logger.warning(f"写入迁移标记失败：{error}")
    finally:
        try:
            connection.close()
        except Exception:
            pass


def migrate_from_lyrics(
    source: Any,
    *,
    path: Optional[str] = None,
) -> int:
    """
    把 MusicLyricsMulti 旧版插件 data 里的 ``artist_aliases`` JSON 幂等导入共享库。

    :param source: 别名 JSON（dict），或返回该 dict 的可调用对象
    :return: 实际写入的 upsert 次数（已迁移过返回 0）
    """
    if _read_migration_flag(path):
        return 0
    data = source() if callable(source) else source
    if not isinstance(data, dict):
        # 没有旧数据：不写标记，留给真正持有数据的插件首次导入
        return 0

    imported = 0
    for primary, record in data.items():
        if not isinstance(record, dict):
            continue
        grouped: Dict[str, List[str]] = {}
        for entry in record.get("aliases") or []:
            if isinstance(entry, dict):
                value = str(entry.get("value") or "").strip()
                source_name = _coerce_source(entry.get("source"))
            else:
                value = str(entry or "").strip()
                source_name = "manual"
            if value:
                grouped.setdefault(source_name, []).append(value)
        if not grouped:
            grouped["manual"] = []
        for source_name, values in grouped.items():
            if upsert(
                str(primary),
                record.get("mb_artist_id") or None,
                values,
                source_name,
                path=path,
            ) is not None:
                imported += 1
    _write_migration_flag(path)
    if imported:
        logger.info(f"已从 MusicLyricsMulti 旧版别名库导入 {imported} 条记录")
    return imported


# --------------------------------------------------------------------------- #
# 按 MB id 直查（MusicLyricsMulti 的 artist_ids 优先链路）
# --------------------------------------------------------------------------- #
def resolve_by_id(
    mb_artist_id: str,
    *,
    path: Optional[str] = None,
    fetch_json: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
    timeout: float = _MB_DEFAULT_TIMEOUT,
) -> Optional[ArtistRecord]:
    """
    按 MusicBrainz artist id 直查 name + aliases 并写入共享库。

    以 ``musicbrainz`` 来源 upsert，同时记录 ``mb_checked_at``（7 天缓存依据）。
    空 id / 网络失败 / 响应异常一律返回 ``None`` 并记 warning，绝不抛异常。
    """
    mbid = str(mb_artist_id or "").strip()
    if not mbid:
        return None
    # 本地缓存：7 天内查过的 MB id 直接复用，避免每个文件都请求 MusicBrainz。
    cached = lookup_by_mb_id(mbid, path=path)
    if cached is not None and cached.mb_checked_at:
        try:
            fresh = int(time.time()) - int(cached.mb_checked_at) <= _MB_CACHE_SECONDS
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            return replace(cached, matched_source="cache")
    params = {"inc": "aliases", "fmt": "json"}
    payload, error = _fetch_with_retry(
        f"{MB_WS_ROOT}/artist/{urllib.parse.quote(mbid)}",
        params,
        timeout,
        fetch_json,
    )
    if not isinstance(payload, dict):
        logger.info(f"MusicBrainz 按 id 查询失败（{mbid}）：{error or '响应格式异常'}")
        return None
    primary = str(payload.get("name") or "").strip()
    if not primary:
        logger.warning(f"MusicBrainz 按 id 查询缺少艺人名（{mbid}），跳过落库")
        return None
    alias_values = [
        str(item.get("name") or "")
        for item in payload.get("aliases") or []
        if isinstance(item, dict)
    ]
    return upsert(
        primary,
        mbid,
        _clean_aliases(primary, alias_values),
        "musicbrainz",
        path=path,
    )


# --------------------------------------------------------------------------- #
# 手工维护（增 / 改 / 删 / 列表）
# --------------------------------------------------------------------------- #
def _safe_rollback(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except Exception:
        pass


def _run_transaction(
    operation: Callable[[sqlite3.Connection], Any],
    path: Optional[str],
    *,
    attempts: int = 5,
) -> Any:
    """
    在 ``BEGIN IMMEDIATE`` 事务内执行 ``operation``；``database is locked`` 退避重试。

    打开连接/执行事务/提交任何异常都返回 ``None`` 并记 warning，绝不外抛。
    """
    try:
        connection = conn(path)
    except Exception as error:
        logger.warning(f"打开别名库失败，跳过写入：{error}")
        return None
    try:
        for attempt in range(attempts):
            try:
                connection.execute("BEGIN IMMEDIATE")
                result = operation(connection)
                connection.execute("COMMIT")
                return result
            except sqlite3.OperationalError as error:
                _safe_rollback(connection)
                if "locked" in str(error).lower() and attempt < attempts - 1:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        return None
    except Exception as error:
        _safe_rollback(connection)
        logger.warning(f"写入别名库失败：{error}")
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _find_artist_row(
    connection: sqlite3.Connection,
    primary: str,
) -> Optional[sqlite3.Row]:
    """按主名或别名整名匹配查找艺人行（不做子串包含）。"""
    keys = name_keys(primary)
    if not keys:
        return None
    placeholders = ",".join("?" for _ in keys)
    params = sorted(keys)
    row = connection.execute(
        f"SELECT * FROM artists WHERE primary_norm IN ({placeholders}) ORDER BY id LIMIT 1",
        params,
    ).fetchone()
    if row is not None:
        return row
    return connection.execute(
        "SELECT DISTINCT a.* FROM aliases al JOIN artists a ON a.id = al.artist_id "
        f"WHERE al.norm IN ({placeholders}) ORDER BY a.id LIMIT 1",
        params,
    ).fetchone()


def add_alias(
    primary: str,
    value: str,
    source: str = "manual",
    *,
    path: Optional[str] = None,
) -> bool:
    """给已知艺人（按主名或别名查找）加一个别名；找不到时新建记录。"""
    primary = str(primary or "").strip()
    value = str(value or "").strip()
    source_name = str(source or "").strip().lower()
    if not primary or not value or source_name not in SOURCE_PRIORITY:
        return False
    norm = normalize(value).strip(_EDGE_PUNCT)
    if not norm:
        return False
    now = int(time.time())

    def operation(connection: sqlite3.Connection) -> bool:
        row = _find_artist_row(connection, primary)
        name = str(row["primary_name"]) if row is not None else primary
        mb_id = row["mb_artist_id"] if row is not None else None
        _upsert_once(
            connection,
            name,
            normalize(name).strip(_EDGE_PUNCT),
            mb_id,
            [value],
            source_name,
            now,
        )
        return True

    return bool(_run_transaction(operation, path))


def update_alias(
    primary: str,
    old_value: str,
    new_value: str,
    *,
    path: Optional[str] = None,
) -> bool:
    """把某艺人的一个别名值改掉（同艺人内保持归一化唯一，来源升为 manual）。"""
    primary = str(primary or "").strip()
    old_value = str(old_value or "").strip()
    new_value = str(new_value or "").strip()
    old_norm = normalize(old_value).strip(_EDGE_PUNCT)
    new_norm = normalize(new_value).strip(_EDGE_PUNCT)
    if not primary or not old_norm or not new_norm:
        return False
    now = int(time.time())

    def operation(connection: sqlite3.Connection) -> bool:
        row = _find_artist_row(connection, primary)
        if row is None:
            return False
        artist_id = int(row["id"])
        target = connection.execute(
            "SELECT id, value, norm FROM aliases WHERE artist_id=? AND norm=?",
            (artist_id, old_norm),
        ).fetchone()
        if target is None:
            return False
        if new_norm == old_norm:
            connection.execute(
                "UPDATE aliases SET value=?, source='manual' WHERE id=?",
                (new_value, target["id"]),
            )
        else:
            clash = connection.execute(
                "SELECT id FROM aliases WHERE artist_id=? AND norm=?",
                (artist_id, new_norm),
            ).fetchone()
            if clash is not None:
                # 新写法已存在：直接合并（删掉旧条目，保留已有条目）
                connection.execute("DELETE FROM aliases WHERE id=?", (target["id"],))
            else:
                connection.execute(
                    "UPDATE aliases SET value=?, norm=?, source='manual' WHERE id=?",
                    (new_value, new_norm, target["id"]),
                )
        connection.execute(
            "UPDATE artists SET updated_at=? WHERE id=?", (now, artist_id)
        )
        return True

    return bool(_run_transaction(operation, path))


def remove_alias(
    primary: str,
    value: str,
    *,
    path: Optional[str] = None,
) -> bool:
    """删除某艺人的一个别名；艺人或别名不存在时返回 False。"""
    primary = str(primary or "").strip()
    norm = normalize(value).strip(_EDGE_PUNCT)
    if not primary or not norm:
        return False
    now = int(time.time())

    def operation(connection: sqlite3.Connection) -> bool:
        row = _find_artist_row(connection, primary)
        if row is None:
            return False
        deleted = connection.execute(
            "DELETE FROM aliases WHERE artist_id=? AND norm=?",
            (int(row["id"]), norm),
        ).rowcount
        if not deleted:
            return False
        connection.execute(
            "UPDATE artists SET updated_at=? WHERE id=?", (now, int(row["id"]))
        )
        return True

    return bool(_run_transaction(operation, path))


def delete_artist(
    primary: str,
    *,
    path: Optional[str] = None,
) -> bool:
    """删除整条艺人记录及其全部别名（外键 ON DELETE CASCADE）。"""
    primary = str(primary or "").strip()
    if not primary:
        return False

    def operation(connection: sqlite3.Connection) -> bool:
        row = _find_artist_row(connection, primary)
        if row is None:
            return False
        # 显式先删别名，避免个别连接未开启 foreign_keys 时留下孤儿行
        connection.execute(
            "DELETE FROM aliases WHERE artist_id=?", (int(row["id"]),)
        )
        connection.execute("DELETE FROM artists WHERE id=?", (int(row["id"]),))
        return True

    return bool(_run_transaction(operation, path))


def list_records(*, path: Optional[str] = None) -> List[ArtistRecord]:
    """返回共享库中的全部艺人记录（按 primary_name 不区分大小写排序）。"""
    try:
        connection = conn(path)
    except Exception as error:
        logger.warning(f"打开别名库失败，返回空列表：{error}")
        return []
    try:
        rows = connection.execute(
            "SELECT * FROM artists ORDER BY primary_name"
        ).fetchall()
        records = [_row_to_record(connection, row) for row in rows]
        records.sort(key=lambda item: item.primary_name.casefold())
        return records
    except Exception as error:
        logger.warning(f"读取别名库列表失败，返回空列表：{error}")
        return []
    finally:
        try:
            connection.close()
        except Exception:
            pass
