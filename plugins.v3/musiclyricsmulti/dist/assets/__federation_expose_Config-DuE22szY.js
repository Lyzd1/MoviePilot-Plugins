import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc } from './_plugin-vue_export-helper-pcqpp-6-.js';

const {createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,resolveComponent:_resolveComponent,createVNode:_createVNode,withCtx:_withCtx,withModifiers:_withModifiers,openBlock:_openBlock,createElementBlock:_createElementBlock} = await importShared('vue');


const _hoisted_1 = { class: "mlm-config" };
const _hoisted_2 = { class: "d-flex align-center justify-space-between mb-2" };
const _hoisted_3 = { class: "d-flex justify-end mt-2" };

const {onMounted,reactive} = await importShared('vue');



const _sfc_main = {
  __name: 'Config',
  props: {
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
},
  emits: ['layout', 'close', 'save'],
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

const defaults = {
  enabled: true,
  enabled_sources: ['netease', 'qqmusic', 'kugou'],
  translation_mode: 'merge',
  request_interval: 0.3,
  timeout: 8,
  max_candidates: 4,
  mb_query_budget: 30,
};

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

const initial = props.initialConfig || {};

const form = reactive({
  enabled: toBoolean(initial.enabled, defaults.enabled),
  enabled_sources: Array.isArray(initial.enabled_sources) && initial.enabled_sources.length
    ? [...initial.enabled_sources]
    : [...defaults.enabled_sources],
  translation_mode: translationOptions.some(item => item.value === initial.translation_mode)
    ? initial.translation_mode
    : defaults.translation_mode,
  request_interval: toNumber(initial.request_interval, defaults.request_interval),
  timeout: toNumber(initial.timeout, defaults.timeout),
  max_candidates: toNumber(initial.max_candidates, defaults.max_candidates),
  mb_query_budget: toNumber(initial.mb_query_budget, defaults.mb_query_budget),
});

onMounted(() => {
  emit('layout', { maxWidth: '56rem' });
});

/** 宿主配置弹窗走标准 save 事件，由宿主写配置并重新加载插件。 */
function submit() {
  const payload = {
    enabled: Boolean(form.enabled),
    enabled_sources: Array.isArray(form.enabled_sources) ? [...form.enabled_sources] : [...defaults.enabled_sources],
    translation_mode: form.translation_mode || defaults.translation_mode,
    request_interval: toNumber(form.request_interval, defaults.request_interval),
    timeout: toNumber(form.timeout, defaults.timeout),
    max_candidates: toNumber(form.max_candidates, defaults.max_candidates),
    mb_query_budget: toNumber(form.mb_query_budget, defaults.mb_query_budget),
  };
  emit('save', { ...(props.initialConfig || {}), ...payload });
}

return (_ctx, _cache) => {
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VAlert = _resolveComponent("VAlert");
  const _component_VSwitch = _resolveComponent("VSwitch");
  const _component_VCol = _resolveComponent("VCol");
  const _component_VSelect = _resolveComponent("VSelect");
  const _component_VRow = _resolveComponent("VRow");
  const _component_VTextField = _resolveComponent("VTextField");
  const _component_VForm = _resolveComponent("VForm");

  return (_openBlock(), _createElementBlock("div", _hoisted_1, [
    _createElementVNode("div", _hoisted_2, [
      _cache[9] || (_cache[9] = _createElementVNode("div", { class: "text-subtitle-1" }, [
        _createTextVNode(" 多源歌词设置 "),
        _createElementVNode("span", { class: "text-caption mlm-muted ml-2" }, "保存后由系统写入配置并重新加载插件")
      ], -1)),
      _createVNode(_component_VBtn, {
        icon: "mdi-close",
        variant: "text",
        size: "small",
        title: "关闭",
        "aria-label": "关闭",
        onClick: _cache[0] || (_cache[0] = $event => (emit('close')))
      })
    ]),
    _createVNode(_component_VAlert, {
      type: "info",
      variant: "tonal",
      class: "mb-4",
      style: {"white-space":"pre-line"}
    }, {
      default: _withCtx(() => [...(_cache[10] || (_cache[10] = [
        _createTextVNode(" 聚合网易云、QQ 音乐、酷狗三个歌词源，逐源串行探测并向宿主提供歌词候选，不写入任何文件。 匹配要求标题命中且艺人对上（有艺人信息时），时长差超过 10 秒的候选直接淘汰。 ", -1)
      ]))]),
      _: 1
    }),
    _createVNode(_component_VForm, {
      onSubmit: _withModifiers(submit, ["prevent"])
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VRow, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCol, {
              cols: "12",
              md: "3"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VSwitch, {
                  modelValue: form.enabled,
                  "onUpdate:modelValue": _cache[1] || (_cache[1] = $event => ((form.enabled) = $event)),
                  label: "启用插件",
                  hint: "总开关",
                  "persistent-hint": "",
                  color: "primary"
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCol, {
              cols: "12",
              md: "9"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VSelect, {
                  modelValue: form.enabled_sources,
                  "onUpdate:modelValue": _cache[2] || (_cache[2] = $event => ((form.enabled_sources) = $event)),
                  items: sourceOptions,
                  label: "启用的歌词源",
                  multiple: "",
                  chips: "",
                  hint: "三源逐首串行探测；单源失败不影响其它源",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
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
              md: "4"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VSelect, {
                  modelValue: form.translation_mode,
                  "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((form.translation_mode) = $event)),
                  items: translationOptions,
                  label: "翻译模式",
                  hint: "仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCol, {
              cols: "12",
              md: "4"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: form.request_interval,
                  "onUpdate:modelValue": _cache[4] || (_cache[4] = $event => ((form.request_interval) = $event)),
                  label: "请求间隔（秒）",
                  type: "number",
                  step: "0.1",
                  placeholder: "0.3",
                  hint: "同一域名相邻请求的最小间隔",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCol, {
              cols: "12",
              md: "4"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: form.timeout,
                  "onUpdate:modelValue": _cache[5] || (_cache[5] = $event => ((form.timeout) = $event)),
                  label: "请求超时（秒）",
                  type: "number",
                  placeholder: "8",
                  hint: "单首总预算固定 25 秒",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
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
              md: "4"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: form.max_candidates,
                  "onUpdate:modelValue": _cache[6] || (_cache[6] = $event => ((form.max_candidates) = $event)),
                  label: "最多候选数",
                  type: "number",
                  placeholder: "4",
                  hint: "每个源最多一条，超出时按匹配分截断",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCol, {
              cols: "12",
              md: "4"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: form.mb_query_budget,
                  "onUpdate:modelValue": _cache[7] || (_cache[7] = $event => ((form.mb_query_budget) = $event)),
                  label: "MusicBrainz 每小时查询上限",
                  type: "number",
                  placeholder: "30",
                  hint: "进程级预算，0 表示关闭自动采集",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            })
          ]),
          _: 1
        }),
        _createElementVNode("div", _hoisted_3, [
          _createVNode(_component_VBtn, {
            variant: "text",
            class: "mr-2",
            onClick: _cache[8] || (_cache[8] = $event => (emit('close')))
          }, {
            default: _withCtx(() => [...(_cache[11] || (_cache[11] = [
              _createTextVNode("取消", -1)
            ]))]),
            _: 1
          }),
          _createVNode(_component_VBtn, {
            color: "primary",
            type: "submit"
          }, {
            default: _withCtx(() => [...(_cache[12] || (_cache[12] = [
              _createTextVNode("保存", -1)
            ]))]),
            _: 1
          })
        ])
      ]),
      _: 1
    })
  ]))
}
}

};
const Config = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-36959e66"]]);

export { Config as default };
