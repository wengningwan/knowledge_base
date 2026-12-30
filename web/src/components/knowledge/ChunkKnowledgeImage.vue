<template>
  <span v-if="failure" class="chunk-image-notice" role="status">{{ failure }}</span>
  <template v-else-if="objectUrl && preview">
    <button type="button" class="preview-trigger" @click="expanded = true">
      <img :src="objectUrl" :alt="alt" class="chunk-knowledge-image" @error="decodeFailed" />
      <span><ZoomIn :size="16" /> 放大</span>
    </button>
    <a-modal v-if="expanded" :open="true" :width="maximized ? '100vw' : 'min(1100px, 96vw)'" :footer="null"
      :closable="false" :wrap-class-name="maximized ? 'modal-maximized-window' : undefined"
      @cancel="closeExpanded">
      <template #title>
        <div class="chunk-modal-title">
          <span class="chunk-modal-title-text" :title="alt">{{ alt }}</span>
          <button type="button" class="custom-max-btn" :title="maximized ? '还原' : '最大化'"
            :aria-label="maximized ? '还原图片' : '最大化图片'" @click="maximized = !maximized">
            <Minimize2 v-if="maximized" :size="16" />
            <Maximize2 v-else :size="16" />
          </button>
          <button type="button" class="custom-close-btn" title="关闭" aria-label="关闭图片" @click="closeExpanded">
            <X :size="16" />
          </button>
        </div>
      </template>
      <div class="expanded-image" :class="{ 'expanded-maximized': maximized }"><img :src="objectUrl" :alt="alt" /></div>
    </a-modal>
  </template>
  <img v-else-if="objectUrl" :src="objectUrl" :alt="alt" loading="lazy" class="chunk-knowledge-image" @error="decodeFailed" />
  <span v-else class="chunk-image-notice">图片加载中…</span>
</template>

<script setup>
import { ref, watch } from 'vue'
import { Maximize2, Minimize2, X, ZoomIn } from '@lucide/vue'
import { documentApi } from '@/apis/knowledge_api'

const props = defineProps({
  src: { type: String, required: true },
  alt: { type: String, default: '' },
  preview: Boolean
})
const objectUrl = ref('')
const failure = ref('')
const expanded = ref(false)
const maximized = ref(false)

/** 关闭放大图并复位最大化，下次打开回到默认窗口。 */
function closeExpanded() {
  expanded.value = false
  maximized.value = false
}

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
    closeExpanded()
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
.expanded-image.expanded-maximized { max-height: 100%; }
/* 标题栏与右上角图标按钮：与 FileDetailModal 的最大化/关闭按钮同款。 */
.chunk-modal-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.chunk-modal-title-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
  font-size: 15px;
  color: var(--gray-900);
}
.custom-close-btn,
.custom-max-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 28px;
  width: 28px;
  height: 28px;
  border: none;
  background: transparent;
  border-radius: 6px;
  cursor: pointer;
  color: var(--gray-500);
  transition: all 0.2s;

  &:hover {
    background: var(--gray-100);
    color: var(--gray-700);
  }
}
/* 窄屏弹窗本来就近全屏，与 FileDetailModal 一致地隐藏最大化按钮。 */
@media (max-width: 768px) {
  .custom-max-btn { display: none; }
}
</style>
