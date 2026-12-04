# MusicTagGuard — 音乐整理优化（纯钩子模式）

宿主在音乐整理时，若文件没有 MusicBrainz 身份、又「看起来本地标签可用」，
会直接走本地标签直通。本插件通过宿主链式事件 `MusicIdentityResolve` 在这条
路径前统一接管：非单曲目录用 **「专辑 + 规范艺人」**
联合检索 MusicBrainz；分数达标直接提供身份，仅低分/未命中/歧义才交给 AI
判断，仍失败则完全不干预，交宿主原生流程。

> 版本：v0.11.2 · 作者：Lyzd1 · 标签：音乐

---

## 0.11.2 变更

- 修复「命中判定缓存」INFO 按文件重复打印的刷屏问题：同一目录同一进程内
  只在首次命中时记录一次。缓存失效策略与筛选/判定逻辑不变。

---

## 0.11.1 变更

- 命中目录判定 / AI 判定缓存时补日志：AI 缓存命中打 INFO
  `【音乐整理优化】命中判定缓存：<原因>（<rgid 或 ->）`，目录判定缓存命中
  打 DEBUG，避免重复整理同一专辑时看起来没工作。缓存失效策略与筛选逻辑不变。

---

## 0.11.0 变更

- **非 AI 硬筛改三态**：候选分为 `ok / unknown / reject`。曲目数差 >1、
  单曲候选数不为 1、总时长超限、艺人归属不匹配才 `reject`；缺曲目数/总时长
  只标 `unknown`，不再等同于不合格。
- **AI 阶段不再否决**：三组候选全部进入 AI 候选池（最多 8 条，并标注状态与
  原因）；AI 选中即采纳，不再用曲目数/时长/艺人复核否决。仅保留「AI 给的
  rgid 必须真实存在」这一护栏（候选池或 MusicBrainz 可解析）。
- **详情补全重试与缓存**：候选详情 7 天内复用缓存（同一 rgid 不再重复请求），
  首轮补不齐的候选间隔 2s、4s 再重试两轮；仍缺字段按 `unknown` 处理。
  MediaChain 搜索异常/空结果会重试一次。
- **检索结果先展示**：日志先输出「检索结果 N 个」，再输出「可用候选 M 个 /
  淘汰 K 个（原因摘要）」；判定记录同时带上候选统计与检索摘要。
- AI/目录缓存 key 并入规则版本，升级规则后不会命中旧失败结论。

---

## 前置条件

- MoviePilot 提供链式事件 `ChainEventType.MusicIdentityResolve`。
  **没有该事件时插件不会启用**（日志 warning + 通知一次，模式显示
  「宿主缺少事件（未启用）」）。
- 使用 AI 阶段需要在 MP 里配置好 LLM（`LLM_PROVIDER` / `LLM_MODEL` 等）。
- 插件不安装任何 Python 依赖，`mutagen` 使用宿主自带版本。
- 插件不安装任何 monkeypatch、不校验宿主源码指纹；宿主升级不会让插件失效。

---

## 运行路线

启动时只注册 `on_music_identity_resolve` 处理器：

1. **目录级闸门**（不递归）：封面、逐曲/专辑元数据、多碟碟号。
2. 单曲豁免目录 → 不参与，宿主照常使用 `local_tags`。
3. 其余目录一律进入识别阶段：
   - 解析专辑艺术家规范名；
   - 用「专辑 + 规范艺人」联合检索，候选按艺人归属优先排序；
   - 预校验 0 个可用候选时，让 AI 清洗专辑/艺人名再检索一次；
   - 唯一候选或分数明显领先 → 直接采用；真歧义才调用 LLM 挑选。
4. 命中 → 只写回 `release_group_id` + 专辑级 `mediainfo` 兜底；
   宿主拿 ID 后由原生识别逐曲对位，失败静默回落原有流程。
5. 未命中/异常/超时 → 不改事件任何字段，只记「钩子未命中」。

插件不修改、不移动、不删除任何音频文件；`dry_run` 默认开启。

---

## 配置项

| 配置 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | 总开关。需宿主提供 `MusicIdentityResolve` 事件。 |
| `single_track_exempt` | `true` | 单音轨目录不参与在线识别，避免单曲被在线改名。 |
| `dry_run` | `true` | 只判定和记录，**不改变整理结果**。建议先观察一轮。 |
| `ai_enabled` | `true` | 在线检索无可用候选时是否调用 LLM。 |
| `ai_timeout_seconds` | `60` | LLM 超时秒数，超时直接放行。 |
| `min_confidence` | `0.75` | AI 最低置信度，低于该值按 AI 失败放行。 |
| `notify` | `true` | 是否发送 MP 原生通知。 |

> 0.9.0 起移除 `normalize_before_online` 与全部 `enrich_*` 配置：
> 艺人名清洗已并入规范名解析，元数据补全能力整体删除。

---

## 判定规则（目录级，不递归子目录）

判定对象是当前文件所在目录内的全部音频文件
（`.flac/.mp3/.m4a/.ogg/.opus/.wav/...`）。

- **封面**：任一音频有内嵌封面，或目录内有 `cover/folder/front.jpg|png|webp`。
- **元数据**：每个音频有 `title/album/track`；专辑级有 `album/album_artist/年份`。
  年份必须来自标签，目录名年份只作辅助。
- **多碟目录**（存在 `CD1/Disc1/碟1` 子目录，或标签出现 ≥2 个碟号）：
  任一文件缺 `disc` 或全部缺 `total_discs` 即不通过。单碟目录不要求 `disc`。
- 目录里至少一个音频带艺人字段；缺艺人只记录，不做脚本判断、不查 MusicBrainz。

判定缓存键为「规则版本 + 目录路径 + 文件摘要」，规则版本变化后旧缓存失效。

---

## 专辑艺术家规范名解析与系统别名库

模块：`artist_names.py`（依赖可注入，离线可测）。

### 1. 取专辑艺术家 `resolve_album_artist(gate)`

1. 优先 `gate.album_artist`；
2. 缺失时取目录内所有曲目 `artists` 的共识：去空、归一后只有唯一一人时采用；
3. 多人 / 群星（`Various Artists`/`VA`/`群星`/`众艺人`）返回 `None`。

### 2. 解析规范名 `resolve_canonical(name, repo, mb_lookup)`

1. **系统别名库**：`repo.find_by_alias_key(music_artist_alias_key(name))`；
   `canonical_name` 唯一 → 直接采用，别名取全部 `alias_name`；
2. **MusicBrainz**：候选的 `name` 或 `aliases` 归一后与输入整名相等，且命中
   的 `media_id` 唯一 → 采用，并尽力 `repo.save_artist(...)` 回写别名库
   （失败只记 debug，绝不影响整理）；
3. **本地清洗**：用 `normalize.clean_artists` 去掉括号注解/统一分隔符；
   清洗后仍为空则返回 `None`。

结果（含 `None`）进程内缓存，上限 2000，满则整体清空。
只有单曲豁免目录才不解析规范名；解析失败退回纯专辑名搜索。

---

## 候选检索与排序

1. 首轮查询词（`ai.search_queries`，上限 5）：
   - 有规范艺人时**第一个**是 `"{album} {artist}"`；
   - 随后是专辑名、括号内外名、繁简变体；
   - 单曲再补曲名。
2. 宿主 `MediaChain().search_music` 与 MusicBrainz WS 都会先跑带艺人的查询词；
   MB WS 对前两个查询使用 `releasegroup:"X" AND artist:"Y"`，后续退回纯专辑名。
3. 补详情（曲目数/总时长）后：
   - 先按 `artist_affiliated` 把艺人匹配的候选排前
     （别名池 = 规范名 + 系统库别名 + MusicBrainz 别名）；
   - 同组内按标题相关度排序；
   - 最后截断为 8 个，避免同名垃圾占满名额。

---

## AI 清洗触发条件

**不是**「首轮 0 候选」，而是「**预校验后 0 个可用候选**」：

1. 候选收集 + 补详情完成；
2. 用 `validate_candidate`（曲目数 / 总时长 / 艺人归属）做一次预校验；
3. 若没有任何候选通过，且 MusicBrainz 未标记不可用：
   - 日志 INFO：`AI 清洗触发：预校验 0 个可用候选`；
   - 调 LLM 只做命名清洗，输出「专辑名 + 艺人名」（debug 保留清洗结果）；
   - 用清洗结果再检索（含 MB WS 带艺人查询）→ 补详情 → 再预校验一次；
   - **只做一次，不循环**。
4. 清洗后仍无可用候选才返回「没有通过预校验的 MusicBrainz 候选」并放行。

---

## AI 阶段

1. 唯一候选校验通过 → 直接采用，不调 LLM。
2. 多候选 → 本地同口径打分；最高分 ≥75 且领先 ≥20 → 直接采用。
3. 否则交 LLM，只允许从候选里选 `release_group_id`，不得编造；
   候选附 aliases，选中时须在 `reason` 说明命中的别名。
4. AI 超时 / 异常 / 返回不可解析 / 置信度不足 / 校验不通过 → 不提供身份。

候选校验（任一不满足即淘汰）：

- 单曲目录要求候选恰为 1 首；专辑要求曲目数差 ≤1；
- 总时长：单曲差 ≤3s；专辑差 ≤10%（宿主 `MUSIC_TRACK_MATCH` 忽略时长时跳过）；
- 艺人归属：候选主名/别名与目录艺人整名归一后有交集（禁止子串包含）。

---

## 钩子回写与安全边界

- 只回写 `release_group_id`、`source`，以及 `mediainfo` 专辑级字段包
  （album / album_artist / artists / year / album_type / media_source / media_id 等）。
- 逐曲对位、详情、封面下载仍由宿主完成；宿主对位失败时静默回落。
- 任何异常都被捕获，只记日志/判定记录，绝不让 MP 崩溃。
- 不安装 monkeypatch，不修改源文件，`dry_run` 下不产生任何身份。

---

## 插件页面

- 运行状态：插件启用、**模式**（「钩子模式（已启用）」/「宿主缺少事件（未启用）」）、
  dry-run、AI 配置；
- 最近 20 条判定记录（时间、目录、动作、详情）；
- 统计卡片：**放行 / 拦截 / 直采 / AI采集 / AI失败 / 钩子身份 / 钩子未命中**。
  - 钩子身份：`adopt_reason` 为「唯一候选」或「分数领先」计入直采，否则计入 AI采集；
  - 钩子未命中：原因包含「AI 超时 / AI 失败 / 不可解析」时同时计入 AI失败。

---

## 排错

| 现象 | 排查方向 |
| --- | --- |
| 模式显示「宿主缺少事件（未启用）」 | 宿主版本不提供 `MusicIdentityResolve`；升级 MP。 |
| 日志没有「钩子模式已启用」 | 检查 `enabled` 与启动日志里的注册异常。 |
| 一直「放行」但目录明显有问题 | 先确认 `dry_run`；再看最近记录里的判定详情。 |
| AI 总是失败 | 检查 MP 的 LLM 配置、网络/代理；看通知或日志里的原因。 |
| 有同名垃圾专辑 | 确认目录不是单曲豁免，日志应出现带艺人的首轮查询。 |

---

## 本地验证

```bash
python3 -m unittest tests.test_musictagguard -v
python3 -m py_compile plugins.v3/musictagguard/*.py
```

目录 dry-run（不调用 AI，不修改文件；需要 `mutagen`，可在 MP 容器内执行）：

```bash
python3 tools/gate_dryrun.py "/path/to/album"
python3 tools/gate_dryrun.py "/path/to/album" --offline
```
