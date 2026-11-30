# -*- coding: utf-8 -*-
"""多源歌词 · 宿主歌词契约源码指纹校验（纯逻辑，便于离线测试）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Dict

#: 受影响即拒绝接管歌词的宿主符号：
#: - MusicLyrics：插件返回的数据结构
#: - LyricsChain.get_music_lyrics / get_music_lyrics_candidates：调用插件的契约
FINGERPRINT_NAMES = (
    "MusicLyrics",
    "get_music_lyrics",
    "get_music_lyrics_candidates",
)


def sha256_source(source: str) -> str:
    """源码文本的 sha256。"""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def load_expected(path: str | Path) -> Dict[str, str]:
    """读取 source.sha256；格式错误返回空字典。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def verify_fingerprints(
    expected: Dict[str, str],
    get_source: Callable[[str], str],
) -> tuple[bool, Dict[str, str], str]:
    """
    校验宿主歌词契约的源码指纹。

    :return: (是否一致, 实际指纹, 不一致说明)
    """
    actual: Dict[str, str] = {}
    problems = []
    for name in FINGERPRINT_NAMES:
        want = expected.get(name)
        if not want:
            problems.append(f"{name}: 缺少期望指纹")
            continue
        try:
            got = sha256_source(get_source(name))
        except Exception as error:
            problems.append(f"{name}: 无法读取源码（{error.__class__.__name__}: {error}）")
            continue
        actual[name] = got
        if got != want:
            problems.append(f"{name}: 指纹不一致（期望 {want[:12]}…，实际 {got[:12]}…）")
    return not problems, actual, "；".join(problems)
