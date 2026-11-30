# -*- coding: utf-8 -*-
"""
艺人规范名统一层（纯逻辑，不依赖宿主，便于离线测试）。

在写标签 / 生成目录名之前，把所有通道拿到的 ``artist`` 与 ``album_artist``
统一为 MusicBrainz 规范名（``ArtistRecord.primary_name``）。只做整名匹配，
不做子串替换；不做繁简转换（由宿主开关在调用方处理）；合辑艺人跳过；
任何解析失败都保留原值（fail-open）。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

try:  # 插件包内导入
    from .shared_aliases import display_name as _display_name
    from .shared_aliases import name_keys as _name_keys
except ImportError:  # 直接以顶层模块导入（测试）  # pragma: no cover
    from shared_aliases import display_name as _display_name  # type: ignore
    from shared_aliases import name_keys as _name_keys  # type: ignore

try:
    from .gate import is_collective_artist, split_artist_field
except ImportError:  # pragma: no cover
    from gate import is_collective_artist, split_artist_field  # type: ignore

_WS_RE = re.compile(r"\s+")

ArtistRecord = Any
Resolver = Callable[[str], Optional[ArtistRecord]]


def _field_value(obj: Any, name: str) -> Optional[str]:
    """从 MetaMusic/MusicInfo（属性）或 dict 中取字符串字段。"""
    if obj is None:
        return None
    if isinstance(obj, dict):
        value = obj.get(name)
    else:
        value = getattr(obj, name, None)
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text if text.strip() else None


def _primary_of(record: Any, policy: str = "zh_then_latin") -> Optional[str]:
    """取 ArtistRecord（或 dict）的显示名：非中英脚本时按别名兜底。"""
    if record is None:
        return None
    if isinstance(record, dict):
        value = record.get("primary_name")
    else:
        try:
            value = _display_name(record, policy)
        except Exception:
            value = None
        value = value or getattr(record, "primary_name", None)
    text = str(value or "").strip()
    return text or None


def _aliases_of(record: Any) -> List[str]:
    """取 ArtistRecord（或 dict）的别名列表。"""
    if record is None:
        return []
    if isinstance(record, dict):
        values = record.get("aliases")
    else:
        values = getattr(record, "aliases", None)
    return [str(item) for item in (values or []) if str(item or "").strip()]


def _record_keys(record: Any) -> set:
    """记录的主名 + 全部别名的整名归一化集合。"""
    keys = set(_name_keys(_primary_of(record) or ""))
    for alias in _aliases_of(record):
        keys |= _name_keys(alias)
    return keys


def _safe_resolve(resolver: Optional[Resolver], value: str) -> Optional[ArtistRecord]:
    """调用 resolver；任何异常都按未命中处理。"""
    if resolver is None or not value:
        return None
    try:
        return resolver(value)
    except Exception:
        return None


def _artist_ids(info: Any) -> List[str]:
    """读取 ``info.artist_ids``（兼容 list/tuple/单个字符串）。"""
    if info is None:
        return []
    if isinstance(info, dict):
        values = info.get("artist_ids")
    else:
        values = getattr(info, "artist_ids", None)
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    result: List[str] = []
    for item in values:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _match_canonical(fragment: str, records: List[ArtistRecord]) -> Optional[ArtistRecord]:
    """用整名集合交集在已解析记录中查找（禁子串）。"""
    keys = _name_keys(fragment)
    if not keys:
        return None
    for record in records:
        if _record_keys(record) & keys:
            return record
    return None


def _resolve_fragment(
    fragment: str,
    records: List[ArtistRecord],
    resolver: Optional[Resolver],
    policy: str = "zh_then_latin",
) -> Optional[str]:
    """
    解析单个艺人片段，返回需要替换成的规范名（无需替换时返回 ``None``）。

    先查已解析出的规范名集合，再调 ``resolver``；只有规范名与原文的整名键
    不同才产生替换。
    """
    if not fragment:
        return None
    record = _match_canonical(fragment, records)
    if record is None:
        record = _safe_resolve(resolver, fragment)
        if record is not None:
            records.append(record)
    primary = _primary_of(record, policy)
    if not primary:
        return None
    if _name_keys(primary) == _name_keys(fragment):
        return None
    return primary


_BRACKET_ONLY_RE = re.compile(r"^[\(（\[【].*[\)）\]】]$")


def _tokenized_artist(value: str) -> List[str]:
    """按空白切 token（去空、跳过纯括号片段、按整名去重、保持原序）。"""
    tokens: List[str] = []
    seen: set = set()
    for token in _WS_RE.split(str(value or "").strip()):
        if not token:
            continue
        if _BRACKET_ONLY_RE.match(token):
            # 括号里的别名不是独立艺人（如 ``JJ Lin (林俊杰)``）。
            continue
        key = frozenset(_name_keys(token)) or frozenset({token})
        if key in seen:
            continue
        seen.add(key)
        tokens.append(token)
    return tokens


def _resolve_tokenized(
    value: str,
    records: List[ArtistRecord],
    resolver: Optional[Resolver],
    is_collective: Callable[[str], bool],
    policy: str = "zh_then_latin",
) -> "tuple[Optional[str], bool]":
    """
    豆瓣式空格串联串（如 ``李知恩 IU 아이유 IU``）整体解析。

    返回 ``(新值, 是否阻止整串回退)``：

    - 至少 2 个 token 命中、且所有命中的规范名相同 → ``(primary, True)``；
    - 有命中但不足 2 个，或命中多个不同 primary → ``(None, True)``（保持原串）；
    - 一个都没命中 → ``(None, False)``，允许按整串继续做单艺人解析
      （``JJ Lin`` 这类含空白的单艺人名）。
    """
    tokens = _tokenized_artist(value)
    if len(tokens) < 2:
        return None, False
    primaries: List[str] = []
    for token in tokens:
        if is_collective(token):
            continue
        record = _match_canonical(token, records)
        if record is None:
            record = _safe_resolve(resolver, token)
            if record is not None:
                records.append(record)
        primary = _primary_of(record, policy)
        if primary:
            primaries.append(primary)
    if not primaries:
        return None, False
    if len(primaries) < 2:
        return None, True
    if len({frozenset(_name_keys(item)) for item in primaries}) != 1:
        return None, True
    primary = primaries[0]
    if _name_keys(primary) == _name_keys(value):
        return None, True
    return primary, True


def _process_field(
    value: str,
    records: List[ArtistRecord],
    resolver: Optional[Resolver],
    is_collective: Callable[[str], bool],
    policy: str = "zh_then_latin",
) -> Optional[str]:
    """处理单个字段，返回新值；无需改动返回 ``None``。"""
    if not value or not value.strip():
        return None
    if is_collective(value):
        return None

    segments = split_artist_field(value)
    if len(segments) == 1 and _WS_RE.search(value.strip()):
        # 整串拆不出多段但含空白：先尝试豆瓣空格串联串。
        tokenized, block_fallback = _resolve_tokenized(
            value, records, resolver, is_collective, policy
        )
        if tokenized is not None:
            return tokenized
        if block_fallback:
            return None

    rebuilt: List[str] = []
    changed = False
    for separator, fragment in segments:
        replacement = fragment
        if fragment and not is_collective(fragment):
            resolved = _resolve_fragment(fragment, records, resolver, policy)
            if resolved is not None:
                replacement = resolved
        if replacement != fragment:
            changed = True
        rebuilt.append(separator + replacement)
    if not changed:
        return None
    new_value = "".join(rebuilt)
    return new_value if new_value != value else None


def normalize_artist_fields(
    meta: Any,
    info: Any,
    *,
    resolve_by_name: Optional[Resolver],
    resolve_by_id: Optional[Resolver],
    is_collective: Callable[[str], bool],
    name_policy: str = "zh_then_latin",
) -> Dict[str, str]:
    """
    计算需要写入的 ``{artist|album_artist: 新值}``；无命中返回 ``{}``。

    :param meta: MetaMusic 或 dict-like
    :param info: MusicInfo 或 None
    :param resolve_by_name: 按名字解析记录（失败返回 None）
    :param resolve_by_id: 按 MB artist id 解析记录（失败返回 None）
    :param is_collective: 合辑艺人判定（接口保留，供调用方注入）
    :param name_policy: 非中英规范名的别名兜底策略（zh_then_latin / latin_then_zh / none）
    """
    collective: Callable[[str], bool] = (
        is_collective if callable(is_collective) else is_collective_artist
    )

    records: List[ArtistRecord] = []
    for mbid in _artist_ids(info):
        record = _safe_resolve(resolve_by_id, mbid)
        if record is not None and _primary_of(record, name_policy):
            records.append(record)

    updates: Dict[str, str] = {}
    for target in ("artist", "album_artist"):
        value = _field_value(meta, target) or _field_value(info, target)
        if not value:
            continue
        new_value = _process_field(
            value, records, resolve_by_name, collective, name_policy
        )
        if new_value is not None and new_value != value:
            updates[target] = new_value
    return updates


def artist_mapping(
    meta: Any,
    info: Any,
    *,
    resolve_by_name: Optional[Resolver],
    resolve_by_id: Optional[Resolver],
    is_collective: Callable[[str], bool],
    name_policy: str = "zh_then_latin",
) -> Dict[str, str]:
    """:func:`normalize_artist_fields` 的别名，供测试直接断言。"""
    return normalize_artist_fields(
        meta,
        info,
        resolve_by_name=resolve_by_name,
        resolve_by_id=resolve_by_id,
        is_collective=is_collective,
        name_policy=name_policy,
    )
