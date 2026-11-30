<template>
  <div class="paper-workspace">
    <aside class="paper-sidebar">
      <nav aria-label="论文结构化栏目">
        <section v-for="group in navigation" :key="group.title">
          <h2>{{ group.title }}</h2>
          <button v-for="key in group.views" :key="key" type="button" :aria-current="view === key ? 'page' : undefined" @click="changeView(key)">
            {{ titles[key] }}
          </button>
        </section>
        <button class="review-nav" type="button" :aria-current="view === 'review' ? 'page' : undefined" @click="changeView('review')">
          人工校对<span v-if="pendingCount"> · {{ pendingCount }}</span>
        </button>
      </nav>
    </aside>

    <ExperimentCorrectionQueue
      v-if="reviewOpened"
      v-show="view === 'review'"
      :paper="paper"
      :snapshot="snapshot"
      :can-manage="canManage"
      :save-review="saveReview"
    />

    <div v-show="view !== 'review'" class="paper-content">
      <main ref="mainPane" class="paper-main">
        <h2>{{ titles[view] }}</h2>
        <template v-if="view === 'observations'">
          <a-input v-model:value="query" class="result-search" allow-clear aria-label="查找观测" placeholder="按样品、指标或数值查找" />
          <div v-if="observationGroups.length > 1 && !query.trim()" class="options" aria-label="选择实验">
            <button v-for="group in observationGroups" :key="group.id" type="button" :aria-pressed="activeGroup?.id === group.id"
              @click="chooseGroup(group.id)">{{ group.title }}</button>
          </div>
          <p v-if="query.trim()" class="muted">{{ displayedObservations.length + displayedManualMeasurements.length }} 项结果</p>
          <article v-for="item in displayedObservations" :key="item.observation_id" class="data-row">
            <header>
              <h3>{{ observationTitle(item) }}</h3>
              <button v-if="refsFor(item).length || usableLinks(item).some(record => record.evidence_ids.length)" type="button" class="text-link" @click="openObservationSource(item)">查看出处</button>
            </header>
            <template v-if="hasCorrection(item)">
              <p v-if="!usableLinks(item).length" class="muted">该观测的记录已排除。</p>
              <dl v-else class="reviewed-values">
                <template v-for="record in usableLinks(item)" :key="record.record_id">
                  <dt>
                    {{ experimentLabel(record.metric) }}<small v-if="record.sample">{{ record.sample }}</small>
                    <small v-if="reviewStatus[record.status]">{{ reviewStatus[record.status] }}</small>
                  </dt>
                  <dd><ExperimentStructureFields :value="{ result: record.result, method: record.test, conditions: record.conditions }" :names="names" /></dd>
                </template>
              </dl>
              <details>
                <summary>查看原提取内容</summary>
                <ExperimentStructureFields :value="item" :names="names" />
              </details>
            </template>
            <ExperimentStructureFields v-else :value="observationFields(item)" :names="names" />
            <div v-if="usableLinks(item).length" class="record-actions">
              <div v-for="record in usableLinks(item)" :key="record.record_id">
                <button v-if="usableLinks(item).length > 1 && record.evidence_ids.length" type="button" class="text-link" @click="openReviewSource(record)">{{ experimentLabel(record.metric) }}的出处</button>
                <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">修改<template v-if="usableLinks(item).length > 1"> {{ experimentLabel(record.metric) }}{{ record.sample ? ' · ' + record.sample : '' }}</template></button>
              </div>
            </div>
          </article>
          <article v-for="record in displayedManualMeasurements" :key="record.record_id" class="data-row">
            <header>
              <h3>{{ [record.sample, experimentLabel(record.metric)].filter(Boolean).join(' · ') }}</h3>
              <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">修改</button>
            </header>
            <ExperimentStructureFields :value="{ result: record.result, conditions: record.conditions, method: record.test }" :names="names" />
            <button v-if="record.evidence_ids.length" type="button" class="text-link" @click="openReviewSource(record)">查看出处</button>
          </article>
          <p v-if="!displayedObservations.length && !displayedManualMeasurements.length" class="muted">没有匹配的观测结果。</p>
        </template>

        <template v-else>
          <section v-for="collection in currentCollections" :key="collection">
            <h3 v-if="view === 'samples'">{{ collectionTitles[collection] }}</h3>
            <div v-if="collectionItems(collection).length > 1" class="options" aria-label="选择记录">
              <button v-for="(item, index) in collectionItems(collection)" :key="index" type="button"
                :aria-pressed="index === chosenIndex(collection)" @click="chooseItem(collection, index)">{{ recordTitle(collection, item) }}</button>
            </div>
            <template v-for="item in selectedItems(collection)" :key="chosenIndex(collection)">
              <article class="data-row">
                <header>
                  <h3>{{ collection === 'document' ? '论文信息' : recordTitle(collection, item) }}</h3>
                  <button v-if="refsFor(item).length" type="button" class="text-link" @click="openSource(item)">查看出处</button>
                </header>
                <ExperimentCurvePreview v-if="collection === 'series_sets'" :key="item.series_set_id" :curve="item" :names="names" />
                <ExperimentStructureFields :value="readingFields(collection, item)" :names="names" />
              </article>
              <template v-if="collection === 'synthesis_routes'">
                <article v-for="step in item.operations" :key="step.operation_id" class="data-row">
                  <header>
                    <h3>{{ step.sequence }}. {{ step.operation_labels?.map(experimentLabel).join('、') || step.label || experimentLabel(step.operation_type) }}</h3>
                    <button v-if="refsFor(step).length" type="button" class="text-link" @click="openSource(step)">查看出处</button>
                  </header>
                  <ExperimentStructureFields :value="stepFields(step)" :names="names" />
                  <dl v-if="hasCorrection(step)" class="reviewed-values">
                    <template v-for="record in usableLinks(step)" :key="record.record_id">
                      <dt>{{ record.sample }}</dt>
                      <dd>
                        {{ experimentLabel(record.metric) }}<small v-if="reviewStatus[record.status]">{{ reviewStatus[record.status] }}</small>
                        <ExperimentStructureFields :value="{ method: record.test, conditions: record.conditions }" :names="names" />
                      </dd>
                    </template>
                  </dl>
                  <p v-if="hasCorrection(step) && !usableLinks(step).length" class="muted">该步骤的样品记录已排除。</p>
                  <div v-if="usableLinks(step).length" class="record-actions">
                    <div v-for="record in usableLinks(step)" :key="record.record_id">
                      <button type="button" class="text-link" @click="openReviewSource(record)">{{ record.sample }}的出处</button>
                      <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">修改</button>
                    </div>
                  </div>
                </article>
              </template>
            </template>
          </section>

          <template v-if="view === 'preparation'">
            <article v-for="record in manualPreparation" :key="record.record_id" class="data-row">
              <header>
                <h3>{{ [record.sample, experimentLabel(record.metric)].filter(Boolean).join(' · ') }}</h3>
                <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">修改</button>
              </header>
              <ExperimentStructureFields :value="{ conditions: record.conditions, method: record.test }" :names="names" />
              <button v-if="record.evidence_ids.length" type="button" class="text-link" @click="openReviewSource(record)">查看出处</button>
            </article>
          </template>
        </template>
      </main>

      <aside ref="sourcePane" class="paper-source" aria-label="原文摘录">
        <h2>原文摘录</h2>
        <button type="button" class="text-link mobile-return" @click="mainPane?.scrollIntoView({ block: 'start' })">返回结果</button>
        <div v-if="selection.sources.length > 1 || (selection.sources.length && !activeSource)" class="options" aria-label="选择出处">
          <button v-for="source in selection.sources" :key="source.evidence_id" type="button"
            :aria-pressed="source.evidence_id === activeSource?.evidence_id" @click="chooseSource(source.evidence_id)">{{ experimentSourceImage(source) ? '原图 · ' : '' }}{{ sourceLabel(source) }}</button>
        </div>
        <section v-if="activeSource">
          <p class="muted">{{ activeSource.page ? 'PDF 第 ' + activeSource.page + ' 页' : '' }}<template v-if="activeSource.printed_page"> · 印刷第 {{ activeSource.printed_page }} 页</template></p>
          <h3>{{ activeSource.location || activeSource.section || sourceLabel(activeSource) }}</h3>
          <MarkdownPreview :content="sourcePreview.content" :highlight-text="sourcePreview.highlight"
            compact @rendered="revealHighlight" />
        </section>
        <p v-else class="muted">{{ sourcePlaceholder }}</p>
      </aside>
    </div>

    <a-modal :open="editorOpen" title="修改实验记录" :width="1000" :footer="null" :mask-closable="false"
      :closable="!reviewEditor?.saving" :keyboard="!reviewEditor?.saving" destroy-on-close @cancel="closeEditor">
      <ExperimentReviewWorkspace v-if="editorOpen" ref="reviewEditor" :snapshot="snapshot" :can-manage="canManage"
        :save-review="saveReview" editor-only @saved="onSaved" @cancel="closeEditor" />
    </a-modal>
  </div>
</template>

<script setup>
import { computed, nextTick, ref } from 'vue'
import { message } from 'ant-design-vue'
import MarkdownPreview from '@/components/common/MarkdownPreview.vue'
import {
  experimentEvidenceMatches, experimentEvidencePreview, experimentEvidenceTargets, experimentLabel,
  experimentObservationValues, experimentSourceImage, experimentValue
} from '@/utils/experimentPresentation'
import ExperimentCorrectionQueue from './ExperimentCorrectionQueue.vue'
import ExperimentCurvePreview from './ExperimentCurvePreview.vue'
import ExperimentReviewWorkspace from './ExperimentReviewWorkspace.vue'
import ExperimentStructureFields from './ExperimentStructureFields.vue'

const props = defineProps({
  paper: { type: Object, required: true },
  snapshot: { type: Object, required: true },
  canManage: { type: Boolean, default: false },
  saveReview: { type: Function, required: true }
})

const titles = {
  document: '论文题录', entities: '物质名录', samples: '材料与样品', preparation: '制备步骤',
  experiments: '实验与计算', curves: '图与曲线', observations: '观测与结果', claims: '机理解释'
}
const viewCollections = {
  document: ['document'], entities: ['chemical_entities'], samples: ['material_identities', 'sample_batches', 'sample_states'],
  preparation: ['synthesis_routes'], experiments: ['experiment_runs'], curves: ['series_sets'],
  observations: ['observations'], claims: ['mechanism_claims']
}
const collectionTitles = { material_identities: '材料类别', sample_batches: '样品配方与批次', sample_states: '样品状态' }
const reviewStatus = { edited: '已修改', confirmed: '已人工确认' }
const groups = [
  { title: '论文', views: ['document'] },
  { title: '材料与制备', views: ['entities', 'samples', 'preparation'] },
  { title: '实验与结果', views: ['experiments', 'curves', 'observations', 'claims'] }
]
const view = ref('document')
const chosen = ref({})
const query = ref('')
const selectedGroup = ref('')
const reviewOpened = ref(false)
const emptySelection = () => ({ opened: false, sources: [], recordId: '', sourceId: '', targets: [] })
const selection = ref(emptySelection())
const sourcePane = ref(null)
const mainPane = ref(null)
const reviewEditor = ref(null)
const editorOpen = ref(false)

const records = computed(() => props.snapshot.review?.records || [])
const pendingCount = computed(() => (props.snapshot.review?.tasks || []).filter(task => !task.resolution).length)
const accepted = new Set(['machine', 'edited', 'confirmed'])
const links = computed(() => {
  const grouped = new Map()
  for (const record of records.value) {
    if (!record.canonical_id) continue
    if (!grouped.has(record.canonical_id)) grouped.set(record.canonical_id, [])
    grouped.get(record.canonical_id).push(record)
  }
  return grouped
})
const manualMeasurements = computed(() => records.value.filter(record => record.kind === 'measurement' && !record.canonical_id && accepted.has(record.status)))
const manualPreparation = computed(() => records.value.filter(record => record.kind === 'preparation' && !record.canonical_id && accepted.has(record.status)))
const navigation = computed(() => groups.map(group => ({
  ...group,
  views: group.views.filter(key => (viewCollections[key] || []).some(collection => collectionItems(collection).length) ||
    key === 'observations' && manualMeasurements.value.length || key === 'preparation' && manualPreparation.value.length)
})).filter(group => group.views.length))
const currentCollections = computed(() => (viewCollections[view.value] || []).filter(collection => collectionItems(collection).length))
const names = computed(() => {
  const labels = new Map()
  const identifiers = {
    chemical_entities: 'entity_id', material_identities: 'material_id', sample_batches: 'sample_batch_id',
    sample_states: 'sample_state_id', synthesis_routes: 'route_id', experiment_runs: 'run_id',
    series_sets: 'series_set_id', observations: 'observation_id', mechanism_claims: 'claim_id'
  }
  for (const [collection, field] of Object.entries(identifiers)) {
    for (const item of collectionItems(collection)) {
      if (item[field]) labels.set(item[field], recordTitle(collection, item))
    }
  }
  return labels
})
const canonicalEvidence = computed(() => new Map((props.paper.evidence || []).map(source => [source.evidence_id, {
  ...source, quote: source.quote_raw, page: source.pdf_page
}])))
const reviewEvidence = computed(() => new Map((props.snapshot.evidence || []).map(source => [source.evidence_id, source])))
const selectedRecord = computed(() => records.value.find(record => record.record_id === selection.value.recordId))
const tableSource = source => /^\s*(?:<table\b|\|)/i.test(source.quote)
const activeSource = computed(() => selection.value.sources.find(source => source.evidence_id === selection.value.sourceId))
const sourcePlaceholder = computed(() => {
  if (selection.value.sources.length) return '请选择要查看的出处。'
  if (!selection.value.opened) return '点击记录的「查看出处」。'
  return view.value === 'entities' ? '暂无可定位到该物质的原文摘录。' : '这条记录未关联原文摘录。'
})
const sourcePreview = computed(() => {
  const source = activeSource.value
  const image = source && experimentSourceImage(source)
  if (image) return { content: `![原图](${image})`, highlight: '' }
  const targets = targetsForSource(selection.value.targets, source?.evidence_id)
  return experimentEvidencePreview(source?.quote, selectedRecord.value, source?.evidence_id, targets)
})
const searchTerms = computed(() => searchable(query.value).trim().split(/\s+/).filter(Boolean))
const observationGroups = computed(() => {
  const groups = new Map()
  for (const observation of collectionItems('observations')) {
    const ids = [...new Set([observation.run_id, ...(observation.run_ids || [])].filter(id => names.value.has(id)))]
    for (const id of ids.length ? ids : ['']) {
      if (!groups.has(id)) groups.set(id, { id, title: names.value.get(id) || '未关联实验', observations: [] })
      groups.get(id).observations.push(observation)
    }
  }
  return [...groups.values()]
})
const activeGroup = computed(() => observationGroups.value.find(group => group.id === selectedGroup.value) || observationGroups.value[0])
const displayedObservations = computed(() => {
  if (!searchTerms.value.length) return activeGroup.value?.observations || []
  return collectionItems('observations').filter(item => {
    const values = hasCorrection(item) ? [] : experimentObservationValues(item)
    return matches([
      observationTitle(item), names.value.get(item.run_id), item.condition_context,
      ...values.flatMap(({ metric, value }) => [experimentLabel(metric), experimentValue(value)]),
      ...usableLinks(item).flatMap(record => [record.sample, experimentLabel(record.metric), record.result, record.conditions])
    ])
  })
})
const displayedManualMeasurements = computed(() => manualMeasurements.value.filter(record =>
  matches([record.sample, experimentLabel(record.metric), record.result, record.conditions, record.test])))

if (!collectionItems('document').length) view.value = navigation.value[0]?.views[0] || 'review'
reviewOpened.value = view.value === 'review'

function collectionItems(collection) {
  return collection === 'document' ? (props.paper.document ? [props.paper.document] : []) : props.paper[collection] || []
}

function recordTitle(collection, item) {
  if (collection === 'experiment_runs') {
    const name = experimentLabel(item.model_name || item.technique || item.run_type || item.method)
    return [name, item.temperature == null ? '' : experimentValue(item.temperature)].filter(Boolean).join(' · ')
  }
  if (collection === 'series_sets') return [experimentLabel(item.series_kind), item.source?.figure].filter(Boolean).join(' · ')
  if (collection === 'observations') return experimentLabel(item.metric_id || item.observation_type)
  if (collection === 'mechanism_claims') return experimentLabel(item.claim_type) || '作者解释'
  return item.reported_name || item.reported_family_name || item.canonical_name || item.route_name || experimentLabel(collection)
}

function observationTitle(item) {
  const ids = [item.sample_state_id, ...(item.sample_state_ids || []), item.entity_id]
  const label = recordTitle('observations', item)
  return [...new Set([...ids.map(id => names.value.get(id)).filter(Boolean), label])].join(' · ')
}

function observationFields(item) {
  const { metric_id, ...fields } = item
  return fields
}

function readingFields(collection, item) {
  if (collection === 'document') {
    const { pdf_page_to_printed_page, ...fields } = item
    return fields
  }
  if (collection === 'synthesis_routes') {
    const { operations, ...fields } = item
    return fields
  }
  if (collection === 'series_sets') {
    return { ...item, series_members: (item.series_members || []).map(({ data_points, ...member }) => member) }
  }
  if (collection === 'chemical_entities' && item.display_formula === item.formula_ascii) {
    const { formula_ascii, ...fields } = item
    return fields
  }
  return item
}

function stepFields(item) {
  if (!hasCorrection(item)) return item
  const { conditions, ...fields } = item
  return fields
}

function searchable(text) {
  return String(text ?? '').normalize('NFKC').toLowerCase()
}

function matches(parts) {
  const text = searchable(parts.filter(Boolean).join(' '))
  return searchTerms.value.every(term => text.includes(term))
}

function chosenIndex(collection) {
  return chosen.value[collection] || 0
}

function selectedItems(collection) {
  const item = collectionItems(collection)[chosenIndex(collection)]
  return item ? [item] : []
}

function hasCorrection(item) {
  return (links.value.get(item.observation_id || item.operation_id) || []).some(record => ['edited', 'confirmed', 'excluded'].includes(record.status))
}

function usableLinks(item) {
  return (links.value.get(item.observation_id || item.operation_id) || []).filter(record => accepted.has(record.status))
}

function refsFor(item) {
  const nested = [...(Array.isArray(item.results) ? item.results : []), ...(item.series_members || []).flatMap(member => member.data_points || [])]
  return [...new Set([...(item.evidence_ids || []), ...nested.flatMap(member => member?.evidence_ids || [])])]
    .map(id => canonicalEvidence.value.get(id)).filter(Boolean)
}

function sourceLabel(source) {
  if (source.location && !/^Markdown/i.test(source.location)) return source.location
  return source.page ? 'PDF 第 ' + source.page + ' 页' : source.section || '原文'
}

function changeView(key) {
  view.value = key
  if (key === 'review') reviewOpened.value = true
  if (key === 'curves') openSource(selectedItems('series_sets')[0], false)
  else selection.value = emptySelection()
  if (mainPane.value) mainPane.value.scrollTop = 0
}

function chooseItem(collection, index) {
  chosen.value[collection] = index
  openSource(collectionItems(collection)[index], false)
}

function chooseGroup(id) {
  selectedGroup.value = id
  selection.value = emptySelection()
}

/** 优先显示曲线引用中图号一致的原图，唯一的直接图片引用也可直接打开。 */
function curveImageSource(item, sources) {
  if (!item.series_set_id) return null
  const images = sources.filter(experimentSourceImage)
  const number = label => /^(?:图|fig(?:ure)?\.?)\s*([a-z]?\d+(?:[.-]\d+)*)/i.exec(label?.trim())?.[1].toLowerCase()
  const figure = number(item.source?.figure)
  const matching = figure ? images.filter(source => number(source.location) === figure) : []
  if (matching.length === 1) return matching[0]
  if (images.length !== 1) return null
  const linkedFigure = number(images[0].location)
  return !figure || !linkedFigure || figure === linkedFigure ? images[0] : null
}

function targetsForSource(targets, evidenceId) {
  return targets.filter(target => target.evidenceIds.includes(evidenceId))
}

function openSource(item, reveal = true) {
  const entity = view.value === 'entities'
  const targets = entity
    ? [item.reported_name, item.canonical_name, item.display_formula, item.formula_ascii].filter(Boolean)
      .map(text => ({ text, evidenceIds: item.evidence_ids, entityName: true }))
    : experimentEvidenceTargets(item)
  const locatesValue = source => experimentEvidenceMatches(source.quote, null, source.evidence_id, targetsForSource(targets, source.evidence_id))
  const linked = refsFor(item)
  const sources = entity ? linked.filter(locatesValue) : linked
  const excerpts = item.series_set_id ? sources.filter(source => !experimentSourceImage(source)) : sources
  const active = entity ? sources.find(source => !tableSource(source)) || sources[0]
    : curveImageSource(item, sources) || excerpts.find(source => tableSource(source) && locatesValue(source)) ||
      excerpts.find(source => !tableSource(source) && locatesValue(source)) || excerpts.find(tableSource) || excerpts[0]
  selection.value = {
    ...emptySelection(), opened: true, sources, targets, sourceId: active?.evidence_id || ''
  }
  positionSource(reveal)
}

/** 单条测量的出处可以使用服务器核对过的表格位置。 */
function openObservationSource(item) {
  const [record, second] = usableLinks(item).filter(record => record.evidence_ids.length)
  if (record && (!second || !refsFor(item).length)) openReviewSource(record)
  else openSource(item)
}

function openReviewSource(record) {
  const sources = record.evidence_ids.map(id => reviewEvidence.value.get(id)).filter(Boolean)
  const located = record.kind === 'measurement'
    ? sources.filter(source => experimentEvidenceMatches(source.quote, record, source.evidence_id)) : []
  const excerpts = located.length ? located : sources
  const active = excerpts.find(tableSource) || excerpts[0]
  selection.value = { ...emptySelection(), opened: true, sources: excerpts, recordId: record.record_id, sourceId: active?.evidence_id || '' }
  positionSource(true)
}

function chooseSource(id) {
  selection.value.sourceId = id
  positionSource(false)
}

function positionSource(reveal) {
  if (sourcePane.value) sourcePane.value.scrollTop = 0
  if (reveal && window.matchMedia('(max-width: 760px)').matches) {
    nextTick(() => sourcePane.value?.scrollIntoView({ block: 'nearest' }))
  }
}

/** 原文高亮只滚动右栏，桌面上继续保留当前阅读位置。 */
function revealHighlight(content) {
  if (content !== sourcePreview.value.content) return
  const pane = sourcePane.value
  const mark = pane?.querySelector('mark')
  if (!mark || window.matchMedia('(max-width: 760px)').matches) return
  const markRect = mark.getBoundingClientRect()
  const paneRect = pane.getBoundingClientRect()
  if (markRect.top < paneRect.top || markRect.bottom > paneRect.bottom) {
    pane.scrollTop += markRect.top - paneRect.top - pane.clientHeight / 3
  }
}

async function openEditor(record) {
  if (!props.canManage) return
  editorOpen.value = true
  await nextTick()
  reviewEditor.value?.editRecord(record)
}

function closeEditor() {
  if (!reviewEditor.value?.saving) editorOpen.value = false
}

function onSaved(record) {
  editorOpen.value = false
  message.success(record.status === 'pending' ? '已保存到人工校对。' : record.status === 'excluded' ? '已排除该记录。' : '实验记录已保存。')
  if (record.status === 'pending') changeView('review')
  else if (selection.value.recordId === record.record_id) openReviewSource(record)
}
</script>

<style scoped lang="less">
.paper-workspace { display: grid; grid-template-columns: 150px minmax(0, 1fr); flex: 1; min-height: 0; border: 1px solid var(--gray-150); }
.paper-sidebar { display: flex; flex-direction: column; min-height: 0; border-right: 1px solid var(--gray-150); }
.paper-sidebar nav { flex: 1; overflow: auto; padding: 7px 0; }
.paper-sidebar nav h2 { margin: 12px 12px 3px; color: var(--color-text-secondary); font-size: 12px; font-weight: 400; }
.paper-sidebar nav button { display: block; width: 100%; padding: 7px 12px; border: 0; border-left: 2px solid transparent; background: transparent; color: var(--color-text); text-align: left; cursor: pointer; }
.paper-sidebar nav button:hover, .options button:hover { background: var(--gray-50); }
.paper-sidebar nav button[aria-current='page'] { border-left-color: var(--main-color); background: var(--main-50); color: var(--main-color); font-weight: 600; }
.paper-sidebar nav .review-nav { margin-top: 10px; border-top: 1px solid var(--gray-150); padding-block: 11px; }
.paper-content { display: grid; grid-template-columns: minmax(0, 1fr) minmax(235px, 31%); min-height: 0; min-width: 0; }
.paper-main, .paper-source { min-height: 0; min-width: 0; overflow: auto; padding: 15px; overflow-wrap: anywhere; }
.paper-source { border-left: 1px solid var(--gray-150); background: var(--gray-50); }
h2 { margin: 0 0 12px; font-size: 17px; }
h3 { margin: 0; font-size: 14px; }
.paper-source h2 { padding-bottom: 8px; border-bottom: 1px solid var(--gray-150); font-size: 14px; }
.paper-source h3 { margin-bottom: 6px; }
.paper-source :deep(table) { font-size: 12px; }
.paper-source :deep(.markdown-text-highlight) { color: inherit; background: var(--color-warning-100); border-radius: 2px; }
.paper-source :deep(.markdown-preview) { overflow-x: auto; }
.data-row { margin: 8px 0 14px; border-top: 1px solid var(--gray-150); }
.data-row > header { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; padding: 9px 0; }
.data-row > header button { flex: none; }
.options { display: flex; flex-wrap: wrap; gap: 4px; margin: 6px 0 12px; }
.options button { max-width: 100%; padding: 3px 7px; border: 1px solid var(--gray-150); border-radius: 3px; background: var(--gray-0); color: var(--color-text); font-size: 12px; cursor: pointer; }
.options button[aria-pressed='true'] { color: var(--main-color); background: var(--main-50); border-color: var(--main-color); }
.text-link { padding: 0; border: 0; background: transparent; color: var(--main-color); text-align: left; cursor: pointer; }
.record-actions { display: flex; flex-direction: column; gap: 3px; padding-block: 7px; }
.record-actions > div { display: flex; gap: 12px; }
.result-search { margin-bottom: 9px; }
.muted { color: var(--color-text-secondary); font-size: 12px; }
summary { cursor: pointer; color: var(--main-color); }
.reviewed-values { display: grid; grid-template-columns: minmax(90px, 145px) minmax(0, 1fr); margin: 0 0 8px; }
.reviewed-values dt, .reviewed-values dd { margin: 0; padding-block: 5px; border-bottom: 1px solid var(--gray-150); }
.reviewed-values small { display: block; color: var(--color-text-secondary); }
.mobile-return { display: none; }
@media (max-width: 760px) {
  .paper-workspace { display: flex; flex-direction: column; overflow: auto; }
  .paper-sidebar nav { display: flex; gap: 4px; }
  .paper-sidebar nav section { display: contents; }
  .paper-sidebar nav h2 { display: none; }
  .paper-sidebar nav button { flex: none; width: auto; }
  .paper-sidebar nav .review-nav { margin: 0; border-top: 0; padding-block: 7px; }
  .paper-content { display: block; }
  .paper-main, .paper-source { overflow: visible; padding: 12px; }
  .paper-source { border-top: 1px solid var(--gray-150); border-left: 0; }
  .mobile-return { display: block; margin-bottom: 6px; }
}
</style>
