<template>
  <!-- 星级评价列表模态框（与点赞/点踩反馈模块完全独立） -->
  <a-modal v-model:open="modalVisible" title="星级评价" width="1200px" :footer="null">
    <div class="filter-bar">
      <span class="filter-label">星级：</span>
      <a-segmented
        v-model:value="starFilter"
        :options="starOptions"
        @change="loadStarRatings"
      />
      <a-tooltip title="导出 JSON">
        <a-button
          class="export-btn"
          size="small"
          :loading="exporting"
          @click="exportJson"
        >
          <template #icon><Download :size="14" /></template>
        </a-button>
      </a-tooltip>
    </div>

    <div v-if="truncated" class="truncated-tip">数据量较大，仅显示最近 5000 条</div>

    <div v-if="loadingStarRatings" class="loading-container">
      <a-spin size="large" />
    </div>

    <template v-else>
      <div class="star-rating-cards-container">
        <div v-for="item in starRatings" :key="item.id" class="star-rating-card">
          <!-- 卡片头部：用户信息与星级 -->
          <div class="card-header">
            <div class="user-info">
              <FallbackAvatar
                :src="item.avatar"
                :default-src="item.uid ? generatePixelAvatar(item.uid) : ''"
                :name="item.username"
                :seed="item.uid || item.username"
                kind="user"
                :size="32"
                shape="circle"
                :alt="item.username"
                class="user-avatar"
              />
              <div class="user-details">
                <div class="username">{{ item.username || '未知用户' }}</div>
              </div>
            </div>
            <span class="stars-display" :title="`${item.stars} 星`">
              <Star
                v-for="n in 5"
                :key="n"
                size="14"
                :fill="n <= item.stars ? 'currentColor' : 'none'"
                :class="{ 'star-active': n <= item.stars }"
              />
            </span>
          </div>

          <!-- 卡片内容：对话信息、问答对照与备注 -->
          <div class="card-content">
            <div class="conversation-info">
              <div class="info-item" v-if="item.conversation_title">
                <span class="value conversation-title">{{ item.conversation_title }}</span>
              </div>
              <div class="info-item" v-if="!props.agentId">
                <span class="label">智能体:</span>
                <span class="value">{{ item.agent_id }}</span>
              </div>
            </div>

            <div class="qa-section">
              <div class="qa-row" v-if="item.question">
                <span class="qa-label">问：</span>
                <span class="qa-text">{{ item.question }}</span>
              </div>
              <div class="qa-row">
                <span class="qa-label">答：</span>
                <span
                  class="qa-text"
                  :class="{ collapsed: !expandedStates.get(`${item.id}-answer`) }"
                >
                  {{ item.message_content }}
                </span>
              </div>
              <a-button
                v-if="shouldShowExpandButton(item.message_content)"
                type="link"
                size="small"
                class="expand-button"
                @click="toggleExpand(item.id)"
              >
                {{ expandedStates.get(`${item.id}-answer`) ? '收起' : '展开全部' }}
              </a-button>
            </div>

            <div v-if="item.comment" class="comment-section">
              <div class="comment-content">{{ item.comment }}</div>
            </div>
          </div>

          <!-- 卡片底部：时间信息 -->
          <div class="card-footer">
            <div class="time-info">
              <ClockCircleOutlined />
              <span>{{ formatFullDate(item.updated_at) }}</span>
            </div>
          </div>
        </div>

        <div v-if="starRatings.length === 0" class="empty-state">
          <a-empty description="暂无星级评价数据" />
        </div>
      </div>
    </template>
  </a-modal>
</template>

<script setup>
import { ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { Download, Star } from '@lucide/vue'
import { ClockCircleOutlined } from '@ant-design/icons-vue'
import { dashboardApi } from '@/apis/dashboard_api'
import { formatFullDateTime } from '@/utils/time'
import { generatePixelAvatar } from '@/utils/pixelAvatar'
import FallbackAvatar from '@/components/common/FallbackAvatar.vue'

const props = defineProps({
  agentId: {
    type: String,
    default: null
  }
})

const modalVisible = ref(false)
const starRatings = ref([])
const loadingStarRatings = ref(false)
const exporting = ref(false)
const truncated = ref(false)
const starFilter = ref(0) // 0 = 全部
const starOptions = [
  { label: '全部', value: 0 },
  { label: '1星', value: 1 },
  { label: '2星', value: 2 },
  { label: '3星', value: 3 },
  { label: '4星', value: 4 },
  { label: '5星', value: 5 }
]

const show = () => {
  modalVisible.value = true
  loadStarRatings()
}

defineExpose({ show })

// 与反馈详情一致的折叠阈值（答内容超过 8 行才显示展开按钮）
const CONFIG = {
  MESSAGE_MAX_LINES: 8,
  AVG_CHARS_PER_LINE: 30
}

// 展开状态映射（使用 Map 避免直接修改对象）
const expandedStates = ref(new Map())

// 估算文本行数（中英文混合按每行平均字符数折算）
const estimateLines = (text) => {
  if (!text) return 0
  return Math.ceil(text.length / CONFIG.AVG_CHARS_PER_LINE)
}

const shouldShowExpandButton = (content) => {
  return estimateLines(content) > CONFIG.MESSAGE_MAX_LINES
}

const toggleExpand = (itemId) => {
  const key = `${itemId}-answer`
  const currentState = expandedStates.value.get(key) ?? false
  expandedStates.value.set(key, !currentState)
}

const loadStarRatings = async () => {
  loadingStarRatings.value = true
  try {
    const response = await dashboardApi.getStarRatings({
      stars: starFilter.value || null
    })
    starRatings.value = response.items || []
    truncated.value = Boolean(response.truncated)
    // 重置展开状态
    expandedStates.value.clear()
  } catch (error) {
    console.error('加载星级评价列表失败:', error)
    message.error(error.message || '加载星级评价列表失败，请稍后重试')
    starRatings.value = []
    truncated.value = false
  } finally {
    loadingStarRatings.value = false
  }
}

const exportJson = async () => {
  if (exporting.value) return
  exporting.value = true
  try {
    const response = await dashboardApi.exportStarRatings({ stars: starFilter.value || null })
    const blob = await response.blob()
    const disposition = response.headers.get('content-disposition') || ''
    const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i)
    const asciiMatch = disposition.match(/filename="?([^";]+)"?/i)
    const filename = utf8Match
      ? decodeURIComponent(utf8Match[1])
      : asciiMatch
        ? asciiMatch[1]
        : `feedback_export_${Date.now()}.json`
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(url)
    message.success('导出成功')
  } catch (error) {
    console.error('导出星级评价失败:', error)
    message.error(error.message || '导出失败，请稍后重试')
  } finally {
    exporting.value = false
  }
}

const formatFullDate = (dateString) => formatFullDateTime(dateString)

// 监听 agentId 变化，重新加载数据
watch(
  () => props.agentId,
  () => {
    if (modalVisible.value) {
      loadStarRatings()
    }
  }
)
</script>

<style lang="less" scoped>
.filter-label {
  font-size: 13px;
  color: var(--gray-600);
}

.filter-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;

  .export-btn {
    margin-left: auto;
  }
}

.truncated-tip {
  font-size: 12px;
  color: var(--color-warning-600, #d48806);
  margin-bottom: 12px;
}

.loading-container {
  display: flex;
  justify-content: center;
  align-items: center;
  padding: 40px 0;
}

.star-rating-cards-container {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 16px;
  max-height: 600px;
  overflow-y: auto;
  padding-right: 8px;

  &::-webkit-scrollbar {
    width: 6px;
  }

  &::-webkit-scrollbar-track {
    background: var(--gray-100);
    border-radius: 3px;
  }

  &::-webkit-scrollbar-thumb {
    background: var(--gray-300);
    border-radius: 3px;

    &:hover {
      background: var(--gray-400);
    }
  }
}

.star-rating-card {
  background: var(--gray-0);
  border: 1px solid var(--gray-100);
  border-radius: 8px;
  transition: all 0.2s ease;
  display: flex;
  flex-direction: column;

  &:hover {
    border-color: var(--main-color);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.1);
  }
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 12px 16px;
  border-bottom: 1px solid var(--gray-100);
  background: var(--gray-25);
  border-radius: 8px 8px 0 0;
}

.user-info {
  display: flex;
  align-items: center;
  gap: 8px;
}

.user-avatar {
  flex-shrink: 0;
}

.user-details {
  .username {
    font-weight: 500;
    color: var(--gray-900);
    font-size: 13px;
    line-height: 1.2;
  }
}

.stars-display {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  color: var(--gray-300);

  .star-active {
    color: #fadb14;
  }
}

.card-content {
  padding: 16px;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.conversation-info {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.info-item {
  display: flex;
  align-items: center;
  font-size: 12px;

  .label {
    color: var(--gray-600);
    margin-right: 6px;
    min-width: 50px;
    font-weight: 500;
  }

  .value {
    color: var(--gray-800);
    font-weight: 400;
    word-break: break-all;
  }

  .conversation-title {
    display: block;
    color: var(--gray-700);
    font-size: 13px;
    font-weight: 500;
    line-height: 1.4;
    word-break: break-word;
  }
}

.qa-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.qa-row {
  display: flex;
  font-size: 13px;
  line-height: 1.5;
  color: var(--gray-800);

  .qa-label {
    flex-shrink: 0;
    font-weight: 500;
    color: var(--gray-600);
    margin-right: 4px;
  }

  .qa-text {
    flex: 1;
    word-break: break-word;
    background: var(--gray-50);
    padding: 8px 10px;
    border-radius: 6px;
    overflow: hidden;
    transition: max-height 0.3s ease;

    &.collapsed {
      display: -webkit-box;
      -webkit-box-orient: vertical;
      -webkit-line-clamp: 8;
      line-clamp: 8;
      overflow: hidden;
      text-overflow: ellipsis;
    }
  }
}

.expand-button {
  align-self: flex-start;
  padding: 0;
  height: auto;
  font-size: 12px;
  color: var(--main-color);
}

.comment-section {
  margin: 0;
}

.comment-content {
  background: var(--color-info-50, #e6f4ff);
  padding: 10px;
  border-radius: 6px;
  border-left: 3px solid var(--color-info-500, #1677ff);
  font-size: 13px;
  line-height: 1.4;
  color: var(--gray-800);
  word-break: break-word;
}

.card-footer {
  padding: 8px 16px;
  border-top: 1px solid var(--gray-100);
  background: var(--gray-25);
  border-radius: 0 0 8px 8px;
}

.time-info {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--gray-500);
}

.empty-state {
  grid-column: 1 / -1;
  display: flex;
  justify-content: center;
  align-items: center;
  padding: 60px 0;
}

@media (max-width: 768px) {
  .star-rating-cards-container {
    grid-template-columns: 1fr;
    gap: 12px;
  }
}
</style>
