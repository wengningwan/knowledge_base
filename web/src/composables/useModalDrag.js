import { computed, nextTick, ref, watch } from 'vue'
import { useEventListener, useMediaQuery } from '@vueuse/core'

/**
 * a-modal 弹窗的窗口化行为：标题栏拖动、视口边界钳制、最大化/还原。
 * transform 只作用于浮层自身，不参与页面文档流；拖动位置在组件卸载或 resetWindowed 时清零。
 * 使用方把 maximized 反映到弹窗宽度/wrapClassName 上，并保持手柄元素随开随在。
 * @param {Object} options
 * @param {Function} options.getModalEl - 返回 .ant-modal 根元素，弹窗未挂载时返回 null
 * @param {Function} options.getHandleEl - 返回拖拽手柄元素（标题栏容器）
 * @param {import('vue').Ref<boolean>|Function} [options.enabled] - 拖拽附加开关，默认恒允许
 * @param {string} [options.skipSelector] - 手柄内不触发拖动的选择器（如右侧控件区）
 */
const INTERACTIVE_SELECTOR = 'button, a, input, select, textarea'

export function useModalDrag({ getModalEl, getHandleEl, enabled, skipSelector = '' }) {
  const maximized = ref(false)
  const isNarrowScreen = useMediaQuery('(max-width: 768px)')
  const canDrag = computed(() => !maximized.value && !isNarrowScreen.value &&
    (typeof enabled === 'function' ? enabled() : enabled?.value !== false))

  let dragX = 0
  let dragY = 0

  const applyTransform = () => {
    const modalEl = getModalEl()
    if (modalEl) modalEl.style.transform = dragX || dragY ? `translate(${dragX}px, ${dragY}px)` : ''
  }

  /** 把已拖出的偏移按当前视口收敛回可见范围，视口或弹窗宽度变化后调用。 */
  const clampOffset = () => {
    if (maximized.value) return
    const modalEl = getModalEl()
    const handleEl = getHandleEl()
    if (!modalEl || !handleEl || (!dragX && !dragY)) return
    const rect = modalEl.getBoundingClientRect()
    const headerHeight = handleEl.closest('.ant-modal-header')?.getBoundingClientRect().height || 56
    const baseLeft = rect.left - dragX
    const baseTop = rect.top - dragY
    dragX = Math.min(Math.max(dragX, 100 - baseLeft - rect.width), window.innerWidth - 100 - baseLeft)
    dragY = Math.min(Math.max(dragY, 12 - baseTop - headerHeight), window.innerHeight - 60 - baseTop)
    applyTransform()
  }

  const toggleMaximize = () => {
    maximized.value = !maximized.value
    if (maximized.value) {
      const modalEl = getModalEl()
      if (modalEl) modalEl.style.transform = ''
      return
    }
    applyTransform()
    // 还原后弹窗宽度随 maximized 变化，等宽度落 DOM 再收敛一次，避免旧偏移越界。
    nextTick(clampOffset)
  }

  const onHandlePointerDown = (event) => {
    if (!canDrag.value) return
    if (event.pointerType === 'mouse' && event.button !== 0) return
    // 关闭按钮、链接与表单控件保持自身行为，不触发拖动；skipSelector 供使用方补充手柄内自定义控件区。
    if (event.target.closest(INTERACTIVE_SELECTOR) || (skipSelector && event.target.closest(skipSelector))) return
    const modalEl = getModalEl()
    const handleEl = getHandleEl()
    if (!modalEl || !handleEl) return
    event.preventDefault()
    const rect = modalEl.getBoundingClientRect()
    const baseLeft = rect.left - dragX
    const baseTop = rect.top - dragY
    const startOffsetX = dragX
    const startOffsetY = dragY
    const startClientX = event.clientX
    const startClientY = event.clientY
    const headerHeight = handleEl.closest('.ant-modal-header')?.getBoundingClientRect().height || 56
    const pointerId = event.pointerId
    const onMove = (moveEvent) => {
      // 边界限制：水平任意一侧至少保留 100px 可见，垂直保证标题栏不出视口。
      const nextX = Math.min(
        Math.max(startOffsetX + (moveEvent.clientX - startClientX), 100 - baseLeft - rect.width),
        window.innerWidth - 100 - baseLeft
      )
      const nextY = Math.min(
        Math.max(startOffsetY + (moveEvent.clientY - startClientY), 12 - baseTop - headerHeight),
        window.innerHeight - 60 - baseTop
      )
      dragX = nextX
      dragY = nextY
      modalEl.style.transform = `translate(${nextX}px, ${nextY}px)`
    }
    const onPointerUp = () => {
      try {
        handleEl.releasePointerCapture(pointerId)
      } catch {
        /* 捕获可能已被浏览器释放，忽略 */
      }
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onPointerUp)
      window.removeEventListener('pointercancel', onPointerUp)
      document.body.style.userSelect = ''
      document.body.style.cursor = ''
    }
    // 捕获指针后，鼠标滑进 PDF 预览等嵌入区域仍持续收到 move 事件；
    // 指针非活动态时捕获会抛错，降级为仅窗口级监听，主拖动不受影响。
    try {
      handleEl.setPointerCapture(pointerId)
    } catch {
      /* 忽略，走窗口监听拖动 */
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onPointerUp)
    window.addEventListener('pointercancel', onPointerUp)
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'grabbing'
  }

  /** 清空拖动位置并退出最大化；弹窗关闭复位时调用，随组件卸载无需手动清理其余状态。 */
  const resetWindowed = () => {
    maximized.value = false
    dragX = 0
    dragY = 0
    applyTransform()
  }

  useEventListener(window, 'resize', clampOffset)
  watch(maximized, () => nextTick(clampOffset))

  return { maximized, isNarrowScreen, canDrag, toggleMaximize, onHandlePointerDown, clampOffset, resetWindowed }
}
