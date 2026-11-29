#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MusicTagGuard 闸门 dry-run：输入一个目录，打印封面/元数据/艺人判定表。

只调用目录级判定（含可选的 MusicBrainz 艺人复核），完全不调用 AI，
也不修改任何文件。

用法：
    python3 tools/gate_dryrun.py <目录>
    python3 tools/gate_dryrun.py <目录> --offline   # 跳过 MusicBrainz 网络校验

依赖：mutagen（MoviePilot 容器内自带）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "plugins.v3" / "musictagguard"))

import gate  # noqa: E402


def fmt(value, width: int = 0) -> str:
    text = "-" if value is None or value == "" else str(value)
    return text.ljust(width) if width else text


def main() -> int:
    parser = argparse.ArgumentParser(description="MusicTagGuard 目录闸门 dry-run（不调用 AI）")
    parser.add_argument("directory", help="待判定目录")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="跳过 MusicBrainz 艺人复核（可疑艺人直接按不合规处理）",
    )
    args = parser.parse_args()

    directory = Path(args.directory).expanduser()
    if not directory.is_dir():
        print(f"目录不存在：{directory}", file=sys.stderr)
        return 2

    verifier = (lambda artist, album: False) if args.offline else gate.mb_artist_album_has_release_group
    result = gate.judge_directory(directory, mb_verifier=verifier)

    print(f"目录：{result.directory}")
    print(f"音频：{result.track_count} 个；总时长：{round(result.total_duration)}s；"
          f"目录年份（辅助）：{fmt(result.directory_year)}")
    print()
    header = f"{'文件':<34} {'title':<22} {'album':<18} {'artist':<20} {'album_artist':<20} {'disc':<4} {'track':<5} {'year':<4} 封面"
    print(header)
    print("-" * len(header))
    for item in result.files:
        print(
            f"{fmt(Path(item.path).name, 34)} "
            f"{fmt(item.title, 22)} "
            f"{fmt(item.album, 18)} "
            f"{fmt(','.join(item.artists), 20)} "
            f"{fmt(item.album_artist, 20)} "
            f"{str(item.disc):<4} "
            f"{fmt(item.track, 5)} "
            f"{fmt(item.year, 4)} "
            f"{'内嵌' if item.has_cover else '-'}"
        )
    print()
    print(f"封面（A）：{'通过' if result.cover_ok else '不通过'}"
          f"（目录图片：{'有' if gate.has_cover_image(Path(result.directory)) else '无'}）")
    print(f"元数据（B）：{'通过' if result.metadata_ok else '不通过'}")
    print(f"艺人（C）：{'通过' if result.artist_ok else '不通过'}"
          f"（合规：{result.compliant_artists or '-'}；可疑：{result.suspicious_artists or '-'}）")
    print()
    if result.passed:
        print("判定：通过 → 放行，继续使用本地标签")
    else:
        print("判定：不通过")
        for reason in result.reasons:
            print(f"  - {reason}")
        print("  → 实际运行时将先跳过 local_tags，尝试原生专辑识别，再进入 AI 阶段（本脚本不调用 AI）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
