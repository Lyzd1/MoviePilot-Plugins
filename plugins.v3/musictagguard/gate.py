# -*- coding: utf-8 -*-
"""
MusicTagGuard 目录级闸门判定（纯逻辑，不依赖 MoviePilot 运行时）。

判定对象是「当前音频所在目录」内的音频文件（不递归子目录）：
封面、逐曲/专辑级元数据完整性、多碟碟号。艺人只检查「字段是否存在」，
不再做脚本判断，也不为艺人合规查询 MusicBrainz——宿主 v3 已有
``MUSIC_ARTIST_CANONICAL_NAME`` 规范名层负责跨语言艺人归一。

在线别名查询（``artist_aliases_via_mb``）仅供 AI 候选校验补充别名，
不参与闸门判定。标签读取以可注入函数实现，便于离线测试与
tools/gate_dryrun.py 复用。

本模块对 mutagen 做惰性导入：不在导入期依赖宿主环境，也方便单元测试替换读取器。
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

# 参与判定的音频扩展名（大小写不敏感）
AUDIO_EXTS = {
    ".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".wav",
    ".ape", ".dsf", ".aiff", ".aif", ".wv",
}

COVER_STEMS = {"cover", "folder", "front"}
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

#: 判定规则版本。规则变化时递增，使旧的目录判定缓存立即失效。
RULES_VERSION = "0.7.1"


def _local_text_key(value: Any) -> str:
    """宿主 ``music_text_key`` 不可用时的本地等价实现（去变音符、大小写与标点）。"""
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(char for char in text if char.isalnum() and not unicodedata.combining(char))


def text_key(value: Any) -> str:
    """优先使用宿主 ``music_text_key`` 做名称归一，不可用时回退本地实现。"""
    try:
        from app.domain.music import music_text_key  # type: ignore

        return str(music_text_key(value) or "")
    except Exception:
        return _local_text_key(value)


def _host_search_music_artist_aliases(name: str) -> List[Any]:
    """调用宿主 MusicBrainz 查询艺人候选（仅此函数依赖宿主，测试可替换）。"""
    from app.chain.musicbrainz import MusicBrainzChain  # type: ignore

    return list(MusicBrainzChain().search_music_artist_aliases(name) or [])


def _unique_mb_artist_match(name: str) -> Optional[Any]:
    """
    按名字查询宿主 MusicBrainz，返回唯一命中同一艺人的候选。

    命中条件：候选的 ``name`` 或 ``aliases`` 中存在与输入 ``music_text_key``
    相等的值，且这些候选的 ``media_id`` 唯一。查不到、多义或任何异常一律返回
    None。仅供 AI 候选校验补充别名，不参与闸门判定。
    """
    artist = (name or "").strip()
    if not artist:
        return None
    key = text_key(artist)
    if not key:
        return None
    try:
        candidates = _host_search_music_artist_aliases(artist)
    except Exception:
        return None
    hits: Dict[str, Any] = {}
    for candidate in candidates or []:
        media_id = str(getattr(candidate, "media_id", "") or "").strip()
        if not media_id:
            continue
        names = [getattr(candidate, "name", None), *(getattr(candidate, "aliases", None) or [])]
        if any(value and text_key(value) == key for value in names):
            hits[media_id] = candidate
    if len(hits) != 1:
        return None
    return next(iter(hits.values()))


def artist_aliases_via_mb(name: str) -> List[str]:
    """返回唯一命中艺人的规范名与别名（仅 MusicBrainz 数据，异常按空）。

    仅供 AI 候选校验补充别名（``alias_provider``），闸门判定从不调用。
    """
    candidate = _unique_mb_artist_match(name)
    if candidate is None:
        return []
    values: List[str] = []
    for value in [getattr(candidate, "name", None), *(getattr(candidate, "aliases", None) or [])]:
        text = str(value or "").strip()
        if text and text not in values:
            values.append(text)
    return values


def canonical_artist_name(name: str) -> Optional[str]:
    """返回唯一命中的 MusicBrainz 规范名（``artist.name``），否则 None。

    只做整名/别名精确命中，不做模糊推断；用于在线识别前的艺人名清洗，
    不参与闸门判定。异常一律返回 None。
    """
    candidate = _unique_mb_artist_match(name)
    if candidate is None:
        return None
    text = str(getattr(candidate, "name", "") or "").strip()
    return text or None


@dataclass
class AudioFacts:
    """单个音频文件参与判定所需的标签事实。"""

    path: str
    title: Optional[str] = None
    album: Optional[str] = None
    artists: List[str] = field(default_factory=list)
    album_artist: Optional[str] = None
    track: Optional[int] = None
    #: 碟号；标签缺失时为 None（由多碟判定/补全使用）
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
    has_audio: bool = False
    album: Optional[str] = None
    album_artist: Optional[str] = None
    tag_year: Optional[int] = None
    directory_year: Optional[int] = None
    total_duration: float = 0.0
    files: List[AudioFacts] = field(default_factory=list)

    @property
    def track_count(self) -> int:
        return len(self.files)

    def summary(self) -> str:
        """供日志/通知使用的一行摘要。"""
        if self.passed:
            return "通过"
        return "不通过：" + "；".join(self.reasons) if self.reasons else "不通过"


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


def _has_artist_fields(facts_list: Sequence[AudioFacts]) -> bool:
    """目录内是否至少有一个音频带艺人字段（album_artist 或 artists）。"""
    for facts in facts_list:
        if (facts.album_artist or "").strip():
            return True
        if any((artist or "").strip() for artist in facts.artists):
            return True
    return False


#: 多艺人署名的常见分隔符（"&"、"/"、逗号、顿号、feat./ft. 等）
_CREDIT_SPLIT_RE = re.compile(
    r"\s*(?:&|＆|/|／|,|，|、|;|；|\+|\bfeat\.?|\bft\.?)\s*", re.IGNORECASE
)

#: 合辑署名：不参与"共同艺人"回落
_COLLECTIVE_KEYS = {
    "群星", "众艺人", "眾藝人", "various artists", "various", "va",
}
_COLLECTIVE_KEY_SET = {_local_text_key(name) for name in _COLLECTIVE_KEYS}


def _credit_parts(value: str) -> List[str]:
    """拆分多艺人署名串（``A & B`` / ``A, B`` / ``A feat. B``）。"""
    return [part.strip() for part in _CREDIT_SPLIT_RE.split(value or "") if part.strip()]


def _common_credit(facts_list: List[AudioFacts]) -> Optional[str]:
    """所有曲目共有的唯一艺人（无则返回 None）。

    用于多艺人专辑的专辑艺术家回落：每首都由同一位艺人参与时，他就是专辑艺术家。
    """
    sets: List[set] = []
    display: Dict[str, str] = {}
    for facts in facts_list:
        names: set = set()
        for raw in list(facts.artists or []):
            text = (raw or "").strip()
            if not text:
                continue
            # 整名先入集合：避免把 AC/DC、Tyler, The Creator 这类自带分隔符的
            # 单一艺名拆成碎片后与其它曲目错配。
            whole_key = _local_text_key(text)
            if whole_key and whole_key not in _COLLECTIVE_KEY_SET:
                names.add(whole_key)
                display.setdefault(whole_key, text)
            for part in _credit_parts(text):
                key = _local_text_key(part)
                if not key or key in _COLLECTIVE_KEY_SET:
                    continue
                names.add(key)
                display.setdefault(key, part)
        if names:
            sets.append(names)
    if len(sets) < 2:
        return None
    common = set.intersection(*sets)
    if len(common) != 1:
        return None
    return display.get(next(iter(common)))


def judge_directory(
    directory: str | os.PathLike[str],
    *,
    reader: Callable[[str], AudioFacts] = read_audio_tags,
    cover_image_checker: Callable[[Path], bool] = has_cover_image,
) -> GateResult:
    """
    判定一个目录是否满足「无 MusicBrainz 身份时继续使用本地标签」的准入条件。

    唯一不通过依据（全部与艺人脚本无关）：

    - 缺封面（无内嵌封面且无 cover/folder/front 图片）；
    - 逐曲元数据缺失（title / album / track）；
    - 专辑级元数据缺失（album / album_artist / 年）；
    - 目录里完全没有艺人字段（album_artist 与 artists 都为空）；
    - 多碟目录缺少碟号或总碟数。

    :param directory: 待判定目录
    :param reader: 标签读取器（测试可注入）
    :param cover_image_checker: 目录封面图检测器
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
    if not result.album_artist:
        # 与宿主 _album_artist() 一致的回落 1：整目录只有唯一曲目艺人时，用它充当专辑署名。
        unique_artists: List[str] = []
        for facts in facts_list:
            for name in list(facts.artists or []):
                text = (name or "").strip()
                if text and text not in unique_artists:
                    unique_artists.append(text)
        if len(unique_artists) == 1:
            only = unique_artists[0]
            if _local_text_key(only) not in _COLLECTIVE_KEY_SET:
                result.album_artist = only
    if not result.album_artist:
        # 回落 2：多艺人专辑里，若每一首曲目都有同一位艺人参与（如每首都是
        # 「薛之谦 & 某某」），以该共同艺人作为专辑艺术家，避免合作曲把署名拼散。
        common = _common_credit(facts_list)
        if common:
            result.album_artist = common
    result.tag_year = next((f.year for f in facts_list if f.year), None)

    album_level_missing: List[str] = []
    if not result.album:
        album_level_missing.append("album")
    if not result.album_artist:
        album_level_missing.append("album_artist")
    if result.tag_year is None:
        album_level_missing.append("year（标签）")

    has_artist = _has_artist_fields(facts_list)

    if per_file_missing or album_level_missing or not has_artist:
        result.metadata_ok = False
        if per_file_missing:
            result.reasons.append("逐曲元数据缺失：" + "，".join(per_file_missing))
            result.missing.append("track_metadata")
        if album_level_missing:
            result.reasons.append("专辑级元数据缺失：" + "，".join(album_level_missing))
            result.missing.extend(album_level_missing)
        if not has_artist:
            # 只记录字段缺失，不做脚本判断，也不查询 MusicBrainz。
            result.reasons.append("缺少艺人（album_artist/artists）")
            result.missing.append("artist")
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

    result.passed = bool(result.has_audio and result.cover_ok and result.metadata_ok)
    return result


def decision_for_gate(result: GateResult, dry_run: bool) -> str:
    """
    返回闸门处置：``pass`` 表示调用原生逻辑，``skip_local`` 表示跳过 local_tags。

    dry_run 只判定和记录，永远 ``pass``，不改变整理行为。
    """
    if result.passed or dry_run:
        return "pass"
    return "skip_local"


def gate_cache_key(directory: str | os.PathLike[str]) -> str:
    """规则版本 + 目录 + 文件摘要组成的判定缓存键（规则升级后旧结果失效）。"""
    dir_path = Path(directory)
    return f"rules={RULES_VERSION}\0{dir_path}\0{directory_digest(list_audio_files(dir_path))}"


def now_text() -> str:
    """本地时间字符串。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")
