<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import {
  aliasEntries,
  aliasPreview,
  countAliasSources,
  formatTimestamp,
  normalizeConfig,
  normalizeStats,
  sourceMeta,
  unwrapResponse,
} from '../utils.js'
import ConfigForm from './ConfigForm.vue'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
  initialTab: { type: String, default: 'list' },
  compact: { type: Boolean, default: false },
  showClose: { type: Boolean, default: false },
})

const emit = defineEmits(['action', 'close'])

const base = computed(() => `plugin/${props.pluginId}`)

const view = ref('list')
const loading = ref(false)
const records = ref([])
const keyword = ref('')
const currentArtist = ref(null)
const detailLoading = ref(false)

const snackbar = reactive({ show: false, text: '', color: 'success' })

/** 提示条统一入口。 */
function notify(text, color = 'success') {
  snackbar.text = text
  snackbar.color = color
  snackbar.show = true
}

/* ------------------------------ 页面内配置 ------------------------------ */
const settingsOpen = ref(false)
const settingsLoading = ref(false)
const settingsSaving = ref(false)
/** ConfigForm 实例：保存时从中取本地草稿快照。 */
const configFormRef = ref(null)
/** 本次打开弹窗的初始配置（只在创建表单实例时读取一次）。 */
const configInitial = ref(normalizeConfig({}))
/** 每次打开递增，强制重建表单实例，实现「打开即初始化」且无 watcher。 */
const configKey = ref(0)

/** 打开设置：先拉取宿主中已保存的配置，失败则回落到默认值。 */
async function openSettings() {
  settingsLoading.value = true
  try {
    const data = unwrapResponse(await props.api.get(base.value))
    configInitial.value = normalizeConfig(data || {})
  } catch (error) {
    configInitial.value = normalizeConfig({})
    const reason = error?.message ? `${error.message}，` : ''
    notify(`${reason}已填入默认配置`, 'warning')
  } finally {
    settingsLoading.value = false
    // 重建表单实例：新实例用上面的 configInitial 作为本地草稿的起点。
    configKey.value += 1
    settingsOpen.value = true
  }
}

/** 保存配置：PUT 完整配置对象，数字字段已由 normalizeConfig 转为 Number。 */
async function saveSettings() {
  if (settingsSaving.value) return
  // 从表单实例取本地草稿快照；实例不可用时回落到打开时的初始配置。
  const payload = normalizeConfig(configFormRef.value?.snapshot() || configInitial.value)
  const disabling = payload.enabled === false
  settingsSaving.value = true
  try {
    // 停用插件时先关弹窗：宿主可能在 PUT 期间卸载/重载组件。
    if (disabling) settingsOpen.value = false
    // unwrapResponse 会把 { success: false } 的响应转成异常，走统一错误提示。
    unwrapResponse(await props.api.put(base.value, payload))
    if (disabling) {
      notify('配置已保存，插件已停用；需要重新启用请回插件卡片开关')
    } else {
      settingsOpen.value = false
      notify('配置已保存，下一首歌生效')
    }
    emit('action')
  } catch (error) {
    // 对话框可能已关（停用场景），错误统一走全局 snackbar。
    notify(error?.message || '保存配置失败', 'error')
  } finally {
    settingsSaving.value = false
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
})
const refreshResultOpen = ref(false)

const refreshPercent = computed(() => {
  if (!refresh.total) return 0
  return Math.round((refresh.done / refresh.total) * 100)
})

/** 顶部统计卡数据。 */
const overview = computed(() => {
  const counts = countAliasSources(records.value)
  return {
    artists: records.value.length,
    aliases: counts.total,
    auto: counts.musicbrainz,
    manual: counts.manual,
  }
})

/** 按艺人名或别名做前端本地过滤。 */
const filteredRecords = computed(() => {
  const text = String(keyword.value ?? '').trim().toLowerCase()
  if (!text) return records.value
  return records.value.filter(record => {
    if (String(record.artist || '').toLowerCase().includes(text)) return true
    return aliasEntries(record).some(entry => entry.value.toLowerCase().includes(text))
  })
})

const detailEntries = computed(() => aliasEntries(currentArtist.value))
const detailStats = computed(() => normalizeStats(currentArtist.value?.stats))

/** 用最新记录覆盖列表中同主名的一行（不存在则追加）。 */
function patchRecord(record) {
  if (!record?.artist) return
  const index = records.value.findIndex(item => item.artist === record.artist)
  if (index >= 0) records.value[index] = record
  else records.value.push(record)
}

/** 拉取全部艺人别名记录。silent 用于写操作后的静默刷新。 */
async function loadRecords(silent = false) {
  if (!silent) loading.value = true
  try {
    const data = unwrapResponse(await props.api.get(`${base.value}/aliases`)) || {}
    records.value = Array.isArray(data.artists) ? data.artists : []
  } catch (error) {
    if (!silent) notify(error?.message || '加载别名库失败', 'error')
  } finally {
    if (!silent) loading.value = false
  }
}

/** 进入某位艺人的详情视图，并拉取最新单条记录。 */
function openDetail(record) {
  view.value = 'detail'
  currentArtist.value = record
  resetEditState()
  loadDetail()
}

/** 返回列表视图。 */
function backToList() {
  view.value = 'list'
  currentArtist.value = null
  resetEditState()
}

/** 拉取当前艺人详情。 */
async function loadDetail() {
  const artist = currentArtist.value?.artist
  if (!artist) return
  detailLoading.value = true
  try {
    const data = unwrapResponse(
      await props.api.get(`${base.value}/alias?artist=${encodeURIComponent(artist)}`),
    )
    if (data?.artist) {
      currentArtist.value = data
      patchRecord(data)
    }
  } catch (error) {
    notify(error?.message || '加载艺人详情失败', 'error')
  } finally {
    detailLoading.value = false
  }
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms))
}

let disposed = false

/** 全量刷新：逐个艺人调用刷新接口，间隔 1.1 秒避免打爆 MusicBrainz。 */
async function refreshAll() {
  if (refresh.running) return
  try {
    await loadRecords(true)
  } catch (error) {
    // loadRecords 内部已提示
  }
  const artists = records.value.map(record => record.artist).filter(Boolean)
  if (!artists.length) {
    notify('当前没有可刷新的艺人', 'info')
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
  })
  const failures = []
  for (let index = 0; index < artists.length; index += 1) {
    if (disposed) break
    const artist = artists[index]
    refresh.current = artist
    try {
      const result = unwrapResponse(
        await props.api.post(`${base.value}/alias/refresh`, { artist }),
      )
      refresh.ok += 1
      if (result?.record) patchRecord(result.record)
    } catch (error) {
      refresh.fail += 1
      failures.push({ artist, message: error?.message || '刷新失败' })
    }
    refresh.done = index + 1
    if (index < artists.length - 1) await sleep(1100)
  }
  refresh.current = ''
  refresh.running = false
  refresh.failures = failures
  try {
    await loadRecords(true)
  } catch (error) {
    // 忽略
  }
  refreshResultOpen.value = true
  emit('action')
}

/** 统一的写操作封装：成功后同步 record、提示后端 message。 */
async function postAction(path, body, label) {
  try {
    const result = unwrapResponse(await props.api.post(`${base.value}${path}`, body))
    if (result?.record) {
      currentArtist.value = result.record
      patchRecord(result.record)
    }
    notify(result?.message || `${label}成功`)
    emit('action')
    return result
  } catch (error) {
    notify(error?.message || `${label}失败`, 'error')
    return null
  }
}

/* ------------------------------ 别名编辑 ------------------------------ */
const editingAlias = ref('')
const editValue = ref('')
const saving = ref(false)

function startEdit(entry) {
  editingAlias.value = entry.value
  editValue.value = entry.value
}

function cancelEdit() {
  editingAlias.value = ''
  editValue.value = ''
}

function resetEditState() {
  cancelEdit()
  newAlias.value = ''
  pendingAlias.value = null
  deleteAliasOpen.value = false
  deleteArtistOpen.value = false
}

/** 保存别名修改。 */
async function saveEdit(entry) {
  const value = String(editValue.value ?? '').trim()
  if (!value) {
    notify('别名不能为空', 'warning')
    return
  }
  if (!currentArtist.value?.artist) return
  saving.value = true
  const result = await postAction(
    '/alias/update',
    { artist: currentArtist.value.artist, old_alias: entry.value, new_alias: value },
    '修改别名',
  )
  saving.value = false
  if (result) cancelEdit()
}

/* ------------------------------ 别名新增 ------------------------------ */
const newAlias = ref('')
const adding = ref(false)

async function addAlias() {
  const value = String(newAlias.value ?? '').trim()
  if (!value) {
    notify('请输入别名', 'warning')
    return
  }
  if (!currentArtist.value?.artist) return
  adding.value = true
  const result = await postAction(
    '/alias/add',
    { artist: currentArtist.value.artist, alias: value },
    '新增别名',
  )
  adding.value = false
  if (result) newAlias.value = ''
}

/* ------------------------------ 新增艺人 ------------------------------ */
const createOpen = ref(false)
const createArtist = ref('')
const createAliases = ref('')
const creating = ref(false)

function openCreate() {
  createArtist.value = ''
  createAliases.value = ''
  createOpen.value = true
}

/** 别名支持逗号（中英文）或换行分隔。 */
function parseAliases(text) {
  return String(text ?? '')
    .split(/[,，\n]/)
    .map(item => item.trim())
    .filter(Boolean)
}

function resetCreateState() {
  createOpen.value = false
  createArtist.value = ''
  createAliases.value = ''
}

async function submitCreate() {
  const artist = String(createArtist.value ?? '').trim()
  if (!artist) {
    notify('请输入艺人主名', 'warning')
    return
  }
  const aliases = parseAliases(createAliases.value)
  creating.value = true
  try {
    if (aliases.length) {
      // 手工来源逐个添加，任一失败记录后端 message。
      let failure = null
      for (const alias of aliases) {
        try {
          await props.api.post(`${base.value}/alias/add`, { artist, alias })
        } catch (error) {
          if (!failure) failure = error?.message || `添加别名「${alias}」失败`
        }
      }
      await loadRecords(true)
      resetCreateState()
      const record = records.value.find(item => item.artist === artist) || { artist }
      openDetail(record)
      if (failure) notify(failure, 'error')
      else notify(`已为「${artist}」添加 ${aliases.length} 个别名`)
    } else {
      // 无别名时让 MusicBrainz 自动采集，后端对不存在的艺人也会建档。
      const result = unwrapResponse(
        await props.api.post(`${base.value}/alias/refresh`, { artist }),
      )
      await loadRecords(true)
      resetCreateState()
      const record =
        records.value.find(item => item.artist === artist) || result?.record || { artist }
      openDetail(record)
      notify(result?.message || `已创建「${artist}」并从 MusicBrainz 采集别名`)
    }
    emit('action')
  } catch (error) {
    notify(error?.message || '新增艺人失败', 'error')
  } finally {
    creating.value = false
  }
}

/* ------------------------------ 删除操作 ------------------------------ */
const deleteAliasOpen = ref(false)
const pendingAlias = ref(null)
const deletingAlias = ref(false)

function askDeleteAlias(entry) {
  pendingAlias.value = entry
  deleteAliasOpen.value = true
}

async function confirmDeleteAlias() {
  const entry = pendingAlias.value
  deleteAliasOpen.value = false
  if (!entry || !currentArtist.value?.artist) return
  deletingAlias.value = true
  await postAction(
    '/alias/delete',
    { artist: currentArtist.value.artist, alias: entry.value },
    '删除别名',
  )
  deletingAlias.value = false
  pendingAlias.value = null
}

const deleteArtistOpen = ref(false)
const deletingArtist = ref(false)

async function confirmDeleteArtist() {
  deleteArtistOpen.value = false
  const artist = currentArtist.value?.artist
  if (!artist) return
  deletingArtist.value = true
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/artist/delete`, { artist }),
    )
    notify(result?.message || '已删除该艺人')
    emit('action')
    view.value = 'list'
    currentArtist.value = null
    await loadRecords(true)
  } catch (error) {
    notify(error?.message || '删除艺人失败', 'error')
  } finally {
    deletingArtist.value = false
  }
}

/* ------------------------------ MB 刷新 / 复制 ------------------------------ */
const refreshingArtist = ref(false)

async function refreshArtist() {
  const artist = currentArtist.value?.artist
  if (!artist) return
  refreshingArtist.value = true
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/refresh`, { artist }),
    )
    notify(
      `${result?.message || '已从 MusicBrainz 刷新'}：新增 ${result?.added ?? 0} · 更新 ${result?.changed ?? 0}`,
    )
    if (result?.record) {
      currentArtist.value = result.record
      patchRecord(result.record)
    } else {
      await loadDetail()
    }
    emit('action')
  } catch (error) {
    notify(error?.message || '从 MusicBrainz 刷新失败', 'error')
  } finally {
    refreshingArtist.value = false
  }
}

async function copyMbId() {
  const id = currentArtist.value?.mb_artist_id
  if (!id) return
  try {
    await navigator.clipboard.writeText(id)
    notify('已复制 MusicBrainz ID')
  } catch (error) {
    notify('复制失败，请手动选择文本', 'warning')
  }
}

onMounted(() => loadRecords())

onUnmounted(() => {
  disposed = true
})
</script>

<template>
  <div class="mlm-root" :class="{ 'mlm-root--compact': compact }">
    <div class="mlm-header">
      <div class="mlm-header__title">
        <VIcon icon="mdi-account-music" size="28" color="primary" class="mr-2" />
        <div>
          <div class="text-h6 font-weight-medium">艺人别名库</div>
          <div class="text-caption mlm-muted">
            跨语言艺人名匹配：主名优先，别名只参与评分，不写入音乐标签
          </div>
        </div>
      </div>
      <div class="mlm-header__actions">
        <VBtn
          v-if="view === 'list'"
          prepend-icon="mdi-account-plus-outline"
          variant="tonal"
          color="primary"
          @click="openCreate"
        >
          新增艺人
        </VBtn>
        <VBtn
          v-if="view === 'list'"
          prepend-icon="mdi-cog"
          variant="tonal"
          color="primary"
          :loading="settingsLoading"
          @click="openSettings"
        >
          设置
        </VBtn>

        <VBtn
          v-if="view === 'list'"
          prepend-icon="mdi-cloud-sync-outline"
          variant="tonal"
          color="primary"
          :loading="refresh.running"
          :disabled="!records.length"
          @click="refreshAll"
        >
          全量刷新
        </VBtn>
        <VBtn prepend-icon="mdi-refresh" variant="text" :loading="loading" @click="loadRecords()">
          刷新
        </VBtn>
        <VBtn
          v-if="showClose"
          icon="mdi-close"
          variant="text"
          aria-label="关闭"
          @click="emit('close')"
        />
      </div>
    </div>

    <VRow dense class="mlm-stats">
      <VCol cols="6" md="3">
        <VCard variant="tonal" class="mlm-stat">
          <VCardText class="d-flex align-center pa-3">
            <VIcon icon="mdi-account-multiple-outline" color="primary" class="mr-2" />
            <div>
              <div class="text-caption">艺人数</div>
              <div class="mlm-stat__value">{{ overview.artists }}</div>
            </div>
          </VCardText>
        </VCard>
      </VCol>
      <VCol cols="6" md="3">
        <VCard variant="tonal" class="mlm-stat">
          <VCardText class="d-flex align-center pa-3">
            <VIcon icon="mdi-tag-multiple-outline" color="info" class="mr-2" />
            <div>
              <div class="text-caption">别名总数</div>
              <div class="mlm-stat__value">{{ overview.aliases }}</div>
            </div>
          </VCardText>
        </VCard>
      </VCol>
      <VCol cols="6" md="3">
        <VCard variant="tonal" class="mlm-stat">
          <VCardText class="d-flex align-center pa-3">
            <VIcon icon="mdi-cloud-download-outline" color="success" class="mr-2" />
            <div>
              <div class="text-caption">自动采集数</div>
              <div class="mlm-stat__value">{{ overview.auto }}</div>
            </div>
          </VCardText>
        </VCard>
      </VCol>
      <VCol cols="6" md="3">
        <VCard variant="tonal" class="mlm-stat">
          <VCardText class="d-flex align-center pa-3">
            <VIcon icon="mdi-pencil-outline" color="warning" class="mr-2" />
            <div>
              <div class="text-caption">手工数</div>
              <div class="mlm-stat__value">{{ overview.manual }}</div>
            </div>
          </VCardText>
        </VCard>
      </VCol>
    </VRow>

    <div v-if="refresh.running" class="mlm-progress">
      <VProgressLinear :model-value="refreshPercent" color="primary" height="8" rounded />
      <div class="text-caption mlm-muted mt-1">
        正在刷新 MusicBrainz：{{ refresh.done }} / {{ refresh.total }}
        <span v-if="refresh.current">· {{ refresh.current }}</span>
      </div>
    </div>

    <!-- 视图一：艺人列表 -->
    <template v-if="view === 'list'">
      <div class="mlm-toolbar">
        <VTextField
          v-model="keyword"
          prepend-inner-icon="mdi-magnify"
          placeholder="搜索艺人或别名"
          clearable
          density="comfortable"
          hide-details
          class="mlm-toolbar__search"
        />
        <VSpacer />
        <div class="text-body-2 mlm-muted">共 {{ filteredRecords.length }} 位艺人</div>
      </div>

      <VProgressLinear v-if="loading" indeterminate color="primary" class="mb-2" />

      <div v-if="!loading && !filteredRecords.length" class="mlm-empty">
        <VIcon icon="mdi-music-box-multiple-outline" size="42" class="mb-2 mlm-muted" />
        <div v-if="!records.length" class="text-body-1 mlm-muted">
          还没有采集到别名：先正常刮削一张专辑，或点全量刷新
        </div>
        <div v-else class="text-body-1 mlm-muted">没有匹配「{{ keyword }}」的艺人</div>
      </div>

      <VTable v-else density="comfortable" class="mlm-table">
        <thead>
          <tr>
            <th>艺人</th>
            <th>别名</th>
            <th>来源</th>
            <th>更新时间</th>
            <th>命中次数</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in filteredRecords"
            :key="row.artist"
            class="mlm-row"
            @click="openDetail(row)"
          >
            <td>
              <div class="mlm-artist">{{ row.artist }}</div>
              <div class="text-caption mlm-muted">{{ row.alias_count || 0 }} 个别名</div>
            </td>
            <td>
              <div class="mlm-chips">
                <VChip
                  v-for="name in aliasPreview(row).shown"
                  :key="name"
                  size="small"
                  variant="tonal"
                >
                  {{ name }}
                </VChip>
                <VChip v-if="aliasPreview(row).more" size="small" variant="outlined">
                  +{{ aliasPreview(row).more }}
                </VChip>
                <span v-if="!row.alias_count" class="text-caption mlm-muted">暂无别名</span>
              </div>
            </td>
            <td>
              <div class="mlm-chips">
                <VChip
                  v-for="source in row.sources || []"
                  :key="source"
                  size="x-small"
                  variant="flat"
                  :color="sourceMeta(source).color"
                >
                  {{ sourceMeta(source).label }}
                </VChip>
                <span v-if="!(row.sources || []).length" class="text-caption mlm-muted">—</span>
              </div>
            </td>
            <td class="text-caption">{{ formatTimestamp(row.updated_at) }}</td>
            <td class="text-caption">
              {{ normalizeStats(row.stats).artist_hits }} /
              {{ normalizeStats(row.stats).queries }}
            </td>
          </tr>
        </tbody>
      </VTable>
      <div class="text-caption mlm-muted mt-2">命中次数：艺人命中 / 查询次数</div>
    </template>

    <!-- 视图二：艺人详情 -->
    <template v-else>
      <div class="mlm-detail-head">
        <VBtn prepend-icon="mdi-arrow-left" variant="text" @click="backToList">返回</VBtn>
        <div class="mlm-detail-title">
          <VIcon icon="mdi-account-music" color="primary" class="mr-2" />
          <span class="text-h6">{{ currentArtist?.artist }}</span>
        </div>
        <VSpacer />
        <div v-if="currentArtist?.mb_artist_id" class="mlm-mbid">
          <span class="text-caption mlm-muted">MB ID：{{ currentArtist.mb_artist_id }}</span>
          <VBtn
            size="small"
            variant="text"
            prepend-icon="mdi-content-copy"
            @click="copyMbId"
          >
            复制
          </VBtn>
        </div>
        <!-- 详情视图顶部工具条（返回行右侧）的设置入口，与列表共用 openSettings() 和页面根部的同一个弹窗 -->
        <VBtn
          prepend-icon="mdi-cog"
          variant="tonal"
          color="primary"
          :loading="settingsLoading"
          @click="openSettings"
        >
          设置
        </VBtn>
      </div>

      <VProgressLinear v-if="detailLoading" indeterminate color="primary" class="mb-2" />

      <VRow dense class="mb-2">
        <VCol cols="6" sm="3">
          <VCard variant="tonal">
            <VCardText class="pa-3">
              <div class="text-caption mlm-muted">查询次数</div>
              <div class="mlm-stat__value">{{ detailStats.queries }}</div>
            </VCardText>
          </VCard>
        </VCol>
        <VCol cols="6" sm="3">
          <VCard variant="tonal">
            <VCardText class="pa-3">
              <div class="text-caption mlm-muted">艺人命中</div>
              <div class="mlm-stat__value">{{ detailStats.artist_hits }}</div>
            </VCardText>
          </VCard>
        </VCol>
        <VCol cols="6" sm="3">
          <VCard variant="tonal">
            <VCardText class="pa-3">
              <div class="text-caption mlm-muted">艺人未命中</div>
              <div class="mlm-stat__value">{{ detailStats.artist_misses }}</div>
            </VCardText>
          </VCard>
        </VCol>
        <VCol cols="6" sm="3">
          <VCard variant="tonal">
            <VCardText class="pa-3">
              <div class="text-caption mlm-muted">最近出现</div>
              <div class="text-body-2">{{ formatTimestamp(detailStats.last_seen_at) }}</div>
            </VCardText>
          </VCard>
        </VCol>
      </VRow>

      <VCard variant="outlined" class="mlm-panel">
        <VCardText>
          <div class="d-flex align-center mb-2">
            <div class="text-subtitle-1">别名（{{ detailEntries.length }}）</div>
            <VSpacer />
            <span class="text-caption mlm-muted">修改后立即写入插件数据</span>
          </div>

          <div v-if="!detailEntries.length" class="text-body-2 mlm-muted mb-2">
            该艺人还没有别名，可在下方手工添加。
          </div>

          <div v-for="entry in detailEntries" :key="entry.value" class="mlm-alias-row">
            <template v-if="editingAlias === entry.value">
              <VTextField
                v-model="editValue"
                density="compact"
                hide-details
                class="mlm-alias-row__input"
                @keyup.enter="saveEdit(entry)"
              />
              <VBtn
                size="small"
                color="primary"
                variant="tonal"
                :loading="saving"
                @click="saveEdit(entry)"
              >
                确定
              </VBtn>
              <VBtn size="small" variant="text" @click="cancelEdit">取消</VBtn>
            </template>
            <template v-else>
              <VChip variant="tonal" size="small">{{ entry.value }}</VChip>
              <VChip
                v-if="entry.source"
                size="x-small"
                variant="flat"
                :color="sourceMeta(entry.source).color"
              >
                {{ sourceMeta(entry.source).label }}
              </VChip>
              <span class="text-caption mlm-muted">{{ formatTimestamp(entry.added_at) }}</span>
              <VSpacer />
              <VBtn
                size="small"
                variant="text"
                prepend-icon="mdi-pencil-outline"
                @click="startEdit(entry)"
              >
                编辑
              </VBtn>
              <VBtn
                size="small"
                variant="text"
                color="error"
                prepend-icon="mdi-delete-outline"
                @click="askDeleteAlias(entry)"
              >
                删除
              </VBtn>
            </template>
          </div>

          <div class="mlm-alias-row mlm-alias-row--add">
            <VTextField
              v-model="newAlias"
              density="compact"
              hide-details
              placeholder="输入新别名，例如：宋雨琦"
              class="mlm-alias-row__input"
              @keyup.enter="addAlias"
            />
            <VBtn
              color="primary"
              variant="tonal"
              prepend-icon="mdi-plus"
              :loading="adding"
              @click="addAlias"
            >
              添加
            </VBtn>
          </div>
        </VCardText>
      </VCard>

      <div class="mlm-detail-actions">
        <VBtn
          prepend-icon="mdi-cloud-sync-outline"
          color="primary"
          variant="tonal"
          :loading="refreshingArtist"
          @click="refreshArtist"
        >
          从 MusicBrainz 刷新
        </VBtn>
        <VSpacer />
        <VBtn
          prepend-icon="mdi-delete-forever-outline"
          color="error"
          variant="text"
          :loading="deletingArtist"
          @click="deleteArtistOpen = true"
        >
          删除该艺人
        </VBtn>
      </div>
    </template>

    <!-- 新增艺人 -->
    <VDialog v-model="createOpen" max-width="520">
      <VCard>
        <VCardTitle>新增艺人</VCardTitle>
        <VCardText>
          <VTextField
            v-model="createArtist"
            label="艺人主名"
            placeholder="例如：宋雨琦"
            density="comfortable"
            class="mb-3"
            hide-details="auto"
            autofocus
            @keyup.enter="submitCreate"
          />
          <VTextField
            v-model="createAliases"
            label="别名（可选）"
            placeholder="宋雨琦, 우기"
            density="comfortable"
            class="mb-3"
            hide-details="auto"
            hint="多个别名用逗号或换行分隔"
          />
          <div class="text-caption mlm-muted">
            只填艺人主名时会去 MusicBrainz 自动采集；填了别名会按手工来源逐个添加。
          </div>
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" :disabled="creating" @click="createOpen = false">取消</VBtn>
          <VBtn color="primary" variant="tonal" :loading="creating" @click="submitCreate">
            确定
          </VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 删除别名确认 -->
    <VDialog v-model="deleteAliasOpen" max-width="420">
      <VCard>
        <VCardTitle>删除别名</VCardTitle>
        <VCardText>确定删除别名「{{ pendingAlias?.value }}」吗？</VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" @click="deleteAliasOpen = false">取消</VBtn>
          <VBtn color="error" variant="tonal" :loading="deletingAlias" @click="confirmDeleteAlias">
            删除
          </VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 删除艺人确认 -->
    <VDialog v-model="deleteArtistOpen" max-width="420">
      <VCard>
        <VCardTitle>删除艺人</VCardTitle>
        <VCardText>
          确定删除「{{ currentArtist?.artist }}」及其全部别名与统计吗？此操作不可撤销。
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" @click="deleteArtistOpen = false">取消</VBtn>
          <VBtn color="error" variant="tonal" :loading="deletingArtist" @click="confirmDeleteArtist">
            删除
          </VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 全量刷新结果 -->
    <VDialog v-model="refreshResultOpen" max-width="520">
      <VCard>
        <VCardTitle>全量刷新完成</VCardTitle>
        <VCardText>
          <div class="text-body-2">
            成功 {{ refresh.ok }} 位 · 失败 {{ refresh.fail }} 位 · 共 {{ refresh.total }} 位
          </div>
          <VAlert
            v-if="refresh.failures.length"
            type="warning"
            variant="tonal"
            density="compact"
            class="mt-3"
          >
            <div v-for="item in refresh.failures" :key="item.artist" class="text-caption">
              {{ item.artist }}：{{ item.message }}
            </div>
          </VAlert>
          <div v-else class="text-caption mlm-muted mt-2">
            所有艺人均已从 MusicBrainz 刷新。
          </div>
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn color="primary" variant="tonal" @click="refreshResultOpen = false">知道了</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 页面内配置 -->
    <!-- max-width 作用于弹窗内容层；:style 用 min() 保证小于 1100px 的屏幕不溢出 -->
    <VDialog v-model="settingsOpen" max-width="1100" scrollable>
      <VCard :style="{ width: 'min(1100px, 94vw)' }">
        <VCardTitle class="d-flex align-center">
          <VIcon icon="mdi-cog" color="primary" class="mr-2" />
          多源歌词设置
        </VCardTitle>
        <VCardText>
          <ConfigForm
            :key="configKey"
            ref="configFormRef"
            :initial-config="configInitial"
            :saving="settingsSaving"
          />
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" :disabled="settingsSaving" @click="settingsOpen = false">取消</VBtn>
          <VBtn color="primary" variant="tonal" :loading="settingsSaving" @click="saveSettings">
            保存
          </VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <VSnackbar v-model="snackbar.show" :color="snackbar.color" :timeout="3200" location="bottom">
      {{ snackbar.text }}
    </VSnackbar>
  </div>
</template>

<style scoped>
.mlm-root {
  padding: 4px 0;
}

.mlm-root--compact {
  max-width: 1100px;
}

.mlm-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 16px;
}

.mlm-header__title {
  display: flex;
  align-items: center;
  min-width: 0;
}

.mlm-header__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.mlm-muted {
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
}

.mlm-stats {
  margin-bottom: 12px;
}

.mlm-stat {
  height: 100%;
}

.mlm-stat__value {
  font-size: 1.25rem;
  font-weight: 600;
}

.mlm-progress {
  margin-bottom: 16px;
}

.mlm-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 12px;
}

.mlm-toolbar__search {
  max-width: 360px;
}

.mlm-table {
  background: transparent;
}

.mlm-row {
  cursor: pointer;
}

.mlm-row:hover {
  background: rgba(var(--v-theme-primary), 0.06);
}

.mlm-artist {
  font-weight: 600;
}

.mlm-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}

.mlm-empty {
  padding: 48px 16px;
  text-align: center;
}

.mlm-detail-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.mlm-detail-title {
  display: flex;
  align-items: center;
  min-width: 0;
}

.mlm-mbid {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}

.mlm-panel {
  margin-bottom: 16px;
}

.mlm-alias-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
}

.mlm-alias-row:last-child {
  border-bottom: none;
}

.mlm-alias-row__input {
  flex: 1 1 220px;
  max-width: 320px;
}

.mlm-alias-row--add {
  margin-top: 8px;
  border-bottom: none;
}

.mlm-detail-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
</style>
