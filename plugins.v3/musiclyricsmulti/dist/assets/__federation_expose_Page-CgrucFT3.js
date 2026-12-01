import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc, c as countAliasSources, a as aliasEntries, s as sourceMeta, u as unwrapResponse } from './_plugin-vue_export-helper-CZl4s8_N.js';

const {resolveComponent:_resolveComponent,createVNode:_createVNode,createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,withCtx:_withCtx,openBlock:_openBlock,createBlock:_createBlock,createCommentVNode:_createCommentVNode,toDisplayString:_toDisplayString,createElementBlock:_createElementBlock,renderList:_renderList,Fragment:_Fragment,unref:_unref,withKeys:_withKeys,normalizeClass:_normalizeClass} = await importShared('vue');


const _hoisted_1 = { class: "mlm-header" };
const _hoisted_2 = { class: "mlm-header__title" };
const _hoisted_3 = { class: "mlm-header__actions" };
const _hoisted_4 = {
  key: 0,
  class: "text-caption mlm-muted d-block mt-1"
};
const _hoisted_5 = { class: "mlm-stat__value" };
const _hoisted_6 = { class: "mlm-stat__value" };
const _hoisted_7 = { class: "mlm-stat__value" };
const _hoisted_8 = { class: "mlm-stat__value" };
const _hoisted_9 = { class: "mlm-toolbar" };
const _hoisted_10 = { class: "text-body-2 mlm-muted" };
const _hoisted_11 = {
  key: 1,
  class: "mlm-empty"
};
const _hoisted_12 = {
  key: 0,
  class: "text-body-1 mlm-muted"
};
const _hoisted_13 = {
  key: 1,
  class: "text-body-1 mlm-muted"
};
const _hoisted_14 = { class: "text-caption" };
const _hoisted_15 = { class: "text-caption mlm-mbid-cell" };
const _hoisted_16 = {
  key: 1,
  class: "text-caption mlm-muted"
};
const _hoisted_17 = { class: "mlm-row-actions" };
const _hoisted_18 = { class: "ml-2" };
const _hoisted_19 = {
  key: 0,
  class: "text-body-2 mlm-muted py-4"
};
const _hoisted_20 = { class: "text-caption" };
const _hoisted_21 = { class: "text-caption" };
const _hoisted_22 = { class: "text-caption" };
const _hoisted_23 = { class: "text-caption" };
const _hoisted_24 = { class: "mlm-row-actions" };
const _hoisted_25 = { class: "text-caption mlm-muted mb-2" };

const {computed,onMounted,reactive,ref} = await importShared('vue');

const SOURCE_HINT =
  '数据来源：MoviePilot 原生音乐艺人别名库（PostgreSQL / musicartistalias）。' +
  '插件不会自动写入，只有在本页新增、修改、删除时才会保存。';


const _sfc_main = {
  __name: 'Page',
  props: {
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
  initialTab: { type: String, default: 'list' },
  compact: { type: Boolean, default: false },
  showClose: { type: Boolean, default: false },
},
  emits: ['action', 'close'],
  setup(__props, { emit: __emit }) {

const props = __props;

const emit = __emit;

const base = computed(() => `plugin/${props.pluginId}`);

/** 页面提示条文案：明确数据来源与“仅手工写入”。 */
const loading = ref(false);
const records = ref([]);
const keyword = ref('');
const sourceInfo = ref(null);

const snackbar = reactive({ show: false, text: '', color: 'success' });

/** 提示条统一入口。 */
function notify(text, color = 'success') {
  snackbar.text = text;
  snackbar.color = color;
  snackbar.show = true;
}

/** 顶部统计卡数据。 */
const overview = computed(() => {
  const counts = countAliasSources(records.value);
  return {
    artists: records.value.length,
    aliases: counts.total,
    auto: counts.musicbrainz,
    manual: counts.manual,
  }
});

/** 按规范名、别名或 MB ID 做前端本地过滤。 */
const filteredRecords = computed(() => {
  const text = String(keyword.value ?? '').trim().toLowerCase();
  if (!text) return records.value
  return records.value.filter(record => {
    if (String(record.artist || '').toLowerCase().includes(text)) return true
    if (String(record.mb_artist_id || '').toLowerCase().includes(text)) return true
    return aliasEntries(record).some(entry => entry.value.toLowerCase().includes(text))
  })
});

/**
 * 表格一行 = 一位艺人：别名不在这里摊平展示，只显示数量，
 * 点规范名进入详情弹窗才展开该艺人的全部别名。
 */
const tableRows = computed(() =>
  filteredRecords.value.map(record => ({
    record,
    count: aliasEntries(record).length,
    key: `${record.mb_artist_id || record.artist}`,
  })),
);

/* ------------------------------ 艺人详情 ------------------------------ */
const detailOpen = ref(false);
const detailArtist = ref('');

/** 详情弹窗始终从最新 records 派生，编辑/删除后自动同步。 */
const detailRecord = computed(
  () =>
    records.value.find(
      item =>
        (item.mb_artist_id && item.mb_artist_id === detailArtist.value) ||
        item.artist === detailArtist.value,
    ) || null,
);

const detailEntries = computed(() => (detailRecord.value ? aliasEntries(detailRecord.value) : []));

function openDetail(record) {
  detailArtist.value = record.mb_artist_id || record.artist;
  detailOpen.value = true;
}

/** 表格单元格展示辅助：空值统一为破折号。 */
function show(value) {
  return value === null || value === undefined || value === '' ? '—' : String(value)
}

function showPrimary(value) {
  if (value === true) return '是'
  if (value === false) return '否'
  return '—'
}

/** 拉取全部艺人别名记录。 */
async function loadRecords(silent = false) {
  if (!silent) loading.value = true;
  try {
    const data = unwrapResponse(await props.api.get(`${base.value}/aliases`)) || {};
    records.value = Array.isArray(data.artists) ? data.artists : [];
  } catch (error) {
    if (!silent) notify(error?.message || '加载别名库失败', 'error');
  } finally {
    if (!silent) loading.value = false;
  }
}

/** 拉取数据来源说明（可选接口，失败时沿用本地提示文案）。 */
async function loadSource() {
  try {
    sourceInfo.value = unwrapResponse(await props.api.get(`${base.value}/source`));
  } catch (error) {
    sourceInfo.value = null;
  }
}

/* ------------------------------ 新增别名 ------------------------------ */
const addOpen = ref(false);
const addForm = reactive({ artist: '', alias: '', mb_artist_id: '' });
const adding = ref(false);

function openAdd(record = null) {
  addForm.artist = record?.artist || '';
  addForm.alias = '';
  addForm.mb_artist_id = record?.mb_artist_id || '';
  addOpen.value = true;
}

async function submitAdd() {
  const artist = String(addForm.artist ?? '').trim();
  const alias = String(addForm.alias ?? '').trim();
  const mbArtistId = String(addForm.mb_artist_id ?? '').trim();
  if (!artist || !alias) {
    notify('规范名与别名不能为空', 'warning');
    return
  }
  adding.value = true;
  try {
    const body = { artist, alias };
    if (mbArtistId) body.mb_artist_id = mbArtistId;
    const result = unwrapResponse(await props.api.post(`${base.value}/alias/add`, body));
    notify(result?.message || '已新增别名');
    addOpen.value = false;
    await loadRecords(true);
    emit('action');
  } catch (error) {
    notify(error?.message || '新增别名失败', 'error');
  } finally {
    adding.value = false;
  }
}

/* ------------------------------ 修改别名 ------------------------------ */
const editOpen = ref(false);
const editForm = reactive({ artist: '', old_alias: '', new_alias: '' });
const saving = ref(false);

function openEdit(record, entry) {
  editForm.artist = record.artist;
  editForm.old_alias = entry.value;
  editForm.new_alias = entry.value;
  editOpen.value = true;
}

async function submitEdit() {
  const newAlias = String(editForm.new_alias ?? '').trim();
  if (!newAlias) {
    notify('别名不能为空', 'warning');
    return
  }
  saving.value = true;
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/update`, {
        artist: editForm.artist,
        old_alias: editForm.old_alias,
        new_alias: newAlias,
      }),
    );
    notify(result?.message || '已修改别名');
    editOpen.value = false;
    await loadRecords(true);
    emit('action');
  } catch (error) {
    notify(error?.message || '修改别名失败', 'error');
  } finally {
    saving.value = false;
  }
}

/* ------------------------------ 删除操作 ------------------------------ */
const deleteAliasOpen = ref(false);
const pendingAlias = ref(null);
const deletingAlias = ref(false);

function askDeleteAlias(record, entry) {
  pendingAlias.value = { record, entry };
  deleteAliasOpen.value = true;
}

async function confirmDeleteAlias() {
  const pending = pendingAlias.value;
  deleteAliasOpen.value = false;
  if (!pending?.record?.artist || !pending?.entry?.value) return
  deletingAlias.value = true;
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/delete`, {
        artist: pending.record.artist,
        alias: pending.entry.value,
      }),
    );
    notify(result?.message || '已删除别名');
    await loadRecords(true);
    emit('action');
  } catch (error) {
    notify(error?.message || '删除别名失败', 'error');
  } finally {
    deletingAlias.value = false;
    pendingAlias.value = null;
  }
}

const deleteArtistOpen = ref(false);
const pendingArtist = ref(null);
const deletingArtist = ref(false);

function askDeleteArtist(record) {
  pendingArtist.value = record;
  deleteArtistOpen.value = true;
}

async function confirmDeleteArtist() {
  const record = pendingArtist.value;
  deleteArtistOpen.value = false;
  if (!record?.artist) return
  deletingArtist.value = true;
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/artist/delete`, { artist: record.artist }),
    );
    notify(result?.message || '已删除该艺人全部别名');
    detailOpen.value = false;
    await loadRecords(true);
    emit('action');
  } catch (error) {
    notify(error?.message || '删除该艺人失败', 'error');
  } finally {
    deletingArtist.value = false;
    pendingArtist.value = null;
  }
}

onMounted(() => {
  loadRecords();
  loadSource();
});

return (_ctx, _cache) => {
  const _component_VIcon = _resolveComponent("VIcon");
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VAlert = _resolveComponent("VAlert");
  const _component_VCardText = _resolveComponent("VCardText");
  const _component_VCard = _resolveComponent("VCard");
  const _component_VCol = _resolveComponent("VCol");
  const _component_VRow = _resolveComponent("VRow");
  const _component_VTextField = _resolveComponent("VTextField");
  const _component_VSpacer = _resolveComponent("VSpacer");
  const _component_VProgressLinear = _resolveComponent("VProgressLinear");
  const _component_VChip = _resolveComponent("VChip");
  const _component_VTable = _resolveComponent("VTable");
  const _component_VCardTitle = _resolveComponent("VCardTitle");
  const _component_VCardSubtitle = _resolveComponent("VCardSubtitle");
  const _component_VCardActions = _resolveComponent("VCardActions");
  const _component_VDialog = _resolveComponent("VDialog");
  const _component_VSnackbar = _resolveComponent("VSnackbar");

  return (_openBlock(), _createElementBlock("div", {
    class: _normalizeClass(["mlm-root", { 'mlm-root--compact': __props.compact }])
  }, [
    _createElementVNode("div", _hoisted_1, [
      _createElementVNode("div", _hoisted_2, [
        _createVNode(_component_VIcon, {
          icon: "mdi-account-music",
          size: "28",
          color: "primary",
          class: "mr-2"
        }),
        _cache[21] || (_cache[21] = _createElementVNode("div", null, [
          _createElementVNode("div", { class: "text-h6 font-weight-medium" }, "艺人别名库"),
          _createElementVNode("div", { class: "text-caption mlm-muted" }, " 跨语言艺人名匹配：主名优先，别名只参与评分，不写入音乐标签 ")
        ], -1))
      ]),
      _createElementVNode("div", _hoisted_3, [
        _createVNode(_component_VBtn, {
          "prepend-icon": "mdi-plus",
          variant: "tonal",
          color: "primary",
          onClick: _cache[0] || (_cache[0] = $event => (openAdd()))
        }, {
          default: _withCtx(() => [...(_cache[22] || (_cache[22] = [
            _createTextVNode(" 新增别名 ", -1)
          ]))]),
          _: 1
        }),
        _createVNode(_component_VBtn, {
          "prepend-icon": "mdi-refresh",
          variant: "text",
          loading: loading.value,
          onClick: _cache[1] || (_cache[1] = $event => (loadRecords()))
        }, {
          default: _withCtx(() => [...(_cache[23] || (_cache[23] = [
            _createTextVNode(" 刷新 ", -1)
          ]))]),
          _: 1
        }, 8, ["loading"]),
        (__props.showClose)
          ? (_openBlock(), _createBlock(_component_VBtn, {
              key: 0,
              icon: "mdi-close",
              variant: "text",
              "aria-label": "关闭",
              onClick: _cache[2] || (_cache[2] = $event => (emit('close')))
            }))
          : _createCommentVNode("", true)
      ])
    ]),
    _createVNode(_component_VAlert, {
      type: "info",
      variant: "tonal",
      density: "compact",
      class: "mb-4"
    }, {
      default: _withCtx(() => [
        _createTextVNode(_toDisplayString(SOURCE_HINT) + " "),
        (sourceInfo.value?.source)
          ? (_openBlock(), _createElementBlock("span", _hoisted_4, " 接口数据源：" + _toDisplayString(sourceInfo.value.source) + " · 自动写入：" + _toDisplayString(sourceInfo.value.readonly_auto ? '关闭' : '开启'), 1))
          : _createCommentVNode("", true)
      ]),
      _: 1
    }),
    _createVNode(_component_VRow, {
      dense: "",
      class: "mlm-stats"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCol, {
          cols: "6",
          md: "3"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VCard, {
              variant: "tonal",
              class: "mlm-stat"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VCardText, { class: "d-flex align-center pa-3" }, {
                  default: _withCtx(() => [
                    _createVNode(_component_VIcon, {
                      icon: "mdi-account-multiple-outline",
                      color: "primary",
                      class: "mr-2"
                    }),
                    _createElementVNode("div", null, [
                      _cache[24] || (_cache[24] = _createElementVNode("div", { class: "text-caption" }, "艺人数", -1)),
                      _createElementVNode("div", _hoisted_5, _toDisplayString(overview.value.artists), 1)
                    ])
                  ]),
                  _: 1
                })
              ]),
              _: 1
            })
          ]),
          _: 1
        }),
        _createVNode(_component_VCol, {
          cols: "6",
          md: "3"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VCard, {
              variant: "tonal",
              class: "mlm-stat"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VCardText, { class: "d-flex align-center pa-3" }, {
                  default: _withCtx(() => [
                    _createVNode(_component_VIcon, {
                      icon: "mdi-tag-multiple-outline",
                      color: "info",
                      class: "mr-2"
                    }),
                    _createElementVNode("div", null, [
                      _cache[25] || (_cache[25] = _createElementVNode("div", { class: "text-caption" }, "别名总数", -1)),
                      _createElementVNode("div", _hoisted_6, _toDisplayString(overview.value.aliases), 1)
                    ])
                  ]),
                  _: 1
                })
              ]),
              _: 1
            })
          ]),
          _: 1
        }),
        _createVNode(_component_VCol, {
          cols: "6",
          md: "3"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VCard, {
              variant: "tonal",
              class: "mlm-stat"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VCardText, { class: "d-flex align-center pa-3" }, {
                  default: _withCtx(() => [
                    _createVNode(_component_VIcon, {
                      icon: "mdi-cloud-outline",
                      color: "success",
                      class: "mr-2"
                    }),
                    _createElementVNode("div", null, [
                      _cache[26] || (_cache[26] = _createElementVNode("div", { class: "text-caption" }, "带语言/类型", -1)),
                      _createElementVNode("div", _hoisted_7, _toDisplayString(overview.value.auto), 1)
                    ])
                  ]),
                  _: 1
                })
              ]),
              _: 1
            })
          ]),
          _: 1
        }),
        _createVNode(_component_VCol, {
          cols: "6",
          md: "3"
        }, {
          default: _withCtx(() => [
            _createVNode(_component_VCard, {
              variant: "tonal",
              class: "mlm-stat"
            }, {
              default: _withCtx(() => [
                _createVNode(_component_VCardText, { class: "d-flex align-center pa-3" }, {
                  default: _withCtx(() => [
                    _createVNode(_component_VIcon, {
                      icon: "mdi-pencil-outline",
                      color: "warning",
                      class: "mr-2"
                    }),
                    _createElementVNode("div", null, [
                      _cache[27] || (_cache[27] = _createElementVNode("div", { class: "text-caption" }, "手工/无元数据", -1)),
                      _createElementVNode("div", _hoisted_8, _toDisplayString(overview.value.manual), 1)
                    ])
                  ]),
                  _: 1
                })
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }),
    _createElementVNode("div", _hoisted_9, [
      _createVNode(_component_VTextField, {
        modelValue: keyword.value,
        "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((keyword).value = $event)),
        "prepend-inner-icon": "mdi-magnify",
        placeholder: "搜索规范名、别名或 MB ID",
        clearable: "",
        density: "comfortable",
        "hide-details": "",
        class: "mlm-toolbar__search"
      }, null, 8, ["modelValue"]),
      _createVNode(_component_VSpacer),
      _createElementVNode("div", _hoisted_10, "共 " + _toDisplayString(filteredRecords.value.length) + " 位艺人", 1)
    ]),
    (loading.value)
      ? (_openBlock(), _createBlock(_component_VProgressLinear, {
          key: 0,
          indeterminate: "",
          color: "primary",
          class: "mb-2"
        }))
      : _createCommentVNode("", true),
    (!loading.value && !filteredRecords.value.length)
      ? (_openBlock(), _createElementBlock("div", _hoisted_11, [
          _createVNode(_component_VIcon, {
            icon: "mdi-music-box-multiple-outline",
            size: "42",
            class: "mb-2 mlm-muted"
          }),
          (!records.value.length)
            ? (_openBlock(), _createElementBlock("div", _hoisted_12, " 当前表为空。MP 在成功解析艺人规范名后会自动写入；你也可以在这里手工添加。 "))
            : (_openBlock(), _createElementBlock("div", _hoisted_13, "没有匹配「" + _toDisplayString(keyword.value) + "」的艺人", 1))
        ]))
      : (_openBlock(), _createBlock(_component_VTable, {
          key: 2,
          density: "comfortable",
          class: "mlm-table"
        }, {
          default: _withCtx(() => [
            _cache[31] || (_cache[31] = _createElementVNode("thead", null, [
              _createElementVNode("tr", null, [
                _createElementVNode("th", null, "规范名"),
                _createElementVNode("th", null, "别名数"),
                _createElementVNode("th", null, "MusicBrainz 艺人 ID"),
                _createElementVNode("th", null, "来源"),
                _createElementVNode("th", null, "操作")
              ])
            ], -1)),
            _createElementVNode("tbody", null, [
              (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(tableRows.value, (row) => {
                return (_openBlock(), _createElementBlock("tr", {
                  key: row.key,
                  class: "mlm-row"
                }, [
                  _createElementVNode("td", null, [
                    _createVNode(_component_VBtn, {
                      variant: "text",
                      color: "primary",
                      class: "mlm-artist-link",
                      "append-icon": "mdi-chevron-right",
                      onClick: $event => (openDetail(row.record))
                    }, {
                      default: _withCtx(() => [
                        _createTextVNode(_toDisplayString(row.record.artist), 1)
                      ]),
                      _: 2
                    }, 1032, ["onClick"])
                  ]),
                  _createElementVNode("td", _hoisted_14, _toDisplayString(row.count), 1),
                  _createElementVNode("td", _hoisted_15, _toDisplayString(show(row.record.mb_artist_id)), 1),
                  _createElementVNode("td", null, [
                    (row.record.sources?.length)
                      ? (_openBlock(), _createBlock(_component_VChip, {
                          key: 0,
                          size: "x-small",
                          variant: "flat",
                          color: _unref(sourceMeta)(row.record.sources[0]).color
                        }, {
                          default: _withCtx(() => [
                            _createTextVNode(_toDisplayString(row.record.sources.map(item => _unref(sourceMeta)(item).label).join(' / ')), 1)
                          ]),
                          _: 2
                        }, 1032, ["color"]))
                      : (_openBlock(), _createElementBlock("span", _hoisted_16, "—"))
                  ]),
                  _createElementVNode("td", null, [
                    _createElementVNode("div", _hoisted_17, [
                      _createVNode(_component_VBtn, {
                        size: "small",
                        variant: "text",
                        color: "primary",
                        "prepend-icon": "mdi-eye-outline",
                        onClick: $event => (openDetail(row.record))
                      }, {
                        default: _withCtx(() => [...(_cache[28] || (_cache[28] = [
                          _createTextVNode(" 查看别名 ", -1)
                        ]))]),
                        _: 1
                      }, 8, ["onClick"]),
                      _createVNode(_component_VBtn, {
                        size: "small",
                        variant: "text",
                        "prepend-icon": "mdi-plus",
                        onClick: $event => (openAdd(row.record))
                      }, {
                        default: _withCtx(() => [...(_cache[29] || (_cache[29] = [
                          _createTextVNode(" 新增别名 ", -1)
                        ]))]),
                        _: 1
                      }, 8, ["onClick"]),
                      _createVNode(_component_VBtn, {
                        size: "small",
                        variant: "text",
                        color: "error",
                        "prepend-icon": "mdi-delete-forever-outline",
                        onClick: $event => (askDeleteArtist(row.record))
                      }, {
                        default: _withCtx(() => [...(_cache[30] || (_cache[30] = [
                          _createTextVNode(" 删除该艺人全部别名 ", -1)
                        ]))]),
                        _: 1
                      }, 8, ["onClick"])
                    ])
                  ])
                ]))
              }), 128))
            ])
          ]),
          _: 1
        })),
    _createVNode(_component_VDialog, {
      modelValue: detailOpen.value,
      "onUpdate:modelValue": _cache[7] || (_cache[7] = $event => ((detailOpen).value = $event)),
      "max-width": "760",
      scrollable: ""
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, { class: "d-flex align-center" }, {
              default: _withCtx(() => [
                _createVNode(_component_VIcon, {
                  icon: "mdi-account-music",
                  color: "primary",
                  class: "mr-2"
                }),
                _createElementVNode("span", null, _toDisplayString(detailRecord.value?.artist || detailArtist.value), 1),
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  icon: "mdi-close",
                  variant: "text",
                  "aria-label": "关闭",
                  onClick: _cache[4] || (_cache[4] = $event => (detailOpen.value = false))
                })
              ]),
              _: 1
            }),
            _createVNode(_component_VCardSubtitle, { class: "mlm-mbid-cell" }, {
              default: _withCtx(() => [
                _createTextVNode(" MusicBrainz 艺人 ID：" + _toDisplayString(show(detailRecord.value?.mb_artist_id)) + " ", 1),
                _createElementVNode("span", _hoisted_18, "别名 " + _toDisplayString(detailEntries.value.length) + " 条", 1)
              ]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                (!detailEntries.value.length)
                  ? (_openBlock(), _createElementBlock("div", _hoisted_19, " 该艺人暂无别名记录。 "))
                  : (_openBlock(), _createBlock(_component_VTable, {
                      key: 1,
                      density: "comfortable",
                      class: "mlm-table"
                    }, {
                      default: _withCtx(() => [
                        _cache[34] || (_cache[34] = _createElementVNode("thead", null, [
                          _createElementVNode("tr", null, [
                            _createElementVNode("th", null, "别名"),
                            _createElementVNode("th", null, "语言"),
                            _createElementVNode("th", null, "类型"),
                            _createElementVNode("th", null, "首选"),
                            _createElementVNode("th", null, "显示名"),
                            _createElementVNode("th", null, "操作")
                          ])
                        ], -1)),
                        _createElementVNode("tbody", null, [
                          (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(detailEntries.value, (entry, index) => {
                            return (_openBlock(), _createElementBlock("tr", {
                              key: `${entry.value}-${index}`
                            }, [
                              _createElementVNode("td", null, [
                                _createVNode(_component_VChip, {
                                  variant: "tonal",
                                  size: "small"
                                }, {
                                  default: _withCtx(() => [
                                    _createTextVNode(_toDisplayString(entry.value), 1)
                                  ]),
                                  _: 2
                                }, 1024)
                              ]),
                              _createElementVNode("td", _hoisted_20, _toDisplayString(show(entry.locale)), 1),
                              _createElementVNode("td", _hoisted_21, _toDisplayString(show(entry.type)), 1),
                              _createElementVNode("td", _hoisted_22, _toDisplayString(showPrimary(entry.primary)), 1),
                              _createElementVNode("td", _hoisted_23, _toDisplayString(show(entry.display_name)), 1),
                              _createElementVNode("td", null, [
                                _createElementVNode("div", _hoisted_24, [
                                  _createVNode(_component_VBtn, {
                                    size: "small",
                                    variant: "text",
                                    "prepend-icon": "mdi-pencil-outline",
                                    onClick: $event => (openEdit(detailRecord.value, entry))
                                  }, {
                                    default: _withCtx(() => [...(_cache[32] || (_cache[32] = [
                                      _createTextVNode(" 修改 ", -1)
                                    ]))]),
                                    _: 1
                                  }, 8, ["onClick"]),
                                  _createVNode(_component_VBtn, {
                                    size: "small",
                                    variant: "text",
                                    color: "error",
                                    "prepend-icon": "mdi-delete-outline",
                                    onClick: $event => (askDeleteAlias(detailRecord.value, entry))
                                  }, {
                                    default: _withCtx(() => [...(_cache[33] || (_cache[33] = [
                                      _createTextVNode(" 删除 ", -1)
                                    ]))]),
                                    _: 1
                                  }, 8, ["onClick"])
                                ])
                              ])
                            ]))
                          }), 128))
                        ])
                      ]),
                      _: 1
                    }))
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                (detailRecord.value)
                  ? (_openBlock(), _createBlock(_component_VBtn, {
                      key: 0,
                      variant: "text",
                      color: "error",
                      "prepend-icon": "mdi-delete-forever-outline",
                      onClick: _cache[5] || (_cache[5] = $event => (askDeleteArtist(detailRecord.value)))
                    }, {
                      default: _withCtx(() => [...(_cache[35] || (_cache[35] = [
                        _createTextVNode(" 删除该艺人全部别名 ", -1)
                      ]))]),
                      _: 1
                    }))
                  : _createCommentVNode("", true),
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  "prepend-icon": "mdi-plus",
                  onClick: _cache[6] || (_cache[6] = $event => (openAdd(detailRecord.value)))
                }, {
                  default: _withCtx(() => [...(_cache[36] || (_cache[36] = [
                    _createTextVNode(" 新增别名 ", -1)
                  ]))]),
                  _: 1
                })
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }, 8, ["modelValue"]),
    _createVNode(_component_VDialog, {
      modelValue: addOpen.value,
      "onUpdate:modelValue": _cache[12] || (_cache[12] = $event => ((addOpen).value = $event)),
      "max-width": "540"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[37] || (_cache[37] = [
                _createTextVNode("新增别名", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: addForm.artist,
                  "onUpdate:modelValue": _cache[8] || (_cache[8] = $event => ((addForm.artist) = $event)),
                  label: "规范名",
                  placeholder: "例如：宋雨琦",
                  density: "comfortable",
                  class: "mb-3",
                  "hide-details": "auto",
                  autofocus: ""
                }, null, 8, ["modelValue"]),
                _createVNode(_component_VTextField, {
                  modelValue: addForm.alias,
                  "onUpdate:modelValue": _cache[9] || (_cache[9] = $event => ((addForm.alias) = $event)),
                  label: "别名",
                  placeholder: "例如：YUQI",
                  density: "comfortable",
                  class: "mb-3",
                  "hide-details": "auto",
                  onKeyup: _withKeys(submitAdd, ["enter"])
                }, null, 8, ["modelValue"]),
                _createVNode(_component_VTextField, {
                  modelValue: addForm.mb_artist_id,
                  "onUpdate:modelValue": _cache[10] || (_cache[10] = $event => ((addForm.mb_artist_id) = $event)),
                  label: "MusicBrainz 艺人 ID",
                  placeholder: "36 位 UUID",
                  density: "comfortable",
                  "hide-details": "auto",
                  hint: "已有规范名时可留空；新艺人必须填写 36 位 UUID",
                  "persistent-hint": ""
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  disabled: adding.value,
                  onClick: _cache[11] || (_cache[11] = $event => (addOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[38] || (_cache[38] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }, 8, ["disabled"]),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  loading: adding.value,
                  onClick: submitAdd
                }, {
                  default: _withCtx(() => [...(_cache[39] || (_cache[39] = [
                    _createTextVNode("确定", -1)
                  ]))]),
                  _: 1
                }, 8, ["loading"])
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }, 8, ["modelValue"]),
    _createVNode(_component_VDialog, {
      modelValue: editOpen.value,
      "onUpdate:modelValue": _cache[15] || (_cache[15] = $event => ((editOpen).value = $event)),
      "max-width": "480"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[40] || (_cache[40] = [
                _createTextVNode("修改别名", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createElementVNode("div", _hoisted_25, _toDisplayString(editForm.artist) + " · 原别名：" + _toDisplayString(editForm.old_alias), 1),
                _createVNode(_component_VTextField, {
                  modelValue: editForm.new_alias,
                  "onUpdate:modelValue": _cache[13] || (_cache[13] = $event => ((editForm.new_alias) = $event)),
                  label: "新别名",
                  density: "comfortable",
                  "hide-details": "auto",
                  autofocus: "",
                  onKeyup: _withKeys(submitEdit, ["enter"])
                }, null, 8, ["modelValue"])
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  disabled: saving.value,
                  onClick: _cache[14] || (_cache[14] = $event => (editOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[41] || (_cache[41] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }, 8, ["disabled"]),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  loading: saving.value,
                  onClick: submitEdit
                }, {
                  default: _withCtx(() => [...(_cache[42] || (_cache[42] = [
                    _createTextVNode("确定", -1)
                  ]))]),
                  _: 1
                }, 8, ["loading"])
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }, 8, ["modelValue"]),
    _createVNode(_component_VDialog, {
      modelValue: deleteAliasOpen.value,
      "onUpdate:modelValue": _cache[17] || (_cache[17] = $event => ((deleteAliasOpen).value = $event)),
      "max-width": "420"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[43] || (_cache[43] = [
                _createTextVNode("删除别名", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createTextVNode(" 确定删除「" + _toDisplayString(pendingAlias.value?.record?.artist) + "」的别名「" + _toDisplayString(pendingAlias.value?.entry?.value) + "」吗？ ", 1)
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  onClick: _cache[16] || (_cache[16] = $event => (deleteAliasOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[44] || (_cache[44] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }),
                _createVNode(_component_VBtn, {
                  color: "error",
                  variant: "tonal",
                  loading: deletingAlias.value,
                  onClick: confirmDeleteAlias
                }, {
                  default: _withCtx(() => [...(_cache[45] || (_cache[45] = [
                    _createTextVNode(" 删除 ", -1)
                  ]))]),
                  _: 1
                }, 8, ["loading"])
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }, 8, ["modelValue"]),
    _createVNode(_component_VDialog, {
      modelValue: deleteArtistOpen.value,
      "onUpdate:modelValue": _cache[19] || (_cache[19] = $event => ((deleteArtistOpen).value = $event)),
      "max-width": "420"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[46] || (_cache[46] = [
                _createTextVNode("删除该艺人全部别名", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createTextVNode(" 确定删除「" + _toDisplayString(pendingArtist.value?.artist) + "」在 musicartistalias 表中的全部行吗？此操作不可撤销。 ", 1)
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  onClick: _cache[18] || (_cache[18] = $event => (deleteArtistOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[47] || (_cache[47] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }),
                _createVNode(_component_VBtn, {
                  color: "error",
                  variant: "tonal",
                  loading: deletingArtist.value,
                  onClick: confirmDeleteArtist
                }, {
                  default: _withCtx(() => [...(_cache[48] || (_cache[48] = [
                    _createTextVNode(" 删除 ", -1)
                  ]))]),
                  _: 1
                }, 8, ["loading"])
              ]),
              _: 1
            })
          ]),
          _: 1
        })
      ]),
      _: 1
    }, 8, ["modelValue"]),
    _createVNode(_component_VSnackbar, {
      modelValue: snackbar.show,
      "onUpdate:modelValue": _cache[20] || (_cache[20] = $event => ((snackbar.show) = $event)),
      color: snackbar.color,
      timeout: 3200,
      location: "bottom"
    }, {
      default: _withCtx(() => [
        _createTextVNode(_toDisplayString(snackbar.text), 1)
      ]),
      _: 1
    }, 8, ["modelValue", "color"])
  ], 2))
}
}

};
const Page = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-486c13d4"]]);

export { Page as default };
