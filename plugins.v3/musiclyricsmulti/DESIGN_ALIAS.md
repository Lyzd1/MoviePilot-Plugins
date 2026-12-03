# MusicLyricsMulti 艺人别名库改造设计（v1.3.0）

## 背景与真实故障
YUQI /《二十七 (27)》(2026) 6 首全部「三源均无歌词」。
实测（用插件自身 `_search` + `score_candidate`）：
- 网易云：候选 `快乐` / 艺人「宋雨琦」/ 专辑「二十七 (27)」→ 标题命中 45，艺人 0 → eligible=False（艺人未命中）
- 酷狗：候选 `快乐` / 艺人「宋雨琦 (YUQI)」→ 标题命中 45，艺人 0 → 同因淘汰（艺人归一化把括号整段删了，别名被吃掉）
- QQ：0 条
根因：文件/MB 侧艺人名是 `YUQI`，站点侧登记成中文名「宋雨琦」。标题与专辑都能对上，只差艺人名字池。

MP 侧事实（已核实，不要改）：
- MetaMusic / MusicInfo 都有 `artist_aliases: list[str]` 字段（app/schemas/music.py），MusicBrainz / TheAudioDB 识别时会 enrich；走 local_tags 快速通道时为空
- MB 上该艺人主名 = `YUQI`，aliases = `宋雨琦`(zh, legal, primary) / `우기`(ko, artist, primary) / `Yuqi`
- MP 写标签/NFO 只取主名，别名不落盘 → 用户要求**保持标签为 YUQI**，只在插件侧解决

## 目标
1. 匹配时把「艺人的其他合法写法」纳入艺人命中判断，标题仍必须命中（**绝不放宽**成"标题+专辑+时长对上就接受"，那是 1.2.3 被回退的规则）
2. 别名库自动采集 + 手工维护，自动采集结果**落库并展示在前端面板**
3. 前端每个艺人可点击进入详情，增 / 删 / 改别名

## 数据模型
存储：插件 data，`self.get_data("artist_aliases")` / `self.save_data("artist_aliases", store)`

```json
{
  "YUQI": {
    "mb_artist_id": "e7385b1f-6356-45e0-ae5e-f690f19ec508",
    "updated_at": 1764403000,
    "mb_checked_at": 1764403000,
    "aliases": [
      {"value": "宋雨琦", "source": "musicbrainz", "added_at": 1764403000},
      {"value": "우기", "source": "musicbrainz", "added_at": 1764403000},
      {"value": "雨琦", "source": "manual", "added_at": 1764403000}
    ],
    "stats": {"queries": 0, "artist_hits": 0, "artist_misses": 0, "last_seen_at": 1764403000}
  }
}
```
约束：
- key 为主名（normalize 后去重不易读，保留原样 key；查找时按 normalize 比较）
- 同一 value 归一化后去重；`source` 优先级 manual > mp > musicbrainz（同 value 冲突时保留高优先级并记录）
- 所有写操作加 `threading.Lock`，读-改-写一次性完成，避免并发覆盖

## 别名来源与合并顺序（每次构建查询时）
1. `manual`：data 中 source=manual 的条目
2. `mp`：`getattr(music, "artist_aliases", [])`（本次刮削对象自带的，不落库）
3. `musicbrainz`：data 中 source=musicbrainz 的条目（历史自动采集）
并在需要时触发一次自动采集（见下）

## 自动采集（MusicBrainz）
- 仅在「该艺人在库中不存在」或「存在但 mb_checked_at 超过 7 天」或「本次匹配因艺人未命中失败」时触发
- 请求：`GET https://musicbrainz.org/ws/2/artist?query=artist:"<name>"&fmt=json&limit=5`（UA 带插件标识）
- 选取规则：候选 score 最高，且其 name 或 aliases 中至少一项与查询艺人名 normalize 后相等/互相包含；否则视为不确定，不落库（记录日志）
- 抓该候选的 aliases（全部 name，去重、去掉与主名相同者）落库，source=musicbrainz，写 mb_artist_id / mb_checked_at
- 预算：每次插件进程每小时最多 N 次 MB 查询（N=30，可配），单次超时 5s；失败静默，不阻断歌词流程
- 结果同步写入 data，前端面板立即可见

## 匹配侧改造（match.py）
- `LyricsQuery` 增加 `artist_aliases: tuple[str, ...] = ()` 与 `all_artist_names` 属性（artists + aliases，按 normalize 去重，保持顺序，主名在前）
- `score_candidate`：`expected_artists` 改用 `all_artist_names`
  - 命中任意一个 → 30 分
  - 「全中 bonus +5」改为：`artists`（主名列表）中每个都有命中时才给（别名命中算命中）
- 新增 `normalize_artist(value) -> set[str]`：**不做**括号版本剔除，而是保留括号内内容并拆分
  `宋雨琦 (YUQI)` → {`宋雨琦`, `yuqi`}；`우기 ((여자)아이들)` → {`우기`, `여자아이들`}
  艺人比对时用集合交集判断（任一相等/包含即命中）
- 标题归一化逻辑（`normalize_text` 的括号剔除）**保持不变**
- 时长 >10s 淘汰、版本标记扣分等规则不动

## 插件侧改造（__init__.py）
- `_build_query`：合并别名 → `LyricsQuery(..., artist_aliases=...)`
- `music_lyrics_candidates`：匹配结束后，若所有候选都因「艺人未命中」被淘汰，则触发一次 MB 采集（受预算/缓存约束）并**重试一次**匹配（单次重试，不递归）
- 统计：每首歌更新 stats（queries/artist_hits/artist_misses/last_seen_at）
- 缓存 key 增加别名集合指纹，避免手工改别名后仍命中旧缓存

## API（get_api）
均 `auth: "bear"`，返回标准结构：
- `GET /aliases` → `{"artists": [{artist, alias_count, aliases:[..], sources:[..], mb_artist_id, updated_at, stats}]}`
- `GET /alias?artist=Yuqi` → 单条详情
- `POST /alias/add` body/query `{artist, alias}` → 新增（source=manual）
- `POST /alias/update` `{artist, old_alias, new_alias}` → 改（保留来源，标 manual）
- `POST /alias/delete` `{artist, alias}` → 删单个别名
- `POST /alias/refresh` `{artist}` → 强制重新从 MB 采集并落库（返回新增/变更数量）
- `POST /artist/delete` `{artist}` → 删除整条艺人记录
- 所有写接口需校验 artist 已存在（add 时可自动创建）

## 前端（vue federation）
- 复用同仓库 `plugins.v3/getmissingepisodes` 的工程脚手架：
  `package.json`（vue 3.5 / vuetify 3.7 / vite 5 / @originjs/vite-plugin-federation 1.4）、`vite.config.js`、`index.html`、`src/main.js`
- federation name 用 `MusicLyricsMulti`；exposes `./Page`（详情页）与 `./Config`（可选，若保留原表单则不做 Config）
- `get_render_mode()`：`dist/assets/remoteEntry.js` 存在 → `("vue", "dist/assets")`，否则回退 `("vuetify", None)`（不得因为缺 dist 导致插件无法渲染）
- 页面结构：
  1. 顶部：搜索框 + 「全量刷新 MusicBrainz」按钮 + 统计（艺人数 / 别名总数 / 自动采集数）
  2. 主表格：艺人名（可点击）/ 别名数 / 别名预览 chips / 来源标签 / 更新时间 / 命中去重次数
  3. 点击行 → 详情视图（同页面内切换，带返回按钮）：
     - 艺人主名 + MB ID（若有）
     - 别名 chips，每个 chip 支持编辑与删除
     - 添加别名输入框 + 按钮
     - 「从 MusicBrainz 刷新」/「删除该艺人」按钮
     - 命中统计
- 打包产物 `dist/` 提交进仓库（`minify: false`，与 getmissingepisodes 一致）

## 版本与发布
- `__init__.py` `plugin_version = "1.3.0"`
- 根 `package.v3.json` 中 `MusicLyricsMulti` 的 version 改 1.3.0，history 追加一条说明
- 发布流程（由 Hermes 执行，不要自行 push）：commit → push → MCP `plugin.source.install`（repo_url + force）→ 核对实例版本

## 验收测试（必须真实跑通）
1. 单元/脚本：构造 `LyricsQuery(title="快乐 (Sadness)", artists=("YUQI",), album="二十七 (27)", artist_aliases=("宋雨琦","우기"))`，断言网易/酷狗候选 eligible=True 且分数 ≥85
2. 反例：`artists=("YUQI",)` 无别名时仍 eligible=False（保持严格）
3. 反例：同名不同歌手的候选（如 `快乐` by deca joins）在加入别名后仍 eligible=False
4. `宋雨琦 (YUQI)` 归一化能同时产出两个可匹配名
5. MB 采集：对 `YUQI` 实跑一次，断言落库别名包含「宋雨琦」「우기」，并第二次调用命中缓存不再发请求
6. 前端 `npm ci && npm run build` 产物含 `dist/assets/remoteEntry.js`


## 三层匹配（v1.5.0 起）

| 层 | 触发 | 检索 | 判定 | 分数 |
|---|---|---|---|---|
| L1 严格单曲 | 每次都走 | 歌名（仅括号变体）+ 主艺人，**不带任何别名** | 标题命中 + 艺人命中 + 时长/专辑加分 | 90~100 |
| L2 专辑 | L1 没命中，或命中的不是双语 | 专辑名+艺人（含别名）搜专辑 → 曲目表 | 碟号+曲序为主键，时长 ≤2s 复核；无曲序时要求时长唯一命中 | 80 |
| L3 别名 | L1+L2 都没有结果 | 同上，但歌名带 `title_aliases`、艺人带 `artist_aliases` | 时长兜底也接受艺人别名（YUQI ↔ 宋雨琦） | 75~85 |

- 专辑层只补「当前这一首」，由宿主按曲目写 `.lrc`；插件不写文件。
- 顺序是「严格单曲 → 专辑 → 别名」：专辑用的曲序/时长/曲目数三重校验比别名模糊匹配更可靠，因此先于别名；严格单曲命中但不是双语时，专辑候选会以双语优先规则参与排序。
- 站点接口（实测于《二十七 (27)》6 首，时长逐首一致）：
  - 网易云：`/api/search/get/web?type=10` + `/api/v1/album/{id}`
  - QQ：`client_search_cp?t=8` + `fcg_v8_album_info_cp.fcg?albummid=`
  - 酷狗：`mobiles.kugou.com/api/v3/search/album` + `/api/v3/album/song?albumid=`（**老域名 mobilecdn/msearchcdn 已不可用**）
- 专辑准入：艺人对上 + 曲目数等于 `total_tracks`（宿主提供时）+ 专辑名兼容或曲目数精确，三者至少两项；版本不符（曲目数/时长对不上）直接放弃。
- 同一专辑出现时长相同的两首（如 182s/182s）时，必须靠曲序区分；曲序和唯一时长都没有就返回空，宁缺勿错。
- 曲目表按 `(专辑名, 艺人, 曲目数, 专辑别名)` 缓存 1 小时，整专只多 1 次搜索 + 1 次详情。
