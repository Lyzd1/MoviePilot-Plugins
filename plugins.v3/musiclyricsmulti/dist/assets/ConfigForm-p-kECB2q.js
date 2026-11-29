import { importShared } from './__federation_fn_import-JrT3xvdd.js';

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

const {createTextVNode:_createTextVNode,resolveComponent:_resolveComponent,withCtx:_withCtx,createVNode:_createVNode,openBlock:_openBlock,createElementBlock:_createElementBlock} = await importShared('vue');


const _hoisted_1 = { class: "mlm-config-form" };

const {reactive,watch} = await importShared('vue');


const _sfc_main = {
  __name: 'ConfigForm',
  props: {
  modelValue: { type: Object, default: () => ({}) },
  saving: { type: Boolean, default: false },
},
  emits: ['update:modelValue'],
  setup(__props, { emit: __emit }) {

const props = __props;

const emit = __emit;

const sourceOptions = [
  { title: '网易云音乐', value: 'netease' },
  { title: 'QQ 音乐', value: 'qqmusic' },
  { title: '酷狗音乐', value: 'kugou' },
];

const translationOptions = [
  { title: '合并为一行', value: 'merge' },
  { title: '同一时间戳两行', value: 'two_lines' },
  { title: '仅原文', value: 'original_only' },
];

/** 本地表单：始终是规范化后的完整配置。 */
const form = reactive(normalizeConfig(props.modelValue));

/** 最近一次对外发出的对象，用于区分「自己的回写」和「外部的重新赋值」。 */
let lastEmitted = null;

// 外部传入新配置（例如打开设置对话框时拉到的值）时同步到本地表单。
watch(
  () => props.modelValue,
  value => {
    if (value === lastEmitted) return
    Object.assign(form, normalizeConfig(value));
  },
);

// 任意字段变化都对外发出完整配置，父组件用 v-model 接收。
watch(
  form,
  () => {
    const payload = normalizeConfig(form);
    lastEmitted = payload;
    emit('update:modelValue', payload);
  },
  { deep: true },
);

return (_ctx, _cache) => {
  const _component_VAlert = _resolveComponent("VAlert");
  const _component_VSwitch = _resolveComponent("VSwitch");
  const _component_VCol = _resolveComponent("VCol");
  const _component_VRow = _resolveComponent("VRow");
  const _component_VSelect = _resolveComponent("VSelect");
  const _component_VTextField = _resolveComponent("VTextField");

  return (_openBlock(), _createElementBlock("div", _hoisted_1, [
    _createVNode(_component_VAlert, {
      type: "info",
      variant: "tonal",
      class: "mb-4",
      style: {"white-space":"pre-line"}
    }, {
      default: _withCtx(() => [...(_cache[7] || (_cache[7] = [
        _createTextVNode(" 聚合网易云、QQ 音乐、酷狗三个歌词源，逐源串行探测并向宿主提供歌词候选，不写入任何文件。 匹配要求标题命中且艺人对上（有艺人信息时），时长差超过 10 秒的候选直接淘汰。 ", -1)
      ]))]),
      _: 1
    }),
    _createVNode(_component_VRow, null, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, { cols: "12" }, {
          default: _withCtx(() => [
            _createVNode(_component_VSwitch, {
              modelValue: form.enabled,
              "onUpdate:modelValue": _cache[0] || (_cache[0] = $event => ((form.enabled) = $event)),
              label: "启用插件",
              hint: "总开关",
              "persistent-hint": "",
              color: "primary",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        })
      ]),
      _: 1
    }),
    _createVNode(_component_VRow, null, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, { cols: "12" }, {
          default: _withCtx(() => [
            _createVNode(_component_VSelect, {
              modelValue: form.enabled_sources,
              "onUpdate:modelValue": _cache[1] || (_cache[1] = $event => ((form.enabled_sources) = $event)),
              items: sourceOptions,
              label: "启用的歌词源",
              multiple: "",
              chips: "",
              hint: "三源逐首串行探测；单源失败不影响其它源",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        })
      ]),
      _: 1
    }),
    _createVNode(_component_VRow, null, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VSelect, {
              modelValue: form.translation_mode,
              "onUpdate:modelValue": _cache[2] || (_cache[2] = $event => ((form.translation_mode) = $event)),
              items: translationOptions,
              label: "翻译模式",
              hint: "仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        }),
        _createVNode(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VTextField, {
              modelValue: form.request_interval,
              "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((form.request_interval) = $event)),
              label: "请求间隔（秒）",
              type: "number",
              step: "0.1",
              placeholder: "0.3",
              variant: "outlined",
              hint: "同一域名相邻请求的最小间隔",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        })
      ]),
      _: 1
    }),
    _createVNode(_component_VRow, null, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VTextField, {
              modelValue: form.timeout,
              "onUpdate:modelValue": _cache[4] || (_cache[4] = $event => ((form.timeout) = $event)),
              label: "请求超时（秒）",
              type: "number",
              placeholder: "8",
              variant: "outlined",
              hint: "单首总预算固定 25 秒",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        }),
        _createVNode(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VTextField, {
              modelValue: form.max_candidates,
              "onUpdate:modelValue": _cache[5] || (_cache[5] = $event => ((form.max_candidates) = $event)),
              label: "最多候选数",
              type: "number",
              placeholder: "4",
              variant: "outlined",
              hint: "每个源最多一条，超出时按匹配分截断",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        })
      ]),
      _: 1
    }),
    _createVNode(_component_VRow, null, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VTextField, {
              modelValue: form.mb_query_budget,
              "onUpdate:modelValue": _cache[6] || (_cache[6] = $event => ((form.mb_query_budget) = $event)),
              label: "MusicBrainz 每小时查询上限",
              type: "number",
              placeholder: "30",
              variant: "outlined",
              hint: "进程级预算，0 表示关闭自动采集",
              "persistent-hint": "",
              disabled: __props.saving
            }, null, 8, ["modelValue", "disabled"])
          ]),
          _: 1
        })
      ]),
      _: 1
    })
  ]))
}
}

};
const ConfigForm = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-f3210fe1"]]);

export { ConfigForm as C, _export_sfc as _, aliasEntries as a, normalizeStats as b, countAliasSources as c, aliasPreview as d, formatTimestamp as f, normalizeConfig as n, sourceMeta as s, unwrapResponse as u };
