/** 多源歌词联邦界面（艺人别名库）使用的公共工具。 */

/** 统一提取宿主 API 客户端与标准响应模型中的业务数据。 */
function unwrapResponse(response) {
  if (response && Object.prototype.hasOwnProperty.call(response, 'success')) {
    if (response.success === false) throw new Error(response.message || '操作失败')
    return response.data !== undefined ? response.data : response
  }
  return response?.data ?? response
}

/** 插件配置默认值（与后端 __init__.py 的默认配置保持一致）。 */
const CONFIG_DEFAULTS = Object.freeze({
  enabled: true,
  enabled_sources: ['netease', 'qqmusic', 'kugou'],
  translation_mode: 'merge',
  request_interval: 0.3,
  timeout: 8,
  max_candidates: 4,
  mb_query_budget: 30,
});

/** 可选的歌词源与翻译模式，用于校验历史配置。 */
const SOURCE_VALUES = ['netease', 'qqmusic', 'kugou'];
const TRANSLATION_VALUES = ['merge', 'two_lines', 'original_only'];

/** 数字字段：空值回落默认值，其余转 Number，非法值同样回落。 */
function toNumber(value, fallback) {
  if (value === '' || value === null || value === undefined) return fallback
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback
}

/** 布尔字段兼容字符串形式的历史配置。 */
function toBoolean(value, fallback) {
  if (typeof value === 'string') {
    return !['', 'false', '0', 'no'].includes(value.trim().toLowerCase())
  }
  if (value === undefined || value === null) return fallback
  return value !== false
}

/**
 * 把任意历史配置规范化为完整配置对象：
 * 缺失/非法字段回落默认值，数字字段统一转 Number，enabled_sources 过滤未知源。
 */
function normalizeConfig(config = {}) {
  const source = config && typeof config === 'object' ? config : {};
  const sources = Array.isArray(source.enabled_sources)
    ? source.enabled_sources.filter(item => SOURCE_VALUES.includes(item))
    : [];
  return {
    enabled: toBoolean(source.enabled, CONFIG_DEFAULTS.enabled),
    enabled_sources: sources.length ? sources : [...CONFIG_DEFAULTS.enabled_sources],
    translation_mode: TRANSLATION_VALUES.includes(source.translation_mode)
      ? source.translation_mode
      : CONFIG_DEFAULTS.translation_mode,
    request_interval: toNumber(source.request_interval, CONFIG_DEFAULTS.request_interval),
    timeout: toNumber(source.timeout, CONFIG_DEFAULTS.timeout),
    max_candidates: toNumber(source.max_candidates, CONFIG_DEFAULTS.max_candidates),
    mb_query_budget: toNumber(source.mb_query_budget, CONFIG_DEFAULTS.mb_query_budget),
  }
}

/** 别名来源的展示文案与主题色。 */
const SOURCE_META = {
  manual: { label: '手工', color: 'primary' },
  mp: { label: '刮削', color: 'info' },
  musicbrainz: { label: '自动采集', color: 'success' },
};

/** 返回来源对应的展示元信息，未知来源兜底为灰色。 */
function sourceMeta(source) {
  return SOURCE_META[source] || { label: source || '未知', color: 'secondary' }
}

/**
 * 把后端返回的时间换算为本地时间。
 * 支持秒级时间戳（别名库统一存秒）、毫秒时间戳与 ISO/日期字符串。
 */
function formatTimestamp(value) {
  if (value === null || value === undefined || value === '') return '暂无'
  let date;
  if (typeof value === 'number' || /^\d+$/.test(String(value))) {
    const number = Number(value);
    date = new Date(number < 1e12 ? number * 1000 : number);
  } else {
    date = new Date(String(value).replace(' ', 'T'));
  }
  if (Number.isNaN(date.getTime())) return String(value)
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date)
}

/**
 * 把一条艺人记录展开为「别名 + 来源 + 添加时间」列表。
 * 优先使用后端新增的 alias_entries；旧数据只有字符串别名时降级展示。
 */
function aliasEntries(record) {
  const entries = Array.isArray(record?.alias_entries) ? record.alias_entries : null;
  if (entries) {
    return entries
      .filter(entry => entry && entry.value)
      .map(entry => ({
        value: String(entry.value),
        source: String(entry.source || ''),
        added_at: entry.added_at ?? null,
      }))
  }
  return (record?.aliases || []).map(value => ({
    value: String(value),
    source: '',
    added_at: null,
  }))
}

/** 统计整张表里各来源的别名数量。 */
function countAliasSources(records = []) {
  const result = { total: 0, musicbrainz: 0, manual: 0, mp: 0 };
  records.forEach(record => {
    aliasEntries(record).forEach(entry => {
      result.total += 1;
      if (entry.source in result) result[entry.source] += 1;
    });
  });
  return result
}

/** 表格里截取别名预览：返回前 n 个与剩余数量。 */
function aliasPreview(record, limit = 3) {
  const names = aliasEntries(record).map(entry => entry.value);
  return {
    shown: names.slice(0, limit),
    more: Math.max(0, names.length - limit),
  }
}

/** 规范化命中统计，避免后端缺字段时模板报错。 */
function normalizeStats(stats) {
  const source = stats && typeof stats === 'object' ? stats : {};
  return {
    queries: Number(source.queries || 0),
    artist_hits: Number(source.artist_hits || 0),
    artist_misses: Number(source.artist_misses || 0),
    last_seen_at: source.last_seen_at ?? null,
  }
}

const _export_sfc = (sfc, props) => {
  const target = sfc.__vccOpts || sfc;
  for (const [key, val] of props) {
    target[key] = val;
  }
  return target;
};

export { _export_sfc as _, aliasEntries as a, normalizeStats as b, countAliasSources as c, aliasPreview as d, formatTimestamp as f, normalizeConfig as n, sourceMeta as s, unwrapResponse as u };
