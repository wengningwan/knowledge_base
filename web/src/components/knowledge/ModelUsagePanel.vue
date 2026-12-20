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
      <!-- KPI 合计卡片已恢复展示；三行下限说明仍按 SHOW_LOWER_BOUND_NOTES 隐藏，环节卡片与记录清单不受影响 -->
      <div v-if="SHOW_TOTALS" class="usage-kpis">
        <div v-for="kpi in kpis" :key="kpi.label" class="usage-card usage-kpi">
          <span class="usage-block-label">{{ kpi.label }}</span>
          <span class="usage-kpi-value">{{ kpi.value }}</span>
        </div>
      </div>
      <p v-if="SHOW_LOWER_BOUND_NOTES && lowerBoundLine" class="usage-muted usage-lower-bound">合计为已知下限：{{ lowerBoundLine }}</p>
      <p v-if="SHOW_LOWER_BOUND_NOTES && records.length" class="usage-muted usage-lower-bound">合计包含以下全部记录，明细见下方清单。</p>
      <p v-if="SHOW_LOWER_BOUND_NOTES && unpublishedLine" class="usage-muted usage-lower-bound">{{ unpublishedLine }}</p>
      <section v-for="group in groups" :key="group.name" class="usage-group">
        <h4 class="usage-group-title">
          {{ group.name }}<span v-if="group.stages.length > 1" class="usage-muted"> · {{ group.stages.length }} 个类别</span>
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
      <details v-if="records.length" class="usage-card usage-unpublished">
        <summary>
          <span class="usage-unpublished-title">全部 {{ records.length }} 条用量记录</span>
          <span v-if="latestLine" class="usage-muted">{{ latestLine }}</span>
          <span v-else class="usage-muted">点击展开明细</span>
        </summary>
        <table class="usage-table">
          <thead>
            <tr><th>环节</th><th>记录</th><th>状态</th><th>调用</th><th>输入 token</th><th>输出 token</th><th>耗时</th><th>开始时间</th><th>结束时间</th></tr>
          </thead>
          <tbody>
            <tr v-for="(attempt, index) in records" :key="`${attempt.attempt}-${index}`">
              <td>{{ attempt.label }}</td>
              <td><span class="usage-tag" :class="attempt.attempt === 'current' ? 'info' : 'gray'">{{ attempt.attempt === 'current' ? '当前' : '历史' }}</span></td>
              <td><span class="usage-tag" :class="tone(attempt.status)">{{ statusText(attempt.status) }}</span></td>
              <!-- 未记录的占位条目没有数字：调用与耗时显示为“—”，不用 0 代替。 -->
              <td>{{ attempt.calls == null || attempt.status === 'not_recorded' ? '—' : fmt(attempt.calls) }}</td>
              <td>{{ tokenText(attempt, 'input_tokens') }}</td>
              <td>{{ attempt.output_applicable === false ? '—' : tokenText(attempt, 'output_tokens') }}</td>
              <td>{{ attempt.status === 'not_recorded' ? '—' : duration(spanSeconds(attempt)) }}</td>
              <td>{{ time(attempt.started_at) }}</td>
              <td>{{ isActive(attempt) ? '进行中' : time(attempt.finished_at) }}</td>
            </tr>
          </tbody>
        </table>
      </details>
    </template>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import dayjs from 'dayjs'
import { RefreshCw } from '@lucide/vue'
import { documentApi } from '@/apis/knowledge_api'

const props = defineProps({
  kbId: { type: [String, Number], required: true },
  fileId: { type: [String, Number], required: true },
  markdownFile: { type: String, default: '' },
  parseAssetsFile: { type: String, default: '' },
  fileStatus: { type: String, default: '' }
})

// 分组由前端按环节键固定映射，接口不返回分组。接口按细分环节返回，页面按类别展示。
const GROUPS = [
  ['解析', ['ocr_engine', 'model_recognition', 'review', 'figure_analysis']],
  ['入库', ['indexing']],
  ['结构化', ['structure']],
  ['图谱', ['graph']]
]
// 校对把两条链路的复核环节并成一张卡片：OCR 模型复核，或逐页校对、跨页接缝、成稿终审。
// 入库把两种向量化并成一张卡片，图谱把抽取与向量化并成一张卡片。
const CATEGORY_OF = {
  ocr_review: 'review',
  recognition_page_review: 'review',
  recognition_seam: 'review',
  recognition_final: 'review',
  chunking_embedding: 'indexing',
  embedding: 'indexing',
  graph_extraction: 'graph',
  graph_vector: 'graph'
}
const CATEGORY_LABELS = { review: '校对', indexing: '入库向量化', graph: '图谱' }
// 类别在页面上的名称与接口名称不同处在此覆盖。
const LABEL_OVERRIDES = { structure: '实验卡片' }
// 合并时逐成员相加的计数；全部未知时保持未知，不把 null 当成 0。
const MERGED_FIELDS = [
  'calls', 'responses', 'failed_requests', 'returned', 'truncated_responses', 'rejected_responses', 'cache_hits',
  'input_tokens', 'call_seconds', 'queue_seconds', 'unknown_usage_requests', 'unrecorded_chunks'
]
const SKIPPED = ['not_run', 'not_requested', 'not_recorded']
// KPI 合计卡片（输入 token / 输出 token / 模型调用次数）已恢复展示（2026-12-15）。
// 三行下限说明按产品要求继续隐藏；totals 计算与下限标记保持不变、仍随接口返回，
// 恢复展示时把 SHOW_LOWER_BOUND_NOTES 改回 true 即可。
const SHOW_TOTALS = true
const SHOW_LOWER_BOUND_NOTES = false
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

const data = ref(null)
const loading = ref(false)
const error = ref('')
let sequence = 0
let timer = null
let disposed = false

const stages = computed(() => data.value?.stages || [])
const categories = computed(() => mergeByCategory(stages.value))

const groups = computed(() =>
  GROUPS
    .map(([name, keys]) => ({
      name,
      // 类别按分组给定的顺序展示，不沿用接口的环节顺序。
      stages: keys
        .map((key) => categories.value.find((stage) => stage.key === key))
        .filter((stage) => stage && stage.status !== 'not_applicable')
    }))
    .filter((group) => group.stages.length)
)
const applicable = computed(() => categories.value.filter((stage) => stage.status !== 'not_applicable'))
// 当前版本之外有记录的尝试（被替换的入库与图谱记录、更早的结构化版本、未发布的解析）：单独列出，已计入合计。
const previous = computed(() =>
  (data.value?.previous_attempts || []).map((view) => ({ ...view, label: LABEL_OVERRIDES[view.key] || view.label }))
)
// 全部真实发生过的用量记录：当前版本各类别加上更早的尝试，按开始时间倒序；没有开始时间的排最后。
const startKey = (record) => {
  const moment = dayjs(record.started_at)
  return moment.isValid() ? moment.valueOf() : Number.NEGATIVE_INFINITY
}
const records = computed(() => {
  const current = applicable.value
    .filter((stage) => stage.status !== 'not_requested' && stage.status !== 'not_run')
    .map((stage) => ({ ...stage, attempt: 'current' }))
  return [...current, ...previous.value].sort((left, right) => startKey(right) - startKey(left))
})
// 收起状态的摘要：开始时间最新的一条记录说明最近一次的结果。
const latestLine = computed(() => {
  const latest = records.value.find((record) => Number.isFinite(startKey(record)))
  if (!latest) return ''
  const started = dayjs(latest.started_at)
  const parts = [`最近一次：${latest.label}`, statusText(latest.status)]
  if (started.isValid()) parts.push(started.format('MM-DD HH:mm'))
  return parts.join(' · ')
})
const isActive = (record) => record.status === 'running' || record.status === 'pending'
// 最近一次未发布的解析尝试：它没有发出任何请求时清单里没有它的环节，这一行仍然说明它发生过。
const unpublishedLine = computed(() => {
  const attempt = data.value?.last_unpublished_parse
  if (!attempt) return ''
  const id = attempt.attempt_id ? `（${attempt.attempt_id.slice(0, 4)}）` : ''
  const parts = [`最近一次未发布的解析尝试${id}：${statusLabel(attempt.status)}`]
  if (attempt.started_at) parts.push(`开始 ${time(attempt.started_at)}`)
  if (attempt.ended_at) parts.push(`结束 ${time(attempt.ended_at)}`)
  if (attempt.reason) parts.push(attempt.reason)
  // 没有发出过模型请求的尝试不产生用量，不能说它“已计入合计”；记录损坏时调用量读不出来，也不能说它没发过请求。
  const stages = Array.isArray(attempt.stages) ? attempt.stages : []
  const called = stages.some((stage) => stage.calls > 0)
  const unreadable = stages.some((stage) => stage.calls == null)
  parts.push(called ? '调用已计入合计' : unreadable ? '用量记录无法读取' : '没有发出模型请求')
  return parts.join(' · ')
})
// 每个类别的说明与小区块只推导一次，模板按类别键取用。
const cards = computed(() =>
  Object.fromEntries(categories.value.map((stage) => [stage.key, { lines: describe(stage), blocks: blocks(stage) }]))
)

// 适用环节都没有任何已记录的调用，且至少有一个未记录（含上线前抽取的分块）时，整份文档没有任何用量。
const allUnrecorded = computed(
  () =>
    applicable.value.length > 0 &&
    applicable.value.every((stage) => stage.calls == null) &&
    applicable.value.some((stage) => stage.status === 'not_recorded' || stage.unrecorded_chunks > 0)
)
const kpis = computed(() => {
  const totals = data.value?.totals || {}
  const callPrefix = totals.calls_is_lower_bound ? '≥' : ''
  const tokenPrefix = totals.tokens_is_lower_bound ? '≥' : ''
  const calls = totals.calls
  return [
    { label: '输入 token', value: totals.input_tokens == null ? '—' : `${tokenPrefix}${fmt(totals.input_tokens)}` },
    { label: '输出 token', value: totals.output_tokens == null ? '—' : `${tokenPrefix}${fmt(totals.output_tokens)}` },
    { label: '模型调用次数', value: calls == null ? '—' : `${callPrefix}${fmt(calls)}` }
  ]
})

const labelOf = (key) => categories.value.find((stage) => stage.key === (CATEGORY_OF[key] || key))?.label || CATEGORY_LABELS[key] || key

const lowerBoundLine = computed(() => {
  const totals = data.value?.totals || {}
  if (!totals.tokens_is_lower_bound && !totals.calls_is_lower_bound) return ''
  const parts = []
  for (const stage of categories.value) {
    if (stage.unknown_usage_requests > 0) parts.push(`${stage.unknown_usage_requests} 次请求未取得用量（${stage.label}）`)
  }
  if (totals.unrecorded_chunks > 0) parts.push(`${totals.unrecorded_chunks} 个分块未记录用量（图谱抽取）`)
  if (totals.previous_unknown_requests > 0) parts.push(`此前的尝试里有 ${totals.previous_unknown_requests} 次请求未取得用量`)
  // 此前的尝试里中断或无法读取的记录同样让合计成为下限，按环节点名的清单只列当前版本，这里只给条数。
  if (totals.previous_interrupted > 0) parts.push(`此前的尝试里有 ${totals.previous_interrupted} 条记录中断或无法读取，未落库的用量未记录`)
  // 同一类别的多个环节可能同时在列表里，按类别名称去重后再列出。
  for (const label of new Set((totals.interrupted_stages || []).map(labelOf))) parts.push(`${label}中断，未落库的用量未记录`)
  // 处理于统计上线之前的环节不逐个解释，图例里的“≥”已经说明含义。
  if (totals.not_run_stages?.length) parts.push(`尚未执行：${[...new Set(totals.not_run_stages.map(labelOf))].join('、')}。`)
  return parts.length ? parts.join('；') : ''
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

// 环节耗时按开始到结束的间隔展示；进行中或时间缺失时为空。
// dayjs(undefined) 会返回当前时间，缺键的历史记录必须先用类型检查拦住。
function spanSeconds(stage) {
  if (typeof stage.started_at !== 'string' || typeof stage.finished_at !== 'string') return null
  const start = dayjs(stage.started_at)
  const end = dayjs(stage.finished_at)
  if (!start.isValid() || !end.isValid() || end.isBefore(start)) return null
  return end.diff(start, 'second', true)
}

// 时间按浏览器本地时区显示，不沿用项目里固定上海时区的工具。
function time(value, pattern = 'YYYY-MM-DD HH:mm') {
  return value && dayjs(value).isValid() ? dayjs(value).format(pattern) : '—'
}

function tone(status) {
  return STATUS_META[status]?.[1] || 'gray'
}

// 按类别合并环节：同类别的环节合成一条，键与类别相同的单个环节原样保留。
function mergeByCategory(items) {
  const members = new Map()
  for (const stage of items) {
    const key = CATEGORY_OF[stage.key] || stage.key
    members.set(key, [...(members.get(key) || []), stage])
  }
  return [...members].map(([key, group]) => {
    const label = CATEGORY_LABELS[key] || LABEL_OVERRIDES[key] || group[0].label
    return group.length === 1 && group[0].key === key ? { ...group[0], label } : mergeStage(key, label, group)
  })
}

// 合并同类别的环节：本文档不经过的成员不参与，数值取各成员之和，时间取最早开始与最晚结束。
function mergeStage(key, label, items) {
  const members = items.filter((stage) => stage.status !== 'not_applicable')
  if (!members.length) return { ...items[0], key, label, status: 'not_applicable' }
  const active = members.some((stage) => stage.status === 'running' || stage.status === 'pending')
  const view = { ...members[0], key, label, status: mergeStatus(members) }
  for (const field of MERGED_FIELDS) view[field] = sumField(members, field)
  view.output_applicable = members.some((stage) => stage.output_applicable !== false)
  view.output_tokens = sumField(members.filter((stage) => stage.output_applicable !== false), 'output_tokens')
  // 模型取第一个非空成员的：首个成员可能没有模型而后面有。
  view.model = members.map((stage) => stage.model).find(Boolean) || null
  // 成员用了不同模型时逐个列出属于哪个环节：合计的 token 分属不同模型，只挂一个名字会把别的模型的调用算到它头上。
  view.models = members
    .filter((stage, index) => stage.model && members.findIndex((other) => other.model === stage.model) === index)
    .map((stage) => ({ model: stage.model, label: stage.label }))
  // “N 次请求未取得用量”按类别合计生成（完成的成员也可能有）；其余说明取未完成成员的。
  const notes = members
    .filter((stage) => stage.status !== 'completed')
    .flatMap((stage) => (stage.status_text || '').split('；'))
    .filter((text) => text && !/^\d+ 次请求未取得用量$/.test(text))
  view.status_text = [view.unknown_usage_requests > 0 ? `${view.unknown_usage_requests} 次请求未取得用量` : '', ...new Set(notes)]
    .filter(Boolean)
    .join('；')
  // 页数、条目数等属于单个环节，合并后不再展示。
  view.pages = view.items_total = view.items_done = view.items_unit = view.batch_size = view.retried_items = view.since = null
  view.scope_id = null
  view.started_at = edgeTime(members, 'started_at', (moment, chosen) => moment.isBefore(chosen))
  // 还有成员在进行时类别没有结束，不给结束时间。
  view.finished_at = active ? null : edgeTime(members, 'finished_at', (moment, chosen) => moment.isAfter(chosen))
  return view
}

// 仍在进行的成员优先于已结束的失败；全部完成才算完成，有成员未执行或未记录按部分完成。
function mergeStatus(members) {
  const statuses = members.map((stage) => stage.status)
  for (const status of ['running', 'pending', 'failed', 'interrupted', 'unreadable', 'cancelled', 'incomplete']) {
    if (statuses.includes(status)) return status
  }
  if (statuses.every((item) => item === 'completed')) return 'completed'
  if (statuses.includes('completed')) return 'incomplete'
  return ['not_recorded', 'not_run', 'not_requested'].find((status) => statuses.includes(status)) || statuses[0]
}

function sumField(members, field) {
  const values = members.map((stage) => stage[field]).filter((value) => Number.isFinite(value))
  return values.length ? values.reduce((total, value) => total + value, 0) : null
}

function edgeTime(members, field, keep) {
  const moments = members.map((stage) => stage[field]).filter(Boolean).map(dayjs).filter((moment) => moment.isValid())
  return moments.length ? moments.reduce((chosen, moment) => (keep(moment, chosen) ? moment : chosen)).toISOString() : null
}

function statusLabel(status) {
  return STATUS_META[status]?.[0] || status
}

// completed 不在 META 里（完成的卡片不挂标签），文本场景在这里统一翻译。
function statusText(status) {
  return status === 'completed' ? '完成' : statusLabel(status)
}

function progress(stage) {
  const total = stage.items_total
  switch (stage.key) {
    case 'ocr_engine': {
      const engine = stage.engine_name || stage.engine || ''
      const pages = Number.isFinite(stage.pages) ? `共 ${stage.pages} 页` : ''
      return [engine, pages].filter(Boolean).join(' · ')
    }
    case 'model_recognition':
      if (!Number.isFinite(total)) return ''
      return `${total} 页${stage.retried_items > 0 ? `，其中 ${stage.retried_items} 页重试` : ''}`
    case 'figure_analysis':
      return Number.isFinite(total) ? `${total} 张图片` : ''
    case 'structure':
      return stage.status === 'pending' && props.fileStatus === 'indexing' ? '入库完成后自动开始' : ''
    default:
      return Number.isFinite(total) && stage.items_unit ? `共 ${total} ${stage.items_unit}` : ''
  }
}

function describe(stage) {
  const lines = [progress(stage)].filter(Boolean)
  if (stage.status_text) lines.push(stage.status_text)
  else if (IDLE_STATUS_TEXT[stage.status]) lines.push(IDLE_STATUS_TEXT[stage.status])
  if (stage.kind === 'non_model') lines.push('不调用大模型，没有 token 用量')
  return lines
}

function tokenText(stage, field) {
  const value = stage[field]
  if (value != null) {
    const lower = stage.status === 'interrupted' || stage.unknown_usage_requests > 0 || stage.unrecorded_chunks > 0
    return `${lower ? '≥' : ''}${fmt(value)}`
  }
  return '—'
}

function callNote(stage) {
  const parts = []
  if (stage.failed_requests > 0) parts.push(`${stage.failed_requests} 次未获响应`)
  if (stage.rejected_responses > 0) parts.push(`${stage.rejected_responses} 次响应未通过校验`)
  if (stage.truncated_responses > 0) parts.push(`${stage.truncated_responses} 次被截断`)
  const withoutUsage = stage.unknown_usage_requests - stage.failed_requests
  if (withoutUsage > 0) parts.push(`${withoutUsage} 次响应未带用量`)
  if (stage.cache_hits > 0) parts.push(`复用 ${stage.cache_hits} 次结果`)
  return parts.join('；')
}

function blocks(stage) {
  if (SKIPPED.includes(stage.status)) return []
  const list = []
  if (stage.kind !== 'non_model') {
    if (stage.models && stage.models.length > 1) {
      list.push({ label: '模型', value: stage.models.map((item) => `${item.model}（${item.label}）`).join('、') })
    } else if (stage.model) list.push({ label: '模型', value: stage.model })
    list.push({
      label: '调用',
      value: stage.calls == null ? '—' : `${stage.status === 'interrupted' ? '≥' : ''}${fmt(stage.calls)}`,
      note: callNote(stage)
    })
    list.push({ label: '输入 token', value: tokenText(stage, 'input_tokens') })
    if (stage.output_applicable !== false) list.push({ label: '输出 token', value: tokenText(stage, 'output_tokens') })
  }
  const active = stage.status === 'running' || stage.status === 'pending'
  // 耗时是开始到结束的间隔；进行中还没有结束时间，保持为空。
  list.push({ label: '耗时', value: duration(active ? null : spanSeconds(stage)), note: stage.queue_seconds >= 1 ? `发出前等待 ${duration(stage.queue_seconds)}` : '' })
  list.push({ label: '开始时间', value: time(stage.started_at) })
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

.usage-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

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

.usage-muted {
  font-size: 12px;
  color: var(--color-text-secondary);
}

@container (max-width: 1100px) {
  .usage-kpi-value { font-size: 20px; }
}

@container (max-width: 680px) {
  .usage-header { flex-wrap: wrap; }
  .usage-kpis { grid-template-columns: 1fr; }
}
</style>
