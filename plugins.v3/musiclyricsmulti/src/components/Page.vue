<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import {
  aliasEntries,
  countAliasSources,
  sourceMeta,
  unwrapResponse,
} from '../utils.js'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
  initialTab: { type: String, default: 'list' },
  compact: { type: Boolean, default: false },
  showClose: { type: Boolean, default: false },
})

const emit = defineEmits(['action', 'close'])

const base = computed(() => `plugin/${props.pluginId}`)

/** 页面提示条文案：明确数据来源与“仅手工写入”。 */
const SOURCE_HINT =
  '数据来源：MoviePilot 原生音乐艺人别名库（PostgreSQL / musicartistalias）。' +
  '插件不会自动写入，只有在本页新增、修改、删除时才会保存。'

const loading = ref(false)
const records = ref([])
const keyword = ref('')
const sourceInfo = ref(null)

const snackbar = reactive({ show: false, text: '', color: 'success' })

/** 提示条统一入口。 */
function notify(text, color = 'success') {
  snackbar.text = text
  snackbar.color = color
  snackbar.show = true
}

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

/** 按规范名、别名或 MB ID 做前端本地过滤。 */
const filteredRecords = computed(() => {
  const text = String(keyword.value ?? '').trim().toLowerCase()
  if (!text) return records.value
  return records.value.filter(record => {
    if (String(record.artist || '').toLowerCase().includes(text)) return true
    if (String(record.mb_artist_id || '').toLowerCase().includes(text)) return true
    return aliasEntries(record).some(entry => entry.value.toLowerCase().includes(text))
  })
})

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
)

/* ------------------------------ 艺人详情 ------------------------------ */
const detailOpen = ref(false)
const detailArtist = ref('')

/** 详情弹窗始终从最新 records 派生，编辑/删除后自动同步。 */
const detailRecord = computed(
  () =>
    records.value.find(
      item =>
        (item.mb_artist_id && item.mb_artist_id === detailArtist.value) ||
        item.artist === detailArtist.value,
    ) || null,
)

const detailEntries = computed(() => (detailRecord.value ? aliasEntries(detailRecord.value) : []))

function openDetail(record) {
  detailArtist.value = record.mb_artist_id || record.artist
  detailOpen.value = true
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

/** 拉取数据来源说明（可选接口，失败时沿用本地提示文案）。 */
async function loadSource() {
  try {
    sourceInfo.value = unwrapResponse(await props.api.get(`${base.value}/source`))
  } catch (error) {
    sourceInfo.value = null
  }
}

/* ------------------------------ 新增别名 ------------------------------ */
const addOpen = ref(false)
const addForm = reactive({ artist: '', alias: '', mb_artist_id: '' })
const adding = ref(false)

function openAdd(record = null) {
  addForm.artist = record?.artist || ''
  addForm.alias = ''
  addForm.mb_artist_id = record?.mb_artist_id || ''
  addOpen.value = true
}

async function submitAdd() {
  const artist = String(addForm.artist ?? '').trim()
  const alias = String(addForm.alias ?? '').trim()
  const mbArtistId = String(addForm.mb_artist_id ?? '').trim()
  if (!artist || !alias) {
    notify('规范名与别名不能为空', 'warning')
    return
  }
  adding.value = true
  try {
    const body = { artist, alias }
    if (mbArtistId) body.mb_artist_id = mbArtistId
    const result = unwrapResponse(await props.api.post(`${base.value}/alias/add`, body))
    notify(result?.message || '已新增别名')
    addOpen.value = false
    await loadRecords(true)
    emit('action')
  } catch (error) {
    notify(error?.message || '新增别名失败', 'error')
  } finally {
    adding.value = false
  }
}

/* ------------------------------ 修改别名 ------------------------------ */
const editOpen = ref(false)
const editForm = reactive({ artist: '', old_alias: '', new_alias: '' })
const saving = ref(false)

function openEdit(record, entry) {
  editForm.artist = record.artist
  editForm.old_alias = entry.value
  editForm.new_alias = entry.value
  editOpen.value = true
}

async function submitEdit() {
  const newAlias = String(editForm.new_alias ?? '').trim()
  if (!newAlias) {
    notify('别名不能为空', 'warning')
    return
  }
  saving.value = true
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/update`, {
        artist: editForm.artist,
        old_alias: editForm.old_alias,
        new_alias: newAlias,
      }),
    )
    notify(result?.message || '已修改别名')
    editOpen.value = false
    await loadRecords(true)
    emit('action')
  } catch (error) {
    notify(error?.message || '修改别名失败', 'error')
  } finally {
    saving.value = false
  }
}

/* ------------------------------ 删除操作 ------------------------------ */
const deleteAliasOpen = ref(false)
const pendingAlias = ref(null)
const deletingAlias = ref(false)

function askDeleteAlias(record, entry) {
  pendingAlias.value = { record, entry }
  deleteAliasOpen.value = true
}

async function confirmDeleteAlias() {
  const pending = pendingAlias.value
  deleteAliasOpen.value = false
  if (!pending?.record?.artist || !pending?.entry?.value) return
  deletingAlias.value = true
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/alias/delete`, {
        artist: pending.record.artist,
        alias: pending.entry.value,
      }),
    )
    notify(result?.message || '已删除别名')
    await loadRecords(true)
    emit('action')
  } catch (error) {
    notify(error?.message || '删除别名失败', 'error')
  } finally {
    deletingAlias.value = false
    pendingAlias.value = null
  }
}

const deleteArtistOpen = ref(false)
const pendingArtist = ref(null)
const deletingArtist = ref(false)

function askDeleteArtist(record) {
  pendingArtist.value = record
  deleteArtistOpen.value = true
}

async function confirmDeleteArtist() {
  const record = pendingArtist.value
  deleteArtistOpen.value = false
  if (!record?.artist) return
  deletingArtist.value = true
  try {
    const result = unwrapResponse(
      await props.api.post(`${base.value}/artist/delete`, { artist: record.artist }),
    )
    notify(result?.message || '已删除该艺人全部别名')
    detailOpen.value = false
    await loadRecords(true)
    emit('action')
  } catch (error) {
    notify(error?.message || '删除该艺人失败', 'error')
  } finally {
    deletingArtist.value = false
    pendingArtist.value = null
  }
}

onMounted(() => {
  loadRecords()
  loadSource()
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
          prepend-icon="mdi-plus"
          variant="tonal"
          color="primary"
          @click="openAdd()"
        >
          新增别名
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

    <VAlert type="info" variant="tonal" density="compact" class="mb-4">
      {{ SOURCE_HINT }}
      <span v-if="sourceInfo?.source" class="text-caption mlm-muted d-block mt-1">
        接口数据源：{{ sourceInfo.source }} · 自动写入：{{ sourceInfo.readonly_auto ? '关闭' : '开启' }}
      </span>
    </VAlert>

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
            <VIcon icon="mdi-cloud-outline" color="success" class="mr-2" />
            <div>
              <div class="text-caption">带语言/类型</div>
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
              <div class="text-caption">手工/无元数据</div>
              <div class="mlm-stat__value">{{ overview.manual }}</div>
            </div>
          </VCardText>
        </VCard>
      </VCol>
    </VRow>

    <div class="mlm-toolbar">
      <VTextField
        v-model="keyword"
        prepend-inner-icon="mdi-magnify"
        placeholder="搜索规范名、别名或 MB ID"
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
        当前表为空。MP 在成功解析艺人规范名后会自动写入；你也可以在这里手工添加。
      </div>
      <div v-else class="text-body-1 mlm-muted">没有匹配「{{ keyword }}」的艺人</div>
    </div>

    <VTable v-else density="comfortable" class="mlm-table">
      <thead>
        <tr>
          <th>规范名</th>
          <th>别名数</th>
          <th>MusicBrainz 艺人 ID</th>
          <th>来源</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in tableRows" :key="row.key" class="mlm-row">
          <td>
            <VBtn
              variant="text"
              color="primary"
              class="mlm-artist-link"
              append-icon="mdi-chevron-right"
              @click="openDetail(row.record)"
            >
              {{ row.record.artist }}
            </VBtn>
          </td>
          <td class="text-caption">{{ row.count }}</td>
          <td class="text-caption mlm-mbid-cell">{{ show(row.record.mb_artist_id) }}</td>
          <td>
            <VChip
              v-if="row.record.sources?.length"
              size="x-small"
              variant="flat"
              :color="sourceMeta(row.record.sources[0]).color"
            >
              {{ row.record.sources.map(item => sourceMeta(item).label).join(' / ') }}
            </VChip>
            <span v-else class="text-caption mlm-muted">—</span>
          </td>
          <td>
            <div class="mlm-row-actions">
              <VBtn
                size="small"
                variant="text"
                color="primary"
                prepend-icon="mdi-eye-outline"
                @click="openDetail(row.record)"
              >
                查看别名
              </VBtn>
              <VBtn
                size="small"
                variant="text"
                prepend-icon="mdi-plus"
                @click="openAdd(row.record)"
              >
                新增别名
              </VBtn>
              <VBtn
                size="small"
                variant="text"
                color="error"
                prepend-icon="mdi-delete-forever-outline"
                @click="askDeleteArtist(row.record)"
              >
                删除该艺人全部别名
              </VBtn>
            </div>
          </td>
        </tr>
      </tbody>
    </VTable>

    <!-- 艺人详情：别名放在弹窗里，不摊在列表上 -->
    <VDialog v-model="detailOpen" max-width="760" scrollable>
      <VCard>
        <VCardTitle class="d-flex align-center">
          <VIcon icon="mdi-account-music" color="primary" class="mr-2" />
          <span>{{ detailRecord?.artist || detailArtist }}</span>
          <VSpacer />
          <VBtn icon="mdi-close" variant="text" aria-label="关闭" @click="detailOpen = false" />
        </VCardTitle>
        <VCardSubtitle class="mlm-mbid-cell">
          MusicBrainz 艺人 ID：{{ show(detailRecord?.mb_artist_id) }}
          <span class="ml-2">别名 {{ detailEntries.length }} 条</span>
        </VCardSubtitle>
        <VCardText>
          <div v-if="!detailEntries.length" class="text-body-2 mlm-muted py-4">
            该艺人暂无别名记录。
          </div>
          <VTable v-else density="comfortable" class="mlm-table">
            <thead>
              <tr>
                <th>别名</th>
                <th>语言</th>
                <th>类型</th>
                <th>首选</th>
                <th>显示名</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(entry, index) in detailEntries" :key="`${entry.value}-${index}`">
                <td>
                  <VChip variant="tonal" size="small">{{ entry.value }}</VChip>
                </td>
                <td class="text-caption">{{ show(entry.locale) }}</td>
                <td class="text-caption">{{ show(entry.type) }}</td>
                <td class="text-caption">{{ showPrimary(entry.primary) }}</td>
                <td class="text-caption">{{ show(entry.display_name) }}</td>
                <td>
                  <div class="mlm-row-actions">
                    <VBtn
                      size="small"
                      variant="text"
                      prepend-icon="mdi-pencil-outline"
                      @click="openEdit(detailRecord, entry)"
                    >
                      修改
                    </VBtn>
                    <VBtn
                      size="small"
                      variant="text"
                      color="error"
                      prepend-icon="mdi-delete-outline"
                      @click="askDeleteAlias(detailRecord, entry)"
                    >
                      删除
                    </VBtn>
                  </div>
                </td>
              </tr>
            </tbody>
          </VTable>
        </VCardText>
        <VCardActions>
          <VBtn
            v-if="detailRecord"
            variant="text"
            color="error"
            prepend-icon="mdi-delete-forever-outline"
            @click="askDeleteArtist(detailRecord)"
          >
            删除该艺人全部别名
          </VBtn>
          <VSpacer />
          <VBtn
            color="primary"
            variant="tonal"
            prepend-icon="mdi-plus"
            @click="openAdd(detailRecord)"
          >
            新增别名
          </VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 新增别名 -->
    <VDialog v-model="addOpen" max-width="540">
      <VCard>
        <VCardTitle>新增别名</VCardTitle>
        <VCardText>
          <VTextField
            v-model="addForm.artist"
            label="规范名"
            placeholder="例如：宋雨琦"
            density="comfortable"
            class="mb-3"
            hide-details="auto"
            autofocus
          />
          <VTextField
            v-model="addForm.alias"
            label="别名"
            placeholder="例如：YUQI"
            density="comfortable"
            class="mb-3"
            hide-details="auto"
            @keyup.enter="submitAdd"
          />
          <VTextField
            v-model="addForm.mb_artist_id"
            label="MusicBrainz 艺人 ID"
            placeholder="36 位 UUID"
            density="comfortable"
            hide-details="auto"
            hint="已有规范名时可留空；新艺人必须填写 36 位 UUID"
            persistent-hint
          />
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" :disabled="adding" @click="addOpen = false">取消</VBtn>
          <VBtn color="primary" variant="tonal" :loading="adding" @click="submitAdd">确定</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 修改别名 -->
    <VDialog v-model="editOpen" max-width="480">
      <VCard>
        <VCardTitle>修改别名</VCardTitle>
        <VCardText>
          <div class="text-caption mlm-muted mb-2">
            {{ editForm.artist }} · 原别名：{{ editForm.old_alias }}
          </div>
          <VTextField
            v-model="editForm.new_alias"
            label="新别名"
            density="comfortable"
            hide-details="auto"
            autofocus
            @keyup.enter="submitEdit"
          />
        </VCardText>
        <VCardActions>
          <VSpacer />
          <VBtn variant="text" :disabled="saving" @click="editOpen = false">取消</VBtn>
          <VBtn color="primary" variant="tonal" :loading="saving" @click="submitEdit">确定</VBtn>
        </VCardActions>
      </VCard>
    </VDialog>

    <!-- 删除别名确认 -->
    <VDialog v-model="deleteAliasOpen" max-width="420">
      <VCard>
        <VCardTitle>删除别名</VCardTitle>
        <VCardText>
          确定删除「{{ pendingAlias?.record?.artist }}」的别名「{{ pendingAlias?.entry?.value }}」吗？
        </VCardText>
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
        <VCardTitle>删除该艺人全部别名</VCardTitle>
        <VCardText>
          确定删除「{{ pendingArtist?.artist }}」在 musicartistalias 表中的全部行吗？此操作不可撤销。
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

.mlm-row:hover {
  background: rgba(var(--v-theme-primary), 0.06);
}

.mlm-artist {
  font-weight: 600;
}

.mlm-artist-link {
  font-weight: 600;
  padding-left: 0;
  text-transform: none;
  justify-content: flex-start;
}

.mlm-mbid-cell {
  word-break: break-all;
  max-width: 280px;
}

.mlm-row-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px;
}

.mlm-empty {
  padding: 48px 16px;
  text-align: center;
}
</style>
