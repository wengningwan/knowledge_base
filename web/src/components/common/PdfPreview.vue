<template>
  <div class="pdf-preview-container" ref="containerRef">
    <!-- 加载中状态 -->
    <div v-if="loading" class="pdf-status-view">
      <LoaderCircle class="pdf-spinner" :size="22" />
      <span class="pdf-status-text">正在加载 PDF 文档...</span>
    </div>

    <!-- 错误状态 -->
    <div v-else-if="error" class="pdf-status-view pdf-error-view">
      <CircleAlert :size="24" class="pdf-error-icon" />
      <span class="pdf-status-text">{{ error }}</span>
    </div>

    <!-- PDF 页面列表 -->
    <div v-else class="pdf-pages-scroll-wrapper">
      <p v-if="pageNotice" class="pdf-status-text" role="status">{{ pageNotice }}</p>
      <div
        v-for="pageNum in visiblePages"
        :key="pageNum"
        class="pdf-page-card"
        :data-page-number="pageNum"
      >
        <div class="pdf-page-surface">
          <canvas :ref="(el) => setCanvasRef(el, pageNum)" class="pdf-canvas" />
          <!-- 高亮层按归一化坐标百分比定位，与页面渲染缩放无关 -->
          <div
            v-for="(region, index) in highlightRegionsFor(pageNum)"
            :key="`${pageNum}-${index}`"
            class="pdf-highlight-region"
            :style="pdfHighlightStyle(region.bbox)"
            :aria-label="region.label || '定位高亮区域'"
          ></div>
        </div>
        <div class="pdf-page-number-tag">{{ pageNum }} / {{ totalPages }}</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CircleAlert, LoaderCircle } from '@lucide/vue'
import { pdfHighlightStyle } from '@/utils/pdfHighlight'
import { resolvePdfLoadErrorMessage } from '@/utils/pdfPreviewErrors'

const props = defineProps({
  url: {
    type: String,
    required: true
  },
  page: {
    type: Number,
    default: null
  },
  pageOnly: Boolean,
  // 左右保留的安全内边距（px）
  horizontalPadding: {
    type: Number,
    default: 32
  },
  // 高亮区域列表 [{ page, bbox, label? }]，bbox 为 PDFium 归一化坐标；不传则行为与旧版完全一致
  highlightRegions: {
    type: Array,
    default: () => []
  }
})

const containerRef = ref(null)
const loading = ref(true)
const error = ref('')
const totalPages = ref(0)
const visiblePages = computed(() => props.pageOnly
  ? (Number.isInteger(props.page) && props.page >= 1 && props.page <= totalPages.value ? [props.page] : [])
  : Array.from({ length: totalPages.value }, (_, index) => index + 1))
const pageNotice = computed(() => props.page !== null && !loading.value && totalPages.value > 0 &&
  (!Number.isInteger(props.page) || props.page < 1 || props.page > totalPages.value)
  ? `PDF 共 ${totalPages.value} 页，无法定位到第 ${props.page} 页。`
  : '')

const canvasMap = new Map()
const renderTasks = new Map()
/** 取出落在指定页的合法高亮区域。 */
const highlightRegionsFor = (pageNum) => props.highlightRegions.filter(
  (region) => region?.page === pageNum && Array.isArray(region?.bbox) && region.bbox.length === 4
)
let pdfjsLibInstance = null
let currentPdfDoc = null
let currentLoadingTask = null
let resizeObserver = null
let resizeTimer = null
let lastRenderedWidth = 0
// 加载代次：仅当前代次可写入组件状态，过期加载静默丢弃。
let loadSeq = 0

const setCanvasRef = (el, pageNum) => {
  if (el) {
    canvasMap.set(pageNum, el)
  } else {
    canvasMap.delete(pageNum)
  }
}

const cancelOngoingRenders = () => {
  for (const [, task] of renderTasks) {
    try {
      task.cancel()
    } catch {
      // 忽略已完成或已取消异常
    }
  }
  renderTasks.clear()
}

const getPdfjs = async () => {
  if (pdfjsLibInstance) return pdfjsLibInstance

  // legacy 构建自带 polyfill：v6 用到 Uint8Array.prototype.toHex 等 ES2025 API，
  // 旧内核浏览器（Chrome<140）没有，现代构建会直接抛 toHex is not a function
  const [pdfjs, workerUrlModule] = await Promise.all([
    import('pdfjs-dist/legacy/build/pdf.mjs'),
    import('pdfjs-dist/legacy/build/pdf.worker.min.mjs?url')
  ])

  pdfjs.GlobalWorkerOptions.workerSrc = workerUrlModule.default || workerUrlModule
  pdfjsLibInstance = pdfjs
  return pdfjs
}

// 获取容器可用的实际显示宽度
const getAvailableContainerWidth = () => {
  const container = containerRef.value
  if (!container) {
    return typeof window !== 'undefined' ? window.innerWidth : 800
  }

  // 优先取容器自身或其滚动父容器的实际 clientWidth
  const width =
    container.clientWidth ||
    container.parentElement?.clientWidth ||
    container.getBoundingClientRect().width ||
    800

  return width
}

// 计算当前容器适合的横向 100% 缩放比例
const calculateFitScale = (page) => {
  const containerWidth = getAvailableContainerWidth()
  const availableWidth = Math.max(containerWidth - props.horizontalPadding, 120)
  const unscaledViewport = page.getViewport({ scale: 1.0 })
  return availableWidth / unscaledViewport.width
}

const renderSinglePage = async (pdfDoc, pageNum, seq) => {
  const canvas = canvasMap.get(pageNum)
  if (!canvas || !pdfDoc) return

  try {
    const page = await pdfDoc.getPage(pageNum)
    if (seq !== loadSeq) return
    const fitScale = calculateFitScale(page)
    const viewport = page.getViewport({ scale: fitScale })

    // 支持 HiDPI / Retina 屏幕的高清绘制
    const outputScale = window.devicePixelRatio || 1
    const ctx = canvas.getContext('2d')

    canvas.width = Math.floor(viewport.width * outputScale)
    canvas.height = Math.floor(viewport.height * outputScale)

    // CSS 保持视口物理显示尺寸
    canvas.style.width = `${Math.floor(viewport.width)}px`
    canvas.style.height = `${Math.floor(viewport.height)}px`

    const transform = outputScale !== 1 ? [outputScale, 0, 0, outputScale, 0, 0] : null

    // 取消同一页之前未完成的渲染
    if (renderTasks.has(pageNum)) {
      try {
        renderTasks.get(pageNum).cancel()
      } catch {
        // 忽略
      }
      renderTasks.delete(pageNum)
    }

    const renderTask = page.render({
      canvasContext: ctx,
      transform,
      viewport
    })

    renderTasks.set(pageNum, renderTask)
    await renderTask.promise
    if (renderTasks.get(pageNum) === renderTask) renderTasks.delete(pageNum)
  } catch (err) {
    if (err?.name !== 'RenderingCancelledException') {
      console.error(`渲染 PDF 第 ${pageNum} 页失败:`, err)
    }
  }
}

const renderAllPages = async () => {
  if (!currentPdfDoc) return
  const seq = loadSeq
  const pdfDoc = currentPdfDoc
  cancelOngoingRenders()

  lastRenderedWidth = getAvailableContainerWidth()

  for (const page of visiblePages.value) {
    if (seq !== loadSeq) break
    await renderSinglePage(pdfDoc, page, seq)
  }
}

/** 页面尺寸确定后定位来源页；越界时保留全文并展示明确提示。 */
const scrollToSourcePage = () => {
  if (props.pageOnly || loading.value || !Number.isInteger(props.page) || props.page < 1 || props.page > totalPages.value) return
  containerRef.value?.querySelector(`[data-page-number="${props.page}"]`)?.scrollIntoView({ block: 'start' })
}

const loadPdf = async () => {
  const seq = ++loadSeq
  loading.value = true
  error.value = ''
  totalPages.value = 0
  currentPdfDoc = null
  cancelOngoingRenders()

  if (currentLoadingTask) {
    try {
      currentLoadingTask.destroy()
    } catch {
      // 忽略
    }
    currentLoadingTask = null
  }

  if (!props.url) {
    loading.value = false
    error.value = '无效的 PDF 链接'
    return
  }

  try {
    const pdfjs = await getPdfjs()
    if (seq !== loadSeq) return
    const loadingTask = pdfjs.getDocument({
      url: props.url,
      cMapUrl: '/assets/pdfjs-cmaps/',
      cMapPacked: true,
      wasmUrl: '/assets/pdfjs-wasm/',
      standardFontDataUrl: '/assets/pdfjs-standard-fonts/'
    })
    currentLoadingTask = loadingTask

    const pdfDoc = await loadingTask.promise
    if (seq !== loadSeq) {
      try {
        loadingTask.destroy()
      } catch {
        // 忽略
      }
      return
    }
    currentPdfDoc = pdfDoc
    totalPages.value = pdfDoc.numPages
    loading.value = false

    await nextTick()
    if (seq === loadSeq) {
      await renderAllPages()
      if (seq === loadSeq) scrollToSourcePage()
    }
  } catch (err) {
    if (seq === loadSeq && err?.name !== 'RenderingCancelledException') {
      console.error('加载 PDF 失败:', err)
      error.value = resolvePdfLoadErrorMessage(err)
    }
    if (seq === loadSeq) {
      loading.value = false
    }
  }
}

const handleResize = () => {
  if (!currentPdfDoc || loading.value || totalPages.value === 0) return

  clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => {
    const currentWidth = getAvailableContainerWidth()
    // 当容器宽度变化超过阈值时自适应重绘
    if (Math.abs(currentWidth - lastRenderedWidth) > 8) {
      renderAllPages()
    }
  }, 120)
}

watch(
  () => props.page,
  async () => {
    await nextTick()
    if (props.pageOnly) await renderAllPages()
    else scrollToSourcePage()
  }
)

watch(
  () => props.url,
  () => {
    loadPdf()
  }
)

onMounted(() => {
  loadPdf()

  if (typeof ResizeObserver !== 'undefined' && containerRef.value) {
    resizeObserver = new ResizeObserver(handleResize)
    // 监听父级或自身的变化
    const target = containerRef.value.parentElement || containerRef.value
    resizeObserver.observe(target)
  }
})

onBeforeUnmount(() => {
  loadSeq += 1
  clearTimeout(resizeTimer)
  if (resizeObserver) {
    resizeObserver.disconnect()
    resizeObserver = null
  }
  cancelOngoingRenders()
  if (currentLoadingTask) {
    try {
      currentLoadingTask.destroy()
    } catch {
      // 忽略
    }
  }
  currentPdfDoc = null
  canvasMap.clear()
})
</script>

<style scoped>
.pdf-preview-container {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-height: 100%;
  background: var(--gray-50, #f8fafc);
  position: relative;
  user-select: text;
  box-sizing: border-box;
}

.pdf-status-view {
  flex: 1;
  min-height: 260px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 40px;
  color: var(--gray-600, #64748b);
}

.pdf-spinner {
  animation: pdf-spin 1s linear infinite;
  color: var(--primary-color, #2563eb);
}

.pdf-error-view {
  color: var(--color-danger, #ef4444);
}

.pdf-error-icon {
  opacity: 0.85;
}

.pdf-status-text {
  font-size: 13px;
}

.pdf-pages-scroll-wrapper {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 24px;
  padding: 16px 12px 28px;
  width: 100%;
  box-sizing: border-box;
}

.pdf-page-card {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  max-width: 100%;
  box-shadow:
    0 4px 14px rgba(0, 0, 0, 0.07),
    0 1px 3px rgba(0, 0, 0, 0.03);
  background: #ffffff;
  border-radius: 4px;
  transition: box-shadow 0.2s ease;
}

.pdf-page-surface {
  position: relative;
  max-width: 100%;
  line-height: 0;
}

.pdf-highlight-region {
  position: absolute;
  border: 2px solid #ef4444;
  background: rgba(239, 68, 68, 0.12);
  border-radius: 2px;
  pointer-events: none;
}

.pdf-page-card:hover {
  box-shadow:
    0 6px 18px rgba(0, 0, 0, 0.1),
    0 2px 5px rgba(0, 0, 0, 0.05);
}

.pdf-canvas {
  display: block;
  max-width: 100%;
  height: auto;
  border-radius: 4px;
  background: #ffffff;
}

.pdf-page-number-tag {
  position: absolute;
  bottom: -18px;
  right: 2px;
  font-size: 11px;
  color: var(--gray-400, #94a3b8);
  user-select: none;
}

@keyframes pdf-spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
