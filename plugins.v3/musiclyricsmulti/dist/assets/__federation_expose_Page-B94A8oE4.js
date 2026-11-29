import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { _ as _export_sfc, n as normalizeConfig, c as countAliasSources, a as aliasEntries, b as normalizeStats, d as aliasPreview, s as sourceMeta, f as formatTimestamp, C as ConfigForm, u as unwrapResponse } from './ConfigForm-DrO9OW8N.js';

const {resolveComponent:_resolveComponent,createVNode:_createVNode,createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,withCtx:_withCtx,openBlock:_openBlock,createBlock:_createBlock,createCommentVNode:_createCommentVNode,toDisplayString:_toDisplayString,createElementBlock:_createElementBlock,renderList:_renderList,Fragment:_Fragment,unref:_unref,withKeys:_withKeys,normalizeClass:_normalizeClass} = await importShared('vue');


const _hoisted_1 = { class: "mlm-header" };
const _hoisted_2 = { class: "mlm-header__title" };
const _hoisted_3 = { class: "mlm-header__actions" };
const _hoisted_4 = { class: "mlm-stat__value" };
const _hoisted_5 = { class: "mlm-stat__value" };
const _hoisted_6 = { class: "mlm-stat__value" };
const _hoisted_7 = { class: "mlm-stat__value" };
const _hoisted_8 = {
  key: 0,
  class: "mlm-progress"
};
const _hoisted_9 = { class: "text-caption mlm-muted mt-1" };
const _hoisted_10 = { key: 0 };
const _hoisted_11 = { class: "mlm-toolbar" };
const _hoisted_12 = { class: "text-body-2 mlm-muted" };
const _hoisted_13 = {
  key: 1,
  class: "mlm-empty"
};
const _hoisted_14 = {
  key: 0,
  class: "text-body-1 mlm-muted"
};
const _hoisted_15 = {
  key: 1,
  class: "text-body-1 mlm-muted"
};
const _hoisted_16 = ["onClick"];
const _hoisted_17 = { class: "mlm-artist" };
const _hoisted_18 = { class: "text-caption mlm-muted" };
const _hoisted_19 = { class: "mlm-chips" };
const _hoisted_20 = {
  key: 1,
  class: "text-caption mlm-muted"
};
const _hoisted_21 = { class: "mlm-chips" };
const _hoisted_22 = {
  key: 0,
  class: "text-caption mlm-muted"
};
const _hoisted_23 = { class: "text-caption" };
const _hoisted_24 = { class: "text-caption" };
const _hoisted_25 = { class: "mlm-detail-head" };
const _hoisted_26 = { class: "mlm-detail-title" };
const _hoisted_27 = { class: "text-h6" };
const _hoisted_28 = {
  key: 0,
  class: "mlm-mbid"
};
const _hoisted_29 = { class: "text-caption mlm-muted" };
const _hoisted_30 = { class: "mlm-stat__value" };
const _hoisted_31 = { class: "mlm-stat__value" };
const _hoisted_32 = { class: "mlm-stat__value" };
const _hoisted_33 = { class: "text-body-2" };
const _hoisted_34 = { class: "d-flex align-center mb-2" };
const _hoisted_35 = { class: "text-subtitle-1" };
const _hoisted_36 = {
  key: 0,
  class: "text-body-2 mlm-muted mb-2"
};
const _hoisted_37 = { class: "text-caption mlm-muted" };
const _hoisted_38 = { class: "mlm-alias-row mlm-alias-row--add" };
const _hoisted_39 = { class: "mlm-detail-actions" };
const _hoisted_40 = { class: "text-body-2" };
const _hoisted_41 = {
  key: 1,
  class: "text-caption mlm-muted mt-2"
};

const {computed,onMounted,onUnmounted,reactive,ref} = await importShared('vue');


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

const view = ref('list');
const loading = ref(false);
const records = ref([]);
const keyword = ref('');
const currentArtist = ref(null);
const detailLoading = ref(false);

const snackbar = reactive({ show: false, text: '', color: 'success' });

/** 提示条统一入口。 */
function notify(text, color = 'success') {
  snackbar.text = text;
  snackbar.color = color;
  snackbar.show = true;
}

/* ------------------------------ 页面内配置 ------------------------------ */
const settingsOpen = ref(false);
const settingsLoading = ref(false);
const settingsSaving = ref(false);
/** ConfigForm 实例：保存时从中取本地草稿快照。 */
const configFormRef = ref(null);
/** 本次打开弹窗的初始配置（只在创建表单实例时读取一次）。 */
const configInitial = ref(normalizeConfig({}));
/** 每次打开递增，强制重建表单实例，实现「打开即初始化」且无 watcher。 */
const configKey = ref(0);

/** 打开设置：先拉取宿主中已保存的配置，失败则回落到默认值。 */
async function openSettings() {
  settingsLoading.value = true;
  try {
    const data = unwrapResponse(await props.api.get(base.value));
    configInitial.value = normalizeConfig(data || {});
  } catch (error) {
    configInitial.value = normalizeConfig({});
    const reason = error?.message ? `${error.message}，` : '';
    notify(`${reason}已填入默认配置`, 'warning');
  } finally {
    settingsLoading.value = false;
    // 重建表单实例：新实例用上面的 configInitial 作为本地草稿的起点。
    configKey.value += 1;
    settingsOpen.value = true;
  }
}

/** 保存配置：PUT 完整配置对象，数字字段已由 normalizeConfig 转为 Number。 */
async function saveSettings() {
  if (settingsSaving.value) return
  // 从表单实例取本地草稿快照；实例不可用时回落到打开时的初始配置。
  const payload = normalizeConfig(configFormRef.value?.snapshot() || configInitial.value);
  const disabling = payload.enabled === false;
  settingsSaving.value = true;
  try {
    // 停用插件时先关弹窗：宿主可能在 PUT 期间卸载/重载组件。
    if (disabling) settingsOpen.value = false;
    // unwrapResponse 会把 { success: false } 的响应转成异常，走统一错误提示。
    unwrapResponse(await props.api.put(base.value, payload));
    if (disabling) {
      notify('配置已保存，插件已停用；需要重新启用请回插件卡片开关');
    } else {
      settingsOpen.value = false;
      notify('配置已保存，下一首歌生效');
    }
    emit('action');
  } catch (error) {
    // 对话框可能已关（停用场景），错误统一走全局 snackbar。
    notify(error?.message || '保存配置失败', 'error');
  } finally {
    settingsSaving.value = false;
  }
}

/** 全量刷新的进度与结果。 */
const refresh = reactive({
  running: false,
  total: 0,
  done: 0,
  ok: 0,
  fail: 0,
  current: '',
  failures: [],
});
const refreshResultOpen = ref(false);

const refreshPercent = computed(() => {
  if (!refresh.total) return 0
  return Math.round((refresh.done / refresh.total) * 100)
});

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

/** 按艺人名或别名做前端本地过滤。 */
const filteredRecords = computed(() => {
  const text = String(keyword.value ?? '').trim().toLowerCase();
  if (!text) return records.value
  return records.value.filter(record => {
    if (String(record.artist || '').toLowerCase().includes(text)) return true
    return aliasEntries(record).some(entry => entry.value.toLowerCase().includes(text))
  })
});

const detailEntries = computed(() => aliasEntries(currentArtist.value));
const detailStats = computed(() => normalizeStats(currentArtist.value?.stats));

/** 用最新记录覆盖列表中同主名的一行（不存在则追加）。 */
function patchRecord(record) {
  if (!record?.artist) return
  const index = records.value.findIndex(item => item.artist === record.artist);
  if (index >= 0) records.value[index] = record;
  else records.value.push(record);
}

/** 拉取全部艺人别名记录。silent 用于写操作后的静默刷新。 */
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

/** 进入某位艺人的详情视图，并拉取最新单条记录。 */
function openDetail(record) {
  view.value = 'detail';
  currentArtist.value = record;
  resetEditState();
  loadDetail();
}

/** 返回列表视图。 */
function backToList() {
  view.value = 'list';
  currentArtist.value = null;
  resetEditState();
}

/** 拉取当前艺人详情。 */
async function loadDetail() {
  const artist = currentArtist.value?.artist;
  if (!artist) return
  detailLoading.value = true;
  try {
    const data = unwrapResponse(
      await props.api.get(`${base.value}/alias?artist=${encodeURIComponent(artist)}`),
    );
    if (data?.artist) {
      currentArtist.value = data;
      patchRecord(data);
    }
  } catch (error) {
    notify(error?.message || '加载艺人详情失败', 'error');
  } finally {
    detailLoading.value = false;
  }
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

let disposed = false;

/** 全量刷新：逐个艺人调用刷新接口，间隔 1.1 秒避免打爆 MusicBrainz。 */
async function refreshAll() {
  if (refresh.running) return
  try {
    await loadRecords(true);
  } catch (error) {
    // loadRecords 内部已提示
  }
  const artists = records.value.map(record => record.artist).filter(Boolean);
  if (!artists.length) {
    notify('当前没有可刷新的艺人', 'info');
    return
  }
  Object.assign(refresh, {
    running: true,
    total: artists.length,
    done: 0,
    ok: 0,
    fail: 0,
    current: '',
    failures: [],
  });
  const failures = [];
  for (let index = 0; index < artists.length; index += 1) {
    if (disposed) break
    const artist = artists[index];
    refresh.current = artist;
    try {
      const result = unwrapResponse(
        await props.api.post(`${base.value}/alias/refresh`, { artist }),
      );
      refresh.ok += 1;
      if (result?.record) patchRecord(result.record);
    } catch (error) {
      refresh.fail += 1;
      failures.push({ artist, message: error?.message || '刷新失败' });
    }
    refresh.done = index + 1;
    if (index < artists.length - 1) await sleep(1100);
  }
  refresh.current = '';
  refresh.running = false;
  refresh.failures = failures;
  try {
    await loadRecords(true);
  } catch (error) {
    // 忽略
  }
  refreshResultOpen.value = true;
  emit('action');
}

/** 统一的写操作封装：成功后同步 record、提示后端 message。 */
async function postAction(path, body, label) {
  try {
    const result = unwrapResponse(await props.api.post(`${base.value}${path}`, body));
    if (result?.record) {
      currentArtist.value = result.record;
      patchRecord(result.record);
    }
    notify(result?.message || `${label}成功`);
    emit('action');
    return result
  } catch (error) {
    notify(error?.message || `${label}失败`, 'error');
    return null
  }
}

/* ------------------------------ 别名编辑 ------------------------------ */
const editingAlias = ref('');
const editValue = ref('');
const saving = ref(false);

function startEdit(entry) {
  editingAlias.value = entry.value;
  editValue.value = entry.value;
}

function cancelEdit() {
  editingAlias.value = '';
  editValue.value = '';
}

function resetEditState() {
  cancelEdit();
  newAlias.value = '';
  pendingAlias.value = null;
  deleteAliasOpen.value = false;
  deleteArtistOpen.value = false;
}

/** 保存别名修改。 */
async function saveEdit(entry) {
  const value = String(editValue.value ?? '').trim();
  if (!value) {
    notify('别名不能为空', 'warning');
    return
  }
  if (!currentArtist.value?.artist) return
  saving.value = true;
  const result = await postAction(
    '/alias/update',
    { artist: currentArtist.value.artist, old_alias: entry.value, new_alias: value },
    '修改别名',
  );
  saving.value = false;
  if (result) cancelEdit();
}

/* ------------------------------ 别名新增 ------------------------------ */
const newAlias = ref('');
const adding = ref(false);

async function addAlias() {
  const value = String(newAlias.value ?? '').trim();
  if (!value) {
    notify('请输入别名', 'warning');
    return
  }
  if (!currentArtist.value?.artist) return
  adding.value = true;
  const result = await postAction(
    '/alias/add',
    { artist: currentArtist.value.artist, alias: value },
    '新增别名',
  );
  adding.value = false;
  if (result) newAlias.value = '';
}

/* ------------------------------ 新增艺人 ------------------------------ */
const createOpen = ref(false);
const createArtist = ref('');
const createAliases = ref('');
const creating = ref(false);

function openCreate() {
  createArtist.value = '';
  createAliases.value = '';
  createOpen.value = true;
}

/** 别名支持逗号（中英文）或换行分隔。 */
function parseAliases(text) {
  return String(text ?? '')
    .split(/[,，\n]/)
    .map(item => item.trim())
    .filter(Boolean)
}

function resetCreateState() {
  createOpen.value = false;
  createArtist.value = '';
  createAliases.value = '';
}

async function submitCreate() {
  const artist = String(createArtist.value ?? '').trim();
  if (!artist) {
    notify('请输入艺人主名', 'warning');
    return
  }
  const aliases = parseAliases(createAliases.value);
  creating.value = true;
  try {
    if (aliases.length) {
      // 手工来源逐个添加，任一失败记录后端 message。
      let failure = null;
      for (const alias of aliases) {
        try {
          await props.api.post(`${base.value}/alias/add`, { artist, alias });
        } catch (error) {
          if (!failure) failure = error?.message || `添加别名「${alias}」失败`;
        }
      }
      await loadRecords(true);
      resetCreateState();
      const record = records.value.find(item => item.artist === artist) || { artist };
      openDetail(record);
      if (failure) notify(failure, 'error');
      else notify(`已为「${artist}」添加 ${aliases.length} 个别名`);
    } else {
      // 无别名时让 MusicBrainz 自动采集，后端对不存在的艺人也会建档。
      const result = unwrapResponse(
        await props.api.post(`${base.value}/alias/refresh`, { artist }),
      );
      await loadRecords(true);
      resetCreateState();
      const record =
        records.value.find(item => item.artist === artist) || result?.record || { artist };
      openDetail(record);
      notify(result?.message || `已创建「${artist}」并从 MusicBrainz 采集别名`);
    }
    emit('action');
  } catch (error) {
    notify(error?.message || '新增艺人失败', 'error');
  } finally {
    creating.value = false;
  }
}

/* ------------------------------ 删除操作 ------------------------------ */
const deleteAliasOpen = ref(false);
const pendingAlias = ref(null);
const deletingAlias = ref(false);

function askDeleteAlias(entry) {
  pendingAlias.value = entry;
  deleteAliasOpen.value = true;
}

async function confirmDeleteAlias() {
  const entry = pendingAlias.value;
  deleteAliasOpen.value = false;
  if (!entry || !currentArtist.value?.artist) return
  deletingAlias.value = true;
  await postAction(
    '/alias/delete',
    { artist: currentArtist.value.artist, alias: entry.value },
    '删除别名',
  );
  deletingAlias.value = false;
  pendingAlias.value = null;
}

const deleteArtistOpen = ref(false);
const deletingArtist = ref(false);

async function confirmDeleteArtist() {
  deleteArtistOpen.value = false;
  const artist = currentArtist.value?.artist;
  if (!artist) return
  deletingArtist.value = true;
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/artist/delete`, { artist }),
    );
    notify(result?.message || '已删除该艺人');
    emit('action');
    view.value = 'list';
    currentArtist.value = null;
    await loadRecords(true);
  } catch (error) {
    notify(error?.message || '删除艺人失败', 'error');
  } finally {
    deletingArtist.value = false;
  }
}

/* ------------------------------ MB 刷新 / 复制 ------------------------------ */
const refreshingArtist = ref(false);

async function refreshArtist() {
  const artist = currentArtist.value?.artist;
  if (!artist) return
  refreshingArtist.value = true;
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/refresh`, { artist }),
    );
    notify(
      `${result?.message || '已从 MusicBrainz 刷新'}：新增 ${result?.added ?? 0} · 更新 ${result?.changed ?? 0}`,
    );
    if (result?.record) {
      currentArtist.value = result.record;
      patchRecord(result.record);
    } else {
      await loadDetail();
    }
    emit('action');
  } catch (error) {
    notify(error?.message || '从 MusicBrainz 刷新失败', 'error');
  } finally {
    refreshingArtist.value = false;
  }
}

async function copyMbId() {
  const id = currentArtist.value?.mb_artist_id;
  if (!id) return
  try {
    await navigator.clipboard.writeText(id);
    notify('已复制 MusicBrainz ID');
  } catch (error) {
    notify('复制失败，请手动选择文本', 'warning');
  }
}

onMounted(() => loadRecords());

onUnmounted(() => {
  disposed = true;
});

return (_ctx, _cache) => {
  const _component_VIcon = _resolveComponent("VIcon");
  const _component_VBtn = _resolveComponent("VBtn");
  const _component_VCardText = _resolveComponent("VCardText");
  const _component_VCard = _resolveComponent("VCard");
  const _component_VCol = _resolveComponent("VCol");
  const _component_VRow = _resolveComponent("VRow");
  const _component_VProgressLinear = _resolveComponent("VProgressLinear");
  const _component_VTextField = _resolveComponent("VTextField");
  const _component_VSpacer = _resolveComponent("VSpacer");
  const _component_VChip = _resolveComponent("VChip");
  const _component_VTable = _resolveComponent("VTable");
  const _component_VCardTitle = _resolveComponent("VCardTitle");
  const _component_VCardActions = _resolveComponent("VCardActions");
  const _component_VDialog = _resolveComponent("VDialog");
  const _component_VAlert = _resolveComponent("VAlert");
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
        _cache[19] || (_cache[19] = _createElementVNode("div", null, [
          _createElementVNode("div", { class: "text-h6 font-weight-medium" }, "艺人别名库"),
          _createElementVNode("div", { class: "text-caption mlm-muted" }, " 跨语言艺人名匹配：主名优先，别名只参与评分，不写入音乐标签 ")
        ], -1))
      ]),
      _createElementVNode("div", _hoisted_3, [
        (view.value === 'list')
          ? (_openBlock(), _createBlock(_component_VBtn, {
              key: 0,
              "prepend-icon": "mdi-account-plus-outline",
              variant: "tonal",
              color: "primary",
              onClick: openCreate
            }, {
              default: _withCtx(() => [...(_cache[20] || (_cache[20] = [
                _createTextVNode(" 新增艺人 ", -1)
              ]))]),
              _: 1
            }))
          : _createCommentVNode("", true),
        (view.value === 'list')
          ? (_openBlock(), _createBlock(_component_VBtn, {
              key: 1,
              "prepend-icon": "mdi-cog",
              variant: "tonal",
              color: "primary",
              loading: settingsLoading.value,
              onClick: openSettings
            }, {
              default: _withCtx(() => [...(_cache[21] || (_cache[21] = [
                _createTextVNode(" 设置 ", -1)
              ]))]),
              _: 1
            }, 8, ["loading"]))
          : _createCommentVNode("", true),
        (view.value === 'list')
          ? (_openBlock(), _createBlock(_component_VBtn, {
              key: 2,
              "prepend-icon": "mdi-cloud-sync-outline",
              variant: "tonal",
              color: "primary",
              loading: refresh.running,
              disabled: !records.value.length,
              onClick: refreshAll
            }, {
              default: _withCtx(() => [...(_cache[22] || (_cache[22] = [
                _createTextVNode(" 全量刷新 ", -1)
              ]))]),
              _: 1
            }, 8, ["loading", "disabled"]))
          : _createCommentVNode("", true),
        _createVNode(_component_VBtn, {
          "prepend-icon": "mdi-refresh",
          variant: "text",
          loading: loading.value,
          onClick: _cache[0] || (_cache[0] = $event => (loadRecords()))
        }, {
          default: _withCtx(() => [...(_cache[23] || (_cache[23] = [
            _createTextVNode(" 刷新 ", -1)
          ]))]),
          _: 1
        }, 8, ["loading"]),
        (__props.showClose)
          ? (_openBlock(), _createBlock(_component_VBtn, {
              key: 3,
              icon: "mdi-close",
              variant: "text",
              "aria-label": "关闭",
              onClick: _cache[1] || (_cache[1] = $event => (emit('close')))
            }))
          : _createCommentVNode("", true)
      ])
    ]),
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
                      _createElementVNode("div", _hoisted_4, _toDisplayString(overview.value.artists), 1)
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
                      _createElementVNode("div", _hoisted_5, _toDisplayString(overview.value.aliases), 1)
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
                      icon: "mdi-cloud-download-outline",
                      color: "success",
                      class: "mr-2"
                    }),
                    _createElementVNode("div", null, [
                      _cache[26] || (_cache[26] = _createElementVNode("div", { class: "text-caption" }, "自动采集数", -1)),
                      _createElementVNode("div", _hoisted_6, _toDisplayString(overview.value.auto), 1)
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
                      _cache[27] || (_cache[27] = _createElementVNode("div", { class: "text-caption" }, "手工数", -1)),
                      _createElementVNode("div", _hoisted_7, _toDisplayString(overview.value.manual), 1)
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
    (refresh.running)
      ? (_openBlock(), _createElementBlock("div", _hoisted_8, [
          _createVNode(_component_VProgressLinear, {
            "model-value": refreshPercent.value,
            color: "primary",
            height: "8",
            rounded: ""
          }, null, 8, ["model-value"]),
          _createElementVNode("div", _hoisted_9, [
            _createTextVNode(" 正在刷新 MusicBrainz：" + _toDisplayString(refresh.done) + " / " + _toDisplayString(refresh.total) + " ", 1),
            (refresh.current)
              ? (_openBlock(), _createElementBlock("span", _hoisted_10, "· " + _toDisplayString(refresh.current), 1))
              : _createCommentVNode("", true)
          ])
        ]))
      : _createCommentVNode("", true),
    (view.value === 'list')
      ? (_openBlock(), _createElementBlock(_Fragment, { key: 1 }, [
          _createElementVNode("div", _hoisted_11, [
            _createVNode(_component_VTextField, {
              modelValue: keyword.value,
              "onUpdate:modelValue": _cache[2] || (_cache[2] = $event => ((keyword).value = $event)),
              "prepend-inner-icon": "mdi-magnify",
              placeholder: "搜索艺人或别名",
              clearable: "",
              density: "comfortable",
              "hide-details": "",
              class: "mlm-toolbar__search"
            }, null, 8, ["modelValue"]),
            _createVNode(_component_VSpacer),
            _createElementVNode("div", _hoisted_12, "共 " + _toDisplayString(filteredRecords.value.length) + " 位艺人", 1)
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
            ? (_openBlock(), _createElementBlock("div", _hoisted_13, [
                _createVNode(_component_VIcon, {
                  icon: "mdi-music-box-multiple-outline",
                  size: "42",
                  class: "mb-2 mlm-muted"
                }),
                (!records.value.length)
                  ? (_openBlock(), _createElementBlock("div", _hoisted_14, " 还没有采集到别名：先正常刮削一张专辑，或点全量刷新 "))
                  : (_openBlock(), _createElementBlock("div", _hoisted_15, "没有匹配「" + _toDisplayString(keyword.value) + "」的艺人", 1))
              ]))
            : (_openBlock(), _createBlock(_component_VTable, {
                key: 2,
                density: "comfortable",
                class: "mlm-table"
              }, {
                default: _withCtx(() => [
                  _cache[28] || (_cache[28] = _createElementVNode("thead", null, [
                    _createElementVNode("tr", null, [
                      _createElementVNode("th", null, "艺人"),
                      _createElementVNode("th", null, "别名"),
                      _createElementVNode("th", null, "来源"),
                      _createElementVNode("th", null, "更新时间"),
                      _createElementVNode("th", null, "命中次数")
                    ])
                  ], -1)),
                  _createElementVNode("tbody", null, [
                    (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(filteredRecords.value, (row) => {
                      return (_openBlock(), _createElementBlock("tr", {
                        key: row.artist,
                        class: "mlm-row",
                        onClick: $event => (openDetail(row))
                      }, [
                        _createElementVNode("td", null, [
                          _createElementVNode("div", _hoisted_17, _toDisplayString(row.artist), 1),
                          _createElementVNode("div", _hoisted_18, _toDisplayString(row.alias_count || 0) + " 个别名", 1)
                        ]),
                        _createElementVNode("td", null, [
                          _createElementVNode("div", _hoisted_19, [
                            (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(_unref(aliasPreview)(row).shown, (name) => {
                              return (_openBlock(), _createBlock(_component_VChip, {
                                key: name,
                                size: "small",
                                variant: "tonal"
                              }, {
                                default: _withCtx(() => [
                                  _createTextVNode(_toDisplayString(name), 1)
                                ]),
                                _: 2
                              }, 1024))
                            }), 128)),
                            (_unref(aliasPreview)(row).more)
                              ? (_openBlock(), _createBlock(_component_VChip, {
                                  key: 0,
                                  size: "small",
                                  variant: "outlined"
                                }, {
                                  default: _withCtx(() => [
                                    _createTextVNode(" +" + _toDisplayString(_unref(aliasPreview)(row).more), 1)
                                  ]),
                                  _: 2
                                }, 1024))
                              : _createCommentVNode("", true),
                            (!row.alias_count)
                              ? (_openBlock(), _createElementBlock("span", _hoisted_20, "暂无别名"))
                              : _createCommentVNode("", true)
                          ])
                        ]),
                        _createElementVNode("td", null, [
                          _createElementVNode("div", _hoisted_21, [
                            (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(row.sources || [], (source) => {
                              return (_openBlock(), _createBlock(_component_VChip, {
                                key: source,
                                size: "x-small",
                                variant: "flat",
                                color: _unref(sourceMeta)(source).color
                              }, {
                                default: _withCtx(() => [
                                  _createTextVNode(_toDisplayString(_unref(sourceMeta)(source).label), 1)
                                ]),
                                _: 2
                              }, 1032, ["color"]))
                            }), 128)),
                            (!(row.sources || []).length)
                              ? (_openBlock(), _createElementBlock("span", _hoisted_22, "—"))
                              : _createCommentVNode("", true)
                          ])
                        ]),
                        _createElementVNode("td", _hoisted_23, _toDisplayString(_unref(formatTimestamp)(row.updated_at)), 1),
                        _createElementVNode("td", _hoisted_24, _toDisplayString(_unref(normalizeStats)(row.stats).artist_hits) + " / " + _toDisplayString(_unref(normalizeStats)(row.stats).queries), 1)
                      ], 8, _hoisted_16))
                    }), 128))
                  ])
                ]),
                _: 1
              })),
          _cache[29] || (_cache[29] = _createElementVNode("div", { class: "text-caption mlm-muted mt-2" }, "命中次数：艺人命中 / 查询次数", -1))
        ], 64))
      : (_openBlock(), _createElementBlock(_Fragment, { key: 2 }, [
          _createElementVNode("div", _hoisted_25, [
            _createVNode(_component_VBtn, {
              "prepend-icon": "mdi-arrow-left",
              variant: "text",
              onClick: backToList
            }, {
              default: _withCtx(() => [...(_cache[30] || (_cache[30] = [
                _createTextVNode("返回", -1)
              ]))]),
              _: 1
            }),
            _createElementVNode("div", _hoisted_26, [
              _createVNode(_component_VIcon, {
                icon: "mdi-account-music",
                color: "primary",
                class: "mr-2"
              }),
              _createElementVNode("span", _hoisted_27, _toDisplayString(currentArtist.value?.artist), 1)
            ]),
            _createVNode(_component_VSpacer),
            (currentArtist.value?.mb_artist_id)
              ? (_openBlock(), _createElementBlock("div", _hoisted_28, [
                  _createElementVNode("span", _hoisted_29, "MB ID：" + _toDisplayString(currentArtist.value.mb_artist_id), 1),
                  _createVNode(_component_VBtn, {
                    size: "small",
                    variant: "text",
                    "prepend-icon": "mdi-content-copy",
                    onClick: copyMbId
                  }, {
                    default: _withCtx(() => [...(_cache[31] || (_cache[31] = [
                      _createTextVNode(" 复制 ", -1)
                    ]))]),
                    _: 1
                  })
                ]))
              : _createCommentVNode("", true),
            _createVNode(_component_VBtn, {
              "prepend-icon": "mdi-cog",
              variant: "tonal",
              color: "primary",
              loading: settingsLoading.value,
              onClick: openSettings
            }, {
              default: _withCtx(() => [...(_cache[32] || (_cache[32] = [
                _createTextVNode(" 设置 ", -1)
              ]))]),
              _: 1
            }, 8, ["loading"])
          ]),
          (detailLoading.value)
            ? (_openBlock(), _createBlock(_component_VProgressLinear, {
                key: 0,
                indeterminate: "",
                color: "primary",
                class: "mb-2"
              }))
            : _createCommentVNode("", true),
          _createVNode(_component_VRow, {
            dense: "",
            class: "mb-2"
          }, {
            default: _withCtx(() => [
              _createVNode(_component_VCol, {
                cols: "6",
                sm: "3"
              }, {
                default: _withCtx(() => [
                  _createVNode(_component_VCard, { variant: "tonal" }, {
                    default: _withCtx(() => [
                      _createVNode(_component_VCardText, { class: "pa-3" }, {
                        default: _withCtx(() => [
                          _cache[33] || (_cache[33] = _createElementVNode("div", { class: "text-caption mlm-muted" }, "查询次数", -1)),
                          _createElementVNode("div", _hoisted_30, _toDisplayString(detailStats.value.queries), 1)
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
                sm: "3"
              }, {
                default: _withCtx(() => [
                  _createVNode(_component_VCard, { variant: "tonal" }, {
                    default: _withCtx(() => [
                      _createVNode(_component_VCardText, { class: "pa-3" }, {
                        default: _withCtx(() => [
                          _cache[34] || (_cache[34] = _createElementVNode("div", { class: "text-caption mlm-muted" }, "艺人命中", -1)),
                          _createElementVNode("div", _hoisted_31, _toDisplayString(detailStats.value.artist_hits), 1)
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
                sm: "3"
              }, {
                default: _withCtx(() => [
                  _createVNode(_component_VCard, { variant: "tonal" }, {
                    default: _withCtx(() => [
                      _createVNode(_component_VCardText, { class: "pa-3" }, {
                        default: _withCtx(() => [
                          _cache[35] || (_cache[35] = _createElementVNode("div", { class: "text-caption mlm-muted" }, "艺人未命中", -1)),
                          _createElementVNode("div", _hoisted_32, _toDisplayString(detailStats.value.artist_misses), 1)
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
                sm: "3"
              }, {
                default: _withCtx(() => [
                  _createVNode(_component_VCard, { variant: "tonal" }, {
                    default: _withCtx(() => [
                      _createVNode(_component_VCardText, { class: "pa-3" }, {
                        default: _withCtx(() => [
                          _cache[36] || (_cache[36] = _createElementVNode("div", { class: "text-caption mlm-muted" }, "最近出现", -1)),
                          _createElementVNode("div", _hoisted_33, _toDisplayString(_unref(formatTimestamp)(detailStats.value.last_seen_at)), 1)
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
          _createVNode(_component_VCard, {
            variant: "outlined",
            class: "mlm-panel"
          }, {
            default: _withCtx(() => [
              _createVNode(_component_VCardText, null, {
                default: _withCtx(() => [
                  _createElementVNode("div", _hoisted_34, [
                    _createElementVNode("div", _hoisted_35, "别名（" + _toDisplayString(detailEntries.value.length) + "）", 1),
                    _createVNode(_component_VSpacer),
                    _cache[37] || (_cache[37] = _createElementVNode("span", { class: "text-caption mlm-muted" }, "修改后立即写入插件数据", -1))
                  ]),
                  (!detailEntries.value.length)
                    ? (_openBlock(), _createElementBlock("div", _hoisted_36, " 该艺人还没有别名，可在下方手工添加。 "))
                    : _createCommentVNode("", true),
                  (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(detailEntries.value, (entry) => {
                    return (_openBlock(), _createElementBlock("div", {
                      key: entry.value,
                      class: "mlm-alias-row"
                    }, [
                      (editingAlias.value === entry.value)
                        ? (_openBlock(), _createElementBlock(_Fragment, { key: 0 }, [
                            _createVNode(_component_VTextField, {
                              modelValue: editValue.value,
                              "onUpdate:modelValue": _cache[3] || (_cache[3] = $event => ((editValue).value = $event)),
                              density: "compact",
                              "hide-details": "",
                              class: "mlm-alias-row__input",
                              onKeyup: _withKeys($event => (saveEdit(entry)), ["enter"])
                            }, null, 8, ["modelValue", "onKeyup"]),
                            _createVNode(_component_VBtn, {
                              size: "small",
                              color: "primary",
                              variant: "tonal",
                              loading: saving.value,
                              onClick: $event => (saveEdit(entry))
                            }, {
                              default: _withCtx(() => [...(_cache[38] || (_cache[38] = [
                                _createTextVNode(" 确定 ", -1)
                              ]))]),
                              _: 1
                            }, 8, ["loading", "onClick"]),
                            _createVNode(_component_VBtn, {
                              size: "small",
                              variant: "text",
                              onClick: cancelEdit
                            }, {
                              default: _withCtx(() => [...(_cache[39] || (_cache[39] = [
                                _createTextVNode("取消", -1)
                              ]))]),
                              _: 1
                            })
                          ], 64))
                        : (_openBlock(), _createElementBlock(_Fragment, { key: 1 }, [
                            _createVNode(_component_VChip, {
                              variant: "tonal",
                              size: "small"
                            }, {
                              default: _withCtx(() => [
                                _createTextVNode(_toDisplayString(entry.value), 1)
                              ]),
                              _: 2
                            }, 1024),
                            (entry.source)
                              ? (_openBlock(), _createBlock(_component_VChip, {
                                  key: 0,
                                  size: "x-small",
                                  variant: "flat",
                                  color: _unref(sourceMeta)(entry.source).color
                                }, {
                                  default: _withCtx(() => [
                                    _createTextVNode(_toDisplayString(_unref(sourceMeta)(entry.source).label), 1)
                                  ]),
                                  _: 2
                                }, 1032, ["color"]))
                              : _createCommentVNode("", true),
                            _createElementVNode("span", _hoisted_37, _toDisplayString(_unref(formatTimestamp)(entry.added_at)), 1),
                            _createVNode(_component_VSpacer),
                            _createVNode(_component_VBtn, {
                              size: "small",
                              variant: "text",
                              "prepend-icon": "mdi-pencil-outline",
                              onClick: $event => (startEdit(entry))
                            }, {
                              default: _withCtx(() => [...(_cache[40] || (_cache[40] = [
                                _createTextVNode(" 编辑 ", -1)
                              ]))]),
                              _: 1
                            }, 8, ["onClick"]),
                            _createVNode(_component_VBtn, {
                              size: "small",
                              variant: "text",
                              color: "error",
                              "prepend-icon": "mdi-delete-outline",
                              onClick: $event => (askDeleteAlias(entry))
                            }, {
                              default: _withCtx(() => [...(_cache[41] || (_cache[41] = [
                                _createTextVNode(" 删除 ", -1)
                              ]))]),
                              _: 1
                            }, 8, ["onClick"])
                          ], 64))
                    ]))
                  }), 128)),
                  _createElementVNode("div", _hoisted_38, [
                    _createVNode(_component_VTextField, {
                      modelValue: newAlias.value,
                      "onUpdate:modelValue": _cache[4] || (_cache[4] = $event => ((newAlias).value = $event)),
                      density: "compact",
                      "hide-details": "",
                      placeholder: "输入新别名，例如：宋雨琦",
                      class: "mlm-alias-row__input",
                      onKeyup: _withKeys(addAlias, ["enter"])
                    }, null, 8, ["modelValue"]),
                    _createVNode(_component_VBtn, {
                      color: "primary",
                      variant: "tonal",
                      "prepend-icon": "mdi-plus",
                      loading: adding.value,
                      onClick: addAlias
                    }, {
                      default: _withCtx(() => [...(_cache[42] || (_cache[42] = [
                        _createTextVNode(" 添加 ", -1)
                      ]))]),
                      _: 1
                    }, 8, ["loading"])
                  ])
                ]),
                _: 1
              })
            ]),
            _: 1
          }),
          _createElementVNode("div", _hoisted_39, [
            _createVNode(_component_VBtn, {
              "prepend-icon": "mdi-cloud-sync-outline",
              color: "primary",
              variant: "tonal",
              loading: refreshingArtist.value,
              onClick: refreshArtist
            }, {
              default: _withCtx(() => [...(_cache[43] || (_cache[43] = [
                _createTextVNode(" 从 MusicBrainz 刷新 ", -1)
              ]))]),
              _: 1
            }, 8, ["loading"]),
            _createVNode(_component_VSpacer),
            _createVNode(_component_VBtn, {
              "prepend-icon": "mdi-delete-forever-outline",
              color: "error",
              variant: "text",
              loading: deletingArtist.value,
              onClick: _cache[5] || (_cache[5] = $event => (deleteArtistOpen.value = true))
            }, {
              default: _withCtx(() => [...(_cache[44] || (_cache[44] = [
                _createTextVNode(" 删除该艺人 ", -1)
              ]))]),
              _: 1
            }, 8, ["loading"])
          ])
        ], 64)),
    _createVNode(_component_VDialog, {
      modelValue: createOpen.value,
      "onUpdate:modelValue": _cache[9] || (_cache[9] = $event => ((createOpen).value = $event)),
      "max-width": "520"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[45] || (_cache[45] = [
                _createTextVNode("新增艺人", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createVNode(_component_VTextField, {
                  modelValue: createArtist.value,
                  "onUpdate:modelValue": _cache[6] || (_cache[6] = $event => ((createArtist).value = $event)),
                  label: "艺人主名",
                  placeholder: "例如：宋雨琦",
                  density: "comfortable",
                  class: "mb-3",
                  "hide-details": "auto",
                  autofocus: "",
                  onKeyup: _withKeys(submitCreate, ["enter"])
                }, null, 8, ["modelValue"]),
                _createVNode(_component_VTextField, {
                  modelValue: createAliases.value,
                  "onUpdate:modelValue": _cache[7] || (_cache[7] = $event => ((createAliases).value = $event)),
                  label: "别名（可选）",
                  placeholder: "宋雨琦, 우기",
                  density: "comfortable",
                  class: "mb-3",
                  "hide-details": "auto",
                  hint: "多个别名用逗号或换行分隔"
                }, null, 8, ["modelValue"]),
                _cache[46] || (_cache[46] = _createElementVNode("div", { class: "text-caption mlm-muted" }, " 只填艺人主名时会去 MusicBrainz 自动采集；填了别名会按手工来源逐个添加。 ", -1))
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  disabled: creating.value,
                  onClick: _cache[8] || (_cache[8] = $event => (createOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[47] || (_cache[47] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }, 8, ["disabled"]),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  loading: creating.value,
                  onClick: submitCreate
                }, {
                  default: _withCtx(() => [...(_cache[48] || (_cache[48] = [
                    _createTextVNode(" 确定 ", -1)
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
      "onUpdate:modelValue": _cache[11] || (_cache[11] = $event => ((deleteAliasOpen).value = $event)),
      "max-width": "420"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[49] || (_cache[49] = [
                _createTextVNode("删除别名", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createTextVNode("确定删除别名「" + _toDisplayString(pendingAlias.value?.value) + "」吗？", 1)
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  onClick: _cache[10] || (_cache[10] = $event => (deleteAliasOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[50] || (_cache[50] = [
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
                  default: _withCtx(() => [...(_cache[51] || (_cache[51] = [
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
      "onUpdate:modelValue": _cache[13] || (_cache[13] = $event => ((deleteArtistOpen).value = $event)),
      "max-width": "420"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[52] || (_cache[52] = [
                _createTextVNode("删除艺人", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createTextVNode(" 确定删除「" + _toDisplayString(currentArtist.value?.artist) + "」及其全部别名与统计吗？此操作不可撤销。 ", 1)
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  onClick: _cache[12] || (_cache[12] = $event => (deleteArtistOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[53] || (_cache[53] = [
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
                  default: _withCtx(() => [...(_cache[54] || (_cache[54] = [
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
      modelValue: refreshResultOpen.value,
      "onUpdate:modelValue": _cache[15] || (_cache[15] = $event => ((refreshResultOpen).value = $event)),
      "max-width": "520"
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, null, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, null, {
              default: _withCtx(() => [...(_cache[55] || (_cache[55] = [
                _createTextVNode("全量刷新完成", -1)
              ]))]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                _createElementVNode("div", _hoisted_40, " 成功 " + _toDisplayString(refresh.ok) + " 位 · 失败 " + _toDisplayString(refresh.fail) + " 位 · 共 " + _toDisplayString(refresh.total) + " 位 ", 1),
                (refresh.failures.length)
                  ? (_openBlock(), _createBlock(_component_VAlert, {
                      key: 0,
                      type: "warning",
                      variant: "tonal",
                      density: "compact",
                      class: "mt-3"
                    }, {
                      default: _withCtx(() => [
                        (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(refresh.failures, (item) => {
                          return (_openBlock(), _createElementBlock("div", {
                            key: item.artist,
                            class: "text-caption"
                          }, _toDisplayString(item.artist) + "：" + _toDisplayString(item.message), 1))
                        }), 128))
                      ]),
                      _: 1
                    }))
                  : (_openBlock(), _createElementBlock("div", _hoisted_41, " 所有艺人均已从 MusicBrainz 刷新。 "))
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  onClick: _cache[14] || (_cache[14] = $event => (refreshResultOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[56] || (_cache[56] = [
                    _createTextVNode("知道了", -1)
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
      modelValue: settingsOpen.value,
      "onUpdate:modelValue": _cache[17] || (_cache[17] = $event => ((settingsOpen).value = $event)),
      "max-width": "1100",
      scrollable: ""
    }, {
      default: _withCtx(() => [
        _createVNode(_component_VCard, { style: { width: 'min(1100px, 94vw)' } }, {
          default: _withCtx(() => [
            _createVNode(_component_VCardTitle, { class: "d-flex align-center" }, {
              default: _withCtx(() => [
                _createVNode(_component_VIcon, {
                  icon: "mdi-cog",
                  color: "primary",
                  class: "mr-2"
                }),
                _cache[57] || (_cache[57] = _createTextVNode(" 多源歌词设置 ", -1))
              ]),
              _: 1
            }),
            _createVNode(_component_VCardText, null, {
              default: _withCtx(() => [
                (_openBlock(), _createBlock(ConfigForm, {
                  key: configKey.value,
                  ref_key: "configFormRef",
                  ref: configFormRef,
                  "initial-config": configInitial.value,
                  saving: settingsSaving.value
                }, null, 8, ["initial-config", "saving"]))
              ]),
              _: 1
            }),
            _createVNode(_component_VCardActions, null, {
              default: _withCtx(() => [
                _createVNode(_component_VSpacer),
                _createVNode(_component_VBtn, {
                  variant: "text",
                  disabled: settingsSaving.value,
                  onClick: _cache[16] || (_cache[16] = $event => (settingsOpen.value = false))
                }, {
                  default: _withCtx(() => [...(_cache[58] || (_cache[58] = [
                    _createTextVNode("取消", -1)
                  ]))]),
                  _: 1
                }, 8, ["disabled"]),
                _createVNode(_component_VBtn, {
                  color: "primary",
                  variant: "tonal",
                  loading: settingsSaving.value,
                  onClick: saveSettings
                }, {
                  default: _withCtx(() => [...(_cache[59] || (_cache[59] = [
                    _createTextVNode(" 保存 ", -1)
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
      "onUpdate:modelValue": _cache[18] || (_cache[18] = $event => ((snackbar.show) = $event)),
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
const Page = /*#__PURE__*/_export_sfc(_sfc_main, [['__scopeId',"data-v-68222139"]]);

export { Page as default };
