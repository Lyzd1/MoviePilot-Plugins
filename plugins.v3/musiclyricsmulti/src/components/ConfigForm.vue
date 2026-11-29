<script setup>
import { computed } from 'vue'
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

/**
 * 无本地副本的单向数据流：表单值直接由外部 modelValue 规范化得到，
 * 任何字段变更都立即发出一个完整的新配置，不再有 watcher 回写本地 state。
 */
const form = computed(() => normalizeConfig(props.modelValue))

/** 修改单个字段：以当前规范值做底，发出完整配置。 */
function patch(key, value) {
  emit('update:modelValue', normalizeConfig({ ...form.value, [key]: value }))
}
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
          :model-value="form.enabled"
          label="启用插件"
          hint="总开关"
          persistent-hint
          color="primary"
          :disabled="saving"
          @update:model-value="patch('enabled', $event)"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12">
        <VSelect
          :model-value="form.enabled_sources"
          :items="sourceOptions"
          label="启用的歌词源"
          multiple
          chips
          hint="三源逐首串行探测；单源失败不影响其它源"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('enabled_sources', $event)"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VSelect
          :model-value="form.translation_mode"
          :items="translationOptions"
          label="翻译模式"
          hint="仅网易云 tlyric / QQ trans 生效；酷狗无独立翻译轨"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('translation_mode', $event)"
        />
      </VCol>
      <VCol cols="12" md="6">
        <VTextField
          :model-value="form.request_interval"
          label="请求间隔（秒）"
          type="number"
          step="0.1"
          placeholder="0.3"
          variant="outlined"
          hint="同一域名相邻请求的最小间隔"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('request_interval', $event)"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VTextField
          :model-value="form.timeout"
          label="请求超时（秒）"
          type="number"
          placeholder="8"
          variant="outlined"
          hint="单首总预算固定 25 秒"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('timeout', $event)"
        />
      </VCol>
      <VCol cols="12" md="6">
        <VTextField
          :model-value="form.max_candidates"
          label="最多候选数"
          type="number"
          placeholder="4"
          variant="outlined"
          hint="每个源最多一条，超出时按匹配分截断"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('max_candidates', $event)"
        />
      </VCol>
    </VRow>

    <VRow>
      <VCol cols="12" md="6">
        <VTextField
          :model-value="form.mb_query_budget"
          label="MusicBrainz 每小时查询上限"
          type="number"
          placeholder="30"
          variant="outlined"
          hint="进程级预算，0 表示关闭自动采集"
          persistent-hint
          :disabled="saving"
          @update:model-value="patch('mb_query_budget', $event)"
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
