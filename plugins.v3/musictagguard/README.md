# MusicTagGuard — 音乐整理优化

在 MoviePilot 音乐整理过程中，「没有确定 MusicBrainz 身份」时决定**先在线识别还是先用标签**：

**默认（原行为）**：先判定标签是否够用，不够用才交给宿主在线识别，再 AI，最后回落标签。

**在线优先（v0.5.0 起可开）**：无身份时**不再区分标签是否完整**，统一按下面的顺序走：

1. **艺人名最小前置清洗**（只影响查询上下文，不改标签、不改最终显示名）：
   拆括号注解串（`우기 ((여자)아이들)` → `우기`）、统一多艺人分隔符、
   整名精确命中 MusicBrainz 时替换为其规范名。目的只是把「宿主自己无法归并、
   会让在线打分直接 0 分」的署名收拾干净。
2. **宿主在线识别**：命中且达到宿主阈值（0–100 分，阈值 60）就直接用，**不调用 AI**。
3. **AI 判断**：仅在「低于阈值 / 未命中 / 多候选分差 ≤5」时触发；歧义场景直接复用
   宿主带回的**带分数候选**，不需要重复搜索。
4. **回落标签**：AI 仍失败才执行本次 `local_tags` 结果，与改造前完全一致。
5. 数据源故障 / 请求预算耗尽（`service_error` / `budget_exhausted`）**不抢跑 AI**，
   原样交回宿主自动重试，避免一次抖动放大成一批错配。

其余安全约束不变：只写内存 meta/info，不写、不移动、不删除任何音频文件；
AI 超时/异常/校验不通过一律放行原始 local_tags；`dry_run` 默认开启。

> 版本：v0.5.0 · 作者：Lyzd1 · 标签：音乐

---

## 前置条件

- MoviePilot v3（本插件按 v3 的 `app.chain.transfer.music` 实现）。
- 插件目录内 `source.sha256` 记录了宿主函数的源码指纹：
  `_local_music_context`、`_recognize_music_batch_file` 与
  `_finalize_music_group_context`。指纹值支持**数组**，可同时登记多个宿主小版本。
- 需要宿主 MoviePilot v3.2.18+（提供 `MusicBrainzChain.search_music_artist_aliases`
  与 `app.domain.music.music_text_key`）。
- **只有指纹命中才会安装 monkeypatch**。MP 升级导致源码变化时，插件会：
  不启用闸门、记录警告、并通过 MP 原生通知发送一次
  「MusicTagGuard：MP 源码已变化，闸门未启用」。
- 使用 AI 阶段需要在 MP 里配置好 LLM（`LLM_PROVIDER` / `LLM_MODEL` / `LLM_API_KEY` 等）。
- 插件不安装任何 Python 依赖，`mutagen` 使用宿主自带版本。

---

## 钩子模式（v0.8.0 起自动启用）

宿主提供链式事件 `ChainEventType.MusicIdentityResolve`（源码分支
`feature/music-identity-b`）时，插件**自动改用钩子模式**：

- 启动时只注册 `on_music_identity_resolve` 处理器，**不再安装** 3 个 monkeypatch，
  **不再校验** `source.sha256` 源码指纹——宿主升级不会让插件失效。
- 宿主在「无手选/下载身份、即将走本地标签直通」前按文件广播事件；插件先做与补丁
  模式完全一致的目录级闸门判定：
  - 闸门通过（或 dry_run）→ 不参与，宿主照常使用 `local_tags`；
  - 闸门拦截 → 走 AI，每个目录只调用一次 LLM（沿用 `_ai_cache`）。
- 插件**只回写 `release_group_id`（B 模式）**，不回 mediainfo、不回 `release_id`；
  宿主拿到 ID 后调用原生 `recognize_music_album_directory` 做逐曲对位，失败时静默
  回落原有流程。
- 未命中、ID 非法或任何异常 → 不改事件任何字段，只记判定记录/日志，不影响整理。

宿主没有该事件时，插件行为与 v0.7.x 完全一致：指纹匹配后安装 3 个补丁 + 指纹校验。
可以用详情页「源码指纹」一栏确认当前模式（显示「钩子模式（已启用）」即钩子模式）。

---

## 配置项

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | 总开关。关闭时不做任何 patch。 |
| `prefer_online` | `false` | **在线优先**：无身份时跳过标签直通，先在线识别。v0.5.0 新增。 |
| `normalize_before_online` | `true` | 在线识别前做艺人名最小清洗（只改查询上下文）。 |
| `single_track_exempt` | `true` | 单音轨目录不参与在线优先，避免单曲被在线改名。 |
| `dry_run` | `true` | 只判定和记录，**不改变整理结果**。建议先用 dry-run 观察一轮。 |
| `ai_enabled` | `true` | 闸门不通过且原生识别无身份时，是否调用 LLM。 |
| `ai_timeout_seconds` | `30` | LLM 超时秒数，超时直接放行。 |
| `min_confidence` | `0.75` | AI 最低置信度，低于该值按 AI 失败放行。 |
| `enrich_missing_metadata` | `true` | 非 MB 命中时补全缺失的封面/年份/总碟数/碟号。 |
| `enrich_sources` | `musicbrainz,doubanmusic` | 补全来源顺序；可选 `theaudiodb` 放最后。 |
| `enrich_timeout_seconds` | `12` | 单次补全网络请求超时（3–60s）。 |
| `enrich_min_track_match` | `0.7` | 采纳 MB 候选所需的最低曲目匹配比例。 |
| `enrich_ai_min_confidence` | `0.5` | 候选并列时 AI 裁决的最低置信度。 |
| `notify` | `true` | 是否发送 MP 原生通知；按目录聚合，每类事件最多一条。 |

**风险提示**：整理方式为 `move` 时，身份修正可能影响做种目录的后续校验。
插件自身不移动、不修改任何文件；发现 move 模式且确实执行了 AI 修正时会额外发一条风险提示。

---

## 判定规则（目录级，不递归子目录）

只在同时满足以下条件时生效：

- `file_meta.media_id` 与 `musicbrainz_release_id` 均为空；
- 当前调用即将返回 `local_tags` 结果（`raw_data.recognition.status == "local_tags"`）。

判定对象是当前文件所在目录内的全部音频文件（`.flac/.mp3/.m4a/.ogg/.opus/.wav/...`）。

### A. 封面

满足任一即可：

- 任一音频存在**内嵌封面**；
- 目录内存在 `cover` / `folder` / `front` 命名的图片（`.jpg/.jpeg/.png/.webp`）。

### B. 元数据（按专辑聚合）

- 每个音频必须有 `title`、`album`、`track`；
- 专辑级必须有 `album`、`album_artist`；
- 专辑级必须有**标签里的** `year`。目录名年份只作为辅助信息，**不能单独满足**；
- **多碟目录**（存在 `CD1/Disc1/碟1/DISK1` 之类子目录，或标签出现 ≥2 个不同碟号）：
  任一文件缺 `disc` → 记 `disc`；所有文件缺 `total_discs`（`DISCTOTAL`/`TOTALDISCS`/`DISC_TOTAL`）→ 记 `total_discs`。
  单碟目录**不要求** `disc`，避免误伤；
- 目录里至少一个音频带艺人字段（`album_artist` 或 `artists`）；
  完全没有艺人字段只记 `artist` 缺失，**不做脚本判断、不查 MusicBrainz**。

> 不再有「艺人脚本合规」这一判定支：韩文 / 假名 / 西里尔字母艺人不会再导致目录不通过。
> 跨语言艺名的规范化由宿主 v3 的规范名层负责；AI 命中 MusicBrainz 身份时会写入
> `artist_ids`，供宿主按 MB artist id 直查规范名。

### 结果

- **全部满足** → 放行，调用宿主原始逻辑。
- **不满足** → 记录原因，返回 `None` 强制跳过 `local_tags`，让原生识别跑一次：
  - 原生识别获得 MusicBrainz 身份 → 保留原生结果；
  - 原生识别仍无身份 → 进入 AI 阶段。

判定缓存以「判定规则版本 + 目录路径 + 目录内文件 `(name,size,mtime)` 摘要」为键；
规则版本（`gate.RULES_VERSION`）变化后旧判定立即失效。

跳过 `local_tags` 时会记录一条 pending（线程 + 文件路径，10 分钟超时），
只供本次同文件的原生识别后 AI 阶段取用；取出即清，绝不跨文件或跨整理复用。

---

## AI 阶段

1. **候选检索**（按顺序合并去重，最多 8 个）：
   1. 只用专辑名调 `MediaChain().search_music`；
   2. 单曲目录再用曲名调一次；
   3. `MusicBrainz WS release-group?query=releasegroup:"<album>"` 补充；
   4. **绝不**把可疑韩文/假名艺人拼进查询词。
   候选包含：release-group id、专辑名、艺人、年份、曲目数、别名（最多 5 个展示）。
2. **LLM 调用**：`LLMHelper.get_llm()` + `ainvoke`，在独立线程中执行，
   用 `asyncio.wait_for` 控制超时。
3. **Prompt**：要求只输出 JSON，只能从候选里选 id，不得编造；候选附 aliases，
   选中时必须在 `reason` 说明命中的别名：
   ```json
   {"decision":"apply|none","release_group_id":"","artist":"","album_artist":"","album":"","year":0,"confidence":0.0,"reason":""}
   ```
4. **候选校验**（任一不满足即淘汰，日志记录原因）：
   - 专辑类型/曲目数：单曲目录要求 1 首；专辑要求曲目数差 ≤ 1；
   - 总时长：单曲差 ≤ 3s；专辑差 ≤ 10%；
   - 艺人归属：候选别名集合（主名 + aliases，仅来自 MusicBrainz 候选）与文件标签艺人
     整名归一化后有交集；交集必须整名相等，禁止子串包含；
   - `confidence ≥ min_confidence`。
5. **落地**：
   - **C（优先）**：用 rgid 取专辑详情（MusicBrainz WS，失败回退宿主
     `MediaChain().get_music_album`），按 `disc + track` 对曲目；缺失时用
     「时长 ±3s 且标题相似」兜底。
     写入内存 meta/info：`media_source=musicbrainz`、`media_id=rgid`、
     `musicbrainz_release_id=rgid`、专辑/专辑艺人/年份、`artist_ids`、曲目 MBID 等。
   - **A（C 失败时）**：只写 AI 给的 `artist/album_artist/album/year`。
   - 同时写 `artist` 与 `artists`，避免宿主命名只看 `artists` 时仍用旧值。
   - 两条路径都**不覆盖**文件里已有的 `title` / `track`；
     只有原字段为空时才用候选曲目补齐。
6. **收口重放**：宿主 `_finalize_music_group_context` 会先套用本地标签的专辑证据，
   可能把 AI 的 album/album_artist 改回旧值。插件在该收口函数前后重放 AI 落地字段，
   并把标记存进 `info.raw_data["musictagguard"]`（随宿主 `deepcopy` 保留）。
   单曲路径（`discard_shared_identity=False`）宿主只返回 meta、info 为 `None` 时，
   插件会用修正后的 meta 重建 `MusicInfo`，不再退回旧的 `local_tags` 对象。
7. **失败策略**：AI 超时、异常、返回不可解析、校验不通过 → **直接放行**，
   执行原始 `local_tags`，不做任何修改；日志 warning，通知按目录聚合一条。

---

## 元数据补全（封面 / 年份 / 总碟数 / 碟号）

用于非 MusicBrainz 命中（`local_tags` 或豆瓣身份）时补齐缺失元数据，**只补空、不覆盖**。

**触发条件**（`enrich_missing_metadata` 开启且满足任一）：

- 目录判定 `missing` 含 `cover` / `year（标签）` / `total_discs` / `disc`；
- 或 `cover_ok` 为 `False`。

**来源顺序**（前一级成功即停止；`enrich_sources` 可裁剪，TheAudioDB 可选放最后）：

1. **MusicBrainz 自查**
   - 已有 `musicbrainz_release_group_id` / `musicbrainz_release_id` / `media_id`
     身份 → 直接取专辑详情；
   - 无身份 → 按 `releasegroup:"<album>" AND artist:"<artist>"` 搜索，取前 5 个，
     按曲目数 / 总时长 / 按曲序时长打分：
     - 最高分与第二名差 ≥ 0.15 且 `accepts()`（默认分数 ≥ 0.55、曲目匹配 ≥ 0.7）→ 直接采纳；
     - 多个候选分数接近（差 < 0.1）→ 复用现有 AI 阶段裁决，**只选候选、不编造数据**，
       最低置信度 `enrich_ai_min_confidence`（默认 0.5）；
   - 仍缺封面 → 直接取 `coverartarchive.org/release-group/<rgid>/front-500`，
     无 rgid 时取 `/release/<release_id>/front-500`，**不做 HEAD 预检**，写入首个非空 URL。
2. **豆瓣音乐兜底**：MB 无可用结果 / CAA 无封面 / 仍缺年份时，
   `MediaChain().search_music("<album> <artist>", media_source=DoubanMusic)`，
   专辑名归一化后完全相等或互相包含、且曲目数一致（若豆瓣提供）→ 取 `cover_url` / `year`。
3. **TheAudioDB（可选）**：仅在前面都没有封面时尝试。

**写回字段**（仅当 meta/info 原值为空）：

- `cover_url`、`year`、`release_date`、`total_tracks`、`total_discs`；
- 逐文件 `disc_number`（仅原 `disc` 为空且 MB 曲目能唯一匹配到碟号）。

**失败行为**：所有网络调用带超时（默认 12s）并捕获异常，失败返回 `None`、保留原样、
不阻塞整理；同一目录只查一次（失败也缓存空结果）；MB WS 请求遵守 1 req/s。

**封面落地**：插件只写 `cover_url`，不下载图片；由宿主 `music_poster` / `with_cover`
负责下载与嵌入，`/front-500` 404 时由宿主回退 `/front` 并走宿主代理。
`dry_run` 下只记录、不写入内存。

---

## 通知（每目录每类事件最多一次）

1. 源码指纹不匹配，闸门未启用（仅在指纹变化时通知一次）；
2. 闸门不通过，已尝试识别 / AI（附缺失项）；
3. AI 身份已修正（C 或 A，附置信度与目标身份）；
4. AI 超时 / 失败，已放行（附原因）；
5. move 模式风险提示（确实执行了 AI 修正时）；
6. 元数据补全（附补到的字段与来源；dry-run 标注「仅记录」）。

`dry_run` 下只发送第 2 类（标注「仅记录」），不发送 AI 相关通知。

---

## 插件页面

- 启用状态、源码指纹状态、dry-run / AI 配置；
- 最近 20 条判定记录（时间、目录、动作、详情）；
- 统计：放行 / 拦截 / 直采 / AI采集 / AI失败。

---

## 源码指纹与升级

`source.sha256`：

```json
{
  "_local_music_context": "…",
  "_recognize_music_batch_file": "…",
  "_finalize_music_group_context": "…"
}
```

MP 升级后如出现「MP 源码已变化，闸门未启用」：

1. 确认新版 `app/chain/transfer/music.py` 中三个函数的语义未变；
2. 重新生成指纹（在 MP 容器内执行）：
   ```bash
   python3 - <<'PY'
   import hashlib, inspect, json
   from app.chain.transfer import music
   out = {name: hashlib.sha256(inspect.getsource(getattr(music, name)).encode()).hexdigest()
          for name in ("_local_music_context", "_recognize_music_batch_file",
                       "_finalize_music_group_context")}
   print(json.dumps(out, indent=2))
   PY
   ```
3. 更新 `source.sha256`、提升插件版本后重新加载插件。

---

## 排错

| 现象 | 排查方向 |
| --- | --- |
| 页面指纹为「不匹配」 | MP 源码版本与 `source.sha256` 不一致；按上一节重新生成。 |
| 日志没有「闸门已启用」 | 检查 `enabled`、指纹状态，以及 MP 启动日志里的 import 异常。 |
| 一直「放行」但目录明显有问题 | 先确认 `dry_run`；再看最近记录里的缺失项；用 dry-run 脚本复现。 |
| AI 总是失败 | 检查 MP 的 LLM 配置、网络/代理；看通知或日志里的原因（超时/不可解析/校验不通过）。 |
| 韩文艺人目录被闸门拦截 | 现在不会因艺人脚本拦截；请检查通知里的缺失项（封面/元数据/碟号）。 |
| AI 成功但目标路径没变 | 确认已加载 0.4.7+（新增 `_finalize_music_group_context` 补丁点且指纹匹配）。 |
| move 模式警告 | 仅提示做种目录风险；插件未移动或修改任何文件。 |

---

## 日志样例

指纹匹配、闸门启用：

```
【音乐整理优化】闸门已启用 (源码指纹匹配)
```

目录判定不通过（逐条判定/候选/淘汰明细均在 DEBUG）：

```
【音乐整理优化】AI 候选 3 个
【音乐整理优化】目录结论：/music/xxx → AI 修正（C，置信度 0.88，目标 d82ffce0）
```

AI 修正成功：

```
【音乐整理优化】AI 筛选：选中 d82ffce0（C，置信度 0.88）
【音乐整理优化】目录结论：/music/xxx → AI 修正（C，置信度 0.88，目标 d82ffce0）
```

AI 失败放行：

```
【音乐整理优化】AI 超时（>30s），已放行：/music/xxx
```

指纹不匹配：

```
【音乐整理优化】源码指纹校验失败：_local_music_context: 指纹不一致（期望 b563…，实际 1a2b…）
```

---

## 本地验证

单元测试（不依赖运行中的 MP，只需 Python 3 + 标准库）：

```bash
python3 -m unittest discover -s tests -v
```

目录 dry-run（不调用 AI，不修改文件；需要 `mutagen`，可在 MP 容器内执行）：

```bash
python3 tools/gate_dryrun.py "/path/to/album"
python3 tools/gate_dryrun.py "/path/to/album" --offline
```
