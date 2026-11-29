<script setup>
import { onMounted, reactive } from 'vue'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
})

const emit = defineEmits(['layout', 'close', 'save'])

const sourceOptions = [
  { title: '网易云音乐', value: 'netease' },
  { title: 'QQ 音乐', value: 'qqmusic' },
  { title: '酷狗音乐', value: 'kugou' },
]

const translationOptions = [
  { title: '合并为一行', value: 'merge' },
  { title: '同一时间戳两行', value: 'two_lines' },
  { title: '仅原文', value: 'original_only' },
]

const defaults = {
  enabled: true,
  enabled_sources: ['netease', 'qqmusic', 'kugou'],
  translation_mode: 'merge',
  request_interval: 0.3,
  timeout: 8,
  max_candidates: 4,
  mb_query_budget: 30,
}

/** 数字字段：空值回落默认值，其余转 Number，非法值同样回落。 */
function toNumber(value, fallback) {
  if (value === '' || value === null || value === undefined) return fallback
  const parsed = Number(value)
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

const initial = props.initialConfig || {}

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
})

onMounted(() => {
  emit('layout', { maxWidth: '56rem' })
})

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
  }
  emit('save', { ...(props.initialConfig || {}), ...payload })
}
</script>

<template>
  <div class="mlm-config">
    <div class="d-flex align-center justify-space-between mb-2">
      <div class="text-subtitle-1">
        多源歌词设置
        <span class="text-caption mlm-muted ml-2">保存后由系统写入配置并重新加载插件</span>
      </div>
      <VBtn
        icon="mdi-close"
        variant="text"
        size="small"
        title="关闭"
        aria-label="关闭"
        @click="emit('close')"
      />
    </div>

    <VAlert type="info" variant="tonal" class="mb-4" style="white-space: pre-line;">
      聚合网易云、QQ 音乐、酷狗三个歌词源，逐源串行探测并向宿主提供歌词候选，不写入任何文件。
      匹配要求标题命中且艺人对上（有艺人信息时），时长差超过 10 秒的候选直接淘汰。
    </VAlert>

    <VForm @submit.prevent="submit">
      <VRow>
        <VCol cols="12" md="3">
          <VSwitch
            v-model="form.enabled"
            label="启用插件"
            hint="总开关"
            persistent-hint
            color="primary"
          />
        </VCol>
        <VCol cols="12" md="9">
          <VSelect
            v-model="form.enabled_sources"
            :items="sourceOptions"
            label="启用的歌词源"
            multiple
            chips
            hint="三源逐首串行探测；单源失败不影响其它源"
            persistent-hint
          />
        </VCol>
      </VRow>

      <VRow>
        <VCol cols="12" md="4">
          <VSelect
            v-model="form.translation_mode"
            :items="translationOptions"
            label="翻译模式"
            hint="仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨"
            persistent-hint
          />
        </VCol>
        <VCol cols="12" md="4">
          <VTextField
            v-model="form.request_interval"
            label="请求间隔（秒）"
            type="number"
            step="0.1"
            placeholder="0.3"
            hint="同一域名相邻请求的最小间隔"
            persistent-hint
          />
        </VCol>
        <VCol cols="12" md="4">
          <VTextField
            v-model="form.timeout"
            label="请求超时（秒）"
            type="number"
            placeholder="8"
            hint="单首总预算固定 25 秒"
            persistent-hint
          />
        </VCol>
      </VRow>

      <VRow>
        <VCol cols="12" md="4">
          <VTextField
            v-model="form.max_candidates"
            label="最多候选数"
            type="number"
            placeholder="4"
            hint="每个源最多一条，超出时按匹配分截断"
            persistent-hint
          />
        </VCol>
        <VCol cols="12" md="4">
          <VTextField
            v-model="form.mb_query_budget"
            label="MusicBrainz 每小时查询上限"
            type="number"
            placeholder="30"
            hint="进程级预算，0 表示关闭自动采集"
            persistent-hint
          />
        </VCol>
      </VRow>

      <div class="d-flex justify-end mt-2">
        <VBtn variant="text" class="mr-2" @click="emit('close')">取消</VBtn>
        <VBtn color="primary" type="submit">保存</VBtn>
      </div>
    </VForm>
  </div>
</template>

<style scoped>
.mlm-config {
  width: 100%;
}
.mlm-muted {
  opacity: 0.7;
}
</style>
