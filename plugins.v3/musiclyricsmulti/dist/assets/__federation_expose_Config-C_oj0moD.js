import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc, n as normalizeConfig, C as ConfigForm } from './ConfigForm-p-kECB2q.js';

const {createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,resolveComponent:_resolveComponent,createVNode:_createVNode,withCtx:_withCtx,withModifiers:_withModifiers,openBlock:_openBlock,createElementBlock:_createElementBlock} = await importShared('vue');


const _hoisted_1 = { class: "mlm-config" };
const _hoisted_2 = { class: "d-flex align-center justify-space-between mb-2" };
const _hoisted_3 = { class: "d-flex justify-end mt-2" };

const {onMounted,ref} = await importShared('vue');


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

const formModel = ref(normalizeConfig(props.initialConfig));
const saving = ref(false);

onMounted(() => {
  emit('layout', { maxWidth: '56rem' });
});

/** 宿主配置弹窗走标准 save 事件，由宿主写配置并重新加载插件。 */
function submit() {
  saving.value = true;
  emit('save', { ...(props.initialConfig || {}), ...normalizeConfig(formModel.value) });
  saving.value = false;
}

return (_ctx, _cache) => {
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VForm = _resolveComponent("VForm");

  return (_openBlock(), _createElementBlock("div", _hoisted_1, [
    _createElementVNode("div", _hoisted_2, [
      _cache[3] || (_cache[3] = _createElementVNode("div", { class: "text-subtitle-1" }, [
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
        _createVNode(ConfigForm, {
          modelValue: formModel.value,
          "onUpdate:modelValue": _cache[1] || (_cache[1] = $event => ((formModel).value = $event)),
          saving: saving.value
        }, null, 8, ["modelValue", "saving"]),
        _createElementVNode("div", _hoisted_3, [
          _createVNode(_component_VBtn, {
            variant: "text",
            class: "mr-2",
            onClick: _cache[2] || (_cache[2] = $event => (emit('close')))
          }, {
            default: _withCtx(() => [...(_cache[4] || (_cache[4] = [
              _createTextVNode("取消", -1)
            ]))]),
            _: 1
          }),
          _createVNode(_component_VBtn, {
            color: "primary",
            type: "submit",
            loading: saving.value
          }, {
            default: _withCtx(() => [...(_cache[5] || (_cache[5] = [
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
const Config = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-b5288f03"]]);

export { Config as default };
