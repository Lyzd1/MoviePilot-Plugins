# -*- coding: utf-8 -*-
"""
SubscribeWatchdog —— 订阅「待确认」资源 AI 复核助手（观察版）。

流程
====
1. 监听 ``EventType.SubscribeAdded``，只接管音乐专辑订阅；
2. 延迟 N 分钟（默认 10）后检查：订阅是否还在、是否已有下载记录；
3. 两条都通过时，用订阅自身的媒体身份调用 ``SearchChain.search_by_id``
   （``include_candidates=True``）拉取该轮资源，仅保留 ``match_status == candidate``
   （即界面上的「待确认」）；
4. 先用规则做粗筛（艺人/标题片段命中，或系统已判 ``partial_album``），
   避免把几百条无关候选丢给模型；
5. 把剩余候选交给 MP 已配置的 LLM 判断哪些属于目标专辑，只输出 JSON；
6. 结果写入插件数据并发送一条汇总通知。

边界
====
- 只读：不改订阅、不改宿主源码、不动媒体文件；第一版不提交下载；
- 任何异常都只记日志，不影响 MP 与订阅流程；
- 定时器在插件停用/重载时取消。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.logging import logger  # type: ignore
from app.sdk.plugin import _PluginBase  # type: ignore
from app.core.event import eventmanager  # type: ignore
from app.schemas.types import EventType, MediaType, NotificationType  # type: ignore

_RECORD_LIMIT = 50
_AI_DEFAULT_TIMEOUT = 60.0


def _text(value: Any) -> str:
    return str(value or "").strip()


def _norm(value: Any) -> str:
    """归一化用于粗筛：小写、去空白与常见分隔符。"""
    text = _text(value).lower()
    return re.sub(r"[\s\-_·•.,，。()（）\[\]【】/&+]", "", text)


class SubscribeWatchdog(_PluginBase):
    """订阅新增后延迟复核「待确认」候选。"""

    plugin_name = "订阅待确认助手"
    plugin_desc = (
        "音乐专辑订阅新增后延迟检查：若该订阅没有下载记录，会重新拉取本轮资源，"
        "筛出「待确认」候选并按规则粗筛，再交给 AI 判断是否为目标专辑。"
        "自动下载开关关闭时只发通知；开启后按订阅专辑身份自动提交下载，"
        "让整理仍走身份命中而不是纯标签流程。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "0.2.1"
    plugin_author = "Lyzd1"
    author_url = "https://github.com/Lyzd1"
    plugin_config_prefix = "subscribewatchdog_"
    plugin_order = 29
    auth_level = 1
    plugin_label = "订阅"

    def __init__(self) -> None:
        super().__init__()
        self._enabled = False
        self._delay_minutes = 10
        self._ai_enabled = True
        self._ai_timeout = _AI_DEFAULT_TIMEOUT
        self._max_candidates = 12
        self._min_confidence = 0.75
        self._notify = True
        self._auto_download = False
        self._only_album = True

        self._lock = threading.RLock()
        self._generation = 0
        self._timers: Dict[str, threading.Timer] = {}
        self._records: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ #
    # 生命周期 / 配置
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        config = config or {}
        self._enabled = self._as_bool(config.get("enabled"), False)
        self._delay_minutes = self._as_int(config.get("delay_minutes"), 10, 0, 720)
        self._ai_enabled = self._as_bool(config.get("ai_enabled"), True)
        self._ai_timeout = self._as_float(config.get("ai_timeout"), _AI_DEFAULT_TIMEOUT, 5.0, 180.0)
        self._max_candidates = self._as_int(config.get("max_candidates"), 12, 1, 50)
        self._min_confidence = self._as_float(config.get("min_confidence"), 0.75, 0.0, 1.0)
        self._notify = self._as_bool(config.get("notify"), True)
        self._auto_download = self._as_bool(config.get("auto_download"), False)
        self._only_album = self._as_bool(config.get("only_album"), True)

        self._records = self._load_records()
        with self._lock:
            self._generation += 1
            self._cancel_timers()
        logger.info(
            f"【订阅待确认助手】初始化：enabled={self._enabled} delay={self._delay_minutes}min "
            f"ai={self._ai_enabled} max_candidates={self._max_candidates}"
        )

    def get_state(self) -> bool:
        return bool(self._enabled)

    def stop_service(self) -> None:
        with self._lock:
            self._generation += 1
            self._cancel_timers()
        logger.info("【订阅待确认助手】已停止，定时器全部取消")

    # ------------------------------------------------------------------ #
    # 事件
    # ------------------------------------------------------------------ #
    @eventmanager.register(EventType.SubscribeAdded)
    def on_subscribe_added(self, event: Any = None) -> None:
        """订阅新增 → 延迟复核。"""
        if not self._enabled:
            return
        try:
            data = getattr(event, "event_data", None) or {}
            sid = data.get("subscribe_id")
            if not sid:
                return
            subscribe = self._get_subscribe(sid)
            if subscribe is None:
                return
            if not self._is_music_album(subscribe):
                return
            self._schedule(int(sid))
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】订阅新增处理异常：{error}")

    def _schedule(self, sid: int) -> None:
        delay = max(0, self._delay_minutes) * 60
        key = str(sid)
        with self._lock:
            generation = self._generation
            old = self._timers.pop(key, None)
            if old is not None:
                try:
                    old.cancel()
                except Exception:  # noqa: BLE001
                    pass
            timer = threading.Timer(delay, lambda: self._execute(sid, generation))
            timer.daemon = True
            self._timers[key] = timer
        timer.start()
        logger.info(f"【订阅待确认助手】订阅 {sid} 已安排 {delay} 秒后复核")

    def _cancel_timers(self) -> None:
        for timer in list(self._timers.values()):
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._timers.clear()

    def _execute(self, sid: int, generation: int) -> None:
        with self._lock:
            if generation != self._generation:
                return
            self._timers.pop(str(sid), None)

        record: Dict[str, Any] = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "sid": sid,
            "name": "",
            "status": "",
            "total": 0,
            "candidate": 0,
            "sent": 0,
            "ai": [],
        }
        try:
            subscribe = self._get_subscribe(sid)
            if subscribe is None:
                record["status"] = "订阅已删除或取消，跳过"
                self._save_record(record)
                return
            record["name"] = _text(getattr(subscribe, "name", ""))
            if not self._is_music_album(subscribe):
                record["status"] = "非音乐专辑订阅，跳过"
                self._save_record(record)
                return

            if self._has_download(subscribe):
                record["status"] = "已有下载记录，跳过"
                self._save_record(record)
                return

            target = self._recognize_target(subscribe)
            if target is None:
                record["status"] = "订阅目标识别失败，跳过"
                self._save_record(record)
                return

            contexts = self._search(subscribe)
            record["total"] = len(contexts)
            pending = [ctx for ctx in contexts if _text(getattr(ctx, "match_status", "")) == "candidate"]
            record["candidate"] = len(pending)
            if not pending:
                record["status"] = "本轮没有待确认候选"
                self._save_record(record)
                self._notify_summary(record, target)
                return

            filtered = self._prefilter(pending, target)
            record["sent"] = len(filtered)
            if not filtered:
                record["status"] = "待确认候选与目标无关联，未送 AI"
                self._save_record(record)
                self._notify_summary(record, target)
                return

            if not self._ai_enabled:
                record["status"] = "AI 未启用，仅记录候选"
                record["ai"] = [
                    {"index": idx + 1, "site": self._site(item), "title": self._title(item), "is_target": None,
                     "confidence": None, "reason": _text(getattr(item, "match_reason", ""))}
                    for idx, item in enumerate(filtered)
                ]
                self._save_record(record)
                self._notify_summary(record, target)
                return

            verdict = self._ask_ai(target, filtered)
            if verdict is None:
                record["status"] = "AI 未返回结果"
                self._save_record(record)
                self._notify_summary(record, target)
                return

            record["ai"] = verdict
            hits = [item for item in verdict if item.get("is_target") and float(item.get("confidence") or 0) >= self._min_confidence]
            record["status"] = f"AI 判定命中 {len(hits)} 条" if hits else "AI 判定无命中"

            if hits:
                record["best"] = self._describe_best(filtered, hits)
            if hits and self._auto_download:
                ok, message, detail = self._submit_download(subscribe, target, filtered, hits)
                record["download"] = {"ok": ok, "message": message, "detail": detail}
                record["status"] = f"{record['status']}；{message}"
            elif hits:
                record["download"] = {"ok": False, "message": "自动下载未开启，仅通知", "detail": None}

            self._save_record(record)
            self._notify_summary(record, target, hits)
        except Exception as error:  # noqa: BLE001
            record["status"] = f"执行异常：{type(error).__name__}: {error}"
            logger.warning(f"【订阅待确认助手】订阅 {sid} 复核异常：{error}")
            self._save_record(record)

    # ------------------------------------------------------------------ #
    # 步骤实现
    # ------------------------------------------------------------------ #
    def _is_music_album(self, subscribe: Any) -> bool:
        media_type = _text(getattr(subscribe, "type", ""))
        if media_type not in (MediaType.MUSIC.value, "music", "音乐"):
            return False
        if not self._only_album:
            return True
        music_type = _text(getattr(subscribe, "music_type", ""))
        return music_type in ("", "album")

    def _has_download(self, subscribe: Any) -> bool:
        try:
            from app.db.oper.downloadhistory import DownloadHistoryOper  # type: ignore

            histories = DownloadHistoryOper().get_by_media_identity(
                media_source=getattr(subscribe, "media_source", None),
                media_id=_text(getattr(subscribe, "media_id", "")),
                music_type=_text(getattr(subscribe, "music_type", "")) or None,
            )
            return bool(histories)
        except Exception as error:  # noqa: BLE001
            logger.debug(f"【订阅待确认助手】查询下载记录失败（按无记录处理）：{error}")
            return False

    def _recognize_target(self, subscribe: Any) -> Optional[Any]:
        try:
            from app.chain.media import MediaChain  # type: ignore

            return MediaChain().recognize_media(
                mtype=MediaType.MUSIC,
                media_source=getattr(subscribe, "media_source", None),
                media_id=_text(getattr(subscribe, "media_id", "")),
                music_type=_text(getattr(subscribe, "music_type", "")) or "album",
                cache=False,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】识别订阅目标失败：{error}")
            return None

    def _search(self, subscribe: Any) -> List[Any]:
        try:
            from app.chain.search import SearchChain  # type: ignore

            sites = getattr(subscribe, "sites", None)
            site_list = list(sites) if isinstance(sites, (list, tuple)) and sites else None
            contexts = SearchChain().search_by_id(
                media_source=getattr(subscribe, "media_source", None),
                media_id=_text(getattr(subscribe, "media_id", "")),
                mtype=MediaType.MUSIC,
                music_type=_text(getattr(subscribe, "music_type", "")) or "album",
                sites=site_list,
                include_candidates=True,
            )
            return list(contexts or [])
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】重新搜索失败：{error}")
            return []

    def _prefilter(self, pending: List[Any], target: Any) -> List[Any]:
        """规则粗筛：艺人/标题片段命中，或系统已判 partial_album。"""
        artists = [a for a in (getattr(target, "artists", None) or []) if _text(a)]
        titles = [t for t in (getattr(target, "title", None), getattr(target, "album", None)) if _text(t)]
        titles += [n for n in (getattr(target, "names", None) or []) if _text(n)]
        title_keys = []
        for item in titles:
            key = _norm(item)
            if key and key not in title_keys:
                title_keys.append(key)
            # 去掉括号内容与常见后缀，得到更短的标题片段
            short = _norm(re.sub(r"[（(].*?[)）]", "", _text(item)))
            if short and short not in title_keys:
                title_keys.append(short)
        artist_keys = [_norm(a) for a in artists if _norm(a)]

        scored: List[Tuple[int, Any]] = []
        for ctx in pending:
            meta = getattr(ctx, "meta_info", None)
            torrent = getattr(ctx, "torrent_info", None)
            text = _norm(" ".join([
                _text(getattr(torrent, "title", "")),
                _text(getattr(torrent, "description", "")),
                _text(getattr(meta, "title", "")),
                " ".join([_text(a) for a in (getattr(meta, "artists", None) or [])]),
            ]))
            score = 0
            for a in artist_keys:
                if a and a in text:
                    score += 2
                    break
            for t in title_keys:
                if t and t in text:
                    score += 3
                    break
            if _text(getattr(ctx, "match_reason", "")) == "partial_album":
                score += 1
            if score > 0:
                scored.append((score, ctx))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [ctx for _, ctx in scored[: self._max_candidates]]

    # ------------------------------------------------------------------ #
    # 自动下载
    # ------------------------------------------------------------------ #
    @staticmethod
    def _rank_candidate(ctx: Any) -> Tuple[int, int, int]:
        torrent = getattr(ctx, "torrent_info", None)
        meta = getattr(ctx, "meta_info", None)
        try:
            quality = int(getattr(meta, "audio_quality_score", 0) or 0)
        except (TypeError, ValueError):
            quality = 0
        try:
            seeders = int(getattr(torrent, "seeders", 0) or 0)
        except (TypeError, ValueError):
            seeders = 0
        try:
            size = int(getattr(torrent, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        return quality, seeders, size

    def _pick_best(self, candidates: List[Any], hits: List[Dict[str, Any]]) -> Optional[Any]:
        best: Optional[Any] = None
        best_rank: Optional[Tuple[int, int, int]] = None
        for item in hits:
            raw_index = item.get("index")
            if raw_index is None:
                continue
            try:
                index = int(raw_index) - 1
            except (TypeError, ValueError):
                continue
            if index < 0 or index >= len(candidates):
                continue
            ctx = candidates[index]
            torrent = getattr(ctx, "torrent_info", None)
            if torrent is None or not _text(getattr(torrent, "enclosure", "")):
                continue
            rank = self._rank_candidate(ctx)
            if best is None or rank > (best_rank or (0, 0, 0)):
                best, best_rank = ctx, rank
        return best

    def _describe_best(self, candidates: List[Any], hits: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        ctx = self._pick_best(candidates, hits)
        if ctx is None:
            return None
        meta = getattr(ctx, "meta_info", None)
        torrent = getattr(ctx, "torrent_info", None)
        return {
            "site": self._site(ctx),
            "title": self._title(ctx),
            "quality": getattr(meta, "audio_quality_score", None),
            "seeders": getattr(torrent, "seeders", None),
        }

    def _submit_download(
        self,
        subscribe: Any,
        target: Any,
        candidates: List[Any],
        hits: List[Dict[str, Any]],
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """按订阅目标身份提交下载；失败只记录不抛出。"""
        import copy

        ctx = self._pick_best(candidates, hits)
        if ctx is None:
            return False, "命中候选缺少下载链接，未提交", None
        detail = self._describe_best(candidates, hits)
        try:
            submit_ctx = copy.copy(ctx)
            # 关键：下载历史写的是 media_info 的身份，必须是订阅目标（MB 专辑）
            submit_ctx.media_info = target
            # 本插件已完成 AI 确认，宿主只放行 match_status 为 exact/None 的候选
            submit_ctx.match_status = "exact"
            submit_ctx.match_reason = "watchdog_ai_confirmed"
            submit_ctx.media_info_is_target = True
            submit_ctx.candidate_recognized = False
            try:
                from app.application.subscription.priority import annotate_subscription_download  # type: ignore

                annotate_subscription_download(subscribe, submit_ctx)
            except Exception as error:  # noqa: BLE001
                logger.warning(f"【订阅待确认助手】标注订阅下载失败（继续提交）：{error}")

            from app.chain.download import DownloadChain  # type: ignore

            result = DownloadChain().batch_download(
                contexts=[submit_ctx],
                username=getattr(subscribe, "username", None),
                save_path=getattr(subscribe, "save_path", None),
                downloader=getattr(subscribe, "downloader", None),
                source="Subscribe",
                custom_words=getattr(subscribe, "custom_words", None),
            )
            downloads = result[0] if isinstance(result, tuple) else result
            if downloads:
                return True, f"已提交下载：{self._title(ctx)[:40]}", detail
            return False, "下载未受理（可能已存在或未通过过滤）", detail
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】提交下载失败：{error}")
            return False, f"提交下载失败：{type(error).__name__}", detail

    def _ask_ai(self, target: Any, candidates: List[Any]) -> Optional[List[Dict[str, Any]]]:
        prompt = self._build_prompt(target, candidates)
        text = self._llm(prompt)
        if not text:
            return None
        payload = self._extract_json(text)
        if not isinstance(payload, dict):
            logger.warning("【订阅待确认助手】AI 输出不是 JSON，已放弃")
            return None
        matches = payload.get("matches")
        if not isinstance(matches, list):
            return None
        result: List[Dict[str, Any]] = []
        for item in matches:
            if not isinstance(item, dict):
                continue
            raw_index = item.get("index")
            if raw_index is None:
                continue
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if index < 1 or index > len(candidates):
                continue
            ctx = candidates[index - 1]
            result.append({
                "index": index,
                "site": self._site(ctx),
                "title": self._title(ctx),
                "is_target": bool(item.get("is_target")),
                "confidence": self._as_float(item.get("confidence"), 0.0, 0.0, 1.0),
                "reason": _text(item.get("reason"))[:120],
            })
        return result

    def _build_prompt(self, target: Any, candidates: List[Any]) -> str:
        name = _text(getattr(target, "title", "")) or _text(getattr(target, "album", ""))
        artists = "、".join([_text(a) for a in (getattr(target, "artists", None) or []) if _text(a)])
        year = getattr(target, "year", None)
        tracks = getattr(target, "total_tracks", None)
        lines = [
            "你是音乐资源匹配助手。判断下面的候选资源是否就是目标专辑（同一张专辑的发行版，允许部分曲目）。",
            "",
            "目标专辑：",
            f"- 专辑名：{name}",
            f"- 艺人：{artists or '未知'}",
            f"- 年份：{year or '未知'}",
            f"- 曲目数：{tracks or '未知'}",
            "",
            "候选资源（被系统判为「待确认」）：",
        ]
        for idx, ctx in enumerate(candidates, 1):
            meta = getattr(ctx, "meta_info", None)
            lines.append(
                f"{idx}) 站点={self._site(ctx)} | 标题={self._title(ctx)} | "
                f"解析艺人={'、'.join([_text(a) for a in (getattr(meta, 'artists', None) or [])]) or '未知'} | "
                f"解析年份={getattr(meta, 'year', None) or '未知'} | "
                f"系统原因={_text(getattr(ctx, 'match_reason', '')) or '未知'}"
            )
        lines += [
            "",
            "只输出 JSON，不要任何解释文字：",
            '{"matches":[{"index":1,"is_target":true,"confidence":0.9,"reason":"简短理由"}]}',
            "对每条候选都给出结论；不确定时 is_target=false 且 confidence 低。",
        ]
        return "\n".join(lines)

    def _llm(self, prompt: str) -> Optional[str]:
        try:
            from app.agent.llm.helper import LLMHelper  # type: ignore
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】导入 LLMHelper 失败：{error}")
            return None

        box: Dict[str, Any] = {}

        def runner() -> None:
            try:
                async def inner() -> str:
                    llm = await LLMHelper.get_llm()
                    if llm is None:
                        raise RuntimeError("未配置可用的 LLM")
                    response = await llm.ainvoke(prompt)
                    content = getattr(response, "content", None)
                    return content if isinstance(content, str) else str(response)

                box["text"] = asyncio.run(asyncio.wait_for(inner(), timeout=self._ai_timeout))
            except Exception as error:  # noqa: BLE001
                box["error"] = f"{type(error).__name__}: {error}"

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join(self._ai_timeout + 5)
        if "error" in box:
            logger.warning(f"【订阅待确认助手】AI 调用失败：{box['error']}")
        return box.get("text")

    @staticmethod
    def _extract_json(text: str) -> Optional[dict]:
        raw = _text(text)
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw).strip()
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            match = re.search(r"\{.*\}", raw, re.S)
            if not match:
                return None
            try:
                return json.loads(match.group(0))
            except Exception:  # noqa: BLE001
                return None

    # ------------------------------------------------------------------ #
    # 记录 / 通知 / 工具
    # ------------------------------------------------------------------ #
    def _save_record(self, record: Dict[str, Any]) -> None:
        self._records.insert(0, record)
        self._records = self._records[:_RECORD_LIMIT]
        try:
            self.save_data("records", self._records)
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】保存记录失败：{error}")

    def _load_records(self) -> List[Dict[str, Any]]:
        try:
            data = self.get_data("records") or []
            return [item for item in data if isinstance(item, dict)][:_RECORD_LIMIT]
        except Exception:  # noqa: BLE001
            return []

    def _notify_summary(self, record: Dict[str, Any], target: Any, hits: Optional[List[Dict[str, Any]]] = None) -> None:
        if not self._notify:
            return
        try:
            name = record.get("name") or _text(getattr(target, "title", ""))
            lines = [
                f"订阅：{name}（ID {record.get('sid')}）",
                f"状态：{record.get('status')}",
                f"候选：本轮 {record.get('total')} 条，待确认 {record.get('candidate')} 条，送判 {record.get('sent')} 条",
            ]
            for item in (hits or [])[:5]:
                lines.append(
                    f"✅ {item.get('site')} · {str(item.get('title'))[:60]}（{item.get('confidence')}）"
                )
            if not hits:
                for item in (record.get("ai") or [])[:3]:
                    lines.append(
                        f"❌ {item.get('site')} · {str(item.get('title'))[:50]} — {item.get('reason')}"
                    )
            download = record.get("download") or {}
            best = record.get("best") or {}
            if hits:
                if best:
                    lines.append(
                        f"选用：{best.get('site')} · {str(best.get('title'))[:50]}"
                        f"（音质分 {best.get('quality')}，做种 {best.get('seeders')}）"
                    )
                if download.get("ok"):
                    lines.append("⬇ 已自动提交下载（带订阅专辑身份）")
                elif self._auto_download:
                    lines.append(f"⚠ 未提交：{download.get('message')}")
                else:
                    lines.append("（自动下载开关关闭：仅通知，未下载）")
            self.post_message(
                mtype=NotificationType.Plugin,
                title="【订阅待确认助手】复核结果",
                text="\n".join(lines),
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】发送通知失败：{error}")

    @staticmethod
    def _get_subscribe(sid: int) -> Optional[Any]:
        try:
            from app.db.oper.subscribe import SubscribeOper  # type: ignore

            return SubscribeOper().get(int(sid))
        except Exception as error:  # noqa: BLE001
            logger.warning(f"【订阅待确认助手】读取订阅 {sid} 失败：{error}")
            return None

    @staticmethod
    def _title(ctx: Any) -> str:
        torrent = getattr(ctx, "torrent_info", None)
        return _text(getattr(torrent, "title", ""))[:160]

    @staticmethod
    def _site(ctx: Any) -> str:
        torrent = getattr(ctx, "torrent_info", None)
        return _text(getattr(torrent, "site_name", "")) or _text(getattr(torrent, "site", ""))

    # ------------------------------------------------------------------ #
    # 配置解析
    # ------------------------------------------------------------------ #
    @staticmethod
    def _as_bool(value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on", "是", "开启")

    @staticmethod
    def _as_int(value: Any, default: int, low: int, high: int) -> int:
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    @staticmethod
    def _as_float(value: Any, default: float, low: float, high: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    # ------------------------------------------------------------------ #
    # 前端
    # ------------------------------------------------------------------ #
    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        def switch(model: str, label: str, hint: str) -> Dict[str, Any]:
            return {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [{
                        "component": "VSwitch",
                        "props": {"model": model, "label": label, "hint": hint, "persistent-hint": True},
                    }],
                }],
            }

        def number(model: str, label: str, hint: str) -> Dict[str, Any]:
            return {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [{
                        "component": "VTextField",
                        "props": {
                            "model": model, "label": label, "hint": hint,
                            "persistent-hint": True, "type": "number",
                        },
                    }],
                }],
            }

        rows = [
            {"component": "VRow", "content": [{
                "component": "VCol", "props": {"cols": 12},
                "content": [{
                    "component": "VAlert", "props": {
                        "type": "info", "variant": "tonal", "class": "mb-2",
                        "text": "订阅新增后延迟检查：无下载记录时重新拉取资源，筛出「待确认」候选交给 AI 判断。观察版只判定不下载。",
                    },
                }],
            }]},
            switch("enabled", "启用插件", "关闭后不监听订阅新增事件"),
            switch("auto_download", "自动下载命中资源", "关闭时只发通知；开启后按订阅专辑身份自动提交下载"),
            switch("only_album", "只处理专辑订阅", "关闭后单曲/录音订阅也会检查"),
            switch("ai_enabled", "启用 AI 判定", "关闭后只记录候选，不调用模型"),
            switch("notify", "发送结果通知", "每次复核发一条汇总，仅在有候选时"),
            number("delay_minutes", "延迟分钟", "订阅新增后等待多少分钟再检查，默认 10"),
            number("max_candidates", "最多送判候选数", "粗筛后最多多少条交给 AI，默认 12"),
            number("min_confidence", "命中置信度阈值", "0~1，默认 0.75"),
            number("ai_timeout", "AI 超时（秒）", "默认 60"),
        ]
        default = {
            "enabled": False,
            "auto_download": False,
            "only_album": True,
            "ai_enabled": True,
            "notify": True,
            "delay_minutes": 10,
            "max_candidates": 12,
            "min_confidence": 0.75,
            "ai_timeout": 60,
        }
        return rows, default

    def get_page(self) -> List[Dict[str, Any]]:
        rows = []
        for record in self._records[:30]:
            hits = [item for item in (record.get("ai") or []) if item.get("is_target")]
            rows.append({
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [{
                        "component": "VCard",
                        "props": {"variant": "tonal", "class": "mb-2"},
                        "content": [{
                            "component": "VCardText",
                            "content": [{
                                "component": "VList",
                                "props": {"density": "compact"},
                                "content": [
                                    {"component": "VListItem", "props": {
                                        "title": f"{record.get('time')} · {record.get('name')}（ID {record.get('sid')}）",
                                        "subtitle": f"{record.get('status')}｜候选 {record.get('candidate')}，送判 {record.get('sent')}",
                                    }},
                                ] + [
                                    {"component": "VListItem", "props": {
                                        "title": f"{'✅' if item.get('is_target') else '❌'} {item.get('site')} · {item.get('title')}",
                                        "subtitle": f"置信度 {item.get('confidence')}｜{item.get('reason')}",
                                    }}
                                    for item in (record.get("ai") or [])[:6]
                                ],
                            }],
                        }],
                    }],
                }],
            })
        if not rows:
            rows.append({
                "component": "VRow",
                "content": [{
                    "component": "VCol", "props": {"cols": 12},
                    "content": [{"component": "VAlert", "props": {"type": "info", "text": "暂无复核记录"}}],
                }],
            })
        return rows

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/records", "endpoint": self.records, "methods": ["GET"], "summary": "复核记录"},
            {"path": "/check/{sid}", "endpoint": self.check_now, "methods": ["POST"], "summary": "立即复核指定订阅"},
        ]

    def records(self) -> Any:
        from fastapi.responses import JSONResponse  # type: ignore

        return JSONResponse(content={"records": self._records})

    def check_now(self, sid: int) -> Any:
        """手动触发一次复核（同步执行，便于测试）。"""
        from fastapi.responses import JSONResponse  # type: ignore

        self._execute(int(sid), self._generation)
        return JSONResponse(content={"success": True, "records": self._records[:3]})
