# -*- coding: utf-8 -*-
"""MusicTagGuard 源码指纹校验（纯逻辑，便于离线测试）。

同一函数允许配置多个可接受指纹（数组），用于跨宿主小版本过渡：
只要实际源码命中其中任意一个即视为通过。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Dict, List, Union

FINGERPRINT_NAMES = (
    "_local_music_context",
    "_recognize_music_batch_file",
    "_finalize_music_group_context",
)

#: 尚未在目标容器内生成的指纹占位值（64 个 0）。
#: 占位时跳过该函数的源码校验；对应补丁不会安装，避免用未验证的源码打补丁。
UNVERIFIED_HASH = "0" * 64

ExpectedValue = Union[str, List[str]]


def sha256_source(source: str) -> str:
    """源码文本的 sha256。"""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def load_expected(path: str | Path) -> Dict[str, ExpectedValue]:
    """读取 source.sha256；值支持字符串或字符串数组，格式错误返回空字典。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result: Dict[str, ExpectedValue] = {}
    for key, value in data.items():
        if isinstance(value, list):
            result[str(key)] = [str(item) for item in value]
        else:
            result[str(key)] = str(value)
    return result


def _wanted_values(value: ExpectedValue) -> List[str]:
    """把期望指纹统一成列表。"""
    return [str(item) for item in value] if isinstance(value, list) else [str(value)]


def verify_fingerprints(
    expected: Dict[str, ExpectedValue],
    get_source: Callable[[str], str],
) -> tuple[bool, Dict[str, str], str]:
    """
    校验目标函数的源码指纹（``UNVERIFIED_HASH`` 占位的函数跳过校验）。

    :return: (是否一致, 实际指纹, 不一致说明)
    """
    actual: Dict[str, str] = {}
    problems = []
    unverified = []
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
        wants = _wanted_values(want)
        if wants and all(item == UNVERIFIED_HASH for item in wants):
            # 目标容器内尚未生成指纹：跳过校验，但记录提示（由安装方决定是否安装）。
            unverified.append(name)
            continue
        if got not in wants:
            expected_hint = "、".join(item[:12] + "…" for item in wants)
            problems.append(f"{name}: 指纹不一致（期望 {expected_hint}，实际 {got[:12]}…）")
    detail = "；".join(problems)
    if unverified:
        note = "未生成指纹（已跳过校验）：" + "、".join(unverified)
        detail = "；".join(item for item in (detail, note) if item)
    return not problems, actual, detail
