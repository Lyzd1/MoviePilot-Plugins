import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc, n as normalizeConfig } from './_plugin-vue_export-helper-CAETV2nn.js';

const {createTextVNode:_createTextVNode$1,resolveComponent:_resolveComponent$1,withCtx:_withCtx$1,createVNode:_createVNode$1,openBlock:_openBlock$1,createElementBlock:_createElementBlock$1} = await importShared('vue');


const _hoisted_1$1 = { class: "mlm-config-form" };

const {reactive} = await importShared('vue');


const _sfc_main$1 = {
  __name: 'ConfigForm',
  props: {
  /** 外部初始配置：只在组件创建时读取一次，之后完全由本地草稿接管。 */
  initialConfig: { type: Object, default: () => ({}) },
  saving: { type: Boolean, default: false },
},
  setup(__props, { expose: __expose }) {

const props = __props;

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

/**
 * 本地草稿表单：创建时从 initialConfig 规范化一份快照，之后字段变更只改本地
 * reactive 对象，Vuetify 仅重渲染被改动的那一个字段，不向父组件发任何事件。
 * 取值统一走 defineExpose 的 snapshot()，避免双向 watch / emit 造成的整表重算。
 */
const form = reactive(normalizeConfig(props.initialConfig));

__expose({
  /** 返回一份规范化后的完整配置快照，供父组件保存时使用。 */
  snapshot: () => normalizeConfig(form),
});

return (_ctx, _cache) => {
  const _component_VAlert = _resolveComponent$1("VAlert");
  const _component_VSwitch = _resolveComponent$1("VSwitch");
  const _component_VCol = _resolveComponent$1("VCol");
  const _component_VRow = _resolveComponent$1("VRow");
  const _component_VSelect = _resolveComponent$1("VSelect");
  const _component_VTextField = _resolveComponent$1("VTextField");

  return (_openBlock$1(), _createElementBlock$1("div", _hoisted_1$1, [
    _createVNode$1(_component_VAlert, {
      type: "info",
      variant: "tonal",
      class: "mb-4",
      style: {"white-space":"pre-line"}
    }, {
      default: _withCtx$1(() => [...(_cache[7] || (_cache[7] = [
        _createTextVNode$1(" 聚合网易云、QQ 音乐、酷狗三个歌词源，逐源串行探测并向宿主提供歌词候选，不写入任何文件。 匹配要求标题命中且艺人对上（有艺人信息时），时长差超过 10 秒的候选直接淘汰。 ", -1)
      ]))]),
      _: 1
    }),
    _createVNode$1(_component_VRow, null, {
      default: _withCtx$1(() => [
        _createVNode$1(_component_VCol, { cols: "12" }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VSwitch, {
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
    _createVNode$1(_component_VRow, null, {
      default: _withCtx$1(() => [
        _createVNode$1(_component_VCol, { cols: "12" }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VSelect, {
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
    _createVNode$1(_component_VRow, null, {
      default: _withCtx$1(() => [
        _createVNode$1(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VSelect, {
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
        _createVNode$1(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VTextField, {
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
    _createVNode$1(_component_VRow, null, {
      default: _withCtx$1(() => [
        _createVNode$1(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VTextField, {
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
        _createVNode$1(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VTextField, {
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
    _createVNode$1(_component_VRow, null, {
      default: _withCtx$1(() => [
        _createVNode$1(_component_VCol, {
          cols: "12",
          md: "6"
        }, {
          default: _withCtx$1(() => [
            _createVNode$1(_component_VTextField, {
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
const ConfigForm = /*#__PURE__*/_export_sfc(_sfc_main$1, [['__scopeId',"data-v-ac0bcef6"]]);

const {createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,resolveComponent:_resolveComponent,createVNode:_createVNode,openBlock:_openBlock,createBlock:_createBlock,withCtx:_withCtx,withModifiers:_withModifiers,createElementBlock:_createElementBlock} = await importShared('vue');


const _hoisted_1 = { class: "mlm-config" };
const _hoisted_2 = { class: "d-flex align-center justify-space-between mb-2" };
const _hoisted_3 = { class: "d-flex justify-end mt-2" };

const {computed,onMounted,ref} = await importShared('vue');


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

const configFormRef = ref(null);
const saving = ref(false);

/** 宿主传入的初始配置指纹：变化时重建表单实例，确保草稿从新配置开始。 */
const configKey = computed(() => {
  try {
    return JSON.stringify(normalizeConfig(props.initialConfig))
  } catch (error) {
    return '1'
  }
});

onMounted(() => {
  emit('layout', { maxWidth: '56rem' });
});

/** 宿主配置弹窗走标准 save 事件，由宿主写配置并重新加载插件。 */
function submit() {
  saving.value = true;
  const snapshot = normalizeConfig(configFormRef.value?.snapshot() || props.initialConfig);
  emit('save', { ...(props.initialConfig || {}), ...snapshot });
  saving.value = false;
}

return (_ctx, _cache) => {
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VForm = _resolveComponent("VForm");

  return (_openBlock(), _createElementBlock("div", _hoisted_1, [
    _createElementVNode("div", _hoisted_2, [
      _cache[2] || (_cache[2] = _createElementVNode("div", { class: "text-subtitle-1" }, [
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
    _createVNode(_component_VForm, {
      onSubmit: _withModifiers(submit, ["prevent"])
    }, {
      default: _withCtx(() => [
        (_openBlock(), _createBlock(ConfigForm, {
          key: configKey.value,
          ref_key: "configFormRef",
          ref: configFormRef,
          "initial-config": __props.initialConfig,
          saving: saving.value
        }, null, 8, ["initial-config", "saving"])),
        _createElementVNode("div", _hoisted_3, [
          _createVNode(_component_VBtn, {
            variant: "text",
            class: "mr-2",
            onClick: _cache[1] || (_cache[1] = $event => (emit('close')))
          }, {
            default: _withCtx(() => [...(_cache[3] || (_cache[3] = [
              _createTextVNode("取消", -1)
            ]))]),
            _: 1
          }),
          _createVNode(_component_VBtn, {
            color: "primary",
            type: "submit",
            loading: saving.value
          }, {
            default: _withCtx(() => [...(_cache[4] || (_cache[4] = [
              _createTextVNode("保存", -1)
            ]))]),
            _: 1
          }, 8, ["loading"])
        ])
      ]),
      _: 1
    })
  ]))
}
}

};
const Config = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-af18dc86"]]);

export { Config as default };
