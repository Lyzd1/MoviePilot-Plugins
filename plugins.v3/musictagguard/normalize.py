# -*- coding: utf-8 -*-
"""MusicTagGuard 在线识别前的艺人名「最小前置清洗」。

目的只有一个：把宿主自己无法归并、会直接导致在线匹配 0 分的署名形态，
在查询前收拾干净，从而提高 MusicBrainz 的召回与打分。**不做全量改名**：

- 宿主已能通过「专辑名 + 年份 + 别名补证」匹配的跨语言别名（IU / 아이유、
  YUQI / 宋雨琦），这里不碰；
- 只处理三种宿主兜不住的形态：括号注解串（``우기 ((여자)아이들)``）、
  多艺人串写法混乱、以及能被 MusicBrainz 唯一确认的整名规范名替换；
- 清洗只在「结果确实变化」时采用，否则原样返回，保证零回归。

本模块不导入 MoviePilot：艺人规范名查询通过 ``resolver`` 注入，
便于离线单测。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Callable, Iterable, List, Optional, Tuple

#: 多艺人连接符：feat./ft./with、逗号、&、斜杠、顿号
_CREDIT_SPLIT_RE = re.compile(
    r"(?i)\s+(?:feat(?:uring)?\.?|ft\.?|with)\s+|\s*[,&/、，／]\s*"
)

#: 群星/合辑署名，不做归一化（宿主同样跳过）
_COLLECTIVE_KEYS = {
    "variousartists", "variousartist", "va",
    "群星", "众艺人", "眾藝人", "众多艺人",
}

Resolver = Callable[[str], Optional[str]]


def _is_collective(text: str) -> bool:
    """是否为群星/合辑署名（去空白与大小写后整名比较）。"""
    key = re.sub(r"\s+", "", normalize_text(text)).casefold()
    return key in _COLLECTIVE_KEYS


def _split_parenthetical(text: str) -> Optional[Tuple[str, str]]:
    """拆出「主名 + 最外层括号注解」，支持注解内部再嵌套括号。

    ``우기 ((여자)아이들)`` → (``우기``, ``(여자)아이들``)；
    括号不成对、以括号开头或主名为空时返回 None。
    """
    value = normalize_text(text)
    if not value or value[0] in "(（":
        return None
    start = -1
    for index, char in enumerate(value):
        if char in "(（":
            start = index
            break
    if start <= 0:
        return None
    depth = 0
    for char in value[start:]:
        if char in "(（":
            depth += 1
        elif char in ")）":
            depth -= 1
            if depth < 0:
                return None
    if depth != 0 or value[-1] not in ")）":
        return None
    primary = value[:start].strip()
    annotation = value[start + 1:-1].strip()
    if not primary:
        return None
    return primary, annotation


def normalize_text(value: object) -> str:
    """NFKC + 去首尾空白。"""
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def split_credit(value: str) -> List[str]:
    """按固定分隔符拆分多艺人署名，保持顺序并去空。"""
    parts = [part.strip() for part in _CREDIT_SPLIT_RE.split(normalize_text(value))]
    return [part for part in parts if part]


def clean_name(name: str, resolver: Resolver) -> Tuple[str, bool]:
    """清洗单个艺人名，返回 ``(结果, 是否变化)``。

    顺序：整名规范名 → 括号主名（括号内容作为注解丢弃）→ 原样。
    不做拼音/模糊推断，解析不到就保留原文。
    """
    text = normalize_text(name)
    if not text:
        return text, False
    if _is_collective(text):
        return text, False
    canonical = _safe_resolve(resolver, text)
    if canonical and canonical != text:
        return canonical, True
    parts = _split_parenthetical(text)
    if parts:
        primary, _annotation = parts
        canonical = _safe_resolve(resolver, primary)
        return (canonical or primary), True
    return text, False


def clean_credit(value: str, resolver: Resolver) -> Tuple[str, bool]:
    """清洗多艺人署名：逐段清洗后用 ``" / "`` 重新拼接（宿主认这一分隔符）。"""
    text = normalize_text(value)
    if not text:
        return text, False
    segments = split_credit(text)
    if len(segments) <= 1:
        return clean_name(text, resolver)
    cleaned: List[str] = []
    changed = False
    for segment in segments:
        result, segment_changed = clean_name(segment, resolver)
        cleaned.append(result)
        changed = changed or segment_changed
    joined = " / ".join(cleaned)
    return joined, changed or joined != text


def clean_artists(
    artists: Iterable[str],
    album_artist: Optional[str],
    resolver: Resolver,
) -> Tuple[List[str], Optional[str], bool]:
    """清洗逐曲艺人列表与专辑艺人。

    :return: ``(artists, album_artist, changed)``；未变化时原样返回入参内容。
    """
    changed = False
    cleaned_artists: List[str] = []
    for artist in list(artists or []):
        result, item_changed = clean_credit(str(artist), resolver)
        cleaned_artists.append(result)
        changed = changed or item_changed
    cleaned_album_artist = album_artist
    if album_artist:
        cleaned_album_artist, item_changed = clean_credit(str(album_artist), resolver)
        changed = changed or item_changed
    if not changed:
        return list(artists or []), album_artist, False
    return cleaned_artists, cleaned_album_artist, True


def _safe_resolve(resolver: Resolver, name: str) -> Optional[str]:
    """调用注入的规范名查询，任何异常都按「查不到」处理。"""
    if not name:
        return None
    try:
        value = resolver(name)
    except Exception:
        return None
    text = normalize_text(value)
    return text or None
