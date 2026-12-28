<template>
  <section class="correction-workspace" aria-label="人工校对">
    <header class="correction-heading">
      <h2>{{ topic === 'missing' ? '缺失说明' : '校验疑点' }}</h2>
      <div class="queue-filters" role="group" aria-label="处理进度">
        <button type="button" :disabled="saving" :aria-pressed="mode === 'pending'" @click="changeMode('pending')">待处理 <strong>{{ pending.length }}</strong></button>
        <button type="button" :disabled="saving" :aria-pressed="mode === 'processed'" @click="changeMode('processed')">已处理 <strong>{{ processed.length }}</strong></button>
      </div>
    </header>
    <div v-if="topicTasks.length" class="review-tools">
      <a-select v-model:value="level" :options="levelOptions" aria-label="筛选优先级" :disabled="saving" />
      <a-select v-model:value="category" :options="categoryOptions" aria-label="筛选问题类型" :disabled="saving" />
      <a-input v-model:value="search" allow-clear placeholder="查找实验、样品或指标" aria-label="查找实验、样品或指标" :disabled="saving" />
      <a-button v-if="filtering" type="text" :disabled="saving" @click="resetFilters">清除</a-button>
    </div>
    <div class="correction-columns">
      <nav v-if="queue.length" aria-label="任务列表" class="task-list">
        <button v-for="(task, index) in queue" :key="task.task_id" type="button" :disabled="saving"
          :aria-current="activeTask === task ? 'true' : undefined" @click="chooseTask(task.task_id)">
          <small>{{ index + 1 }} · {{ task.question.type }}</small>
          <strong>{{ task.candidate?.name || task.fields.metric || task.question.title }}</strong>
          <span>{{ task.contextLabel || task.question.level }}</span>
        </button>
      </nav>
      <div ref="mainPane" class="correction-main">
        <nav v-if="activeTask" class="queue-picker" aria-label="校对事项">
          <a-select :value="activeTask.task_id" :options="taskOptions" :disabled="saving" show-search
            option-filter-prop="label" aria-label="选择校对事项" @change="chooseTask" />
          <a-button :disabled="saving || activeIndex === 0" @click="chooseTask(queue[activeIndex - 1].task_id)">上一条</a-button>
          <a-button :disabled="saving || activeIndex === queue.length - 1" @click="chooseTask(queue[activeIndex + 1].task_id)">下一条</a-button>
        </nav>
        <template v-if="activeTask">
          <section :key="activeTask.task_id" class="correction-editor" aria-label="处理当前待办">
            <header>
              <strong>{{ activeTask.resolution ? outcomeLabels[activeTask.resolution.outcome] : activeTask.question.level }} · {{ activeTask.question.type }}</strong>
              <span>{{ activeIndex + 1 }} / {{ queue.length }}</span>
            </header>
            <h3 class="question-title">{{ activeTask.question.title }}</h3>
            <div class="review-context" v-if="activeTask.contextLabel || reviewCurveIds.length">
              <span>{{ activeTask.contextLabel }}</span>
              <a-button v-if="activeTask.run" type="link" size="small" :disabled="saving"
                @click="emit('locate', { runId: activeTask.run.run_id })">查看实验</a-button>
              <a-button v-for="id in reviewCurveIds" :key="id" type="link" size="small" :disabled="saving"
                @click="emit('locate', { curveId: id })">查看系列 {{ id }}</a-button>
            </div>
            <dl v-if="comparison" class="comparison">
              <dt>当前登记</dt><dd>{{ experimentValue(currentValue) }}</dd>
              <dt>补充说法</dt><dd>{{ experimentValue(comparison.proposed) }}</dd>
            </dl>
            <p v-if="comparisonChanged" class="correction-outcome">登记内容已更新，请按最新内容重新判断。</p>
            <details v-if="related.length" class="review-related" :open="related.length <= 2">
              <summary>同一实验已登记 {{ related.length }} 条同指标结果，核对后再决定是否补录</summary>
              <button v-for="(row, index) in related" :key="index" type="button" :disabled="saving"
                @click="emit('locate', { runId: activeTask.candidate.run_id, observationId: row.id })">{{ row.text }} ›</button>
            </details>
            <p v-if="activeTask.resolution?.outcome === 'checked'" class="correction-outcome">核对状态和所选出处已保存，原文和实验数据保留原值。</p>
            <p v-if="!comparison" class="correction-reason">{{ readableReason(activeTask) }}</p>
            <p v-if="!activeTask.resolution || editingGap" class="decision-hint">{{ activeTask.question.hint }}</p>
            <p v-if="!canManage" class="save-hint">当前为只读模式，需管理权限才能提交校对。</p>
            <details v-if="activeTask.history?.length" class="review-history">
              <summary>处理记录 · {{ activeTask.history.length }}</summary>
              <p v-for="(event, index) in activeTask.history" :key="index">
                {{ new Date(event.updated_at).toLocaleString() }} · {{ outcomeLabels[event.outcome] }}
              </p>
            </details>
            <a-popconfirm v-if="canManage && activeTask.can_undo" title="恢复上次提交前的状态？本次补录或修改将一并撤销。"
              ok-text="撤销" cancel-text="取消" @confirm="submit('undo')">
              <a-button size="small" class="edit-gap" :disabled="saving">撤销上次处理</a-button>
            </a-popconfirm>
            <template v-if="showGapReceipt">
              <p class="correction-outcome" role="status">{{ outcomeLabels[activeTask.resolution.outcome] }}</p>
              <dl v-if="activeTask.resolution.outcome === 'saved'" class="gap-receipt">
                <div><dt>样品</dt><dd>{{ fields.sample }}</dd></div>
                <div v-if="fields.kind === 'measurement'"><dt>结果</dt><dd>{{ fields.result }}</dd></div>
                <div v-if="fields.conditions"><dt>条件</dt><dd>{{ fields.conditions }}</dd></div>
              </dl>
              <a-button v-if="canManage" class="edit-gap" :disabled="saving" @click="editingGap = true">修改</a-button>
            </template>
            <p v-if="showCandidateValue" class="save-hint">原文候选值 {{ activeTask.candidate.raw_text }}</p>
            <div v-if="tableValues.length && !showGapReceipt" class="correction-fields">
              <label>样品状态<a-select v-model:value="tableSample" :options="tableSampleOptions"
                :disabled="saving || !canManage" placeholder="请选择该列对应的样品状态" /></label>
              <ul class="table-candidate-values">
                <li v-for="item in tableValues" :key="item.row">
                  第 {{ item.row + 1 }} 行 · {{ item.name }} · {{ item.value.raw_text }}
                  <span v-if="item.value.unit_raw && !item.value.raw_text.includes(item.value.unit_raw)">{{ item.value.unit_raw }}</span>
                </li>
              </ul>
            </div>
            <div v-if="isDataGap && showRecordFields" class="gap-fields">
              <label v-if="fields.kind === 'measurement'" class="gap-primary result-field">
                <span class="required-field">结果</span>
                <a-input ref="gapInput" v-model:value="fields.result" :maxlength="1000" :disabled="saving || !canManage" aria-required="true" />
              </label>
              <label v-else class="gap-primary">
                <span class="required-field">制备操作</span>
                <a-input ref="gapInput" v-model:value="fields.metric" :maxlength="1000" :disabled="saving || !canManage" aria-required="true" />
              </label>
              <label class="gap-conditions">条件
                <a-textarea v-model:value="fields.conditions" :maxlength="16000" :auto-size="{ minRows: 1, maxRows: 4 }" :disabled="saving || !canManage" />
              </label>
              <label><span class="required-field">样品</span>
                <a-auto-complete v-model:value="fields.sample" :options="sampleOptions" :disabled="saving || !canManage"
                  :filter-option="filterSample" aria-required="true" placeholder="选择或填写样品名称" />
              </label>
              <label v-if="fields.kind === 'measurement'"><span class="required-field">指标</span>
                <a-input v-model:value="fields.metric" :maxlength="1000" :disabled="saving || !canManage" aria-required="true" />
              </label>
              <label>记录类型<a-select v-model:value="fields.kind" :options="kindOptions" :disabled="saving || !canManage" /></label>
              <label>测试方法<a-input v-model:value="fields.test" :maxlength="1000" :disabled="saving || !canManage" /></label>
            </div>
            <div v-else-if="showRecordFields" class="correction-fields">
              <label>样品<a-auto-complete v-model:value="fields.sample" :options="sampleOptions" :disabled="saving || !canManage" :filter-option="filterSample" placeholder="选择或填写样品名称" /></label>
              <label>指标或操作<a-input v-model:value="fields.metric" :maxlength="1000" :disabled="saving || !canManage" placeholder="待补充" /></label>
              <label v-if="fields.kind === 'measurement'" class="result-field">结果<a-input v-model:value="fields.result" :maxlength="1000" :disabled="saving || !canManage" placeholder="保留原文数值、单位和限定词" /></label>
              <label>条件<a-textarea v-model:value="fields.conditions" :maxlength="16000" :auto-size="{ minRows: 2, maxRows: 5 }" :disabled="saving || !canManage" placeholder="原文未注明可留空" /></label>
            </div>
            <details v-if="!isDataGap && (showRecordFields || activeTask.kind === 'source')" class="source-picker" :open="!selectedSources.length">
              <summary>{{ selectedSources.length ? '更换或补充出处 · 已选 ' + selectedSources.length + ' 条' : '选择原文出处' }}</summary>
              <a-select v-model:value="fields.evidence_ids" mode="multiple" show-search :max-tag-count="2" :options="sourceOptions" :filter-option="filterSource" :disabled="saving || !canManage" placeholder="按页码或原文内容查找" />
            </details>
            <details v-if="showRecordFields && !isDataGap" class="more-fields">
              <summary>记录类型与测试方法</summary>
              <label>记录类型<a-select v-model:value="fields.kind" :options="kindOptions" :disabled="saving || !canManage" /></label>
              <label>测试方法<a-input v-model:value="fields.test" :maxlength="1000" :disabled="saving || !canManage" /></label>
            </details>
            <a-alert v-if="error" type="error" :message="error" show-icon />
            <a-alert v-if="tooManySources" type="warning" message="最多保存 32 条出处，请先精简所选出处。" show-icon />
            <p v-if="canManage && showRecordFields && !isDataGap && !readyToSave" class="save-hint">补齐样品、指标或操作{{ fields.kind === 'measurement' ? '、结果' : '' }}，并选择出处后即可保存。</p>
            <p v-if="canManage && !showGapReceipt" class="save-hint">{{ impact }}</p>
            <div v-if="canManage && !showGapReceipt" class="correction-actions">
              <a-button v-if="tableValues.length" type="primary" :loading="saving" :disabled="!tableSample"
                @click="submit('save')">确认样品并保存 {{ tableValues.length }} 个值</a-button>
              <a-button v-if="showRecordFields" type="primary" :loading="saving" :disabled="!readyToSave" @click="submit('save')">{{ activeTask.resolution ? '保存修改' : '保存并下一条' }}</a-button>
              <a-button v-if="activeTask.kind === 'source'" type="primary" :loading="saving" :disabled="!selectedSources.length || tooManySources" @click="submit('resolve', 'checked')">{{ activeTask.resolution?.outcome === 'checked' ? '保存核对出处' : '已核对，保留现状' }}</a-button>
              <a-button v-if="isDataGap" :disabled="saving" @click="submit('resolve', 'unreported')">原文未提供</a-button>
              <a-popconfirm v-if="activeTask.record_id || activeTask.resolution?.sample_state_id"
                title="排除后，这次保存的数据将从当前结果和下载中移除。确定继续？" ok-text="排除" cancel-text="取消" @confirm="submit('resolve', 'ignored')">
                <a-button danger :disabled="saving">排除已存记录</a-button>
              </a-popconfirm>
              <a-button v-else-if="activeTask.kind !== 'source'" :disabled="saving" @click="submit('resolve', 'ignored')">不采用此项</a-button>
              <a-button v-if="mode === 'pending' && queue.length > 1" type="text" :disabled="saving" @click="skipTask">暂时跳过</a-button>
            </div>
          </section>
        </template>
        <section v-else class="correction-finished">
          <h3>{{ filtering ? '没有匹配的校对事项' : mode === 'pending' ? '当前类别没有待处理事项' : '当前类别没有已处理事项' }}</h3>
        </section>
        <section v-if="topic === 'missing' && missingNotes.length" class="missing-notes" aria-label="已确认的缺失">
          <h3>已确认的缺失</h3>
          <dl>
            <template v-for="item in missingNotes" :key="item.missing_id">
              <dt>{{ item.fields.map(experimentLabel).join('、') }}</dt>
              <dd>{{ experimentLabel(item.status || item.reason) }}<span v-if="item.reason && item.reason !== item.status"> · {{ experimentLabel(item.reason) }}</span></dd>
            </template>
          </dl>
        </section>
      </div>
      <section v-if="activeTask || topic !== 'missing'" :key="activeTask?.task_id" class="correction-source" aria-label="原文摘录">
        <header><h3>原文摘录</h3><span v-if="activeTask">已选 {{ selectedSources.length }} 条</span></header>
        <div v-if="advice" class="matched-quote">
          <strong>AI 定位 · {{ adviceLabels[advice.action] }}</strong>
          <p>{{ advice.quote }}</p>
        </div>
        <label v-if="isDataGap && showRecordFields && canManage" class="gap-source-picker">
          <span class="required-field">原文出处</span>
          <a-select v-model:value="fields.evidence_ids" mode="multiple" show-search :options="sourceOptions" :filter-option="filterSource"
            :disabled="saving" :max-tag-count="1" aria-required="true" placeholder="选择原文出处" />
        </label>
        <p v-if="activeTask && !selectedSources.length" class="source-empty">这条事项暂无原文摘录。<template v-if="!isDataGap && canManage && (showRecordFields || activeTask.kind === 'source')">可以在表单中选择出处。</template></p>
        <p v-else-if="!activeTask" class="source-empty">选择校对事项查看出处。</p>
        <article v-for="source in sourcePreviews" v-show="activeTask" :key="source.evidence_id" class="correction-quote">
          <strong v-if="source.page || !source.figure">{{ source.page ? 'PDF 第 ' + source.page + ' 页' : '正文出处' }}</strong>
          <a-button v-if="source.figure" type="link" size="small" :disabled="saving"
            @click="emit('locate', {
              anchor: source.figure.anchor, panel: activeTask.figure_panel,
              curveId: reviewCurveIds.length === 1 ? reviewCurveIds[0] : undefined
            })">
            {{ source.figure.label }} ›
          </a-button>
          <a-button v-if="canManage && selectedSources.length > 1 && !tableValues.length && !showGapReceipt" type="link"
            size="small" :disabled="saving" @click="fields.evidence_ids = [source.evidence_id]">只选这条出处</a-button>
          <MarkdownPreview v-if="source.preview.content" :content="source.preview.content" :highlight-text="source.highlight" compact />
        </article>
        <a-button v-if="activeTask && selectedSources.length > 3" type="link" @click="expanded = !expanded">
          {{ expanded ? '收起其他出处' : '展开其余 ' + (selectedSources.length - 3) + ' 条出处' }}
        </a-button>
      </section>
    </div>
  </section>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { useUserStore } from '@/stores/user'
import MarkdownPreview from '@/components/common/MarkdownPreview.vue'
import { experimentEvidencePreview, experimentLabel, experimentValue } from '@/utils/experimentPresentation'
import { readableReason, relatedResults, reviewQuestion } from '@/utils/experimentReview'

const props = defineProps({
  snapshot: { type: Object, required: true },
  figureTargets: { type: Map, required: true },
  paper: { type: Object, required: true },
  visible: { type: Boolean, default: false },
  canManage: { type: Boolean, default: false },
  saveReview: { type: Function, required: true }
})
const emit = defineEmits(['locate'])
const outcomeLabels = { saved: '已保存数据', unreported: '原文未提供', ignored: '已不采用', checked: '已核对，保留现状', undo: '已撤销' }
const adviceLabels = { original: '原句含当前登记内容', proposed: '原句含补充说法', result: '原句含候选结果', inspect: '建议核对' }
const levels = ['优先核对', '建议核对', '系统提示']
const levelOptions = ['全部优先级', ...levels].map((label, index) => ({ label, value: index ? label : '' }))
const level = ref('')
const category = ref('')
const search = ref('')
const filtering = computed(() => Boolean(level.value || category.value || search.value.trim()))
const expanded = ref(false)
const mainPane = ref(null)
const kindOptions = [{ value: 'measurement', label: '测量结果' }, { value: 'preparation', label: '制备操作' }]
const topic = defineModel('topic', { type: String, required: true })
const topicViews = reactive({ issues: { mode: 'pending', selectedId: '' }, missing: { mode: 'pending', selectedId: '' } })
const topicView = computed(() => topicViews[topic.value])
const mode = computed(() => topicView.value.mode)
const fields = ref({ evidence_ids: [] })
const user = useUserStore()
const draftKey = props.canManage && user.uid && props.snapshot.revision_id
  ? 'experiment-review-drafts:' + user.uid + ':' + props.snapshot.revision_id : ''
const drafts = restoreDrafts()
const saving = ref(false)
const error = ref('')
const editingGap = ref(false)
const gapInput = ref(null)
const tableSample = ref()
const tasks = computed(() => {
  const runs = new Map((props.paper.experiment_runs || []).map(run => [run.run_id, run]))
  return (props.snapshot.review?.tasks || []).map(task => {
    const run = runs.get(task.candidate?.run_id)
    const contextLabel = [...new Set([run?.run_type, run?.technique || run?.method || task.fields.test,
      task.fields.sample].filter(Boolean))].join(' · ')
    return { ...task, question: reviewQuestion(task), run, contextLabel }
  })
})
const missingInformation = computed(() => props.paper.missing_information || [])
const taskIds = computed(() => new Set(tasks.value.map(task => task.task_id)))
const linkedMissingIds = computed(() => new Set(missingInformation.value.flatMap(item => item.review_task_ids || [])))
const missingNotes = computed(() => missingInformation.value.flatMap(item => {
  if (!['not_reported', 'unavailable'].includes(item.status || item.reason) ||
    item.review_task_ids?.some(id => taskIds.value.has(id))) return []
  const fields = item.fields.filter((_, index) => !taskIds.value.has(`${item.missing_id}:${index}`))
  return fields.length ? [{ ...item, fields }] : []
}))
const topicTasks = computed(() => tasks.value.filter(task => {
  const isMissing = task.kind === 'missing' || (task.kind === 'source' && linkedMissingIds.value.has(task.task_id))
  return isMissing === (topic.value === 'missing')
}))
const pending = computed(() => topicTasks.value.filter(task => !task.resolution))
const processed = computed(() => topicTasks.value.filter(task => task.resolution))
const categoryOptions = computed(() => [
  { label: '全部类型', value: '' },
  ...[...new Set(topicTasks.value.map(task => task.question.type))].map(label => ({ label, value: label }))
])
const queue = computed(() => {
  const text = search.value.trim().toLowerCase()
  const list = mode.value === 'pending' ? pending.value : processed.value
  return list.filter(task => (!level.value || task.question.level === level.value) &&
    (!category.value || task.question.type === category.value) &&
    [task.contextLabel, task.question.title, task.fields.metric, task.fields.result, task.reason].join(' ').toLowerCase().includes(text))
    .sort((a, b) => levels.indexOf(a.question.level) - levels.indexOf(b.question.level))
})
const activeTask = computed(() => queue.value.find(task => task.task_id === topicView.value.selectedId) || queue.value[0])
const reviewCurveIds = computed(() => {
  const issue = props.paper.validation_issues?.find(item => item.issue_id === activeTask.value?.task_id)
  return (issue?.record_ids || []).filter(id => props.paper.series_sets?.some(item => item.series_set_id === id))
})
const activeIndex = computed(() => queue.value.indexOf(activeTask.value))
const isDataGap = computed(() => activeTask.value?.kind === 'missing')
const showGapReceipt = computed(() => isDataGap.value && Boolean(activeTask.value.resolution) && !editingGap.value)
const taskOptions = computed(() => queue.value.map((task, index) => ({
  value: task.task_id,
  label: [String(index + 1), task.question.type, task.candidate?.name || task.fields.metric,
    task.fields.result, task.contextLabel].filter(Boolean).join(' · ')
})))
const comparison = computed(() => activeTask.value?.comparison)
const currentValue = computed(() => comparison.value && activeTask.value.run?.[comparison.value.field]?.[comparison.value.name])
const comparisonChanged = computed(() => comparison.value &&
  JSON.stringify(currentValue.value) !== JSON.stringify(comparison.value.original))
const related = computed(() => relatedResults(activeTask.value, props.paper))
const impact = computed(() => {
  if (activeTask.value?.kind === 'source') return '仅保存核对结论和所选出处，实验数据保持原值。'
  if (activeTask.value?.record_id || activeTask.value?.resolution?.sample_state_id) return '保存会更新这条人工登记的数据和下载内容。'
  return isDataGap.value ? '保存会补录数据。选择原文未提供只记录缺失原因。' : '保存会新增实验数据。不采用仅关闭这条候选。'
})
const canRecord = computed(() => activeTask.value && (activeTask.value.kind !== 'source' || activeTask.value.record_id))
const tableValues = computed(() => activeTask.value?.candidate?.table_values || [])
const tableSampleOptions = computed(() => {
  const eligible = activeTask.value?.candidate?.sample_state_ids || []
  return props.paper.sample_states.filter(item => eligible.includes(item.sample_state_id)).map(item => ({
    value: item.sample_state_id,
    label: [...new Set([item.reported_name, item.state].filter(Boolean))].join(' · ')
  }))
})
const showRecordFields = computed(() => !tableValues.value.length && canRecord.value && !showGapReceipt.value)
const showCandidateValue = computed(() => {
  const raw = activeTask.value?.candidate?.raw_text
  return raw && !showGapReceipt.value && (!showRecordFields.value || ![fields.value.result, fields.value.conditions].includes(raw))
})
const selectedSources = computed(() => {
  const task = activeTask.value
  if (!task) return []
  const terms = [task.comparison?.name, task.candidate?.raw_text, task.candidate?.name].filter(Boolean)
  const rank = source => {
    if (task.advice && task.advice.evidence_id === source.canonical_evidence_id) return 5
    if (task.table_cells?.[source.evidence_id]) return 4
    if (terms.some(term => source.quote.includes(term))) return 3
    if (source.quote.trim() === '$$') return 0
    return 1
  }
  const selected = new Set(fields.value.evidence_ids)
  return (props.snapshot.evidence || []).filter(source => selected.has(source.evidence_id))
    .sort((a, b) => rank(b) - rank(a))
})
const advice = computed(() => {
  const suggestion = activeTask.value?.advice
  if (!suggestion || activeTask.value.resolution || comparisonChanged.value ||
    fields.value.result !== activeTask.value.fields.result || fields.value.metric !== activeTask.value.fields.metric ||
    fields.value.sample !== activeTask.value.fields.sample || fields.value.conditions !== activeTask.value.fields.conditions) return null
  return selectedSources.value.some(source => source.canonical_evidence_id === suggestion.evidence_id &&
    source.quote.includes(suggestion.quote)) ? suggestion : null
})
const sourcePreviews = computed(() => selectedSources.value.slice(0, expanded.value ? undefined : 3).map(source => {
  const preview = experimentEvidencePreview(source.quote, {
    ...fields.value,
    table_cells: activeTask.value?.table_cells
  }, source.evidence_id)
  const highlight = preview.table ? '' : isDataGap.value ? gapHighlights(source.quote)
    : comparison.value?.name || preview.highlight
  const figure = props.figureTargets.get(source.canonical_evidence_id || source.evidence_id)
  return { ...source, preview, highlight, figure }
}))
const tooManySources = computed(() => !tableValues.value.length && fields.value.evidence_ids.length > 32)
const readyToSave = computed(() => !tooManySources.value && fields.value.sample?.trim() && fields.value.metric?.trim() &&
  (fields.value.kind === 'preparation' || fields.value.result?.trim()) && selectedSources.value.length)
const sampleOptions = computed(() => [...new Set([
  ...props.paper.sample_states.map(item => item.reported_name),
  ...(props.snapshot.review?.records || []).map(item => item.sample).filter(Boolean)
])].map(value => ({ value })))
const sourceOptions = computed(() => (props.snapshot.evidence || []).map(source => ({
  value: source.evidence_id,
  label: [
    source.page ? 'PDF 第 ' + source.page + ' 页' : '',
    props.figureTargets.get(source.canonical_evidence_id || source.evidence_id)?.label,
    source.quote.replace(/<[^>]*>/g, ' ').slice(0, 110)
  ].filter(Boolean).join(' · ')
})))

watch(activeTask, (task, previous) => {
  if (task?.task_id !== previous?.task_id) {
    expanded.value = false
    if (mainPane.value) mainPane.value.scrollTop = 0
  }
  error.value = ''
  if (!task) return
  const savedDraft = drafts.get(task.task_id)
  const draft = savedDraft?.outcome === task.resolution?.outcome ? savedDraft : null
  fields.value = draft?.fields || taskFields(task)
  tableSample.value = draft?.tableSample ?? task.resolution?.sample_state_id
  editingGap.value = Boolean(task.kind === 'missing' && task.resolution && draft)
}, { immediate: true })

watch([fields, tableSample], rememberDraft, { deep: true })
watch([gapInput, () => activeTask.value?.task_id, () => props.visible, saving], ([input, , visible, busy]) => {
  if (visible && props.canManage && !busy && !error.value) input?.focus()
}, { flush: 'post' })

/** 保持服务器返回的证据集合，折叠展示不影响保存。 */
function taskFields(task) {
  return { ...task.fields, evidence_ids: [...task.fields.evidence_ids] }
}

function restoreDrafts() {
  if (!draftKey) return new Map()
  try {
    return new Map(JSON.parse(sessionStorage.getItem(draftKey) || '[]'))
  } catch {
    return new Map()
  }
}

function persistDrafts() {
  if (!draftKey) return
  try {
    if (drafts.size) sessionStorage.setItem(draftKey, JSON.stringify([...drafts]))
    else sessionStorage.removeItem(draftKey)
  } catch {
    // 会话存储不可用时保留当前页面的草稿。
  }
}

/** 记录未提交的输入，服务器回执仍决定处理状态。 */
function rememberDraft() {
  const task = activeTask.value
  if (!task || !props.canManage || saving.value) return
  if (tableSample.value === task.resolution?.sample_state_id &&
    JSON.stringify(fields.value) === JSON.stringify(taskFields(task))) {
    drafts.delete(task.task_id)
  } else {
    drafts.set(task.task_id, {
      fields: { ...fields.value, evidence_ids: [...fields.value.evidence_ids] },
      tableSample: tableSample.value,
      outcome: task.resolution?.outcome
    })
  }
  persistDrafts()
}

/** 清空查找条件，不改动已选任务及草稿。 */
function resetFilters() {
  level.value = ''
  category.value = ''
  search.value = ''
}

/** 跳过只移动焦点，当前项仍为待处理。 */
function skipTask() {
  chooseTask(queue.value[(activeIndex.value + 1) % queue.value.length].task_id)
}

function chooseTask(id) {
  if (saving.value) return
  rememberDraft()
  topicView.value.selectedId = id
}

/** 离开类别时保存草稿，回来时接着查看原事项。 */
function changeTopic(value) {
  if (saving.value || topic.value === value) return
  rememberDraft()
  topic.value = value
  resetFilters()
}

/** 切换处理状态时保留当前输入。 */
function changeMode(value) {
  if (saving.value || mode.value === value) return
  chooseTask('')
  topicView.value.mode = value
}

/** 样品选择支持按已有名称筛选。 */
function filterSample(input, option) {
  return option.value.toLowerCase().includes(input.toLowerCase())
}

/** 出处搜索覆盖完整原文，选项摘要只用于列表阅读。 */
function filterSource(input, option) {
  const source = (props.snapshot.evidence || []).find(item => item.evidence_id === option.value)
  return (option.label + ' ' + (source?.quote || '')).toLowerCase().includes(input.toLowerCase())
}

/** 有字面匹配时高亮填写内容，否则用唯一相关原句呈现前后条件。 */
function gapHighlights(quote) {
  const terms = [fields.value.result, fields.value.conditions].map(value => value.trim()).filter(Boolean)
  if (terms.some(term => quote.includes(term))) return terms
  const metric = fields.value.metric.trim()
  if (!metric) return terms
  const sentences = quote.split(/(?<=[。！？!?])|(?<=\.)[ \t]+(?=[A-Z])|\r?\n/)
    .map(sentence => sentence.trim()).filter(sentence => sentence.includes(metric) && /\d/.test(sentence))
  return [...terms, sentences.length === 1 ? sentences[0] : metric]
}

/** 以服务器提交结果推进队列，失败时保留输入。 */
async function submit(action, resolution) {
  if (saving.value || !props.canManage || !activeTask.value) return
  const task = activeTask.value
  const index = queue.value.indexOf(task)
  const nextId = queue.value[index + 1]?.task_id || queue.value.find(item => item.task_id !== task.task_id)?.task_id || ''
  saving.value = true
  error.value = ''
  try {
    const result = await props.saveReview({
      task_id: task.task_id, action, resolution,
      ...(action === 'save' && tableValues.value.length ? { sample_state_id: tableSample.value } : {
        fields: action === 'save' ? { ...fields.value, result: fields.value.kind === 'preparation' ? '' : fields.value.result }
          : resolution === 'checked' ? { kind: fields.value.kind, evidence_ids: fields.value.evidence_ids } : null
      })
    })
    if (!result) return
    drafts.delete(task.task_id)
    persistDrafts()
    if (action === 'undo') {
      const restored = result.tasks.find(item => item.task_id === task.task_id)
      topicView.value.mode = restored?.resolution ? 'processed' : 'pending'
      topicView.value.selectedId = task.task_id
      resetFilters()
      editingGap.value = false
      message.success('已恢复上次处理前的状态。')
      return
    }
    if (task.kind === 'missing' && (task.resolution || !nextId)) {
      topicView.value.mode = 'processed'
      topicView.value.selectedId = task.task_id
      editingGap.value = false
    } else {
      topicView.value.selectedId = nextId
    }
    let successText = action === 'save' ? '数据已保存。' : outcomeLabels[resolution] + '。'
    if (resolution === 'checked') {
      successText = task.resolution ? '核对状态和出处已更新，数据保持原值。' : '已移到「已处理」，原文和实验数据保持原值。'
    }
    message.success(successText)
  } catch (cause) {
    error.value = cause.message || '保存失败，请重试。'
  } finally {
    saving.value = false
  }
}

defineExpose({ changeTopic, saving })
</script>

<style scoped lang="less">
.correction-workspace { display: flex; flex: 1; flex-direction: column; min-height: 0; min-width: 0; color: var(--color-text); container-type: inline-size; }
.review-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 8px 12px; border-bottom: 1px solid var(--gray-150); }
.review-tools :deep(.ant-select) { min-width: 112px; }
.review-tools :deep(.ant-input-affix-wrapper) { flex: 1; min-width: 170px; }
.task-list { display: none; min-height: 0; overflow: auto; border-right: 1px solid var(--gray-150); }
.task-list button, .review-related button { display: grid; width: 100%; gap: 5px; padding: 12px; text-align: left; background: transparent; border: 0; border-bottom: 1px solid var(--gray-150); color: var(--color-text); cursor: pointer; }
.task-list button:hover, .review-related button:hover { background: var(--gray-50); }
.task-list button[aria-current] { background: var(--main-50); box-shadow: inset 3px 0 var(--main-color); }
.task-list small, .task-list span, .review-history p { color: var(--color-text-secondary); font-size: 12px; }
.task-list span, .task-list strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.correction-editor .question-title { margin: 14px 0 6px; font-size: 16px; line-height: 1.55; }
.correction-editor header strong, .review-related button { color: var(--main-color); font-size: 13px; }
.review-context { color: var(--color-text-secondary); font-size: 13px; }
.comparison { display: grid; grid-template-columns: 76px minmax(0, 1fr); margin: 12px 0; }
.comparison dt, .comparison dd { padding-block: 9px; margin: 0; border-top: 1px solid var(--gray-150); line-height: 1.65; }
.comparison dt { color: var(--color-text-secondary); }
.decision-hint, .matched-quote { margin: 10px 0 14px; padding: 10px 12px; background: var(--main-50); border-left: 3px solid var(--main-color); line-height: 1.65; font-size: 13px; }
.matched-quote strong { color: var(--main-color); }
.review-history, .review-related { margin-bottom: 12px; }
.correction-heading { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 12px; border-bottom: 1px solid var(--gray-150); }
.correction-heading h2 { margin: 0; font-size: 17px; }
h3, p { margin: 0; }
h3 { font-size: 14px; }
.queue-filters { display: flex; gap: 5px; padding: 4px; border-radius: 7px; background: var(--gray-50); }
.queue-filters button { padding: 6px 10px; border: 0; border-radius: 4px; background: transparent; color: var(--color-text-secondary); cursor: pointer; white-space: nowrap; }
.queue-filters button[aria-pressed='true'] { color: var(--main-color); background: var(--gray-0); }
.queue-filters strong { margin-left: 8px; }
.correction-columns { display: grid; flex: 1; min-height: 0; grid-template-columns: minmax(0, 1fr) minmax(235px, 31%); }
.correction-source, .correction-editor { min-height: 0; min-width: 0; overflow: auto; border: 1px solid var(--gray-150); border-radius: 8px; background: var(--gray-0); }
.correction-main { min-height: 0; min-width: 0; overflow: auto; padding: 12px; }
.queue-picker { display: flex; gap: 6px; margin-bottom: 12px; }
.queue-picker :deep(.ant-select) { flex: 1; min-width: 0; }
.missing-notes { margin-top: 12px; padding: 12px; border: 1px solid var(--gray-150); border-radius: 8px; overflow-wrap: anywhere; }
.missing-notes dl { margin: 8px 0 0; }
.missing-notes dt { font-weight: 600; }
.missing-notes dd { margin: 3px 0 8px; color: var(--color-text-secondary); }
.missing-notes dd:last-child { margin-bottom: 0; }
.correction-source, .correction-editor { padding: 12px; overflow-wrap: anywhere; }
.correction-source { border: 0; border-left: 1px solid var(--gray-150); border-radius: 0; background: var(--gray-50); }
.correction-editor { overflow: visible; }
.correction-source > header, .correction-editor > header { display: flex; justify-content: space-between; gap: 8px; padding-bottom: 12px; border-bottom: 1px solid var(--gray-150); }
header > span { color: var(--color-text-secondary); font-size: 12px; }
.correction-quote { margin-top: 16px; }
.correction-quote > strong { display: block; margin-bottom: 8px; color: var(--main-color); font-size: 12px; }
.correction-quote :deep(table) { font-size: 12px; }
.correction-quote :deep(.markdown-text-highlight) { color: inherit; background: var(--color-warning-100); border-radius: 2px; }
.source-empty { padding: 18px 6px; color: var(--color-text-secondary); }
.correction-reason { padding: 12px 0; line-height: 1.65; }
.correction-outcome { margin-top: 12px; color: var(--main-color); font-size: 12px; }
.correction-fields, .more-fields { display: flex; flex-direction: column; gap: 12px; }
.gap-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 12px; }
.gap-primary, .gap-conditions { grid-column: 1 / -1; }
.gap-primary { padding: 10px 12px; border: 1px solid var(--main-color); border-radius: 8px; background: var(--main-50); }
.gap-primary .required-field { color: var(--color-text); font-weight: 600; }
.required-field::after { content: ' *'; color: var(--color-error-700); }
.gap-source-picker, .gap-receipt, .edit-gap { margin-top: 12px; }
.gap-receipt > div { display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 8px; padding: 5px 0; border-bottom: 1px solid var(--gray-150); }
.gap-receipt dt { color: var(--color-text-secondary); }
.gap-receipt dd { margin: 0; white-space: pre-wrap; }
.table-candidate-values { padding-left: 20px; margin: 0; line-height: 1.7; }
label { display: flex; flex-direction: column; gap: 5px; color: var(--color-text-secondary); font-size: 12px; }
.result-field :deep(input) { font-weight: 600; }
details { margin-top: 15px; }
summary { cursor: pointer; color: var(--color-text-secondary); font-size: 12px; }
.source-picker .ant-select, .more-fields .ant-select, .gap-source-picker .ant-select { width: 100%; }
.source-picker .ant-select, .more-fields label { margin-top: 10px; }
.save-hint { margin-top: 12px; color: var(--color-text-secondary); font-size: 12px; }
.correction-actions { position: sticky; bottom: -12px; z-index: 1; display: flex; gap: 8px; flex-wrap: wrap; padding: 12px 0; margin-top: 12px; border-top: 1px solid var(--gray-150); background: var(--gray-0); }
.correction-finished { padding: 10px 6px; }
button:focus-visible, summary:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
button:disabled { cursor: default; opacity: .6; }
@container (min-width: 1020px) {
  .correction-columns:has(.task-list) { grid-template-columns: 206px minmax(0, 1fr) minmax(270px, 31%); }
  .task-list { display: block; }
  .queue-picker { justify-content: flex-end; }
  .queue-picker :deep(.ant-select) { display: none; }
}
@container (max-width: 620px) {
  .correction-columns { display: flex; flex-direction: column; overflow: auto; }
  .correction-main { flex: none; overflow: visible; }
  .correction-source { flex: none; max-height: 42vh; }
  .gap-fields { grid-template-columns: 1fr; }
  .correction-actions { position: static; }
}
@media (max-width: 760px) {
  .correction-workspace { overflow: auto; }
  .correction-columns { display: flex; flex-direction: column; flex: none; }
  .correction-main { overflow: visible; }
  .correction-source { max-height: 40vh; }
  .correction-editor { overflow: visible; }
}
</style>
