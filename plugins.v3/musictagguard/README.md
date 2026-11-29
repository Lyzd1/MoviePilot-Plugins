# MusicTagGuard — 音乐标签闸门

在 MoviePilot 音乐整理过程中，「没有确定 MusicBrainz 身份、准备使用文件标签整理」时加一道准入闸门：

1. 对当前音频所在目录做**封面 / 元数据 / 艺人合规**判定；
2. 不合规则先**强制跳过 `local_tags`**，让宿主原生的专辑目录识别跑一次；
3. 原生识别仍无身份时，调用 MP 已配置的 LLM，从 MusicBrainz 候选里选择身份；
4. 只把身份写入**内存 meta/info**，不写、不移动、不删除任何音频文件；
5. AI 超时 / 异常 / 输出不可解析 / 校验不通过 → **一律放行**，执行原始 local_tags，不做任何修改。

> 版本：v0.1.0 · 作者：Lyzd1 · 标签：音乐

---

## 前置条件

- MoviePilot v3（本插件按 v3 的 `app.chain.transfer.music` 实现）。
- 插件目录内 `source.sha256` 记录了两个宿主函数的源码指纹：
  `_local_music_context` 与 `_recognize_music_batch_file`。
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

- 每个音频必须有 `title`、`album`、`track`（`disc` 缺省视为 1）；
- 专辑级必须有 `album` 或 `album_artist`；
- 专辑级必须有**标签里的** `year`。目录名年份只作为辅助信息，**不能单独满足**；
- 艺人：`album_artist` 或 `artists` 至少一个合规（见 C）。

### C. 艺人合规

- 含汉字（繁简均可）→ 合规，如 `優里`、`宋雨琦`；
- 含拉丁字母 → 合规，如 `Adele`、`YUQI (宋雨琦)`；
- **仅**由韩文 / 假名 / 西里尔字母组成 → 可疑；
- 可疑时调用一次 MusicBrainz 校验：用「艺人 + 专辑」搜索 release-group，
  存在同名发行组 → 合规（保护 `あいみょん` 这类纯假名正统艺人）；
- MusicBrainz 请求失败按「不合规」处理，然后进入 AI 阶段；整体不抛异常。

### 结果

- **全部满足** → 放行，调用宿主原始逻辑。
- **不满足** → 记录原因，返回 `None` 强制跳过 `local_tags`，让原生识别跑一次：
  - 原生识别获得 MusicBrainz 身份 → 保留原生结果；
  - 原生识别仍无身份 → 进入 AI 阶段。

判定缓存以「目录路径 + 目录内文件 `(name,size,mtime)` 摘要」为键，目录内容不变时一次整理只判定一次。

---

## AI 阶段

1. **候选**：优先 `MediaChain().search_music(query, limit=5)` 取前 5；
   失败则直接查 MusicBrainz Web Service 的 release-group。
   候选包含：release-group id、专辑名、艺人、年份、曲目数。
2. **LLM 调用**：`LLMHelper.get_llm()` + `ainvoke`，在独立线程中执行，
   用 `asyncio.wait_for` 控制超时。
3. **Prompt**：要求只输出 JSON，只能从候选里选 id，不得编造：
   ```json
   {"decision":"apply|none","release_group_id":"","artist":"","album_artist":"","album":"","year":0,"confidence":0.0,"reason":""}
   ```
4. **校验**：
   - `decision=apply` 且 rgid 在候选内，或在 MusicBrainz 查得到；
   - 曲目数差异 ≤ 1 **或** 总时长差 ≤ 10%；
   - `confidence ≥ min_confidence`。
   任一不满足 → 视为 `decision=none`。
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

## 通知（每目录每类事件最多一次）

1. 源码指纹不匹配，闸门未启用（仅在指纹变化时通知一次）；
2. 闸门不通过，已尝试识别 / AI（附缺失项）；
3. AI 已修正（C 或 A，附置信度与目标身份）；
4. AI 超时 / 失败，已放行（附原因）；
5. move 模式风险提示（确实执行了 AI 修正时）。

`dry_run` 下只发送第 2 类（标注「仅记录」），不发送 AI 相关通知。

---

## 插件页面

- 启用状态、源码指纹状态、dry-run / AI 配置；
- 最近 20 条判定记录（时间、目录、动作、详情）；
- 统计：放行 / 拦截 / AI 成功 / AI 失败。

---

## 源码指纹与升级

`source.sha256`：

```json
{
  "_local_music_context": "…",
  "_recognize_music_batch_file": "…"
}
```

MP 升级后如出现「MP 源码已变化，闸门未启用」：

1. 确认新版 `app/chain/transfer/music.py` 中两个函数的语义未变；
2. 重新生成指纹（在 MP 容器内执行）：
   ```bash
   python3 - <<'PY'
   import hashlib, inspect, json
   from app.chain.transfer import music
   out = {name: hashlib.sha256(inspect.getsource(getattr(music, name)).encode()).hexdigest()
          for name in ("_local_music_context", "_recognize_music_batch_file")}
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
| 韩文艺人被放行 | 该艺人的「艺人+专辑」在 MusicBrainz 有同名 release-group（按规格视为合规）。 |
| move 模式警告 | 仅提示做种目录风险；插件未移动或修改任何文件。 |

---

## 日志样例

指纹匹配、闸门启用：

```
【音乐标签闸门】闸门已启用 (源码指纹匹配)
```

目录判定不通过：

```
【音乐标签闸门】目录判定：/music/우기 - Radio → 不通过：缺少封面（…）；艺人脚本可疑且 MusicBrainz 未确认：우기 ((여자)아이들)
【音乐标签闸门】AI 候选 3 个：8f0c…, d82f…
```

AI 修正成功：

```
【音乐标签闸门】AI 已修正（C，置信度 0.88）：/music/xxx → d82ffce0-5c54-478e-879f-21bc8fc40b8f
```

AI 失败放行：

```
【音乐标签闸门】AI 超时（>30s），已放行：/music/xxx
```

指纹不匹配：

```
【音乐标签闸门】源码指纹校验失败：_local_music_context: 指纹不一致（期望 b563…，实际 1a2b…）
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
