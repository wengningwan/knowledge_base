<template>
  <div class="usage-panel">
    <div v-if="loading && !data" class="usage-state"><a-spin tip="正在加载用量…" /></div>
    <div v-else-if="error" class="usage-state">
      <a-alert type="error" show-icon :message="error">
        <template #action><a-button size="small" @click="load">重试</a-button></template>
      </a-alert>
    </div>
    <template v-else-if="data">
      <div class="usage-header">
        <div class="usage-title">
          <h3>模型用量</h3>
          <span v-if="headerLine" class="usage-muted">{{ headerLine }}</span>
        </div>
        <span v-if="data.poll_after_seconds" class="usage-live">
          <i class="usage-dot"></i>处理进行中 · 每 {{ data.poll_after_seconds }} 秒自动刷新
        </span>
        <a-button v-else size="small" class="usage-refresh" title="刷新" aria-label="刷新用量" @click="load">
          <RefreshCw :size="14" />
        </a-button>
      </div>
      <a-alert
        v-if="data.showing_previous_parse"
        type="warning"
        show-icon
        message="当前显示上一版解析结果"
        description="新一轮解析尚未成功，用量记录属于上一版。"
      />
      <a-alert
        v-if="allUnrecorded"
        type="info"
        show-icon
        message="这份文档处理于用量统计上线之前"
        description="重新解析或重新入库后才有记录。下面不显示任何数字，也不会用 0 代替。"
      />
      <div class="usage-kpis">
        <div v-for="kpi in kpis" :key="kpi.label" class="usage-card usage-kpi">
          <span class="usage-block-label">{{ kpi.label }}</span>
          <span class="usage-kpi-value">{{ kpi.value }}</span>
        </div>
      </div>
      <p v-if="lowerBoundLine" class="usage-muted usage-lower-bound">合计为已知下限：{{ lowerBoundLine }}</p>
      <section v-for="group in groups" :key="group.name" class="usage-group">
        <h4 class="usage-group-title">
          {{ group.name }}<span v-if="group.stages.length > 1" class="usage-muted"> · {{ group.stages.length }} 个环节</span>
        </h4>
        <div class="usage-cards">
          <article
            v-for="stage in group.stages"
            :key="stage.key"
            class="usage-card usage-stage"
            :class="{ 'is-muted': SKIPPED.includes(stage.status) }"
          >
            <div class="usage-stage-head">
              <span>{{ stage.label }}</span>
              <span v-if="STATUS_META[stage.status]" class="usage-tag" :class="tone(stage.status)">
                <i v-if="stage.status === 'running' || stage.status === 'pending'" class="usage-dot"></i>{{ statusLabel(stage.status) }}
              </span>
            </div>
            <p v-for="(line, index) in cards[stage.key].lines" :key="index" class="usage-muted usage-desc">{{ line }}</p>
            <div v-if="cards[stage.key].blocks.length" class="usage-blocks">
              <div v-for="block in cards[stage.key].blocks" :key="block.label" class="usage-block">
                <span class="usage-block-label">{{ block.label }}</span>
                <span class="usage-block-value">{{ block.value }}</span>
                <span v-if="block.note" class="usage-muted usage-block-note">{{ block.note }}</span>
              </div>
            </div>
          </article>
        </div>
      </section>
      <p v-if="omitted.length" class="usage-muted usage-omitted">
        已省略 {{ omitted.length }} 个本文档不经过的环节：{{ omitted.map((stage) => stage.label).join('、') }}
      </p>
      <ul class="usage-muted usage-list">
        <li v-for="item in LEGEND" :key="item">{{ item }}</li>
      </ul>
      <details v-if="unpublished" class="usage-card usage-unpublished" open>
        <summary>
          <span class="usage-tag" :class="tone(unpublished.status)">{{ statusLabel(unpublished.status) }}</span>
          <span class="usage-unpublished-title">最近一次未发布的解析尝试（{{ unpublished.attempt_id?.slice(0, 4) || '—' }}）</span>
          <span class="usage-muted">{{ unpublishedLine }}</span>
        </summary>
        <table v-if="unpublished.stages.length" class="usage-table">
          <thead>
            <tr><th>环节</th><th>调用</th><th>输入 token</th><th>输出 token</th><th>开始时间</th><th>结束时间</th><th>状态</th></tr>
          </thead>
          <tbody>
            <tr v-for="stage in unpublished.stages" :key="stage.key">
              <td>{{ stage.label }}</td>
              <td>{{ stage.calls == null ? '—' : fmt(stage.calls) }}</td>
              <td>{{ tokenText(stage, 'input_tokens') }}</td>
              <td>{{ stage.output_applicable === false ? '—' : tokenText(stage, 'output_tokens') }}</td>
              <td>{{ time(stage.started_at) }}</td>
              <td>{{ time(stage.finished_at) }}</td>
              <td><span class="usage-tag" :class="tone(stage.status)">{{ statusLabel(stage.status) }}</span></td>
            </tr>
          </tbody>
        </table>
        <p v-else class="usage-muted usage-unpublished-empty">这次尝试没有发出任何模型请求。</p>
      </details>
      <ul v-if="data.notes?.length" class="usage-muted usage-list">
        <li v-for="(note, index) in data.notes" :key="index"><Info :size="14" /><span>{{ note }}</span></li>
      </ul>
    </template>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import dayjs from 'dayjs'
import { Info, RefreshCw } from '@lucide/vue'
import { documentApi } from '@/apis/knowledge_api'

const props = defineProps({
  kbId: { type: [String, Number], required: true },
  fileId: { type: [String, Number], required: true },
  markdownFile: { type: String, default: '' },
  parseAssetsFile: { type: String, default: '' },
  fileStatus: { type: String, default: '' }
})

// 分组由前端按环节键固定映射，接口不返回分组。
const GROUPS = [
  ['解析', ['ocr_engine', 'ocr_review', 'model_recognition', 'recognition_page_review', 'recognition_seam', 'recognition_final', 'figure_analysis']],
  ['入库', ['chunking_embedding', 'embedding']],
  ['结构化', ['structure']],
  ['图谱', ['graph_extraction']]
]
const VECTOR_STAGES = ['chunking_embedding', 'embedding']
const SKIPPED = ['not_run', 'not_requested', 'not_recorded']
const STATUS_META = {
  incomplete: ['部分完成', 'warning'],
  interrupted: ['中断', 'warning'],
  not_recorded: ['未记录', 'warning'],
  unreadable: ['数据无法读取', 'warning'],
  failed: ['失败', 'error'],
  cancelled: ['已取消', 'gray'],
  not_run: ['尚未执行', 'gray'],
  not_requested: ['未启用', 'gray'],
  running: ['进行中', 'info'],
  pending: ['等待开始', 'info']
}
const IDLE_STATUS_TEXT = {
  pending: '任务已创建，还没有开始执行',
  not_requested: '知识库没有选择该环节使用的模型',
  not_recorded: '处理于用量统计上线之前，没有用量记录'
}
const LEGEND = [
  '≥ 已知下限：有请求或分块没取得用量',
  '— 没有数据',
  '未知 请求已发出，但用量没有取得',
  '耗时为各次调用相加，并发请求会重复计时'
]

const data = ref(null)
const loading = ref(false)
const error = ref('')
let sequence = 0
let timer = null
let disposed = false

const stages = computed(() => data.value?.stages || [])
const byKey = (keys) => stages.value.filter((stage) => keys.includes(stage.key))

const groups = computed(() =>
  GROUPS
    .map(([name, keys]) => ({ name, stages: byKey(keys).filter((stage) => stage.status !== 'not_applicable') }))
    .filter((group) => group.stages.length)
)
const omitted = computed(() => stages.value.filter((stage) => stage.status === 'not_applicable'))
const applicable = computed(() => stages.value.filter((stage) => stage.status !== 'not_applicable'))
const unpublished = computed(() => data.value?.last_unpublished_parse || null)
// 每个环节的说明与小区块只推导一次，模板按环节键取用。
const cards = computed(() =>
  Object.fromEntries(stages.value.map((stage) => [stage.key, { lines: describe(stage), blocks: blocks(stage) }]))
)

// 适用环节都没有任何已记录的调用，且至少有一个未记录（含上线前抽取的分块）时，整份文档没有任何用量。
const allUnrecorded = computed(
  () =>
    applicable.value.length > 0 &&
    applicable.value.every((stage) => stage.calls == null) &&
    applicable.value.some((stage) => stage.status === 'not_recorded' || stage.unrecorded_chunks > 0)
)
// “已经执行或未记录”的环节让空数值显示为未知；尚未执行与未启用不算。
const UNEXECUTED = ['not_run', 'not_requested']
const executed = computed(() => applicable.value.some((stage) => !UNEXECUTED.includes(stage.status)))
const outputExecuted = computed(() =>
  applicable.value.some((stage) => !UNEXECUTED.includes(stage.status) && stage.output_applicable !== false)
)

const kpis = computed(() => {
  const totals = data.value?.totals || {}
  const callPrefix = totals.calls_is_lower_bound ? '≥' : ''
  const tokenPrefix = totals.tokens_is_lower_bound ? '≥' : ''
  const calls = totals.calls
  return [
    { label: '模型调用次数', value: calls == null ? (executed.value ? '未知' : '—') : `${callPrefix}${fmt(calls)}` },
    { label: '调用耗时合计', value: calls == null ? (executed.value ? '未知' : '—') : `${callPrefix}${duration(totals.call_seconds)}` },
    { label: '输入 token', value: totals.input_tokens == null ? (executed.value ? '未知' : '—') : `${tokenPrefix}${fmt(totals.input_tokens)}` },
    { label: '输出 token', value: totals.output_tokens == null ? (outputExecuted.value ? '未知' : '—') : `${tokenPrefix}${fmt(totals.output_tokens)}` }
  ]
})

const labelOf = (key) => stages.value.find((stage) => stage.key === key)?.label || key

const lowerBoundLine = computed(() => {
  const totals = data.value?.totals || {}
  if (!totals.tokens_is_lower_bound && !totals.calls_is_lower_bound) return ''
  const parts = []
  for (const stage of stages.value) {
    if (stage.unknown_usage_requests > 0) parts.push(`${stage.unknown_usage_requests} 次请求未取得用量（${stage.label}）`)
  }
  if (totals.unrecorded_chunks > 0) parts.push(`${totals.unrecorded_chunks} 个分块未记录用量（图谱抽取）`)
  for (const key of totals.interrupted_stages || []) parts.push(`${labelOf(key)}中断，未落库的用量未记录`)
  for (const key of totals.not_recorded_stages || []) parts.push(`${labelOf(key)}未记录`)
  if (totals.not_run_stages?.length) parts.push(`尚未执行：${totals.not_run_stages.map(labelOf).join('、')}。`)
  return parts.join('；')
})

const headerLine = computed(() => {
  const starts = stages.value.map((stage) => stage.started_at).filter(Boolean).map(dayjs)
  const updates = stages.value.map((stage) => stage.recorded_at).filter(Boolean).map(dayjs)
  if (!starts.length) return ''
  // dayjs 的 min/max 属于项目未注册的 minMax 插件，这里直接比较取值。
  const earliest = starts.reduce((oldest, moment) => (moment.isBefore(oldest) ? moment : oldest))
  const parts = [`处理日期 ${earliest.format('YYYY-MM-DD')}`, `最早开始 ${earliest.format('HH:mm')}`]
  if (updates.length) {
    const latest = updates.reduce((newest, moment) => (moment.isAfter(newest) ? moment : newest))
    parts.push(`最后更新 ${latest.format('YYYY-MM-DD HH:mm')}`)
  }
  return parts.join(' · ')
})

const unpublishedLine = computed(() => {
  const attempt = unpublished.value
  if (!attempt) return ''
  const parts = [`开始 ${time(attempt.started_at)}`, `${time(attempt.ended_at)} 结束`]
  if (attempt.reason) parts.push(attempt.reason)
  parts.push('不计入上面的合计')
  return parts.join(' · ')
})

function fmt(value) {
  return Number(value).toLocaleString('zh-CN')
}

function duration(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '—'
  if (seconds < 60) return `${seconds.toFixed(1)} 秒`
  const total = Math.floor(seconds)
  const hours = Math.floor(total / 3600)
  if (hours) return `${hours} 小时 ${Math.floor((total % 3600) / 60)} 分`
  return `${Math.floor(total / 60)} 分 ${total % 60} 秒`
}

// 时间按浏览器本地时区显示，不沿用项目里固定上海时区的工具。
function time(value, pattern = 'YYYY-MM-DD HH:mm') {
  return value && dayjs(value).isValid() ? dayjs(value).format(pattern) : '—'
}

function tone(status) {
  return STATUS_META[status]?.[1] || 'gray'
}

function statusLabel(status) {
  return STATUS_META[status]?.[0] || status
}

function progress(stage) {
  const total = stage.items_total
  switch (stage.key) {
    case 'ocr_engine':
      return Number.isFinite(stage.pages) ? `OXR 远端服务 · ${stage.pages} 页` : ''
    case 'model_recognition':
      if (!Number.isFinite(total)) return ''
      return `${total} 页${stage.retried_items > 0 ? `，其中 ${stage.retried_items} 页重试` : ''}`
    case 'figure_analysis':
      return Number.isFinite(total) ? `${total} 张图片` : ''
    case 'embedding':
      if (!Number.isFinite(total)) return ''
      if (stage.status === 'running') return `${batch(stage)}已入库 ${stage.items_done ?? 0} / ${total} 块`
      return `${batch(stage)}共 ${total} 块`
    case 'structure':
      if (stage.status === 'pending' && props.fileStatus === 'indexing') return '入库完成后自动开始'
      return stage.scope_id ? `当前版本 ${stage.scope_id.slice(0, 6)}` : ''
    case 'graph_extraction':
      if (!Number.isFinite(total)) return ''
      return `已抽取 ${stage.items_done ?? 0} / ${total} 块${stage.since ? ` · 自 ${time(stage.since, 'MM-DD HH:mm')} 起累计` : ''}`
    default:
      return Number.isFinite(total) && stage.items_unit ? `共 ${total} ${stage.items_unit}` : ''
  }
}

function batch(stage) {
  return Number.isFinite(stage.batch_size) ? `批大小 ${stage.batch_size} · ` : ''
}

function describe(stage) {
  const lines = [progress(stage)].filter(Boolean)
  if (stage.status_text) lines.push(stage.status_text)
  else if (IDLE_STATUS_TEXT[stage.status]) lines.push(IDLE_STATUS_TEXT[stage.status])
  if (stage.kind === 'non_model') lines.push('不调用大模型，没有 token 用量')
  else if (VECTOR_STAGES.includes(stage.key)) lines.push('向量模型无输出 token')
  return lines
}

function tokenText(stage, field) {
  const value = stage[field]
  if (value != null) {
    const lower = stage.status === 'interrupted' || stage.unknown_usage_requests > 0 || stage.unrecorded_chunks > 0
    return `${lower ? '≥' : ''}${fmt(value)}`
  }
  return !SKIPPED.includes(stage.status) && stage.calls > 0 ? '未知' : '—'
}

function callNote(stage) {
  const parts = []
  if (stage.failed_requests > 0) parts.push(`${stage.failed_requests} 次未获响应`)
  if (stage.rejected_responses > 0) parts.push(`${stage.rejected_responses} 次响应未通过校验`)
  if (stage.truncated_responses > 0) parts.push(`${stage.truncated_responses} 次被截断`)
  const withoutUsage = stage.unknown_usage_requests - stage.failed_requests
  if (withoutUsage > 0) parts.push(`${withoutUsage} 次响应未带用量`)
  if (stage.cache_hits > 0) parts.push(`${stage.cache_hits} 次命中缓存`)
  return parts.join('；')
}

function blocks(stage) {
  if (SKIPPED.includes(stage.status)) return []
  const list = []
  if (stage.kind !== 'non_model') {
    if (stage.model) list.push({ label: '模型', value: stage.model })
    list.push({
      label: '调用',
      value: stage.calls == null ? '—' : `${stage.status === 'interrupted' ? '≥' : ''}${fmt(stage.calls)}`,
      note: callNote(stage)
    })
    list.push({ label: '输入 token', value: tokenText(stage, 'input_tokens') })
    if (stage.output_applicable !== false) list.push({ label: '输出 token', value: tokenText(stage, 'output_tokens') })
  }
  // 非模型环节只有耗时毫秒数；没有记录时保持为空，不能把 null 当成 0 秒。
  const elapsed = stage.kind === 'non_model'
    ? (Number.isFinite(stage.elapsed_ms) ? stage.elapsed_ms / 1000 : null)
    : stage.call_seconds
  list.push({ label: '耗时', value: duration(elapsed), note: stage.queue_seconds >= 1 ? `发出前等待 ${duration(stage.queue_seconds)}` : '' })
  list.push({ label: '开始时间', value: time(stage.started_at) })
  const active = stage.status === 'running' || stage.status === 'pending'
  list.push({ label: '结束时间', value: active ? '进行中' : time(stage.finished_at) })
  return list
}

async function load() {
  const requestId = ++sequence
  clearTimeout(timer)
  timer = null
  loading.value = true
  error.value = ''
  try {
    const result = await documentApi.getDocumentModelUsage(props.kbId, props.fileId)
    // 递增序号：旧响应不得覆盖新响应。
    if (disposed || requestId !== sequence) return
    data.value = result
    if (result.poll_after_seconds) {
      timer = setTimeout(() => {
        timer = null
        void load()
      }, result.poll_after_seconds * 1000)
    }
  } catch (requestError) {
    if (disposed || requestId !== sequence) return
    data.value = null
    error.value = requestError.message || '加载模型用量失败'
  } finally {
    if (!disposed && requestId === sequence) loading.value = false
  }
}

watch(
  () => [props.kbId, props.fileId, props.markdownFile, props.parseAssetsFile, props.fileStatus],
  () => void load(),
  { immediate: true }
)

onBeforeUnmount(() => {
  disposed = true
  sequence += 1
  clearTimeout(timer)
})
</script>

<style scoped lang="less">
.usage-panel {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 16px;
  color: var(--color-text);
  container-type: inline-size;
}

.usage-state {
  display: flex;
  justify-content: center;
  padding: 40px 0;
}

.usage-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.usage-title h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}

.usage-title .usage-muted {
  display: block;
  margin-top: 2px;
}

.usage-live {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  gap: 6px;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  white-space: nowrap;
  background: var(--color-info-50);
  color: var(--color-info-700);
}

.usage-refresh {
  flex-shrink: 0;
}

.usage-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--color-info-500);
  animation: usage-blink 1.2s infinite;
}

@keyframes usage-blink {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.2; }
}

.usage-panel > :deep(.ant-alert) {
  margin-bottom: 12px;
}

.usage-card {
  padding: 12px 16px;
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  background: var(--gray-0);
}

.usage-kpis,
.usage-cards {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.usage-kpi-value {
  display: block;
  margin-top: 2px;
  font-size: 24px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.usage-lower-bound {
  margin: 8px 0 0;
}

.usage-group-title {
  margin: 12px 0 8px;
  font-size: 13px;
  font-weight: 600;
}

.usage-stage.is-muted {
  opacity: 0.6;
}

.usage-stage-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-weight: 600;
}

.usage-desc {
  margin: 4px 0 0;
}

.usage-blocks {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}

.usage-block {
  flex: 1 1 112px;
  min-width: 112px;
  padding: 6px 10px;
  border-radius: 6px;
  background: var(--gray-50);
}

.usage-block-label {
  display: block;
  font-size: 12px;
  color: var(--color-text-tertiary);
}

.usage-block-value {
  display: block;
  font-size: 14px;
  font-weight: 500;
  overflow-wrap: anywhere;
}

.usage-block-note {
  display: block;
  font-size: 12px;
}

.usage-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  line-height: 20px;

  &.warning { background: var(--color-warning-50); color: var(--color-warning-900); }
  &.error { background: var(--color-error-50); color: var(--color-error-700); }
  &.info { background: var(--color-info-50); color: var(--color-info-700); }
  &.gray { background: var(--gray-100); color: var(--color-text-secondary); }
}

.usage-omitted {
  margin: 12px 0 0;
}

.usage-list {
  display: grid;
  gap: 4px;
  margin: 12px 0 0;
  padding: 0;
  list-style: none;

  li {
    display: flex;
    align-items: flex-start;
    gap: 6px;
  }
}

.usage-unpublished {
  margin-top: 12px;

  summary {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    cursor: pointer;
  }
}

.usage-unpublished-title {
  font-weight: 600;
}

.usage-table {
  width: 100%;
  margin-top: 8px;
  border-collapse: collapse;
  font-size: 13px;

  th,
  td {
    padding: 6px 8px;
    text-align: left;
    border-bottom: 1px solid var(--gray-150);
  }
}

.usage-unpublished-empty {
  margin: 8px 0 0;
}

.usage-muted {
  font-size: 12px;
  color: var(--color-text-secondary);
}

@container (max-width: 1100px) {
  .usage-kpi-value { font-size: 20px; }
}

@container (max-width: 680px) {
  .usage-header { flex-wrap: wrap; }
}
</style>
