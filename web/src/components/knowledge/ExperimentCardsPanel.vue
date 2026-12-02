<template>
  <div class="experiment-panel" :class="{ 'is-draft': snapshot?.status === 'draft' }">
    <div v-if="!snapshot?.canonical_available" class="experiment-toolbar">
      <span>实验卡片</span>
    </div>
    <a-spin v-if="loading && !snapshot" tip="正在读取实验卡片…" />
    <a-alert v-if="error" type="error" show-icon :message="error" />
    <template v-if="snapshot">
      <details v-if="inventory.length" class="experiment-inventory" :open="snapshot.status !== 'draft'">
        <summary>实验清单（{{ inventory.length }} 项）</summary>
        <ol>
          <li v-for="(experiment, index) in inventory" :key="index">
            <strong>{{ experiment.name }}</strong>
            <div v-if="experiment.parts.length > 1">{{ experiment.parts.join('、') }}</div>
            <div v-if="experiment.sections.length" class="inventory-meta">{{ experiment.sections.join('、') }}</div>
            <div v-if="snapshot.status !== 'draft'" class="inventory-meta">
              {{ extractionLabel('做法', experiment.methods_complete) }} ·
              {{ extractionLabel('结果', experiment.results_complete) }}
            </div>
          </li>
        </ol>
        <a :href="inventoryMarkdownUrl" download="实验清单.md">下载 Markdown</a>
      </details>
      <a-alert
        v-if="!snapshot.canonical_available && snapshot.status === 'draft' && !snapshot.review?.records?.length"
        type="info"
        show-icon
        :message="snapshot.message"
      />
      <template v-if="snapshot.status === 'draft' && snapshot.canonical_available">
        <a-alert v-if="canonicalError" type="error" show-icon :message="canonicalError">
          <template #action><a-button size="small" :loading="loading" @click="refresh">重新读取</a-button></template>
        </a-alert>
        <a-spin v-else-if="!canonical" tip="正在读取完整结构化数据…" />
        <CanonicalExperimentWorkspace
          v-else
          :key="snapshot.revision_id"
          :paper="paper"
          :snapshot="snapshot"
          :can-manage="canManage"
          :save-review="saveReview"
        />
      </template>
      <ExperimentReviewWorkspace
        v-else-if="snapshot.status === 'draft'"
        :key="snapshot.revision_id"
        :snapshot="snapshot"
        :can-manage="canManage"
        :save-review="saveReview"
      />
      <template v-else>
        <a-alert :type="noticeType" show-icon :message="statusLabel" :description="snapshot.message" />
        <a-progress v-if="active" :percent="Math.round(snapshot.progress || 0)" size="small" />
        <div v-if="canRetry">
          <a-button :loading="retrying" @click="retry">重试失败任务</a-button>
        </div>
      </template>
    </template>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { documentApi } from '@/apis/knowledge_api'
import ExperimentReviewWorkspace from './ExperimentReviewWorkspace.vue'
import CanonicalExperimentWorkspace from './CanonicalExperimentWorkspace.vue'

const props = defineProps({
  kbId: { type: [String, Number], required: true },
  fileId: { type: [String, Number], required: true },
  canManage: { type: Boolean, default: false }
})
const snapshot = ref(null)
const loading = ref(false)
const retrying = ref(false)
const error = ref('')
const canonical = ref(null)
const paper = computed(() => canonical.value && ({
  ...canonical.value,
  observations: [...(canonical.value.observations || []), ...(snapshot.value?.review?.table_observations || [])]
}))
const canonicalError = ref('')
let sequence = 0
let retrySequence = 0
let timer = null
let disposed = false

const active = computed(() => ['pending', 'running'].includes(snapshot.value?.status))
const inventory = computed(() => snapshot.value?.coverage?.experiment_inventory || [])
const inventoryMarkdownUrl = computed(() => {
  const literal = (text) => text.replace(/\s+/g, ' ').replace(/[\\<>&*_`~[\]()]/g, '\\$&')
  const sections = inventory.value.map((experiment, index) => [
    `## ${index + 1}. ${literal(experiment.name)}`,
    ...experiment.parts.map((part) => `- ${literal(part)}`),
    ...(experiment.sections.length ? [`\n原文位置  ${experiment.sections.map(literal).join('、')}`] : [])
  ].join('\n'))
  return `data:text/markdown;charset=utf-8,${encodeURIComponent(['# 实验清单', ...sections].join('\n\n') + '\n')}`
})
const extractionLabel = (label, status) => ({
  true: `${label}已提取`,
  false: `${label}待提取`,
  needs_review: `${label}待核对`,
  null: `清单暂无${label}出处`
}[String(status)])
const canonicalRevisionId = computed(() => snapshot.value?.canonical_available ? snapshot.value.revision_id : '')
const canRetry = computed(() => props.canManage && ['failed', 'cancelled'].includes(snapshot.value?.status))
const statusLabel = computed(() => ({
  not_generated: '尚未生成实验卡片', pending: '原文已入库，等待生成实验卡片',
  running: '原文已入库，正在生成实验卡片',
  failed: '原文已入库，实验卡片生成失败', cancelled: '实验卡片生成已取消', stale: '实验草稿对应旧正文'
}[snapshot.value?.status] || '实验卡片状态未知'))
const noticeType = computed(() => ['failed', 'cancelled', 'stale'].includes(snapshot.value?.status) ? 'warning' : 'info')

/** 每次读取废弃旧请求；轮询只在任务进行中继续。 */
const refresh = async () => {
  clearTimeout(timer)
  const request = ++sequence
  const kbId = String(props.kbId)
  const fileId = String(props.fileId)
  loading.value = true
  error.value = ''
  canonicalError.value = ''
  try {
    const result = await documentApi.getExperimentCards(kbId, fileId)
    if (disposed || request !== sequence) return
    canonical.value = null
    snapshot.value = result
    if (['pending', 'running'].includes(result.status)) timer = setTimeout(refresh, 3000)
    if (result.status === 'draft' && result.canonical_available) {
      try {
        const record = await documentApi.getExperimentJson(kbId, fileId, result.revision_id, false)
        if (!disposed && request === sequence) canonical.value = record
      } catch (cause) {
        if (!disposed && request === sequence) canonicalError.value = cause.message || '完整结构化数据读取失败，请重新读取。'
      }
    }
  } catch (cause) {
    if (!disposed && request === sequence) {
      snapshot.value = null
      error.value = cause.message || '实验卡片读取失败，请重新打开卡片后再试。'
    }
  } finally {
    if (!disposed && request === sequence) loading.value = false
  }
}

/** 用服务端提交的记录替换本页投影，旧页签响应不能覆盖新文档。 */
const saveReview = async (change) => {
  const current = snapshot.value
  const result = await documentApi.saveExperimentReview(String(props.kbId), String(props.fileId), {
    ...change,
    revision_id: current.revision_id,
    source_sha256: current.source_sha256,
    version: current.review?.version || 0
  })
  if (disposed || snapshot.value !== current) return null
  const records = [...(current.review?.records || [])]
  if (result.record) {
    const index = records.findIndex((record) => record.record_id === result.record.record_id)
    if (index === -1) records.push(result.record)
    else records[index] = result.record
  }
  snapshot.value = { ...current, review: {
    version: result.version, records, tasks: result.tasks, table_observations: result.table_observations
  } }
  return change.task_id ? result : result.record
}

/** 重试携带当前正文版本，服务端再次校验权限。 */
const retry = async () => {
  const retryRequest = ++retrySequence
  const kbId = String(props.kbId)
  const fileId = String(props.fileId)
  const current = snapshot.value
  retrying.value = true
  try {
    await documentApi.retryExperimentCards(kbId, fileId, {
      revision_id: current.revision_id, source_sha256: current.source_sha256
    })
    if (!disposed && retryRequest === retrySequence) {
      retrying.value = false
      await refresh()
    }
  } catch (cause) {
    if (!disposed && retryRequest === retrySequence) error.value = cause.message || '重试失败，请重新打开卡片后再试。'
  } finally {
    if (!disposed && retryRequest === retrySequence) retrying.value = false
  }
}

watch(() => [props.kbId, props.fileId], () => {
  retrySequence += 1
  snapshot.value = null
  canonical.value = null
  canonicalError.value = ''
  retrying.value = false
  refresh()
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
  sequence += 1
  retrySequence += 1
  clearTimeout(timer)
})

defineExpose({ canonicalRevisionId })
</script>

<style scoped lang="less">
.experiment-panel { display: flex; flex: 1; flex-direction: column; min-height: 0; overflow: auto; padding: 16px; color: var(--color-text); }
.experiment-panel.is-draft { overflow: hidden; }
.experiment-toolbar { display: flex; flex-shrink: 0; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; font-weight: 600; }
.experiment-panel > :deep(.ant-alert) { margin-bottom: 12px; }
.experiment-inventory { flex-shrink: 0; max-height: 36vh; margin: 0 0 12px; overflow: auto; }
.experiment-inventory summary { cursor: pointer; font-weight: 600; }
.experiment-inventory ol { margin: 8px 0; }
.experiment-inventory li { padding: 4px 0; }
.inventory-meta { color: var(--color-text-secondary); }
</style>
