# MusicTagGuard — 音乐整理优化

在 MoviePilot 音乐整理过程中，「没有确定 MusicBrainz 身份、准备使用文件标签整理」时加一道准入闸门：

1. 对当前音频所在目录做**封面 / 元数据 / 艺人合规**判定；
2. 可疑跨语言艺人（如 `우기 ↔ YUQI / 宋雨琦`）先查**共享别名库**再查 MusicBrainz，
   解析到主名即视为合规，并可把内存 `artist/album_artist` 改为主名；
3. 仍不合规则先**强制跳过 `local_tags`**，让宿主原生的专辑目录识别跑一次；
4. 原生识别仍无身份时，调用 MP 已配置的 LLM，从 MusicBrainz 候选里选择身份；
5. 只把身份写入**内存 meta/info**，不写、不移动、不删除任何音频文件；
6. AI 超时 / 异常 / 输出不可解析 / 校验不通过 → **一律放行**，执行原始 local_tags，不做任何修改。

> 版本：v0.3.0 · 作者：Lyzd1 · 标签：音乐

---

## 前置条件

- MoviePilot v3（本插件按 v3 的 `app.chain.transfer.music` 实现）。
- 插件目录内 `source.sha256` 记录了三个宿主函数的源码指纹：
  `_local_music_context`、`_recognize_music_batch_file` 与
  `_finalize_music_group_context`。
- **只有指纹完全一致才会安装 monkeypatch**。MP 升级导致源码变化时，插件会：
  不启用闸门、记录警告、并通过 MP 原生通知发送一次
  「MusicTagGuard：MP 源码已变化，闸门未启用」。
- 使用 AI 阶段需要在 MP 里配置好 LLM（`LLM_PROVIDER` / `LLM_MODEL` / `LLM_API_KEY` 等）。
- 插件不安装任何 Python 依赖，`mutagen` 使用宿主自带版本。

---

## 配置项

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | 总开关。关闭时不做任何 patch。 |
| `dry_run` | `true` | 只判定和记录，**不改变整理结果**。建议先用 dry-run 观察一轮。 |
| `ai_enabled` | `true` | 闸门不通过且原生识别无身份时，是否调用 LLM。 |
| `ai_timeout_seconds` | `30` | LLM 超时秒数，超时直接放行。 |
| `min_confidence` | `0.75` | AI 最低置信度，低于该值按 AI 失败放行。 |
| `normalize_artist` | `true` | 可疑艺人解析到主名时，把内存 `artist/album_artist` 改为主名。 |
| `canonical_artist` | `true` | 所有艺人（`artist`/`album_artist`）解析到 MusicBrainz 规范名时按段改写；**只写规范名原文，不做繁简转换**（如写 `林俊傑`，繁简交给宿主后续流程）。 |
| `artist_name_fallback` | `zh_then_latin` | 当 MB 规范名是韩文/假名/西里尔时，从该艺人别名里提升显示名：`zh_then_latin`（先中文后拉丁）/ `latin_then_zh` / `none`（保留原文）。规范名为汉字或拉丁字母时不受影响。 |
| `canonical_all_channels` | `true` | 统一层：在宿主最终落地函数（`_finalize_music_group_context`）里对所有整理通道（MB 身份 / 豆瓣 / 单曲 recording / 手动 / 自动）把 `artist` 与 `album_artist` 改写为 MusicBrainz 规范名，再按宿主 `MUSIC_METADATA_TO_SIMPLIFIED` 开关做繁→简；合辑跳过，失败保留原名。 |
| `alias_mb_budget` | `30` | MusicBrainz 每小时查询预算（SQLite meta 表跨进程共享）；用尽后只查本地。 |
| `enrich_missing_metadata` | `true` | 非 MB 命中时补全缺失的封面/年份/总碟数/碟号。 |
| `enrich_sources` | `musicbrainz,doubanmusic` | 补全来源顺序；可选 `theaudiodb` 放最后。 |
| `enrich_timeout_seconds` | `12` | 单次补全网络请求超时（3–60s）。 |
| `enrich_min_track_match` | `0.7` | 采纳 MB 候选所需的最低曲目匹配比例。 |
| `enrich_ai_min_confidence` | `0.5` | 候选并列时 AI 裁决的最低置信度。 |
| `notify` | `true` | 是否发送 MP 原生通知；按目录聚合，每类事件最多一条。 |

### 两个「规范名」开关的关系

- `canonical_artist`：**本地标签路径**（`local_tags` 放行分支）的既有行为，
  由目录判定阶段解析出的别名映射按段改写内存字段；受 `dry_run` 控制。
- `canonical_all_channels`：新增的**统一层**，包装宿主最终的
  `_finalize_music_group_context`，覆盖 MB 身份 / 豆瓣身份 / 单曲 recording /
  手动整理 / 自动整理等所有通道；按 MB artist id 与名字整名解析，
  再按宿主 `MUSIC_METADATA_TO_SIMPLIFIED` 做繁→简。
- 两者都关掉时完全保持宿主原样（不装统一层、不做别名改写）。

### 非中英规范名的显示名兜底

MusicBrainz 规范名并不总是汉字或拉丁字母，例如 `가인`、`박주원`、`양희은`、`오혁`、`최백호`。严格照搬会让韩文/假名目录进入媒体库，因此增加脚本兜底：

1. 规范名是汉字 → 用规范名，再繁→简（`林俊傑`→`林俊杰`）；
2. 规范名是拉丁字母 → 保持（`IU`、`YUQI`、`DEAN`）；
3. 规范名是韩文/假名/西里尔 → 按 `artist_name_fallback` 从别名提升：
   - `zh_then_latin`（默认）：优先中文别名（按 `zh_Hans > zh > zh_Hant` 近似排序），没有再用拉丁别名；
   - `latin_then_zh`：优先拉丁别名，没有再用中文；
   - `none`：保留 MB 规范名；
4. 拉丁别名并列时：带空格的写法优先（`Ga In` 优于 `Gain`），再按更短、字典序，保证每次结果一致；
5. 没有任何可用别名 → 保留规范名，不硬造英文名。

兜底只影响显示名（标签/目录），MB 身份与别名数据不变。
- 合辑艺人（Various Artists / VA / 群星 / 众艺人）始终跳过；
  解析失败、网络异常、无 ID 一律保留原值，绝不阻塞整理。

---

## 共享别名库

路径固定为容器内持久化目录：

```
/config/music_artist_aliases.db
```

- **SQLite**（不是 JSON）：两个插件可能同时写，JSON 读-改-写容易整库覆盖；
- `journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=5000`、`foreign_keys=ON`；
- 每次写操作一个 `BEGIN IMMEDIATE` 事务，事务内查重 + 插入/更新，UNIQUE 兜底；
- 别名按 `norm`（NFKC 全半角统一、小写、压缩空白）去重，**不剥离括号内容**，
  括号拆成多个候选名（`YUQI (宋雨琦)` → `yuqi` / `宋雨琦`）；
- 来源优先级 `manual(3) > mp(2) > musicbrainz(1)`，只升不降，**永不因时间删除**；
- 读失败/库损坏返回空结果并记 warning，不影响整理；
- 首次打开时若检测到 MusicLyricsMulti 旧版插件 data 中的 `artist_aliases` JSON，
  做一次幂等迁移并写 `meta.migrated_from_lyrics=1`。

`shared_aliases.py` 可原样复制给 MusicLyricsMulti 共用同一个 DB。核心接口：
`name_keys` / `conn` / `lookup` / `upsert` / `resolve_artist` / `migrate_from_lyrics`。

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
- 专辑级必须有 `album` 或 `album_artist`；
- 专辑级必须有**标签里的** `year`。目录名年份只作为辅助信息，**不能单独满足**；
- **多碟目录**（存在 `CD1/Disc1/碟1/DISK1` 之类子目录，或标签出现 ≥2 个不同碟号）：
  任一文件缺 `disc` → 记 `disc`；所有文件缺 `total_discs`（`DISCTOTAL`/`TOTALDISCS`/`DISC_TOTAL`）→ 记 `total_discs`。
  单碟目录**不要求** `disc`，避免误伤；
- 艺人：`album_artist` 或 `artists` 至少一个合规（见 C）。

### C. 艺人合规

- 含汉字（繁简均可）→ 合规，如 `優里`、`宋雨琦`；
- 含拉丁字母 → 合规，如 `Adele`、`YUQI (宋雨琦)`；
- **仅**由韩文 / 假名 / 西里尔字母组成 → 可疑；
- 合辑类（`Various Artists` / `Various` / `VA` / `群星` / `众艺人` 等）→ 直接合规，不解析、不改写；
- 除合辑类外，**所有艺人**（合规与可疑都一样）都会调用 `resolve_artist(name)` 解析一次：
  1. 先查共享别名库（任意写法命中）；
  2. 未命中 → MusicBrainz `alias:"<name>" OR artist:"<name>"`；
  3. 给了 `title_hint` 仍未命中 → MB recording 查 artist-credit 再拉 aliases；
  4. 候选必须 score 最高且与查询名**整名相等**（禁子串包含）；
  5. 命中后写入共享库（来源 `musicbrainz`）；
- 解析到规范名（如 `JJ Lin → 林俊傑`、`우기 → YUQI`）→ **视为合规**，记录「别名归一化」，
  并在 `normalize_artist=true`、`canonical_artist=true` 且非 dry-run 时把内存
  `artist/album_artist` 按段改写为规范名；
- 规范名只写 MB 原文，**不做繁简转换**（写 `林俊傑`，繁简由宿主后续流程处理）；
- 多艺人字段（`JJ Lin (林俊杰), MOE (消除联萌)`）按 `,，/&;；、`、` feat. `、` ft. `、` with `
  切段后**逐段替换**：命中段写规范名，未命中段与分隔符原样保留；
- 合规艺人解析不到 / MB 失败 → 仍按合规放行（不影响 `artist_ok`/`passed`）；
  仅可疑艺人解析不到才判不合规进入 AI 阶段；整体不抛异常。
- MB 查询 503/超时按 1s/2s/4s 退避重试，最多 3 次；每小时预算默认 30 次，用尽只查本地。

### 结果

- **全部满足** → 放行，调用宿主原始逻辑。
- **不满足** → 记录原因，返回 `None` 强制跳过 `local_tags`，让原生识别跑一次：
  - 原生识别获得 MusicBrainz 身份 → 保留原生结果；
  - 原生识别仍无身份 → 进入 AI 阶段。

判定缓存以「目录路径 + 目录内文件 `(name,size,mtime)` 摘要」为键，目录内容不变时一次整理只判定一次。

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
   - 艺人归属：候选别名集合（主名 + aliases，来自共享库或候选自带）与文件标签艺人
     `name_keys` 有交集，**或**候选主名等于标签名；交集必须整名相等，禁止子串包含；
   - `confidence ≥ min_confidence`。
5. **落地**：
   - **C（优先）**：用 rgid 取专辑详情（`MediaChain().get_music_album`），
     按 `disc + track` 对曲目；缺失时用「时长 ±3s 且标题相似」兜底。
     写入内存 meta/info：`media_source=musicbrainz`、`media_id=rgid`、
     `musicbrainz_release_id=rgid`、专辑/专辑艺人/年份、曲目 MBID 等。
   - **A（C 失败时）**：只写 AI 给的 `artist/album_artist/album/year`。
   - 两条路径都**不覆盖**文件里已有的 `title` / `track`；
     只有原字段为空时才用候选曲目补齐。
6. **失败策略**：AI 超时、异常、返回不可解析、校验不通过 → **直接放行**，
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
   - 仍缺封面 → 依次 HEAD `coverartarchive.org/release-group/<rgid>/front-500`、
     `/release/<release_id>/front-500`，**200 才写入**。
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
负责下载与嵌入。`dry_run` 下只记录、不写入内存。

---

## 通知（每目录每类事件最多一次）

1. 源码指纹不匹配，闸门未启用（仅在指纹变化时通知一次）；
2. 别名归一化（附 `우기 → YUQI（musicbrainz）`）；
3. 闸门不通过，已尝试识别 / AI（附缺失项）；
4. AI 身份已修正（C 或 A，附置信度与目标身份）；
5. AI 超时 / 失败，已放行（附原因）；
6. move 模式风险提示（确实执行了 AI 修正时）；
7. 元数据补全（附补到的字段与来源；dry-run 标注「仅记录」）。

`dry_run` 下只发送第 2/3 类（标注「仅记录」），不发送 AI 相关通知；
别名归一化只在非 dry-run 且 `normalize_artist` / `canonical_artist` 均开启时改写内存字段。

---

## 插件页面

- 启用状态、源码指纹状态、dry-run / AI / 别名库配置；
- 最近 20 条判定记录（时间、目录、动作、详情）；
- 统计：放行 / 拦截 / **别名命中** / AI 成功 / AI 失败。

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

> `_finalize_music_group_context` 的指纹必须在本机 MP 容器内生成。未生成时
> `source.sha256` 里该值为 64 个 `0`：插件会**跳过该函数的源码校验但仍安装统一层**
> （包装函数纯透传、异常全捕获，不会改变宿主行为），并在日志中提示。
> 建议尽快在上述容器内生成真实 sha256 填入，以恢复源码变更保护。

MP 升级后如出现「MP 源码已变化，闸门未启用」：

1. 确认新版 `app/chain/transfer/music.py` 中两个函数的语义未变；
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
| 韩文艺人被放行 | 共享别名库/MB 已解析到主名（日志「别名归一化」）；或该艺人本就是跨语言正统艺人。 |
| 别名库没有新记录 | 检查 `/config/music_artist_aliases.db` 可写、MB 预算是否用尽（页面可见）。 |
| move 模式警告 | 仅提示做种目录风险；插件未移动或修改任何文件。 |

---

## 日志样例

指纹匹配、闸门启用：

```
【音乐整理优化】闸门已启用 (源码指纹匹配)
```

别名归一化：

```
【音乐整理优化】别名归一化：우기 → YUQI（musicbrainz）；目录 /music/우기 ((여자)아이들) [2025.03.17] Radio (Dum-Dum)
```

目录判定不通过：

```
【音乐整理优化】目录判定：/music/xxx → 不通过：缺少封面（…）；艺人脚本可疑且别名库/MusicBrainz 未确认：…
【音乐整理优化】AI 候选 3 个：8f0c…, d82f…
【音乐整理优化】候选淘汰：d82f…（Radio）：曲目数差 5 > 1
```

AI 修正成功：

```
【音乐整理优化】AI 已修正（C，置信度 0.88）：/music/xxx → d82ffce0-5c54-478e-879f-21bc8fc40b8f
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
