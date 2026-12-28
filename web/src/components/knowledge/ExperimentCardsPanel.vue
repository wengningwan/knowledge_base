<template>
  <div class="experiment-panel" :class="{ 'is-draft': snapshot?.status === 'draft' }">
    <div v-if="!snapshot?.canonical_available" class="experiment-toolbar">
      <span>实验卡片</span>
    </div>
    <a-spin v-if="loading && !snapshot" tip="正在读取实验卡片…" />
    <a-alert v-if="error" type="error" show-icon :message="error" />
    <template v-if="snapshot">
      <a-alert
        v-if="!snapshot.canonical_available && snapshot.status === 'draft' && !snapshot.review?.records?.length"
        type="info"
        show-icon
        :message="snapshot.message"
      />
      <template v-if="snapshot.status !== 'draft'">
        <a-alert :type="noticeType" show-icon :message="statusLabel" :description="snapshot.message" />
        <a-progress v-if="active" :percent="Math.round(snapshot.progress || 0)" size="small" />
        <div v-if="canRetry" class="resume-actions">
          <span v-if="snapshot.resume_ready">
            已保存 {{ snapshot.saved_batches }} 批 · {{ snapshot.model_spec }}
          </span>
          <span v-else-if="snapshot.saved_batches">旧版本批次无法复用，请重新结构化</span>
          <a-button type="primary" :loading="retrying" @click="retry">
            {{ snapshot.resume_ready ? '继续结构化' : '重试失败任务' }}
          </a-button>
          <a-button :disabled="retrying" @click="restartOpen = true">重新结构化</a-button>
          <RestructureExperimentModal
            v-model:open="restartOpen"
            :kb-id="kbId"
            :file-id="fileId"
            :source-sha256="snapshot.source_sha256"
            :prefill-model="snapshot.model_spec || ''"
            @submitted="refresh"
          />
        </div>
        <div v-else-if="indexingFailed && canManage" class="resume-actions">
          <span>请在文件列表对该文件执行「重试入库」，入库完成后回到这里继续结构化。</span>
        </div>
      </template>
      <details v-if="inventory.length" :key="`inventory-${snapshot.revision_id}`" class="experiment-inventory">
        <summary>实验清单 · {{ inventory.length }} 组</summary>
        <div class="inventory-content" tabindex="0" role="region" aria-label="实验清单详情">
          <p v-if="hasResultCoverage" class="inventory-meta">按登记且关联原文的结果项计数。</p>
          <ul class="inventory-groups">
            <li v-for="(group, index) in inventory" :key="index">
              <strong>{{ group.name }}</strong>
              <div class="inventory-meta">
                做法{{ extractionState[group.methods_complete] || '未记录' }}
                · 结果{{ extractionState[group.results_complete] || '未记录' }}
                <template v-if="group.count_complete === false"> · 正在清点</template>
              </div>
              <template v-if="group.result_coverage">
                <div>{{ formatResultCoverage(group.result_coverage) }}</div>
                <ul>
                  <li v-for="run in group.result_coverage.runs" :key="run.run_id">
                    {{ run.name }} · {{ formatResultCoverage(run) }}
                    <ul v-if="run.gaps?.length" class="inventory-meta">
                      <li v-for="(gap, gapIndex) in run.gaps" :key="gapIndex">
                        {{ gap.metric }}<template v-if="gap.raw_text">「{{ gap.raw_text }}」</template>
                        · {{ gapState[gap.status] || '待核对' }}
                        <template v-if="gap.reason"> · {{ gap.reason }}</template>
                        <template v-if="gap.evidence_id"> · 出处 {{ gap.evidence_id }}</template>
                      </li>
                    </ul>
                  </li>
                </ul>
              </template>
              <div v-else-if="group.parts?.length" class="inventory-meta">{{ group.parts.join('、') }}</div>
            </li>
          </ul>
        </div>
      </details>
      <template v-if="snapshot.status === 'draft' && snapshot.canonical_available">
        <a-alert v-if="canonicalError" type="error" show-icon :message="canonicalError">
          <template #action><a-button size="small" :loading="loading" @click="refresh">重新读取</a-button></template>
        </a-alert>
        <a-spin v-else-if="!canonical" tip="正在读取完整结构化数据…" />
        <CanonicalExperimentWorkspace
          v-else
          :key="snapshot.revision_id"
          :kb-id="kbId"
          :paper="paper"
          :snapshot="snapshot"
          :can-manage="canManage"
          :save-review="saveReview"
          :parameters="canonical"
          :save-parameters="saveParameters"
        />
      </template>
      <ExperimentReviewWorkspace
        v-else-if="snapshot.status === 'draft'"
        :key="snapshot.revision_id"
        :snapshot="snapshot"
        :can-manage="canManage"
        :save-review="saveReview"
      />
    </template>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { documentApi } from '@/apis/knowledge_api'
import ExperimentReviewWorkspace from './ExperimentReviewWorkspace.vue'
import RestructureExperimentModal from './RestructureExperimentModal.vue'
import CanonicalExperimentWorkspace from './CanonicalExperimentWorkspace.vue'

const props = defineProps({
  kbId: { type: [String, Number], required: true },
  fileId: { type: [String, Number], required: true },
  fileStatus: { type: String, default: '' },
  canManage: { type: Boolean, default: false }
})
const snapshot = ref(null)
const loading = ref(false)
const retrying = ref(false)
const restartOpen = ref(false)
const error = ref('')
const canonical = ref(null)
const paper = computed(() => {
  const current = canonical.value
  if (!current || current.editable) return current?.paper
  return { ...current.paper, observations: [
    ...(current.paper.observations || []), ...(snapshot.value?.review?.table_observations || [])
  ] }
})
const canonicalError = ref('')
let sequence = 0
let retrySequence = 0
let timer = null
let disposed = false

const active = computed(() => ['pending', 'running'].includes(snapshot.value?.status))
const inventory = computed(() => snapshot.value?.coverage?.experiment_inventory || [])
// 文件被标记为「重试入库」时分两种情况：结构化失败落库的（structure_only_resume，分块与向量完好）可直接续跑抽取；
// 入库环节失败的（无该标志）chunk 可能不完整，必须先回列表重试入库，继续抽取会拿到残缺输入。
const structureResumeOnly = computed(() =>
  props.fileStatus === 'error_indexing' && snapshot.value?.structure_only_resume === true)
const indexingFailed = computed(() =>
  props.fileStatus === 'error_indexing' && snapshot.value?.structure_only_resume !== true)
const revisionRetryable = computed(() => props.canManage && ['failed', 'cancelled'].includes(snapshot.value?.status))
const hasResultCoverage = computed(() => inventory.value.some((group) => group.result_coverage))
const extractionState = { true: '已完成', false: '待完成', needs_review: '待复核', null: '未标注出处' }
const gapState = { missing: '未找到', rejected: '未通过校验', mismatched: '与清单不一致', misplaced: '保存在其他栏目' }

/** 显示结果项计数，区分尚未统计与零项。 */
const formatResultCoverage = ({ basis, expected, found, accepted, inventory_complete: complete }) => {
  const label = basis === 'first_pass' ? '首轮候选' : complete === false ? '部分清点' : '预期'
  return `${label} ${expected} · 找到 ${found ?? '待统计'} · 已核对 ${accepted ?? '待统计'}`
}

const canonicalRevisionId = computed(() => snapshot.value?.canonical_available ? snapshot.value.revision_id : '')
const canRetry = computed(() => revisionRetryable.value && !indexingFailed.value)
const statusLabel = computed(() => {
  if (props.fileStatus === 'error_indexing' && revisionRetryable.value) {
    if (structureResumeOnly.value) {
      return snapshot.value?.status === 'cancelled'
        ? '实验卡片生成已取消，原文索引完好，可直接继续结构化'
        : '结构化失败，原文索引完好，可直接继续结构化'
    }
    return snapshot.value?.status === 'cancelled'
      ? '实验卡片生成已取消，请在文件列表重试入库'
      : '实验卡片生成失败，请在文件列表重试入库'
  }
  return ({
    not_generated: '尚未生成实验卡片', pending: '等待生成实验卡片，入库完成后文件状态变更为已入库',
    running: '正在生成实验卡片，入库完成后文件状态变更为已入库',
    failed: '实验卡片生成失败，文件将标记为入库失败', cancelled: '实验卡片生成已取消', stale: '实验草稿对应旧正文'
  }[snapshot.value?.status] || '实验卡片状态未知')
})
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
        const record = await documentApi.getExperimentJson(kbId, fileId, result.revision_id, false, true)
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
  const kbId = String(props.kbId)
  const fileId = String(props.fileId)
  const result = await documentApi.saveExperimentReview(kbId, fileId, {
    ...change,
    revision_id: current.revision_id,
    source_sha256: current.source_sha256,
    version: current.review?.version || 0
  })
  if (disposed || snapshot.value !== current) return null
  const records = result.records || [...(current.review?.records || [])]
  if (result.record) {
    const index = records.findIndex((record) => record.record_id === result.record.record_id)
    if (index === -1) records.push(result.record)
    else records[index] = result.record
  }
  snapshot.value = { ...current, review: {
    version: result.version, records, tasks: result.tasks, table_observations: result.table_observations
  } }
  if (result.workspace) canonical.value = result.workspace
  return change.task_id ? result : result.record
}

/** 只采用服务器成功提交后返回的当前记录。 */
const saveParameters = async (change) => {
  const current = snapshot.value
  const result = await documentApi.savePaperParameters(String(props.kbId), String(props.fileId), {
    ...change,
    revision_id: current.revision_id,
    source_sha256: current.source_sha256,
    version: canonical.value.version,
    review_version: change.review_version
  })
  if (disposed || snapshot.value !== current) return false
  canonical.value = result
  return true
}

/** 重试携带当前正文版本，服务端再次校验权限。 */
const retry = async () => {
  if (retrying.value || !canRetry.value) return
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
  restartOpen.value = false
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
.resume-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; overflow-wrap: anywhere; }
.experiment-toolbar { display: flex; flex-shrink: 0; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; font-weight: 600; }
.experiment-panel > :deep(.ant-alert) { margin-bottom: 12px; }
.experiment-inventory { flex-shrink: 0; margin-block: 8px 12px; padding: 8px 12px; border: 1px solid var(--gray-150); border-radius: 8px; overflow-wrap: anywhere; }
.experiment-inventory summary { cursor: pointer; font-weight: 600; }
.experiment-inventory ul { margin: 0; padding-inline-start: 16px; }
.inventory-content { max-height: min(42vh, 280px); margin-top: 8px; overflow: auto; }
.inventory-meta { color: var(--color-text-secondary); font-size: 12px; }
.inventory-groups > li + li { margin: 8px 0 0; padding: 8px 0 0; border-top: 1px solid var(--gray-150); }
</style>
