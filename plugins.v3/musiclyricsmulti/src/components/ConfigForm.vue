<script setup>
import { reactive, watch } from 'vue'
import { normalizeConfig } from '../utils.js'

const props = defineProps({
  modelValue: { type: Object, default: () => ({}) },
  saving: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue'])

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

/** 本地表单：始终是规范化后的完整配置。 */
const form = reactive(normalizeConfig(props.modelValue))

/** 最近一次对外发出的对象，用于区分「自己的回写」和「外部的重新赋值」。 */
let lastEmitted = null

// 外部传入新配置（例如打开设置对话框时拉到的值）时同步到本地表单。
watch(
  () => props.modelValue,
  value => {
    if (value === lastEmitted) return
    Object.assign(form, normalizeConfig(value))
  },
)

// 任意字段变化都对外发出完整配置，父组件用 v-model 接收。
watch(
  form,
  () => {
    const payload = normalizeConfig(form)
    lastEmitted = payload
    emit('update:modelValue', payload)
  },
  { deep: true },
)
</script>

<template>
  <div class="mlm-config-form">
    <VAlert type="info" variant="tonal" class="mb-4" style="white-space: pre-line;">
      聚合网易云、QQ 音乐、酷狗三个歌词源，逐源串行探测并向宿主提供歌词候选，不写入任何文件。
      匹配要求标题命中且艺人对上（有艺人信息时），时长差超过 10 秒的候选直接淘汰。
    </VAlert>

    <VRow>
      <VCol cols="12">
        <VSwitch
          v-model="form.enabled"
          label="启用插件"
          hint="总开关"
          persistent-hint
          color="primary"
          :disabled="saving"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12">
        <VSelect
          v-model="form.enabled_sources"
          :items="sourceOptions"
          label="启用的歌词源"
          multiple
          chips
          hint="三源逐首串行探测；单源失败不影响其它源"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VSelect
          v-model="form.translation_mode"
          :items="translationOptions"
          label="翻译模式"
          hint="仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
      <VCol cols="12" md="6">
        <VTextField
          v-model="form.request_interval"
          label="请求间隔（秒）"
          type="number"
          step="0.1"
          placeholder="0.3"
          variant="outlined"
          hint="同一域名相邻请求的最小间隔"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VTextField
          v-model="form.timeout"
          label="请求超时（秒）"
          type="number"
          placeholder="8"
          variant="outlined"
          hint="单首总预算固定 25 秒"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
      <VCol cols="12" md="6">
        <VTextField
          v-model="form.max_candidates"
          label="最多候选数"
          type="number"
          placeholder="4"
          variant="outlined"
          hint="每个源最多一条，超出时按匹配分截断"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VTextField
          v-model="form.mb_query_budget"
          label="MusicBrainz 每小时查询上限"
          type="number"
          placeholder="30"
          variant="outlined"
          hint="进程级预算，0 表示关闭自动采集"
          persistent-hint
          :disabled="saving"
        />
      </VCol>
    </VRow>
  </div>
</template>

<style scoped>
.mlm-config-form {
  width: 100%;
}
</style>
