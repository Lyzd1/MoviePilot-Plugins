<script setup>
import { onMounted, ref } from 'vue'
import ConfigForm from './ConfigForm.vue'
import { normalizeConfig } from '../utils.js'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, default: () => ({}) },
  pluginId: { type: String, default: 'MusicLyricsMulti' },
})

const emit = defineEmits(['layout', 'close', 'save'])

const formModel = ref(normalizeConfig(props.initialConfig))
const saving = ref(false)

onMounted(() => {
  emit('layout', { maxWidth: '56rem' })
})

/** 宿主配置弹窗走标准 save 事件，由宿主写配置并重新加载插件。 */
function submit() {
  saving.value = true
  emit('save', { ...(props.initialConfig || {}), ...normalizeConfig(formModel.value) })
  saving.value = false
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

    <VForm @submit.prevent="submit">
      <ConfigForm v-model="formModel" :saving="saving" />

      <div class="d-flex justify-end mt-2">
        <VBtn variant="text" class="mr-2" @click="emit('close')">取消</VBtn>
        <VBtn color="primary" type="submit" :loading="saving">保存</VBtn>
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
