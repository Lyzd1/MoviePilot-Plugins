import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc, n as normalizeConfig, C as ConfigForm } from './ConfigForm-DrO9OW8N.js';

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
