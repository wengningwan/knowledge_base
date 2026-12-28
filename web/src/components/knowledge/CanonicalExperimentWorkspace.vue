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
        <section>
          <button class="review-nav" type="button" :disabled="savingParameters" :class="{ 'is-active': view === 'review' }" @click="changeView('review')">
            人工校对<span v-if="pendingCount"> · {{ pendingCount }}</span>
          </button>
          <div class="review-children" role="group" aria-label="校对类别">
            <button v-for="topic in reviewTopics" :key="topic.key" type="button" :disabled="correctionQueue?.saving || savingParameters"
              :aria-current="view === 'review' && reviewTopic === topic.key ? 'page' : undefined" @click="openReviewTopic(topic.key)">
              {{ topic.label }} · {{ topic.count }}
            </button>
          </div>
        </section>
      </nav>
    </aside>

    <ExperimentCorrectionQueue
      v-if="reviewOpened"
      v-show="view === 'review'"
      ref="correctionQueue"
      v-model:topic="reviewTopic"
      @locate="locateReviewRecord"
      :visible="view === 'review'"
      :paper="paper"
      :snapshot="snapshot"
      :figure-targets="figureTargets"
      :can-manage="canManage"
      :save-review="saveReview"
    />

    <div v-show="view !== 'review'" class="paper-content">
      <main ref="mainPane" class="paper-main">
        <h2>{{ titles[view] }}</h2>
        <template v-if="view === 'observations'">
          <div v-if="observationGroups.length > 1" class="options" aria-label="选择实验">
            <button v-for="group in observationGroups" :key="group.id" type="button" :aria-pressed="activeGroup?.id === group.id"
              @click="chooseGroup(group.id)">{{ group.title }}</button>
          </div>
          <a-select v-if="observationOptions.length > 1" class="observation-picker" :value="activeObservation?.value"
            :options="observationOptions" aria-label="选择观测结果" @change="chooseObservation" />
          <article v-for="item in visibleObservations" :key="item.observation_id" class="data-row">
            <PaperRecordParameters v-if="parameters.editable" v-bind="recordParameters('observations', item, item, observationTitle(item))"
              @source="openFieldSource(item, $event)" @clear-source="clearParameterSource" />
            <template v-else>
              <header>
                <h3>{{ observationTitle(item) }}</h3>
              </header>
              <template v-if="hasCorrection(item)">
                <p v-if="!usableLinks(item).length" class="muted">该观测的记录已排除。</p>
                <dl v-else class="reviewed-values">
                  <template v-for="record in usableLinks(item)" :key="record.record_id">
                    <dt>
                      {{ experimentLabel(record.metric) }}<small v-if="record.sample">{{ record.sample }}</small>
                      <small v-if="reviewStatus[record.status]">{{ reviewStatus[record.status] }}</small>
                    </dt>
                    <dd><ExperimentStructureFields :value="{ result: record.result, method: record.test, conditions: record.conditions }" :names="names"
                      :active-row="selection.rowId" :evidence-ids="record.evidence_ids" @source="openFieldSource(record, $event)" /></dd>
                  </template>
                </dl>
                <details>
                  <summary>查看原提取内容</summary>
                  <ExperimentStructureFields :value="item" :names="names" :active-row="selection.rowId"
                    :bindings="linkedFields(item)" @source="openFieldSource(item, $event)" />
                </details>
              </template>
              <ExperimentStructureFields v-else :value="observationFields(item)" :names="names" :active-row="selection.rowId"
                :bindings="linkedFields(item)" @source="openFieldSource(item, $event)" />
              <div v-if="canManage && usableLinks(item).length" class="record-actions">
                <div v-for="record in usableLinks(item)" :key="record.record_id">
                  <button type="button" class="text-link" @click="openEditor(record)">编辑<template v-if="usableLinks(item).length > 1"> {{ experimentLabel(record.metric) }}{{ record.sample ? ' · ' + record.sample : '' }}</template></button>
                </div>
              </div>
            </template>
          </article>
          <article v-for="record in visibleManualMeasurements" :key="record.record_id" class="data-row">
            <header>
              <h3>{{ [record.sample, experimentLabel(record.metric)].filter(Boolean).join(' · ') }}</h3>
              <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">编辑</button>
            </header>
            <ExperimentStructureFields :value="{ result: record.result, conditions: record.conditions, method: record.test }" :names="names"
              :active-row="selection.rowId" :evidence-ids="record.evidence_ids" @source="openFieldSource(record, $event)" />
          </article>
          <p v-if="!activeObservation" class="muted">暂无观测结果。</p>
        </template>

        <template v-else>
          <div v-if="view === 'curves'" class="options" aria-label="选择原文插图">
            <button v-for="(group, index) in figureGroups" :key="group.anchor" type="button"
              :aria-pressed="activeFigure === group" @click="chooseFigure(group)">
              {{ index + 1 }} · {{ sourceLabel(group) }}<template v-if="group.page && group.location"> · PDF 第 {{ group.page }} 页</template>
            </button>
            <button v-if="ungroupedCurves.length" type="button" :aria-pressed="!activeFigure"
              @click="chooseFigure(null)">其他曲线</button>
          </div>
          <template v-if="view === 'curves' && activeFigure">
            <p v-if="activeFigure.assignment?.status === 'unassigned'">{{ activeFigure.assignment.reason }}</p>
            <div v-if="activeFigure.panels?.length > 1" class="options" aria-label="选择分图">
              <button type="button" :aria-pressed="!activePanel" @click="choosePanel('')">整图</button>
              <button v-for="panel in activeFigure.panels" :key="panel.panel_id" type="button"
                :aria-pressed="activePanel === panel" :title="panel.quote" @click="choosePanel(panel.panel_id)">
                {{ panel.label }}
              </button>
            </div>
            <p v-for="result in figureGaps" :key="result.run_id" class="figure-warning">
              {{ curveExperimentName(result.run_id) }}（{{ result.run_id }}）·
              {{ result.status === 'partial' ? '部分曲线待核' : '未确认曲线' }} · {{ result.reason }}
            </p>
            <p v-if="activePanel && !visibleCurves.length" class="muted">本分图尚无已确认的曲线，请核对原图。</p>
          </template>
          <section v-for="collection in currentCollections" :key="collection">
            <div v-if="collection !== 'series_sets' && collectionItems(collection).length > 1" class="options" aria-label="选择记录">
              <button v-for="(item, index) in collectionItems(collection)" :key="index" type="button"
                :aria-pressed="index === chosenIndex(collection)" @click="chooseItem(collection, index)">
                {{ recordTitle(collection, item) }}
              </button>
            </div>
            <template v-for="item in selectedItems(collection)" :key="item[identifiers[collection]]">
              <article class="data-row">
                <PaperRecordParameters
                  v-bind="recordParameters(collection, item, readingFields(collection, item), collection === 'document' ? '论文信息' : recordTitle(collection, item))"
                  @source="openFieldSource(item, $event)" @clear-source="clearParameterSource(item)">
                  <template v-if="collection === 'series_sets'" #title>
                    <button type="button" class="text-link curve-source-trigger" :aria-pressed="selection.curveId === item.series_set_id"
                      @click="openCurveSource(item)">{{ curveTitle(item) }}</button>
                    <small class="curve-identifiers">实验 <code>{{ item.run_id }}</code> · 系列 <code>{{ item.series_set_id }}</code></small>
                  </template>
                  <template v-if="collection === 'series_sets'" #preview>
                    <template v-for="(member, index) in item.series_members" :key="index">
                      <details v-if="member.data_points?.length">
                        <summary>{{ member.label || names.get(member.sample_state_id) || '曲线 ' + (index + 1) }} · 原报坐标</summary>
                        <div class="options" aria-label="选择坐标查看出处">
                          <button v-for="(point, i) in member.data_points" :key="i" type="button"
                            @click="openPointSource(item, point)">({{ point.x }}, {{ point.y }})</button>
                        </div>
                      </details>
                    </template>
                  </template>
                </PaperRecordParameters>
              </article>
              <template v-if="collection === 'synthesis_routes'">
                <article v-for="step in item.operations" :key="step.operation_id" class="data-row">
                  <PaperRecordParameters
                    v-bind="recordParameters('operations', step, stepFields(step), stepTitle(step))"
                    @source="openFieldSource(step, $event)" @clear-source="clearParameterSource" />
                  <template v-if="!parameters.editable">
                    <dl v-if="hasCorrection(step)" class="reviewed-values">
                      <template v-for="record in usableLinks(step)" :key="record.record_id">
                        <dt>{{ record.sample }}</dt>
                        <dd>
                          {{ experimentLabel(record.metric) }}<small v-if="reviewStatus[record.status]">{{ reviewStatus[record.status] }}</small>
                          <ExperimentStructureFields :value="{ method: record.test, conditions: record.conditions }" :names="names"
                            :active-row="selection.rowId" :evidence-ids="record.evidence_ids" @source="openFieldSource(record, $event)" />
                        </dd>
                      </template>
                    </dl>
                    <p v-if="hasCorrection(step) && !usableLinks(step).length" class="muted">该步骤的样品记录已排除。</p>
                    <div v-if="canManage && usableLinks(step).length" class="record-actions">
                      <div v-for="record in usableLinks(step)" :key="record.record_id">
                        <button type="button" class="text-link" @click="openEditor(record)">编辑</button>
                      </div>
                    </div>
                  </template>
                </article>
              </template>
            </template>
          </section>

          <template v-if="view === 'preparation'">
            <article v-for="record in manualPreparation" :key="record.record_id" class="data-row">
              <header>
                <h3>{{ [record.sample, experimentLabel(record.metric)].filter(Boolean).join(' · ') }}</h3>
                <button v-if="canManage" type="button" class="text-link" @click="openEditor(record)">编辑</button>
              </header>
              <ExperimentStructureFields :value="{ conditions: record.conditions, method: record.test }" :names="names"
                :active-row="selection.rowId" :evidence-ids="record.evidence_ids" @source="openFieldSource(record, $event)" />
            </article>
          </template>
        </template>
      </main>

      <aside ref="sourcePane" class="paper-source" aria-label="原文摘录">
        <h2>原文摘录<template v-if="selection.label"> · {{ selection.label }}</template>
          <small v-if="selection.curveId" class="curve-identifiers">系列 <code>{{ selection.curveId }}</code></small>
        </h2>
        <button type="button" class="text-link mobile-return" @click="mainPane?.scrollIntoView({ block: 'start' })">返回结果</button>
        <p v-if="selection.note" class="muted">{{ selection.note }}</p>
        <div v-if="selection.sources.length > 1" class="options" aria-label="选择出处">
          <button v-for="source in selection.sources" :key="source.evidence_id" type="button"
            :aria-pressed="source.evidence_id === activeSource?.evidence_id" @click="chooseSource(source.evidence_id)">{{ source.tab || sourceLabel(source) }}</button>
        </div>
        <section v-if="activeSource" :key="activeSource.evidence_id">
          <p v-if="activeSource.page || activeSource.printed_page" class="muted">{{ activeSource.page ? 'PDF 第 ' + activeSource.page + ' 页' : '' }}<template v-if="activeSource.printed_page"> · 印刷第 {{ activeSource.printed_page }} 页</template></p>
          <h3>{{ sourceLabel(activeSource) }}</h3>
          <template v-if="activeSource.figureGroup">
            <p v-if="activeSource.figureGroup.warning && activeSource.figureGroup.caption_ids.length"
              class="figure-warning">{{ activeSource.figureGroup.warning }}</p>
            <p v-if="!activeSource.figureGroup.image_ids.length" class="muted">未关联原图，请核对图注。</p>
            <figure v-for="(id, index) in activeSource.figureGroup.image_ids" :key="id">
              <figcaption v-if="activeSource.figureGroup.image_ids.length > 1" class="muted">
                图片 {{ index + 1 }} · {{ sourceLabel(figureEvidence.get(id)) }}
              </figcaption>
              <ChunkKnowledgeImage v-if="figureImages.get(id)" :src="figureImages.get(id)" preview
                :alt="sourceLabel(activeSource) + (activeSource.figureGroup.image_ids.length > 1 ? ' · 图片 ' + (index + 1) : '')" />
              <p v-else class="muted">暂无可用原图，请按出处查阅原文。</p>
            </figure>
            <p v-for="source in activeSource.descriptions" :key="source.evidence_id" class="figure-description">
              <span class="muted">{{ sourceLabel(source) }}</span>
              <ExperimentText :text="source.quote" />
            </p>
          </template>
          <template v-else-if="figureImages.has(figureRef(activeSource)) || containsImage(activeSource)">
            <ChunkKnowledgeImage v-if="figureImages.get(figureRef(activeSource))" preview
              :src="figureImages.get(figureRef(activeSource))" :alt="sourceLabel(activeSource)" />
            <p v-else class="muted">暂无可用原图，请按出处查阅原文。</p>
          </template>
          <ExperimentText v-else-if="activeSource.textOnly" :text="activeSource.quote" />
          <MarkdownPreview v-else :content="activeSource.preview.content" :highlight-text="activeSource.preview.highlight"
            compact @rendered="revealHighlight" />
        </section>
        <p v-else class="muted">{{ sourcePlaceholder }}</p>
      </aside>
    </div>

    <a-modal :open="editorOpen" title="编辑实验记录" :width="1000" :footer="null" :mask-closable="false"
      :closable="!reviewEditor?.saving" :keyboard="!reviewEditor?.saving" destroy-on-close @cancel="closeEditor">
      <ExperimentReviewWorkspace v-if="editorOpen" ref="reviewEditor" :snapshot="snapshot" :can-manage="canManage"
        :save-review="saveReview" editor-only @saved="onSaved" @cancel="closeEditor" />
    </a-modal>
  </div>
</template>

<script setup>
import { computed, nextTick, reactive, ref } from 'vue'
import { message } from 'ant-design-vue'
import { isKnowledgeImageProxyPath } from '@/utils/knowledge_images.js'
import MarkdownPreview from '@/components/common/MarkdownPreview.vue'
import ChunkKnowledgeImage from './ChunkKnowledgeImage.vue'
import ExperimentText from './ExperimentText.vue'
import {
  experimentBibliographyPreview, experimentEvidencePreview, experimentFieldEvidenceTargets, experimentLabel,
  experimentPreviewMatches, experimentValue
} from '@/utils/experimentPresentation'
import ExperimentCorrectionQueue from './ExperimentCorrectionQueue.vue'
import ExperimentReviewWorkspace from './ExperimentReviewWorkspace.vue'
import ExperimentStructureFields from './ExperimentStructureFields.vue'
import PaperRecordParameters from './PaperRecordParameters.vue'

const props = defineProps({
  kbId: { type: [String, Number], required: true },
  paper: { type: Object, required: true },
  snapshot: { type: Object, required: true },
  canManage: { type: Boolean, default: false },
  saveReview: { type: Function, required: true },
  parameters: { type: Object, required: true },
  saveParameters: { type: Function, required: true }
})

const titles = {
  document: '论文题录', entities: '物质名录', materials: '材料类别', sampleRecipes: '样品配方', sampleStates: '样品状态',
  preparation: '制备步骤',
  experiments: '实验与计算', curves: '图与曲线', observations: '观测与结果', claims: '机理解释'
}
const viewCollections = {
  document: ['document'], entities: ['chemical_entities'], materials: ['material_identities'],
  sampleRecipes: ['sample_batches'], sampleStates: ['sample_states'],
  preparation: ['synthesis_routes'], experiments: ['experiment_runs'], curves: ['series_sets'],
  observations: ['observations'], claims: ['mechanism_claims']
}
const reviewStatus = { edited: '已修改', confirmed: '已人工确认' }
const groups = [
  { title: '论文', views: ['document'] },
  { title: '材料与制备', views: ['entities', 'materials', 'sampleRecipes', 'sampleStates', 'preparation'] },
  { title: '实验与结果', views: ['experiments', 'curves', 'observations', 'claims'] }
]
const view = ref('document')
const chosen = ref({})
const selectedGroup = ref('')
const selectedObservation = ref('')
const reviewOpened = ref(false)
const correctionQueue = ref(null)
const reviewTopics = computed(() => {
  const linked = new Set((props.paper.missing_information || []).flatMap(item => item.review_task_ids || []))
  const missing = (props.snapshot.review?.tasks || []).filter(task => !task.resolution &&
    (task.kind === 'missing' || (task.kind === 'source' && linked.has(task.task_id)))).length
  return [
    { key: 'issues', label: '校验疑点', count: pendingCount.value - missing },
    { key: 'missing', label: '缺失说明', count: missing }
  ]
})
const reviewTopic = ref('issues')
const emptySelection = () => ({ rowId: '', curveId: '', label: '', note: '', sources: [], sourceId: '' })
const selection = ref(emptySelection())
const sourcePane = ref(null)
const mainPane = ref(null)
const reviewEditor = ref(null)
const editorOpen = ref(false)
const parameterDrafts = reactive(new Map())
const savingParameters = ref(false)
const identifiers = {
  document: 'document_id', chemical_entities: 'entity_id', material_identities: 'material_id',
  sample_batches: 'sample_batch_id', sample_states: 'sample_state_id', synthesis_routes: 'route_id',
  operations: 'operation_id', experiment_runs: 'run_id', series_sets: 'series_set_id',
  observations: 'observation_id', mechanism_claims: 'claim_id'
}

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
const manualMeasurements = computed(() => records.value.filter(record => record.kind === 'measurement' && !record.canonical_id &&
  accepted.has(record.status) && !collectionItems('observations').some(item => item.observation_id === 'review:' + record.record_id)))
const manualPreparation = computed(() => records.value.filter(record => record.kind === 'preparation' && !record.canonical_id &&
  accepted.has(record.status) && !collectionItems('synthesis_routes').some(item => item.route_id === 'route:review:' + record.record_id)))
const figureGroups = computed(() => props.snapshot.coverage?.source_check?.figure_groups || [])
const figureTargets = computed(() => {
  const targets = new Map()
  figureGroups.value.forEach((group, index) => {
    const label = (index + 1) + ' · ' + sourceLabel(group)
    for (const id of [...group.image_ids, ...group.caption_ids, ...group.marker_ids]) {
      targets.set(id, { anchor: group.anchor, label })
    }
  })
  return targets
})
const selectedAnchor = ref('')
const activeFigure = computed(() => figureGroups.value.find(group => group.anchor === selectedAnchor.value))
const selectedPanel = ref('')
const activePanel = computed(() => activeFigure.value?.panels?.find(panel => panel.panel_id === selectedPanel.value))
const figureGaps = computed(() => activeFigure.value?.results?.filter(result => result.reason) || [])
const inventoryNames = computed(() => new Map((props.snapshot.coverage?.experiment_inventory || []).flatMap(group =>
  (group.run_ids || []).map((id, index) => [id, group.parts?.[index]]))))
const curvePanels = computed(() => new Map((activeFigure.value?.panels || []).flatMap(panel =>
  panel.series_set_ids.map(id => [id, panel]))))
const curves = computed(() => new Map(collectionItems('series_sets').map(item => [item.series_set_id, item])))
const ungroupedCurves = computed(() => {
  const grouped = new Set(figureGroups.value.flatMap(group => group.series_set_ids || []))
  return collectionItems('series_sets').filter(item => !grouped.has(item.series_set_id))
})
const visibleCurves = computed(() => {
  if (!activeFigure.value) return ungroupedCurves.value
  // 整图按分图顺序相邻展示各实验，已归图但未定位的系列排在最后。
  const ids = activePanel.value?.series_set_ids ||
    new Set([...curvePanels.value.keys(), ...(activeFigure.value.series_set_ids || [])])
  return Array.from(ids, id => curves.value.get(id)).filter(Boolean)
})
const navigation = computed(() => groups.map(group => ({
  ...group,
  views: group.views.filter(key => (viewCollections[key] || []).some(collection => collectionItems(collection).length) ||
    key === 'curves' && figureGroups.value.length ||
    key === 'observations' && manualMeasurements.value.length || key === 'preparation' && manualPreparation.value.length)
})).filter(group => group.views.length))
const currentCollections = computed(() => (viewCollections[view.value] || []).filter(collection => collectionItems(collection).length))
const names = computed(() => {
  const labels = new Map()
  for (const [collection, field] of Object.entries(identifiers)) {
    if (collection === 'document' || collection === 'operations') continue
    for (const item of collectionItems(collection)) {
      if (item[field]) labels.set(item[field], recordTitle(collection, item))
    }
  }
  for (const route of collectionItems('synthesis_routes')) {
    for (const step of route.operations || []) {
      if (step.output_intermediate_id && !labels.has(step.output_intermediate_id)) {
        labels.set(step.output_intermediate_id, '中间产物 · ' + stepTitle(step))
      }
    }
  }
  return labels
})
const referenceChoices = computed(() => ({
  ...Object.fromEntries(Object.entries(identifiers).filter(([collection]) => collection !== 'operations')
    .map(([collection, field]) => [collection, collectionItems(collection).map(item => item[field])])),
  intermediates: [...new Set(collectionItems('synthesis_routes').flatMap(route =>
    (route.operations || []).map(step => step.output_intermediate_id).filter(Boolean)))]
}))
const canonicalEvidence = computed(() => new Map((props.paper.evidence || []).map(source => [source.evidence_id, {
  ...source, canonical_evidence_id: source.evidence_id, quote: source.quote_raw, page: source.pdf_page
}])))
const reviewEvidence = computed(() => new Map((props.snapshot.evidence || []).map(source => [source.evidence_id, source])))
// 早期修订只有审核编号，限于图组展示，不据此关联曲线。
const figureRef = source => source.canonical_evidence_id || source.evidence_id
const figureEvidence = computed(() => new Map((props.snapshot.evidence || []).map(source => [figureRef(source), source])))
const containsImage = source => /!\[|<(?:img|svg|image|picture|video|source|object|embed|iframe)\b/i.test(source.quote)
// 图片与占位逐项对齐，不用相邻图片补缺，也不从引文解析地址。
const figureImages = computed(() => new Map(figureGroups.value.flatMap(group => group.image_ids.map((id, index) => {
  const path = group.images[index]
  return [id, isKnowledgeImageProxyPath(path, props.kbId) ? path : null]
}))))
const noFieldLinks = Object.freeze({})
const tableSource = source => source.extraction_origin === 'table' || /^\s*(?:<table\b|\|)/i.test(source.quote)
const activeSource = computed(() => selection.value.sources.find(source => source.evidence_id === selection.value.sourceId))
const sourcePlaceholder = computed(() => {
  if (selection.value.curveId) return selection.value.rowId ? '这一行暂无可定位的原文摘录。' : '这条曲线暂无可定位的图文出处。'
  if (selection.value.note) return '暂无可核对该物质的原文摘录。'
  if (view.value === 'document' && selection.value.rowId) return '当前结构化结果中未找到这一项的原文证据。'
  if (selection.value.rowId) return '这一行暂无可定位的原文摘录。'
  if (view.value === 'curves') return activeFigure.value ? '点击插图查看出处。' : '点击曲线标题查看出处。'
  return '点击数据行查看原文出处。'
})
const observationGroups = computed(() => {
  const groups = new Map()
  for (const observation of collectionItems('observations')) {
    const ids = [...new Set([observation.run_id, ...(observation.run_ids || [])].filter(id => names.value.has(id)))]
    for (const id of ids.length ? ids : ['']) {
      if (!groups.has(id)) groups.set(id, { id, title: names.value.get(id) || '未关联实验', observations: [] })
      groups.get(id).observations.push(observation)
    }
  }
  if (manualMeasurements.value.length) groups.set('review-records', {
    id: 'review-records', title: '其他实验记录', observations: [], records: manualMeasurements.value
  })
  return [...groups.values()]
})
const activeGroup = computed(() => observationGroups.value.find(group => group.id === selectedGroup.value) || observationGroups.value[0])
const observationOptions = computed(() => [
  ...(activeGroup.value?.observations || []).map(item => ({
    value: item.observation_id, label: [observationTitle(item), item.condition_context].filter(Boolean).join(' · '), item
  })),
  ...(activeGroup.value?.records || []).map(record => ({
    value: record.record_id, label: [record.sample, experimentLabel(record.metric)].filter(Boolean).join(' · '), record
  }))
])
const activeObservation = computed(() => observationOptions.value.find(option => option.value === selectedObservation.value) || observationOptions.value[0])
const visibleObservations = computed(() => activeObservation.value?.item ? [activeObservation.value.item] : [])
const visibleManualMeasurements = computed(() => activeObservation.value?.record ? [activeObservation.value.record] : [])

if (!collectionItems('document').length) view.value = navigation.value[0]?.views[0] || 'review'
if (view.value === 'curves') chooseFigure(figureGroups.value[0])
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
    const { pdf_page_to_printed_page, field_evidence, ...fields } = item
    return fields
  }
  if (collection === 'sample_batches') {
    const { sample_batch_id, ...fields } = item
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
  const { sequence, ...fields } = item
  if (props.parameters.editable || !hasCorrection(item)) return fields
  const { conditions, ...reviewedFields } = fields
  return reviewedFields
}

function stepTitle(step) {
  return step.sequence + '. ' + (step.operation_labels?.map(experimentLabel).join('、') || step.label || experimentLabel(step.operation_type))
}

/** 各栏目共用记录内的编辑、草稿和原文入口。 */
function recordParameters(collection, item, value, title) {
  const recordId = item[identifiers[collection]]
  return {
    title, collection, recordId, value, names: names.value, referenceChoices: referenceChoices.value, activeRow: selection.value.rowId,
    bindings: linkedFields(item), metadata: props.parameters.records[collection + '/' + recordId],
    drafts: parameterDrafts, canManage: props.canManage && props.parameters.editable,
    busy: savingParameters.value || correctionQueue.value?.saving || editorOpen.value,
    reviewVersion: props.snapshot.review?.version || 0,
    saveParameters: saveInlineParameters
  }
}

async function saveInlineParameters(change) {
  savingParameters.value = true
  try {
    const saved = await props.saveParameters(change)
    if (saved) message.success('修改已保存')
    return saved
  } finally {
    savingParameters.value = false
  }
}

function clearParameterSource(item) {
  if (item?.series_set_id && selection.value.curveId !== item.series_set_id) return
  selection.value = emptySelection()
}

/** 新版结果使用字段自己的原文，旧修订仍可使用已保存的记录出处。 */
function linkedFields(item) {
  if (item === props.paper.document && item.field_evidence) {
    return Object.fromEntries(Object.entries(item.field_evidence).map(([key, binding]) => ['/' + key, binding]))
  }
  return item.field_evidence || (props.snapshot.schema_version >= 4 ? noFieldLinks : null)
}

/** 同版清单区分实验方法相同的子项，旧修订缺名时沿用记录标签。 */
function curveExperimentName(runId) {
  return inventoryNames.value.get(runId) || names.value.get(runId) || '待核实验'
}

/** 标题仅供阅读，分图归属只认同版系列编号。 */
function curveTitle(item) {
  const panel = activeFigure.value?.panels?.length ? curvePanels.value.get(item.series_set_id)?.label || '分图未定位' : ''
  return [panel, curveExperimentName(item.run_id), recordTitle('series_sets', item)].filter(Boolean).join(' · ')
}

function chosenIndex(collection) {
  return Math.min(chosen.value[collection] || 0, Math.max(0, collectionItems(collection).length - 1))
}

function selectedItems(collection) {
  if (collection === 'series_sets') return visibleCurves.value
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
  if (!source) return '未找到原文位置'
  const lines = /^Markdown lines (\d+)-(\d+)$/i.exec(source.location)
  if (lines) return lines[1] === lines[2] ? `正文第 ${lines[1]} 行` : `正文第 ${lines[1]}–${lines[2]} 行`
  if (source.line_start && source.origin === 'figure') {
    const range = source.line_end > source.line_start ? source.line_start + '–' + source.line_end : source.line_start
    return [source.location, '正文第 ' + range + ' 行'].filter(Boolean).join(' · ')
  }
  if (source.location) return source.location
  return source.page ? 'PDF 第 ' + source.page + ' 页' : source.section || '原文'
}

function changeView(key, group = figureGroups.value[0]) {
  view.value = key
  if (key === 'review') reviewOpened.value = true
  selection.value = emptySelection()
  if (key === 'curves') chooseFigure(group)
  if (mainPane.value) mainPane.value.scrollTop = 0
}

/** 首次打开时直接选择类别，已打开时沿用队列的草稿切换。 */
function openReviewTopic(topic) {
  if (correctionQueue.value) correctionQueue.value.changeTopic(topic)
  else reviewTopic.value = topic
  changeView('review')
}

/** 从校对项定位同版记录，返回校对页时仍保留草稿。 */
function locateReviewRecord({ runId, observationId, anchor, panel, curveId }) {
  if (correctionQueue.value?.saving || savingParameters.value) return
  if (anchor || curveId) {
    const group = figureGroups.value.find(item => anchor ? item.anchor === anchor : item.series_set_ids?.includes(curveId))
    if (anchor && !group) return
    changeView('curves', group || null)
    const item = visibleCurves.value.find(curve => curve.series_set_id === curveId)
    if (item) {
      openCurveSource(item)
      nextTick(() => mainPane.value?.querySelector('.curve-source-trigger[aria-pressed="true"]')?.scrollIntoView({ block: 'nearest' }))
    } else if (panel && panel.anchor === anchor) {
      choosePanel(panel.panel_id)
    }
    return
  }
  if (observationId) {
    const group = observationGroups.value.find(item => item.id === runId &&
      item.observations.some(obs => obs.observation_id === observationId))
    if (!group) return
    changeView('observations')
    chooseGroup(group.id)
    chooseObservation(observationId)
    return
  }
  const index = collectionItems('experiment_runs').findIndex(run => run.run_id === runId)
  if (index < 0) return
  changeView('experiments')
  chooseItem('experiment_runs', index)
}

function chooseItem(collection, index) {
  chosen.value[collection] = index
  selection.value = emptySelection()
}

function chooseGroup(id) {
  selectedGroup.value = id
  chooseObservation('')
}

function chooseObservation(id) {
  selectedObservation.value = id
  selection.value = emptySelection()
}

/** 选择图组时立即展示原文，未归组曲线保留自己的出处。 */
function chooseFigure(group) {
  selectedAnchor.value = group?.anchor || ''
  choosePanel('')
}

/** 分图编号只在当前原图中生效。 */
function choosePanel(id) {
  selectedPanel.value = id
  if (activeFigure.value) openFigureSource(activeFigure.value, false)
  else selection.value = emptySelection()
}

/** 双语图注与分图标记共用图组入口。 */
function figureSource(group) {
  const evidence = figureEvidence.value
  const descriptions = [...(group.marker_ids || []), ...group.caption_ids].map(id => evidence.get(id)).filter(Boolean)
  return { evidence_id: group.anchor, figureGroup: group, descriptions, location: group.location, page: group.page }
}

/** 原图优先展示，相关正文与曲线原表各自保留可切换的出处。 */
function openFigureSource(group, reveal, item, row) {
  if (item) selectedPanel.value = curvePanels.value.get(item.series_set_id)?.panel_id || ''
  const tab = group.caption_ids.length ? (group.image_ids.length ? '原图与图注' : '图注') : '原图'
  const sources = [
    { ...figureSource(group), tab },
    ...group.text_ids.map(id => figureEvidence.value.get(id)).filter(Boolean).map((source, index) => ({
      ...source, evidence_id: figureRef(source), textOnly: true, tab: '正文 ' + (index + 1)
    }))
  ]
  if (item) {
    const shown = new Set([...group.image_ids, ...group.caption_ids, ...group.marker_ids, ...group.text_ids])
    sources.push(...curveExcerpts(item).filter(source => !shown.has(source.evidence_id)))
  }
  const originalFigure = item && props.parameters.records['series_sets/' + item.series_set_id]?.original_values?.['/source/figure']
  selection.value = {
    ...emptySelection(), rowId: row?.id || '', curveId: item?.series_set_id || '',
    label: item ? curveTitle(item) : activePanel.value?.label || '', sources, sourceId: group.anchor,
    note: originalFigure != null ? '图号已修改，以下为原图号“' + originalFigure + '”对应的出处。' : ''
  }
  positionSource(reveal)
}

/** 直接显示正式记录及其数值点引用的原文，不根据图号匹配图组。 */
function curveExcerpts(item) {
  return refsFor(item).map(source => ({
    ...source, textOnly: !tableSource(source),
    preview: tableSource(source) && !containsImage(source) ? experimentEvidencePreview(source.quote, null, source.evidence_id) : null
  }))
}

/** 原报坐标仅打开该点引用的正文或原表，不借用曲线的其他证据。 */
function openPointSource(item, point) {
  const sources = curveExcerpts(point)
  selection.value = { ...emptySelection(), curveId: item.series_set_id, label: '原报坐标', sources, sourceId: sources[0]?.evidence_id || '' }
  positionSource(true)
}

/** 有明确图组时打开该组，其余曲线优先展示原表。 */
function openCurveSource(item) {
  if (activeFigure.value) return openFigureSource(activeFigure.value, true, item)
  const sources = curveExcerpts(item)
  const active = sources.find(tableSource) || sources[0]
  const needsFigure = item.source?.figure || item.source?.data_availability === 'figure_only_not_digitized' ||
    sources.some(source => source.extraction_origin === 'figure')
  selection.value = { ...emptySelection(), curveId: item.series_set_id, label: curveTitle(item),
    sources, sourceId: active?.evidence_id || '',
    note: needsFigure ? '现有证据无法确定这条曲线对应的图组，请核对原文。' : '' }
  positionSource(true)
}

/** 只有指标和取值都一致的结果行可以沿用已核对的表格坐标。 */
function checkedCellsFor(item, row) {
  if (!item.observation_id || !['value', 'result'].includes(row.field)) return new Map()
  const metric = row.metric === 'result' ? item.metric_id : row.metric || item.metric_id
  const value = experimentValue(row.value)
  const cells = new Map()
  for (const record of usableLinks(item)) {
    if (experimentLabel(record.metric) !== experimentLabel(metric) || record.result !== value) continue
    for (const [id, position] of Object.entries(record.table_cells || {})) {
      const ref = reviewEvidence.value.get(id)?.canonical_evidence_id
      if (!ref) continue
      const previous = cells.get(ref)
      const same = previous && previous[0] === position[0] && previous[1] === position[1]
      cells.set(ref, !cells.has(ref) || same ? position : null)
    }
  }
  return cells
}

/** 题录只核对结构化结果中当前论文的证据，避免正文中的同值数字被当作题录。 */
function openBibliographySource(item, row) {
  const evidence = canonicalEvidence.value
  const fields = item.field_evidence
  const refs = row.binding?.evidence_ids || (fields ? fields[row.field]?.evidence_ids || [] : row.evidenceIds)
  const candidates = fields || refs.length ? refs.map(id => evidence.get(id)).filter(Boolean)
    : [...evidence.values()].filter(source => {
      const location = [source.section, source.location].join(' ')
      if (source.section === row.label || source.location === row.label ||
        /题录|论文信息|文献信息|出版信息|title block|front matter|article (?:information|metadata)|bibliograph/i.test(location)) return true
      return source.page === 1 && (['title', 'doi'].includes(row.field) ||
        row.field === 'keywords' && /^\s*[#*\s]*(?:关键词|key\s*words)\s*[*:：]/i.test(source.quote))
    })
  const sources = candidates.filter(source => source.document_id === item.document_id && !containsImage(source))
    .flatMap(source => {
      const preview = experimentBibliographyPreview(source, row, Boolean(fields))
      return preview ? [{ ...source, preview }] : []
    })
  selection.value = { ...emptySelection(), rowId: row.id, label: row.label, sources, sourceId: sources[0]?.evidence_id || '' }
  positionSource(true)
}

/** 只从该字段关联的证据生成预览，切换字段时替换整组出处。 */
function openFieldSource(item, row) {
  const curveId = view.value === 'curves' ? item.series_set_id : ''
  const figureNumber = view.value === 'curves' && row.parentField === 'source' && row.field === 'figure'
  if (figureNumber && activeFigure.value) return openFigureSource(activeFigure.value, true, item, row)
  if (row.modified) {
    row = { ...row, label: row.label + ' · 修改前为“' + experimentValue(row.value) + '”' }
    if (!row.binding) {
      selection.value = { ...emptySelection(), curveId, rowId: row.id, label: row.label, note: '修改前的值没有可定位的字段证据。' }
      positionSource(true)
      return
    }
  }
  if (view.value === 'document') {
    openBibliographySource(item, row)
    return
  }
  if (figureNumber && !row.binding) return openCurveSource(item)
  const classification = view.value === 'entities' && row.field === 'entity_class'
  const sourceMap = item.record_id ? reviewEvidence.value : canonicalEvidence.value
  if (row.binding) {
    const targets = experimentFieldEvidenceTargets(row)
    const sources = row.binding.evidence_ids.map(id => sourceMap.get(id)).filter(Boolean).map(source => {
      if (containsImage(source)) return source
      const position = row.binding.table_cells?.[source.evidence_id]
      const record = position ? { table_cells: { [source.evidence_id]: position } } : null
      return { ...source, preview: experimentEvidencePreview(source.quote, record, source.evidence_id, targets) }
    }).filter(source => !row.binding.table_cells?.[source.evidence_id] || source.preview?.matched)
    selection.value = {
      ...emptySelection(), curveId, rowId: row.id, label: row.label, sources, sourceId: sources[0]?.evidence_id || ''
    }
    positionSource(true)
    return
  }
  const targets = experimentFieldEvidenceTargets({ ...row, metric: row.metric || item.metric_id || row.field,
    value: classification ? [item.reported_name, item.display_formula, item.formula_ascii].filter(Boolean) : row.value })
  const checkedCells = checkedCellsFor(item, row)
  const linked = row.evidenceIds.map(id => sourceMap.get(id)).filter(source => source && checkedCells.get(source.evidence_id) !== null)
  const excerpts = linked.filter(source => !classification || !/^\s*[#*\s]*(?:关键词|key\s*words)\s*[*:：]/i.test(source.quote)).map(source => {
    if (containsImage(source)) return source
    const position = checkedCells.get(source.evidence_id)
    const record = position ? { result: experimentValue(row.value), table_cells: { [source.evidence_id]: position } }
      : item.record_id && row.field === 'result' ? item : null
    return { ...source, preview: experimentEvidencePreview(source.quote, record, source.evidence_id, targets) }
  }).filter(source => (source.preview && experimentPreviewMatches(source.preview)) ||
    item.series_set_id && ['x', 'y', 'x_axis_reported_in_figure'].includes(row.parentField) &&
      figureImages.value.has(figureRef(source)))
  const groups = /^series_set_ids?$/.test(row.field) ? figureGroups.value
    .filter(group => group.series_set_ids?.some(id => row.referenceIds.includes(id))).map(figureSource) : []
  const sources = [...groups, ...excerpts.filter(source => !groups.some(group => group.evidence_id === source.evidence_id))]
  const active = groups[0] || excerpts.find(tableSource) || excerpts[0]
  selection.value = { ...emptySelection(), curveId, rowId: row.id, label: row.label, sources, sourceId: active?.evidence_id || '',
    note: classification ? '该类别由结构化归类。以下原文提到该物质，可用来核对其用途。' : '' }
  positionSource(true)
}

function chooseSource(id) {
  selection.value.sourceId = id
  positionSource(false)
}

function positionSource(reveal) {
  if (sourcePane.value) sourcePane.value.scrollTop = 0
  if (reveal && window.matchMedia('(max-width: 760px)').matches) {
    nextTick(() => sourcePane.value?.scrollIntoView({ block: 'start' }))
  }
}

/** 原文高亮只滚动右栏，桌面上继续保留当前阅读位置。 */
function revealHighlight(content) {
  if (content !== activeSource.value?.preview?.content) return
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
  if (!props.canManage || savingParameters.value) return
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
  else selection.value = emptySelection()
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
.paper-sidebar nav .review-nav.is-active { font-weight: 600; }
.paper-sidebar nav .review-children button { padding-left: 26px; }
.paper-sidebar nav .review-children button:disabled { cursor: default; opacity: .6; }
.paper-content { display: grid; grid-template-columns: minmax(0, 1fr) minmax(235px, 31%); min-height: 0; min-width: 0; }
.paper-main, .paper-source { min-height: 0; min-width: 0; overflow: auto; padding: 15px; overflow-wrap: anywhere; }
.paper-source { border-left: 1px solid var(--gray-150); background: var(--gray-50); }
h2 { margin: 0 0 12px; font-size: 17px; }
h3 { margin: 0; font-size: 14px; }
.paper-source h2 { padding-bottom: 8px; border-bottom: 1px solid var(--gray-150); font-size: 14px; }
.paper-source h3 { margin-bottom: 6px; }
.paper-source figure { margin: 8px 0; }
.figure-warning { color: var(--color-warning-900); }
.figure-description { margin: 12px 0; white-space: pre-wrap; }
.figure-description .muted { display: block; }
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
.observation-picker { width: 100%; margin-bottom: 9px; }
.curve-source-trigger:hover, .curve-source-trigger[aria-pressed='true'] { text-decoration: underline; }
.curve-identifiers { display: block; margin-top: 4px; color: var(--color-text-secondary); font-size: 12px; font-weight: 400; }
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
  .paper-sidebar nav .review-children { display: contents; }
  .paper-sidebar nav .review-children button { padding-left: 12px; }
  .paper-content { display: block; }
  .paper-main, .paper-source { overflow: visible; padding: 12px; }
  .paper-source { border-top: 1px solid var(--gray-150); border-left: 0; }
  .mobile-return { display: block; margin-bottom: 6px; }
  .options button { min-height: 40px; }
}
</style>
