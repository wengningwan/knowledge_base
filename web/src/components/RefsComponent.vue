<template>
  <div class="refs" v-if="showRefs">
    <div class="tags">
      <!-- 反馈 -->
      <span
        class="item btn"
        :class="{ disabled: feedbackState.hasSubmitted }"
        @click="likeThisResponse(msg)"
        :title="feedbackState.hasSubmitted && feedbackState.rating === 'like' ? '已点赞' : '点赞'"
      >
        <ThumbsUp size="12" :fill="feedbackState.rating === 'like' ? 'currentColor' : 'none'" />
      </span>
      <span
        class="item btn"
        :class="{ disabled: feedbackState.hasSubmitted }"
        @click="dislikeThisResponse(msg)"
        :title="
          feedbackState.hasSubmitted && feedbackState.rating === 'dislike' ? '已点踩' : '点踩'
        "
      >
        <ThumbsDown
          size="12"
          :fill="feedbackState.rating === 'dislike' ? 'currentColor' : 'none'"
        />
      </span>
      <!-- 星级评价（独立模块：可重新打分覆盖） -->
      <span
        v-if="showKey('star-rating') && !starEditorVisible"
        class="item btn"
        :title="
          starRatingState.hasSubmitted
            ? `已评 ${starRatingState.stars} 星，点击重新评价`
            : '为这条回复打分'
        "
        @click="openStarEditor"
      >
        <Star
          v-for="n in 5"
          :key="n"
          size="12"
          :fill="n <= (starRatingState.stars || 0) ? 'currentColor' : 'none'"
          :class="{ 'star-active': n <= (starRatingState.stars || 0) }"
        />
      </span>
      <!-- 模型名称 -->
      <span v-if="showKey('model') && getModelName(msg)" class="item" @click="console.log(msg)">
        <Bot size="12" /> {{ getModelName(msg) }}
      </span>
      <!-- 复制 -->
      <span v-if="showKey('copy')" class="item btn" @click="copyText(msg.content)" title="复制">
        <Check v-if="isCopied" size="12" />
        <Copy v-else size="12" />
      </span>

      <!-- 对话结束时间 / 执行耗时：纯文本，紧挨复制按钮展示 -->
      <span
        v-if="messageFinishedAt"
        class="time-entry"
        :class="{ toggleable: hasMessageDuration }"
        @click="toggleTimeDisplay"
        :title="
          hasMessageDuration
            ? showingDuration
              ? '点击显示结束时间'
              : '点击显示执行耗时'
            : '结束时间'
        "
      >
        <span v-if="showingDuration && messageDurationLabel">{{ messageDurationLabel }}</span>
        <span v-else>{{ messageFinishedAt }}</span>
      </span>

      <!-- 重试 -->
      <span
        v-if="showKey('regenerate')"
        class="item btn"
        @click="regenerateMessage()"
        title="重新生成"
        ><RotateCcw size="12" />
      </span>

      <!-- 来源按钮 - 使用 flex-grow 占据剩余空间并右对齐 -->
      <div v-if="hasSources && showKey('sources')" class="sources-spacer"></div>
      <button
        v-if="hasSources && showKey('sources')"
        type="button"
        class="item btn sources-btn"
        :class="{ expanded: isSourcesExpanded }"
        :aria-expanded="isSourcesExpanded"
        @click="toggleSources"
        :title="isSourcesExpanded ? '收起详情' : '查看来源详情'"
      >
        <BookOpen size="12" />
        <span class="sources-label">
          来源
          <template v-if="sourceCount > 0">
            {{ sourceCount }}
          </template>
          <template v-if="hasGraphSources"> · 图谱辅助检索</template>
        </span>
        <ChevronDown :size="12" class="expand-icon" :class="{ rotated: isSourcesExpanded }" />
      </button>
    </div>

    <!-- 来源详情面板 -->
    <div v-if="isSourcesExpanded" class="sources-panel-body">
      <KnowledgeSourceSection v-if="knowledgeChunks.length > 0" :chunks="knowledgeChunks" />
      <WebSearchSourceSection v-if="webSources.length > 0" :sources="webSources" />
    </div>

    <!-- 星级编辑器：点星后就地展开，可重打覆盖 -->
    <div v-if="showKey('star-rating') && starEditorVisible" class="star-editor">
      <div class="star-editor-stars">
        <span
          v-for="n in 5"
          :key="n"
          class="star-editor-star"
          :title="`${n} 星`"
          @click="starDraftStars = n"
        >
          <Star
            size="16"
            :fill="n <= starDraftStars ? 'currentColor' : 'none'"
            :class="{ 'star-active': n <= starDraftStars }"
          />
        </span>
        <span class="star-editor-label">{{ starDraftStars ? `${starDraftStars} 星` : '请选择星级' }}</span>
      </div>
      <a-textarea
        v-model:value="starDraftComment"
        :rows="2"
        :maxlength="500"
        placeholder="写点说明，帮助改进回答质量（可选）"
        class="star-editor-comment"
      />
      <div class="star-editor-actions">
        <span class="star-editor-count">{{ (starDraftComment || '').length }}/500</span>
        <div class="star-editor-buttons">
          <a-button
            size="small"
            type="primary"
            :disabled="!starDraftStars"
            :loading="submittingStarRating"
            @click="submitStarRatingAction"
          >
            提交
          </a-button>
          <a-button size="small" @click="cancelStarEdit">取消</a-button>
        </div>
      </div>
    </div>
  </div>

  <!-- Dislike reason modal -->
  <a-modal
    v-model:open="dislikeModalVisible"
    title="请告诉我们不满意的原因"
    @ok="submitDislikeFeedback"
    @cancel="cancelDislike"
    :confirmLoading="submittingFeedback"
    okText="提交"
    cancelText="取消"
  >
    <a-textarea
      v-model:value="dislikeReason"
      :rows="4"
      placeholder="您的反馈将帮助我们改进服务（可选）"
      :maxlength="500"
      show-count
    />
  </a-modal>
</template>

<script setup>
import { ref, computed, reactive, watch } from 'vue'
import { useClipboard } from '@vueuse/core'
import { message as antMessage } from 'ant-design-vue'
import {
  ThumbsUp,
  ThumbsDown,
  Bot,
  Copy,
  Check,
  RotateCcw,
  BookOpen,
  ChevronDown,
  Star
} from '@lucide/vue'
import { agentApi } from '@/apis'
import { formatChatTime } from '@/utils/time'
import KnowledgeSourceSection from '@/components/KnowledgeSourceSection.vue'
import WebSearchSourceSection from '@/components/WebSearchSourceSection.vue'
import { formatRunTimingDuration, getRunTotalLatencyMs } from '@/utils/runTiming'

const emit = defineEmits(['retry', 'openRefs'])
const props = defineProps({
  message: Object,
  run: { type: Object, default: null },
  showRefs: {
    type: [Array, Boolean],
    default: () => false
  },
  isLatestMessage: {
    type: Boolean,
    default: false
  },
  sources: {
    type: Object,
    default: () => ({})
  }
})

const msg = ref(props.message)

// Sources state
const isSourcesExpanded = ref(false)

const knowledgeChunks = computed(() =>
  Array.isArray(props.sources?.knowledgeChunks) ? props.sources.knowledgeChunks : []
)
const webSources = computed(() =>
  Array.isArray(props.sources?.webSources) ? props.sources.webSources : []
)

const hasSources = computed(() => knowledgeChunks.value.length > 0 || webSources.value.length > 0)

const sourceCount = computed(() => knowledgeChunks.value.length + webSources.value.length)
const hasGraphSources = computed(() =>
  knowledgeChunks.value.some((chunk) => chunk.metadata?.graph_retrieved === true)
)

const toggleSources = () => {
  isSourcesExpanded.value = !isSourcesExpanded.value
}

// Feedback state
const feedbackState = reactive({
  hasSubmitted: false,
  rating: null, // 'like' or 'dislike'
  reason: null
})

// 对话结束时间 / 执行耗时切换
const showingDuration = ref(false)
const messageFinishedAt = computed(() => {
  const finishedAt = props.run?.timing?.finished_at || msg.value?.created_at
  return finishedAt ? formatChatTime(finishedAt) : ''
})
const messageDurationMs = computed(() => {
  return getRunTotalLatencyMs(props.run?.timing)
})
const hasMessageDuration = computed(() => messageDurationMs.value !== null)
const messageDurationLabel = computed(() => {
  const duration = formatRunTimingDuration(messageDurationMs.value)
  return duration ? `耗时 ${duration}` : ''
})
const toggleTimeDisplay = () => {
  if (!hasMessageDuration.value) return
  showingDuration.value = !showingDuration.value
}

// 初始化反馈状态 - 从 antMessage.feedback 读取历史反馈
const initFeedbackState = () => {
  if (msg.value?.feedback) {
    feedbackState.hasSubmitted = true
    feedbackState.rating = msg.value.feedback.rating
    feedbackState.reason = msg.value.feedback.reason
  } else {
    feedbackState.hasSubmitted = false
    feedbackState.rating = null
    feedbackState.reason = null
  }
}

// 星级评价状态（独立模块：可重新打分覆盖）
const starRatingState = reactive({
  hasSubmitted: false,
  stars: null,
  comment: null
})
const starEditorVisible = ref(false)
const starDraftStars = ref(0)
const starDraftComment = ref('')
const submittingStarRating = ref(false)

// 初始化星级状态 - 从 message.star_rating 读取历史评价
const initStarRatingState = () => {
  if (msg.value?.star_rating) {
    starRatingState.hasSubmitted = true
    starRatingState.stars = msg.value.star_rating.stars
    starRatingState.comment = msg.value.star_rating.comment
  } else {
    starRatingState.hasSubmitted = false
    starRatingState.stars = null
    starRatingState.comment = null
  }
  starEditorVisible.value = false
  starDraftStars.value = 0
  starDraftComment.value = ''
}

// 监听 message prop 变化 (用于切换对话时更新状态)
watch(
  () => props.message,
  () => {
    msg.value = props.message
    initFeedbackState()
    initStarRatingState()
    showingDuration.value = false
  },
  { immediate: true }
)

// Modal state for dislike
const dislikeModalVisible = ref(false)
const dislikeReason = ref('')
const submittingFeedback = ref(false)

// 使用 useClipboard 实现复制功能
const { copy, isSupported } = useClipboard()

const showKey = (key) => {
  if (props.showRefs === true) {
    return true
  }
  return props.showRefs.includes(key)
}

// 复制状态
const isCopied = ref(false)

// 定义 copy 方法
const copyText = async (text) => {
  if (isSupported) {
    try {
      await copy(text)
      antMessage.success('文本已复制到剪贴板')
      isCopied.value = true
      setTimeout(() => {
        isCopied.value = false
      }, 2000)
    } catch (error) {
      console.error('复制失败:', error)
      antMessage.error('复制失败，请手动复制')
    }
  } else {
    console.warn('浏览器不支持自动复制')
    antMessage.warning('浏览器不支持自动复制，请手动复制')
  }
}

const showRefs = computed(() => {
  // 如果只是为了显示模型信息，不需要检查状态
  if (props.showRefs && Array.isArray(props.showRefs) && props.showRefs.includes('model')) {
    return true
  }
  // 原有的逻辑
  return (
    (msg.value.role == 'received' || msg.value.role == 'assistant') &&
    msg.value.status == 'finished'
  )
})

// 添加重新生成方法
const regenerateMessage = () => {
  emit('retry')
}

// 获取模型名称
const getModelName = (msg) => {
  if (msg.response_metadata?.model_name) {
    return msg.response_metadata.model_name
  }
  return null
}
// Handle like action
const likeThisResponse = async (msg) => {
  if (feedbackState.hasSubmitted) {
    antMessage.info('您已经提交过反馈了')
    return
  }

  if (!msg?.id) {
    antMessage.error('无法提交反馈：消息ID不存在')
    console.error('Message object:', msg)
    return
  }

  try {
    submittingFeedback.value = true
    await agentApi.submitMessageFeedback(msg.id, 'like', null)

    feedbackState.hasSubmitted = true
    feedbackState.rating = 'like'

    antMessage.success('感谢您的反馈！')
  } catch (error) {
    console.error('Failed to submit like feedback:', error)
    if (error.message?.includes('already submitted')) {
      antMessage.info('您已经提交过反馈了')
      feedbackState.hasSubmitted = true
    } else {
      antMessage.error('提交反馈失败，请稍后重试')
    }
  } finally {
    submittingFeedback.value = false
  }
}

// Handle dislike action
const dislikeThisResponse = async (msg) => {
  if (feedbackState.hasSubmitted) {
    antMessage.info('您已经提交过反馈了')
    return
  }

  if (!msg?.id) {
    antMessage.error('无法提交反馈：消息ID不存在')
    console.error('Message object:', msg)
    return
  }

  // Open modal to get reason
  dislikeModalVisible.value = true
}

// Submit dislike feedback with reason
const submitDislikeFeedback = async () => {
  try {
    submittingFeedback.value = true
    await agentApi.submitMessageFeedback(msg.value.id, 'dislike', dislikeReason.value || null)

    feedbackState.hasSubmitted = true
    feedbackState.rating = 'dislike'
    feedbackState.reason = dislikeReason.value

    dislikeModalVisible.value = false
    dislikeReason.value = ''

    antMessage.success('感谢您的反馈！')
  } catch (error) {
    console.error('Failed to submit dislike feedback:', error)
    if (error.message?.includes('already submitted')) {
      antMessage.info('您已经提交过反馈了')
      feedbackState.hasSubmitted = true
      dislikeModalVisible.value = false
    } else {
      antMessage.error('提交反馈失败，请稍后重试')
    }
  } finally {
    submittingFeedback.value = false
  }
}

// Cancel dislike modal
const cancelDislike = () => {
  dislikeModalVisible.value = false
  dislikeReason.value = ''
}

// 打开星级编辑器（已提交则预填旧值，可重打覆盖）
const openStarEditor = () => {
  if (!msg.value?.id) {
    antMessage.error('无法提交评价：消息ID不存在')
    return
  }
  starDraftStars.value = starRatingState.stars || 0
  starDraftComment.value = starRatingState.comment || ''
  starEditorVisible.value = true
}

// 取消星级编辑
const cancelStarEdit = () => {
  starEditorVisible.value = false
  starDraftStars.value = 0
  starDraftComment.value = ''
}

// 提交星级评价（重复提交为覆盖）
const submitStarRatingAction = async () => {
  if (!starDraftStars.value) {
    antMessage.warning('请先选择星级')
    return
  }
  try {
    submittingStarRating.value = true
    await agentApi.submitStarRating(msg.value.id, starDraftStars.value, starDraftComment.value || null)
    starRatingState.hasSubmitted = true
    starRatingState.stars = starDraftStars.value
    starRatingState.comment = starDraftComment.value || null
    starEditorVisible.value = false
    antMessage.success('感谢您的评价！')
  } catch (error) {
    console.error('Failed to submit star rating:', error)
    antMessage.error(error.message || '提交评价失败，请稍后重试')
  } finally {
    submittingStarRating.value = false
  }
}
</script>

<style lang="less" scoped>
.star-active {
  color: #fadb14;
}

.star-editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: var(--gray-50);
  border: 1px solid var(--gray-100);
  border-radius: 8px;
  padding: 10px;

  .star-editor-stars {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  .star-editor-star {
    cursor: pointer;
    color: var(--gray-400);
    line-height: 1;
    transition: color 0.15s ease;

    &:hover,
    &.star-active {
      color: #fadb14;
    }
  }

  .star-editor-label {
    margin-left: 6px;
    font-size: 12px;
    color: var(--gray-600);
  }

  .star-editor-actions {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-top: 8px;

    .star-editor-count {
      font-size: 12px;
      color: var(--gray-500);
    }

    .star-editor-buttons {
      display: flex;
      align-items: center;
      gap: 8px;
    }
  }
}

.refs {
  display: flex;
  flex-direction: column;
  margin-bottom: 20px;
  margin-top: 10px;
  color: var(--gray-500);
  font-size: 13px;
  gap: 12px;

  .item {
    background: var(--gray-50);
    color: var(--gray-700);
    padding: 6px 8px;
    border-radius: 8px;
    font-size: 13px;
    user-select: none;
    transition: all 0.2s ease;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    line-height: 1;

    &.btn {
      cursor: pointer;
      &:hover {
        background: var(--gray-100);
      }
      &:active {
        background: var(--gray-200);
      }

      // Disabled state - when feedback has been submitted
      &.disabled {
        &:hover {
          background: var(--gray-50);
        }
      }
    }
  }

  .tags {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    width: 100%;

    .sources-spacer {
      flex-grow: 1;
    }

    .sources-btn {
      margin-left: auto;
      background: var(--gray-50);
      border: 1px solid transparent;
      padding: 6px 10px;

      &:hover {
        background: var(--gray-100);
      }

      &.expanded {
        background: var(--main-50);
        color: var(--main-700);
        border-color: var(--main-100);
      }

      .sources-label {
        font-weight: 500;
        margin-left: 2px;
      }

      .expand-icon {
        margin-left: 4px;
        transition: transform 0.2s ease;

        &.rotated {
          transform: rotate(180deg);
        }
      }
    }

    .time-entry {
      color: var(--gray-400);
      font-variant-numeric: tabular-nums;
      user-select: none;

      &.toggleable {
        cursor: pointer;

        &:hover {
          color: var(--gray-700);
        }
      }
    }

  }

  .sources-panel-body {
    background: var(--gray-25);
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    animation: slideDown 0.2s ease-out;
  }
}

@keyframes slideDown {
  from {
    opacity: 0;
    transform: translateY(-8px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
</style>
