# -*- coding: utf-8 -*-
"""
MusicTagGuard 目录级闸门判定（纯逻辑，不依赖 MoviePilot 运行时）。

判定对象是「当前音频所在目录」内的音频文件（不递归子目录）：
封面、元数据完整性、艺人脚本合规性。在线校验（MusicBrainz）与标签读取
均以可注入函数实现，便于离线测试与 tools/gate_dryrun.py 复用。

本模块对 mutagen 做惰性导入：不在导入期依赖宿主环境，也方便单元测试替换读取器。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # 作为包导入（宿主 / 单元测试均可）
    from . import shared_aliases as _shared_aliases
    from .shared_aliases import name_keys as _name_keys
except ImportError:  # 测试里把插件目录直接放进 sys.path
    import shared_aliases as _shared_aliases  # type: ignore
    from shared_aliases import name_keys as _name_keys  # type: ignore

# 参与判定的音频扩展名（大小写不敏感）
AUDIO_EXTS = {
    ".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".wav",
    ".ape", ".dsf", ".aiff", ".aif", ".wv",
}

COVER_STEMS = {"cover", "folder", "front"}
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

# 汉字（含扩展区与兼容区）
_HAN_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿\U00020000-\U0002fa1f]")
# 拉丁字母（基础拉丁、拉丁扩展、拉丁扩展附加）
_LATIN_RE = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ]")
# 韩文（谚文音节、字母、兼容字母）
_HANGUL_RE = re.compile(r"[ᄀ-ᇿ㄰-㆏ꥠ-꥿가-힯]")
# 日文假名（平假名、片假名、片假名语音扩展）
_KANA_RE = re.compile(r"[぀-ゟ゠-ヿㇰ-ㇿ]")
# 西里尔字母
_CYRILLIC_RE = re.compile(r"[Ѐ-ӿԀ-ԯ]")

_SUSPICIOUS_SCRIPTS = (_HANGUL_RE, _KANA_RE, _CYRILLIC_RE)

MB_WS_ROOT = "https://musicbrainz.org/ws/2"
MB_USER_AGENT = "MusicTagGuard/0.2.0 ( https://github.com/Lyzd1/MoviePilot-Plugins )"

_mb_cache: Dict[Tuple[str, str], bool] = {}


@dataclass
class AudioFacts:
    """单个音频文件参与判定所需的标签事实。"""

    path: str
    title: Optional[str] = None
    album: Optional[str] = None
    artists: List[str] = field(default_factory=list)
    album_artist: Optional[str] = None
    track: Optional[int] = None
    #: 碟号；标签缺失时为 None（由 P2 多碟判定/补全使用）
    disc: Optional[int] = None
    #: 总碟数（DISCTOTAL / TOTALDISCS / DISC_TOTAL）
    total_discs: Optional[int] = None
    year: Optional[int] = None
    has_cover: bool = False
    duration: Optional[float] = None


@dataclass
class GateResult:
    """一个目录的判定结果。"""

    directory: str
    passed: bool = False
    reasons: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    cover_ok: bool = False
    metadata_ok: bool = False
    artist_ok: bool = False
    has_audio: bool = False
    album: Optional[str] = None
    album_artist: Optional[str] = None
    tag_year: Optional[int] = None
    directory_year: Optional[int] = None
    total_duration: float = 0.0
    suspicious_artists: List[str] = field(default_factory=list)
    compliant_artists: List[str] = field(default_factory=list)
    files: List[AudioFacts] = field(default_factory=list)
    #: 原始可疑艺人 → 别名库/MB 解析出的主名（如 우기 → YUQI）
    normalized_artists: Dict[str, str] = field(default_factory=dict)
    #: 每个归一化命中的来源（musicbrainz / manual / mp / shared）
    normalization_sources: Dict[str, str] = field(default_factory=dict)

    @property
    def track_count(self) -> int:
        return len(self.files)

    def summary(self) -> str:
        """供日志/通知使用的一行摘要。"""
        if self.passed:
            return "通过"
        return "不通过：" + "；".join(self.reasons) if self.reasons else "不通过"


# --------------------------------------------------------------------------- #
# 艺人脚本判定
# --------------------------------------------------------------------------- #
def has_han(text: str) -> bool:
    """是否含汉字（繁简均算）。"""
    return bool(_HAN_RE.search(text or ""))


def has_latin(text: str) -> bool:
    """是否含拉丁字母。"""
    return bool(_LATIN_RE.search(text or ""))


def only_suspicious_script(text: str) -> bool:
    """去除标点/空白后，是否仅由韩文、假名、西里尔字母组成。"""
    letters = [ch for ch in (text or "") if ch.isalpha()]
    if not letters:
        return False
    for ch in letters:
        if not any(pattern.match(ch) for pattern in _SUSPICIOUS_SCRIPTS):
            return False
    return True


def artist_is_compliant(artist: str) -> bool:
    """
    按脚本快速判定艺人是否「表面上合规」。

    - 含汉字 → 合规（如 優里、宋雨琦）
    - 含拉丁字母 → 合规（如 YUQI (宋雨琦)、Adele）
    - 仅韩文/假名/西里尔 → 可疑（需要 MusicBrainz 复核）
    - 其它（希腊、阿拉伯、纯符号等）→ 保守放行，避免误伤
    """
    text = (artist or "").strip()
    if not text:
        return False
    if has_han(text) or has_latin(text):
        return True
    return not only_suspicious_script(text)


#: 合辑类艺人：不解析、不改写（规范化后整名相等）
_COLLECTIVE_ARTIST_KEYS = frozenset({
    "various artists",
    "various",
    "va",
    "群星",
    "众艺人",
    "众星",
    "合辑",
})


def is_collective_artist(name: str) -> bool:
    """是否为合辑类艺人（Various Artists / VA / 群星 / 众艺人 等）。"""
    text = _shared_aliases.normalize(name)
    if text in _COLLECTIVE_ARTIST_KEYS:
        return True
    return bool(_name_keys(name) & _COLLECTIVE_ARTIST_KEYS)


def _normalize_title(text: str) -> str:
    """标题归一：统一连字符、大小写折叠，只保留字母数字与汉字。"""
    value = unicodedata.normalize("NFKC", text or "")
    for dash in "‐‑‒–—―−":
        value = value.replace(dash, "-")
    value = value.casefold()
    return re.sub(r"[^0-9a-z㐀-䶿一-鿿豈-﫿]", "", value)


def mb_artist_album_has_release_group(
    artist: str,
    album: str,
    *,
    timeout: float = 10.0,
) -> bool:
    """
    用「艺人 + 专辑」查询 MusicBrainz release-group，存在同名发行组即视为合规。

    网络/解析失败一律返回 False（按不合规处理），绝不抛异常。
    """
    artist = (artist or "").strip()
    album = (album or "").strip()
    if not artist or not album:
        return False
    key = (artist.casefold(), _normalize_title(album))
    if key in _mb_cache:
        return _mb_cache[key]
    query = f'artist:"{artist}" AND releasegroup:"{album}"'
    url = f"{MB_WS_ROOT}/release-group?" + urllib.parse.urlencode({
        "query": query,
        "fmt": "json",
        "limit": "5",
    })
    ok = False
    try:
        request = urllib.request.Request(url, headers={"User-Agent": MB_USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        target = _normalize_title(album)
        for group in payload.get("release-groups") or []:
            if _normalize_title(str(group.get("title") or "")) == target:
                ok = True
                break
    except Exception:
        ok = False
    _mb_cache[key] = ok
    return ok


# --------------------------------------------------------------------------- #
# 标签读取（mutagen，惰性导入）
# --------------------------------------------------------------------------- #
def _first(values: Any) -> Optional[str]:
    """取标签第一个值并去空白。"""
    if isinstance(values, (list, tuple)):
        for value in values:
            text = str(value).strip()
            if text:
                return text
        return None
    if values is None:
        return None
    text = str(values).strip()
    return text or None


def _parse_int(value: Any) -> Optional[int]:
    """从 "3"、"3/12"、"03" 中提取整数。"""
    text = _first(value)
    if not text:
        return None
    match = re.match(r"\s*(\d+)", text)
    return int(match.group(1)) if match else None


def _parse_year(value: Any) -> Optional[int]:
    """从 "2023"、"2023-11-18" 中提取四位年份。"""
    text = _first(value)
    if not text:
        return None
    match = re.search(r"((?:19|20)\d{2})", text)
    return int(match.group(1)) if match else None


def _has_embedded_cover(audio: Any) -> bool:
    """检测各容器的内嵌封面。"""
    try:
        if getattr(audio, "pictures", None):
            return True
        tags = getattr(audio, "tags", None)
        if tags is None:
            return False
        if hasattr(tags, "getall") and tags.getall("APIC"):
            return True
        if "covr" in tags and tags.get("covr"):
            return True
        if tags.get("metadata_block_picture"):
            return True
        for key in tags.keys():
            if str(key).startswith("APIC"):
                return True
    except Exception:
        return False
    return False


def read_audio_tags(path: str) -> AudioFacts:
    """用 mutagen 读取单个音频的判定事实；读取失败返回仅含路径的事实。"""
    facts = AudioFacts(path=str(path))
    try:
        import mutagen  # 惰性导入，避免无 mutagen 环境下模块导入失败

        easy = mutagen.File(path, easy=True)
        raw = mutagen.File(path)
        facts.duration = float(getattr(getattr(raw, "info", None), "length", 0.0) or 0.0) or None
        facts.has_cover = _has_embedded_cover(raw)
        if easy is None:
            return facts
        tags = easy.tags or {}
        facts.title = _first(tags.get("title"))
        facts.album = _first(tags.get("album"))
        artist = _first(tags.get("artist"))
        facts.artists = [artist] if artist else []
        facts.album_artist = _first(tags.get("albumartist")) or _first(tags.get("album artist"))
        facts.track = _parse_int(tags.get("tracknumber")) or _parse_int(tags.get("track"))
        facts.disc = _parse_int(tags.get("discnumber")) or _parse_int(tags.get("disc"))
        facts.total_discs = (
            _parse_int(tags.get("disctotal"))
            or _parse_int(tags.get("totaldiscs"))
            or _parse_int(tags.get("disc_total"))
        )
        facts.year = _parse_year(tags.get("date")) or _parse_year(tags.get("year"))
    except Exception:
        return facts
    return facts


# --------------------------------------------------------------------------- #
# 目录扫描与判定
# --------------------------------------------------------------------------- #
def list_audio_files(directory: Path) -> List[Path]:
    """列出目录内（不递归）的音频文件，按名称排序。"""
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return []
    return [p for p in entries if p.is_file() and p.suffix.lower() in AUDIO_EXTS]


def has_cover_image(directory: Path) -> bool:
    """目录内是否存在 cover/folder/front 图片。"""
    try:
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            if entry.stem.casefold() in COVER_STEMS and entry.suffix.lower() in COVER_EXTS:
                return True
    except OSError:
        return False
    return False


def directory_year(directory: Path) -> Optional[int]:
    """从目录名提取年份（仅作辅助，不能单独满足年份要求）。"""
    match = re.search(r"((?:19|20)\d{2})", directory.name)
    return int(match.group(1)) if match else None


#: 多碟子目录名：CD1 / Disc 2 / 碟03 / DISK1 等（大小写不敏感）
_DISC_SUBDIR_RE = re.compile(r"^(?:cd|disc|disk|碟)\s*\d+$", re.IGNORECASE)


def has_disc_subdirs(directory: Path) -> bool:
    """目录内是否存在 CD1/Disc1/碟1/DISK1 之类的多碟子目录。"""
    try:
        for entry in directory.iterdir():
            if not entry.is_dir():
                continue
            if _DISC_SUBDIR_RE.match(entry.name.strip()):
                return True
    except OSError:
        return False
    return False


def directory_digest(files: Sequence[Path]) -> str:
    """目录内文件 (name,size,mtime) 摘要，用作判定缓存键的一部分。"""
    digest = hashlib.sha1()
    for path in files:
        try:
            stat = path.stat()
            digest.update(f"{path.name}\0{stat.st_size}\0{int(stat.st_mtime)}\0".encode("utf-8"))
        except OSError:
            digest.update(f"{path.name}\0missing\0".encode("utf-8"))
    return digest.hexdigest()


def _distinct_artists(facts_list: Sequence[AudioFacts]) -> List[str]:
    """收集目录内出现的专辑艺人与曲目艺人（去重保序）。"""
    seen: List[str] = []
    for facts in facts_list:
        for artist in ([facts.album_artist] if facts.album_artist else []) + list(facts.artists):
            text = (artist or "").strip()
            if text and text not in seen:
                seen.append(text)
    return seen


#: 多艺人分隔符：保留两侧空白与分隔符原文（大小写不敏感）。
#: 单字符分隔符允许无空格（`, `、`/`、`&` 等）；单词分隔符要求两侧空白，
#: 避免把 `With You` 之类的词内片段误拆。
_ARTIST_SEPARATOR_RE = re.compile(
    r"(\s*[,，/&;；、]\s*|\s(?:feat\.|ft\.|with)\s)",
    re.IGNORECASE,
)


def split_artist_field(value: str) -> List[Tuple[str, str]]:
    """
    按多艺人分隔符把字段切为 ``(分隔符, 片段)`` 序列。

    第一段的分隔符为空串；其余段保留其前面的分隔符原文（含两侧空白），
    因此 ``"".join(sep + frag for sep, frag in segments)`` 可原样还原。
    """
    parts = _ARTIST_SEPARATOR_RE.split(value or "")
    segments: List[Tuple[str, str]] = [("", parts[0])]
    for index in range(1, len(parts), 2):
        segments.append((parts[index], parts[index + 1] if index + 1 < len(parts) else ""))
    return segments


def apply_artist_normalization(
    fields: Dict[str, Any],
    normalized_artists: Dict[str, str],
) -> Dict[str, str]:
    """
    把「原始艺人 → 规范名」映射按段应用到 artist / album_artist 字段。

    字段先按多艺人分隔符切段，每段用 ``name_keys`` 与映射做整名匹配
    （禁子串包含）：命中段替换为规范名，未命中段与分隔符原样保留。
    ``fields`` 可以是 dict，也可以像 :class:`AudioFacts` 那样用属性读取。
    返回需要写入的字段更新（无命中或替换后不变时不返回）。
    """
    if not normalized_artists:
        return {}
    updates: Dict[str, str] = {}
    for target in ("artist", "album_artist"):
        value = fields.get(target) if isinstance(fields, dict) else getattr(fields, target, None)
        if not value:
            continue
        rebuilt: List[str] = []
        changed = False
        for separator, fragment in split_artist_field(value):
            replacement: Optional[str] = None
            fragment_keys = _name_keys(fragment)
            if fragment_keys:
                for original, primary in normalized_artists.items():
                    if _name_keys(original) & fragment_keys:
                        replacement = primary
                        break
            if replacement is not None and replacement != fragment:
                rebuilt.append(separator + replacement)
                changed = True
            else:
                rebuilt.append(separator + fragment)
        new_value = "".join(rebuilt)
        if changed and new_value != value:
            updates[target] = new_value
    return updates


def judge_directory(
    directory: str | os.PathLike[str],
    *,
    reader: Callable[[str], AudioFacts] = read_audio_tags,
    mb_verifier: Optional[Callable[[str, str], bool]] = None,
    cover_image_checker: Callable[[Path], bool] = has_cover_image,
    artist_resolver: Optional[Callable[[str], Any]] = None,
    display_policy: str = "zh_then_latin",
) -> GateResult:
    """
    判定一个目录是否满足「无 MusicBrainz 身份时继续使用本地标签」的准入条件。

    :param directory: 待判定目录
    :param reader: 标签读取器（测试可注入）
    :param mb_verifier: 旧版「艺人+专辑」MB 复核器（保留兼容；仅在未提供 resolver 时使用）
    :param cover_image_checker: 目录封面图检测器
    :param artist_resolver: 艺名解析器（对非合辑类艺人均调用），
        默认 ``shared_aliases.resolve_artist``
    """
    dir_path = Path(directory)
    result = GateResult(directory=str(dir_path))
    result.directory_year = directory_year(dir_path)
    audio_files = list_audio_files(dir_path)
    facts_list: List[AudioFacts] = []
    for path in audio_files:
        try:
            facts_list.append(reader(str(path)))
        except Exception:
            facts_list.append(AudioFacts(path=str(path)))
    result.files = facts_list
    result.has_audio = bool(facts_list)
    result.total_duration = sum(f.duration or 0.0 for f in facts_list)

    if not facts_list:
        result.reasons.append("目录内没有音频文件")
        return result

    # A. 封面
    image_cover = cover_image_checker(dir_path)
    embedded_cover = any(f.has_cover for f in facts_list)
    result.cover_ok = image_cover or embedded_cover
    if not result.cover_ok:
        result.reasons.append("缺少封面（无内嵌封面且无 cover/folder/front 图片）")
        result.missing.append("cover")

    # B. 元数据（逐曲 + 专辑级）
    per_file_missing: List[str] = []
    for facts in facts_list:
        missing = []
        if not (facts.title or "").strip():
            missing.append("title")
        if not (facts.album or "").strip():
            missing.append("album")
        if facts.track is None:
            missing.append("track")
        if missing:
            per_file_missing.append(f"{Path(facts.path).name}: {'/'.join(missing)}")
    result.album = next((f.album for f in facts_list if f.album), None)
    result.album_artist = next((f.album_artist for f in facts_list if f.album_artist), None)
    result.tag_year = next((f.year for f in facts_list if f.year), None)

    album_level_missing = []
    if not result.album and not result.album_artist:
        album_level_missing.append("album/album_artist")
    if result.tag_year is None:
        album_level_missing.append("year（标签）")

    if per_file_missing or album_level_missing:
        result.metadata_ok = False
        if per_file_missing:
            result.reasons.append("逐曲元数据缺失：" + "，".join(per_file_missing))
            result.missing.append("track_metadata")
        if album_level_missing:
            result.reasons.append("专辑级元数据缺失：" + "，".join(album_level_missing))
            result.missing.extend(album_level_missing)
    else:
        result.metadata_ok = True

    # B2. 多碟判定：有 CD1/Disc1 子目录，或标签里出现 ≥2 个不同碟号。
    # 仅在多碟目录里要求 disc / total_discs，避免把所有单碟专辑判成缺失。
    disc_values = {facts.disc for facts in facts_list if facts.disc is not None}
    multi_disc = (
        has_disc_subdirs(dir_path)
        or bool(_DISC_SUBDIR_RE.match(dir_path.name.strip()))
        or len(disc_values) >= 2
    )
    if multi_disc:
        disc_missing = any(facts.disc is None for facts in facts_list)
        total_missing = all(facts.total_discs is None for facts in facts_list)
        if disc_missing:
            result.missing.append("disc")
            result.reasons.append("多碟目录缺少碟号")
        if total_missing:
            result.missing.append("total_discs")
            result.reasons.append("多碟目录缺少总碟数")
        if disc_missing or total_missing:
            result.metadata_ok = False

    # C. 艺人合规：含汉字/拉丁 → 合规；仅韩文/假名/西里尔 → 可疑需复核。
    # 所有非合辑类艺人都无条件解析一次（resolve_artist 先查本地库，命中不发 MB 请求），
    # 命中规范名即记录归一化；合规艺人的解析失败不影响放行。
    resolver = artist_resolver
    if resolver is None and mb_verifier is None:
        resolver = _shared_aliases.resolve_artist
    artists = _distinct_artists(facts_list)
    result.artist_ok = False
    for artist in artists:
        if is_collective_artist(artist):
            # 合辑类艺人（Various Artists / 群星 等）不解析、不改写
            result.compliant_artists.append(artist)
            continue

        compliant = artist_is_compliant(artist)
        if not compliant:
            result.suspicious_artists.append(artist)

        record = None
        if resolver is not None:
            try:
                record = resolver(artist)
            except Exception:
                record = None
        primary = ""
        if record is not None:
            try:
                primary = str(
                    _shared_aliases.display_name(record, display_policy) or ""
                ).strip()
            except Exception:
                primary = ""
            if not primary:
                primary = str(getattr(record, "primary_name", "") or "").strip()
        if primary:
            # 解析到规范名（如 JJ Lin → 林俊傑、우기 → YUQI）视为合规并记录来源；
            # 仅大小写/空格差异（name_keys 相同）不记归一化，避免无意义改写与日志。
            source = str(getattr(record, "matched_source", "") or "") or "shared"
            same_name = _name_keys(primary) == _name_keys(artist)
            if not same_name:
                result.normalized_artists[artist] = primary
                result.normalization_sources[artist] = source
            if compliant:
                result.compliant_artists.append(
                    artist if same_name else f"{artist} → {primary}（{source}）"
                )
            else:
                result.compliant_artists.append(f"{artist} → {primary}（{source}）")
            continue

        if compliant:
            result.compliant_artists.append(artist)
            continue

        # 可疑且未解析到：保留旧版「艺人+专辑」MB 复核作为最后兜底
        verified = False
        if resolver is None and mb_verifier is not None and result.album:
            try:
                verified = bool(mb_verifier(artist, result.album))
            except Exception:
                verified = False
        if verified:
            result.compliant_artists.append(f"{artist}（MusicBrainz 复核）")
        else:
            result.reasons.append(f"艺人脚本可疑且别名库/MusicBrainz 未确认：{artist}")
    if not artists:
        result.reasons.append("缺少艺人（album_artist/artists）")
        result.missing.append("artist")
    elif result.compliant_artists:
        result.artist_ok = True
    else:
        result.missing.append("artist")

    result.passed = bool(
        result.has_audio and result.cover_ok and result.metadata_ok and result.artist_ok
    )
    return result


def artist_normalization_enabled(
    normalize_artist: bool,
    canonical_artist: bool,
    dry_run: bool,
) -> bool:
    """是否把别名/规范名映射写入内存艺人字段（三项必须全部满足）。"""
    return bool(normalize_artist and canonical_artist and not dry_run)


def decision_for_gate(result: GateResult, dry_run: bool) -> str:
    """
    返回闸门处置：``pass`` 表示调用原生逻辑，``skip_local`` 表示跳过 local_tags。

    dry_run 只判定和记录，永远 ``pass``，不改变整理行为。
    """
    if result.passed or dry_run:
        return "pass"
    return "skip_local"


def gate_cache_key(directory: str | os.PathLike[str]) -> str:
    """目录 + 文件摘要组成的判定缓存键。"""
    dir_path = Path(directory)
    return f"{dir_path}\0{directory_digest(list_audio_files(dir_path))}"


def now_text() -> str:
    """本地时间字符串。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")
