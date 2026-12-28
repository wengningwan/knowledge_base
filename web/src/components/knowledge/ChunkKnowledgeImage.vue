<template>
  <span v-if="failure" class="chunk-image-notice" role="status">{{ failure }}</span>
  <template v-else-if="objectUrl && preview">
    <button type="button" class="preview-trigger" @click="expanded = true">
      <img :src="objectUrl" :alt="alt" class="chunk-knowledge-image" @error="decodeFailed" />
      <span><ZoomIn :size="16" /> 放大</span>
    </button>
    <a-modal v-if="expanded" :open="true" :title="alt" width="min(1100px, 96vw)" :footer="null" @cancel="expanded = false">
      <div class="expanded-image"><img :src="objectUrl" :alt="alt" /></div>
    </a-modal>
  </template>
  <img v-else-if="objectUrl" :src="objectUrl" :alt="alt" loading="lazy" class="chunk-knowledge-image" @error="decodeFailed" />
  <span v-else class="chunk-image-notice">图片加载中…</span>
</template>

<script setup>
import { ref, watch } from 'vue'
import { ZoomIn } from '@lucide/vue'
import { documentApi } from '@/apis/knowledge_api'

const props = defineProps({
  src: { type: String, required: true },
  alt: { type: String, default: '' },
  preview: Boolean
})
const objectUrl = ref('')
const failure = ref('')
const expanded = ref(false)

/** 返回成功也可能收到损坏的图片。 */
function decodeFailed() {
  failure.value = '图片无法解码，请核对原文。'
}

/** 切换出处和卸载时关闭放大图，旧请求不能覆盖新图。 */
watch(() => props.src, async (src, _, onCleanup) => {
  const controller = new AbortController()
  onCleanup(() => {
    controller.abort()
    if (objectUrl.value) URL.revokeObjectURL(objectUrl.value)
    objectUrl.value = ''
    expanded.value = false
  })
  failure.value = ''
  try {
    const blob = await documentApi.getImageBlob(src, controller.signal)
    if (!controller.signal.aborted) objectUrl.value = URL.createObjectURL(blob)
  } catch (error) {
    if (!controller.signal.aborted) failure.value = error.status ? '图片加载失败，' + error.message : '图片加载失败，请稍后重试。'
  }
}, { immediate: true })
</script>

<style scoped lang="less">
.chunk-knowledge-image {
  max-width: 100%;
  height: auto;
  margin: 4px 0;
  border: 1px solid var(--gray-150);
  border-radius: 6px;
  vertical-align: middle;
}
.chunk-image-notice { color: var(--color-text-tertiary); font-size: 12px; }
.preview-trigger { display: block; width: 100%; border: 0; padding: 0; background: transparent; color: var(--main-color); cursor: zoom-in; }
.preview-trigger img { display: block; width: 100%; }
.preview-trigger span { display: inline-flex; align-items: center; gap: 4px; font-size: 12px; }
.preview-trigger:hover span { text-decoration: underline; }
.expanded-image { overflow: auto; max-height: 75vh; }
.expanded-image img { min-width: 100%; max-width: none; }
</style>
