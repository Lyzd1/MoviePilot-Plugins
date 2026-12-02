# -*- coding: utf-8 -*-
"""专辑艺术家规范名解析（系统别名库 + MusicBrainz，可注入依赖离线测试）。

只服务于「在线优先」模式的首轮搜索：把本地标签里的艺人名解析成宿主能认的
规范名（如 ``우기 ((여자)아이들)`` → ``YUQI``），再用「专辑 + 艺人」联合检索。
解析失败不阻塞整理，调用方会退回纯专辑名搜索。

依赖注入
========
``resolve_canonical(name, repo=None, mb_lookup=None)``：

- ``repo``：``find_by_alias_key(key)`` / ``save_artist(...)`` 适配器，默认使用宿主的
  ``TransactionalMusicArtistAliasRepository``；
- ``mb_lookup``：``(name) -> list[MusicArtistInfo]``，默认使用宿主的
  ``MusicBrainzChain().search_music_artist_aliases``。

两者均为延迟导入，单测可完全离线。

本模块不导入 MoviePilot，也不做网络/数据库调用以外的副作用。
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:  # 包内导入（插件运行时）
    from . import normalize as normalize_stage
except ImportError:  # 直接以 top-level 模块导入（离线单测）
    import normalize as normalize_stage  # type: ignore

logger = logging.getLogger(__name__)

#: 合辑署名：不参与专辑艺术家回落，也不做规范名解析
_COLLECTIVE_KEYS = {
    "variousartists", "variousartist", "various", "va",
    "群星", "众艺人", "眾藝人", "众多艺人",
}

LockType = Any
RepoType = Any
MbLookup = Callable[[str], Sequence[Any]]


@dataclass
class CanonicalName:
    """一次规范名解析的结果。"""

    canonical: str
    aliases: List[str] = field(default_factory=list)
    artist_id: Optional[str] = None
    #: db=系统别名库 / musicbrainz=MB 查询 / cleaned=本地最小清洗
    source: str = "cleaned"


# --------------------------------------------------------------------------- #
# 归一化 / 默认依赖
# --------------------------------------------------------------------------- #
def _fallback_key(value: Any) -> str:
    """宿主 ``music_artist_alias_key`` 不可用时的等价实现（忽略大小写/标点/变音符）。"""
    text = unicodedata.normalize("NFKD", normalize_stage.normalize_text(value)).casefold()
    return "".join(
        char for char in text if char.isalnum() and not unicodedata.combining(char)
    )


def alias_key(value: Any) -> str:
    """归一化 key：优先宿主 ``music_artist_alias_key``（忽略繁简/大小写/标点）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        from app.application.music.artistnames import music_artist_alias_key  # type: ignore

        return str(music_artist_alias_key(text) or "")
    except Exception:
        return _fallback_key(text)


def _is_collective(value: Any) -> bool:
    """是否为群星/合辑署名（整名比较，忽略空白与大小写）。"""
    key = _fallback_key(value)
    return bool(key) and key in _COLLECTIVE_KEYS


_DEFAULT_REPO: Optional[RepoType] = None
_DEFAULT_REPO_LOCK = threading.Lock()


def default_repo() -> RepoType:
    """惰性构造宿主的系统别名库仓储（全局复用）。"""
    global _DEFAULT_REPO
    if _DEFAULT_REPO is None:
        with _DEFAULT_REPO_LOCK:
            if _DEFAULT_REPO is None:
                from app.db.adapters.musicartistalias import (  # type: ignore
                    TransactionalMusicArtistAliasRepository,
                )

                _DEFAULT_REPO = TransactionalMusicArtistAliasRepository()
    return _DEFAULT_REPO


def default_mb_lookup(name: str) -> Sequence[Any]:
    """调用宿主 MusicBrainz 查询艺人候选；任何异常按空处理。"""
    try:
        from app.chain.musicbrainz import MusicBrainzChain  # type: ignore

        return list(MusicBrainzChain().search_music_artist_aliases(name) or [])
    except Exception as error:
        logger.debug("【音乐整理优化】MusicBrainz 艺人查询失败：%s", error)
        return []


# --------------------------------------------------------------------------- #
# 进程内缓存（含 None，上限 2000，满则整体清空）
# --------------------------------------------------------------------------- #
_CACHE_LIMIT = 2000
_CACHE: Dict[Tuple[str, Any, Any], Optional[CanonicalName]] = {}
_CACHE_LOCK = threading.Lock()


def clear_cache() -> None:
    """清空进程内缓存（测试与配置重载时使用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _dependency_token(value: Any, default: Any) -> Any:
    """缓存键里的依赖标识：默认依赖用固定串，注入依赖用对象 id。"""
    if value is None:
        return default
    return id(value)


# --------------------------------------------------------------------------- #
# 专辑艺术家解析
# --------------------------------------------------------------------------- #
def resolve_album_artist(gate: Any) -> Optional[str]:
    """取目录的专辑艺术家；缺失时用曲目艺人共识，合辑/多值返回 None。"""
    album_artist = str(getattr(gate, "album_artist", None) or "").strip()
    if album_artist and not _is_collective(album_artist):
        return album_artist

    keys: List[str] = []
    display: Dict[str, str] = {}
    for item in getattr(gate, "files", None) or []:
        for raw in getattr(item, "artists", None) or []:
            text = str(raw or "").strip()
            if not text or _is_collective(text):
                continue
            key = alias_key(text)
            if not key:
                continue
            display.setdefault(key, text)
            if key not in keys:
                keys.append(key)
    if len(keys) == 1:
        return display[keys[0]]
    return None


# --------------------------------------------------------------------------- #
# 规范名解析
# --------------------------------------------------------------------------- #
def resolve_canonical(
    name: str,
    repo: Optional[RepoType] = None,
    mb_lookup: Optional[MbLookup] = None,
) -> Optional[CanonicalName]:
    """把艺人名解析成规范名；查不到时返回本地清洗结果（可能为 None）。

    顺序：系统别名库（canonical_name 唯一）→ MusicBrainz（整名/别名命中且
    media_id 唯一）→ 本地最小清洗。结果（含 None）进程内缓存。
    """
    text = str(name or "").strip()
    if not text:
        return None
    key = alias_key(text)
    if not key:
        return None

    cache_key = (
        key,
        _dependency_token(repo, "default"),
        _dependency_token(mb_lookup, "default"),
    )
    with _CACHE_LOCK:
        if cache_key in _CACHE:
            return _CACHE[cache_key]

    result = _resolve_uncached(text, key, repo, mb_lookup)

    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_LIMIT:
            _CACHE.clear()
        _CACHE[cache_key] = result
    return result


def _resolve_uncached(
    text: str,
    key: str,
    repo: Optional[RepoType],
    mb_lookup: Optional[MbLookup],
) -> Optional[CanonicalName]:
    if repo is None:
        try:
            repo = default_repo()
        except Exception as error:  # 宿主仓储不可用：继续尝试 MusicBrainz/清洗
            logger.debug("【音乐整理优化】系统别名库不可用：%s", error)
            repo = None

    from_db = _from_repo(repo, key)
    if from_db is not None:
        return from_db

    lookup = mb_lookup or default_mb_lookup
    from_mb = _from_musicbrainz(lookup, text, key, repo)
    if from_mb is not None:
        return from_mb

    return _cleaned(text)


def _from_repo(repo: Optional[RepoType], key: str) -> Optional[CanonicalName]:
    """系统别名库：canonical_name 唯一时直接采用。"""
    if repo is None:
        return None
    try:
        records = list(repo.find_by_alias_key(key) or [])
    except Exception as error:
        logger.debug("【音乐整理优化】读取系统别名库失败：%s", error)
        return None

    canonicals: Dict[str, Tuple[str, Optional[str]]] = {}
    aliases: List[str] = []
    for row in records:
        canonical = str(getattr(row, "canonical_name", "") or "").strip()
        alias_name = str(getattr(row, "alias_name", "") or "").strip()
        if alias_name and alias_name not in aliases:
            aliases.append(alias_name)
        if canonical:
            canonical_key = alias_key(canonical)
            if canonical_key and canonical_key not in canonicals:
                artist_id = str(getattr(row, "musicbrainz_artist_id", "") or "").strip()
                canonicals[canonical_key] = (canonical, artist_id or None)
    if len(canonicals) != 1:
        return None
    canonical, artist_id = next(iter(canonicals.values()))
    return CanonicalName(
        canonical=canonical,
        aliases=aliases,
        artist_id=artist_id,
        source="db",
    )


def _from_musicbrainz(
    lookup: MbLookup,
    text: str,
    key: str,
    repo: Optional[RepoType],
) -> Optional[CanonicalName]:
    """MusicBrainz：整名/别名精确命中且 media_id 唯一时采用，并回写别名库。"""
    try:
        candidates = list(lookup(text) or [])
    except Exception as error:
        logger.debug("【音乐整理优化】MusicBrainz 艺人查询异常：%s", error)
        return None

    hits: Dict[str, Any] = {}
    for candidate in candidates:
        media_id = str(getattr(candidate, "media_id", "") or "").strip()
        if not media_id:
            continue
        names = [
            getattr(candidate, "name", None),
            *(getattr(candidate, "aliases", None) or []),
        ]
        if any(value and alias_key(value) == key for value in names):
            hits[media_id] = candidate
    if len(hits) != 1:
        return None

    candidate = next(iter(hits.values()))
    canonical = str(getattr(candidate, "name", "") or "").strip() or text
    aliases: List[str] = []
    for value in [
        getattr(candidate, "name", None),
        *(getattr(candidate, "aliases", None) or []),
        text,
    ]:
        item = str(value or "").strip()
        if item and item not in aliases:
            aliases.append(item)

    _save_artist(repo, next(iter(hits)), canonical, text, aliases)
    return CanonicalName(
        canonical=canonical,
        aliases=aliases,
        artist_id=next(iter(hits)),
        source="musicbrainz",
    )


def _save_artist(
    repo: Optional[RepoType],
    artist_id: str,
    canonical: str,
    original: str,
    aliases: Sequence[str],
) -> None:
    """把 MB 命中结果写回系统别名库；任何失败只记 debug，绝不影响整理。"""
    if repo is None:
        return
    try:
        from app.application.music.artistnames import (  # type: ignore
            MusicArtistAliasInfo,
        )

        infos = [MusicArtistAliasInfo(name=value) for value in aliases if value]
        repo.save_artist(artist_id, canonical, [original], aliases=infos)
    except Exception as error:
        logger.debug("【音乐整理优化】回写系统别名库失败：%s", error)


def _cleaned(text: str) -> Optional[CanonicalName]:
    """都未命中：退回归一化/去括号注解后的最小清洗名。"""
    try:
        cleaned_artists, _album_artist, _changed = normalize_stage.clean_artists(
            [text], None, lambda _name: None
        )
    except Exception:
        cleaned_artists = [text]
    cleaned = next(
        (str(item).strip() for item in cleaned_artists if str(item).strip()), ""
    )
    if not cleaned:
        return None
    return CanonicalName(
        canonical=cleaned,
        aliases=[cleaned],
        artist_id=None,
        source="cleaned",
    )
