<template>
  <div v-if="quantity">
    <ExperimentText :text="quantity" :formula="formulaField" />
    <details v-if="converted" class="conversion">
      <summary>查看文件中的换算值</summary>
      <ExperimentText :text="converted" />
    </details>
    <ExperimentStructureFields v-if="Object.keys(quantityContext).length" :value="quantityContext" :names="names"
      :active-row="activeRow" :evidence-ids="scopeIds" :bindings="fieldBindings" :path="fieldPath"
      :parameters="parameters" :record-path="recordPath" @source="emit('source', $event)" />
  </div>
  <ul v-else-if="list.length" class="paper-values">
    <li v-for="[item, index] in list" :key="index">
      <button v-if="bindingAt(index)" class="list-source" type="button" :aria-pressed="activeRow === rowId(index)"
        @click="selectRow(index, item)">{{ rowLabel(field) }} {{ index + 1 }}</button>
      <ExperimentStructureFields :value="item" :names="names" :field="field"
        :active-row="activeRow" :evidence-ids="scopeIds" :bindings="fieldBindings" :path="childPath(index)"
        :parameters="parameters" :record-path="[...recordPath, String(index)]" @source="emit('source', $event)" />
    </li>
  </ul>
  <dl v-else-if="pairs.length || customRows.length" class="paper-facts">
    <div v-for="[key, item] in pairs" :key="key" class="fact-row"
      :class="{ 'has-source': isLinkedRow(key, item), 'is-selected': activeRow === rowId(key) }" @click="clickRow($event, key, item)">
      <dt>
        <button v-if="isLinkedRow(key, item)" type="button" :aria-pressed="activeRow === rowId(key)" @click.stop="selectRow(key, item)">{{ rowLabel(key) }}</button>
        <template v-else>{{ rowLabel(key) }}</template>
      </dt>
      <dd>
        <ExperimentStructureFields :value="item" :names="names" :field="key"
          :active-row="activeRow" :evidence-ids="scopeIds" :bindings="fieldBindings" :path="childPath(key)"
          :parameters="parameters" :record-path="[...recordPath, key]" @source="emit('source', $event)" />
      </dd>
    </div>
    <div v-for="(item, index) in customRows" :key="'custom-' + index" class="fact-row">
      <dt>{{ item.name }}</dt>
      <dd><ExperimentText :text="item.value" /></dd>
    </div>
  </dl>
  <span v-else-if="text && field === 'doi'">{{ text }}</span>
  <ExperimentText v-else-if="text" :text="text" :formula="formulaField" />
</template>

<script setup>
import { computed, useId } from 'vue'
import { experimentLabel, experimentUnit, experimentValue } from '@/utils/experimentPresentation'
import { isParameterReference, parameterPointer } from '@/utils/paperParameters'
import ExperimentText from './ExperimentText.vue'

const props = defineProps({
  value: { default: null },
  field: { type: String, default: '' },
  names: { type: Map, required: true },
  activeRow: { type: String, default: '' },
  evidenceIds: { type: Array, default: () => [] },
  bindings: { type: Object, default: null },
  path: { type: String, default: '' },
  parameters: { type: Object, default: null },
  recordPath: { type: Array, default: () => [] }
})
const emit = defineEmits(['source'])
const scope = useId()
const formulaField = computed(() => /(?:equation|expression|公式|方程|表达式)/i.test(props.field))
const internal = new Set(['evidence_ids', 'record_id', 'document_id', 'observation_id', 'claim_id', 'operation_id',
  'reagent_use_id', 'route_id', 'observation_ids', 'normalized_value', 'normalized_unit', 'unit_canonical',
  'field_evidence', 'evidence_id', 'assignment_evidence_ids', 'source_cell', 'source_text'])
const quantityFields = new Set(['kind', 'value', 'reported_value', 'raw_text', 'operator', 'unit',
  'unit_raw', 'reported_unit', 'minimum', 'maximum', 'minimum_inclusive', 'maximum_inclusive'])
const categories = new Set(['article_type', 'provenance_scope', 'extraction_origin', 'entity_class', 'material_class',
  'state', 'operation_type', 'role', 'run_type', 'technique', 'series_kind', 'data_availability', 'axis_consistency_status',
  'observation_type', 'metric_id', 'claim_type', 'causal_strength', 'status', 'data_origin', 'kind', 'basis', 'range_semantics',
  'composition_basis', 'normalization_status'])
const isReference = isParameterReference
const object = computed(() => props.value && typeof props.value === 'object' && !Array.isArray(props.value) ? props.value : null)
const scopeIds = computed(() => object.value?.evidence_ids || props.evidenceIds)
const fieldBindings = computed(() => object.value?.field_evidence || props.bindings)
const fieldPath = computed(() => object.value?.field_evidence ? '' : props.path)
const childPath = key => fieldPath.value + '/' + String(key).replaceAll('~', '~0').replaceAll('/', '~1')
const rowId = key => scope + ':' + key
const recordPointer = key => parameterPointer([...props.recordPath, key])
const bindingAt = key => props.parameters?.original_evidence?.[recordPointer(key)] || fieldBindings.value?.[childPath(key)]
const hasCustomAt = key => props.parameters?.custom?.some(item => {
  const group = parameterPointer(item.group)
  const row = recordPointer(key)
  return group === row || group.startsWith(row + '/')
})
const rowLabel = key => props.parameters?.labels?.[recordPointer(key)] || props.names.get(key) || experimentLabel(key)
const isQuantity = value => value && (typeof value.value === 'number' || typeof value.value === 'string' || value.reported_value != null ||
  value.minimum != null && value.maximum != null || value.raw_text != null)
const quantity = computed(() => {
  const value = object.value
  if (!isQuantity(value)) return ''
  const unit = value.unit_raw ?? value.reported_unit ?? value.unit ?? (value.normalized_value == null ? value.unit_canonical : null)
  const reported = experimentValue(value)
  return value.raw_text && unit && /^[-+−<>~≤≥≈\d.eE\s]+$/.test(value.raw_text) ? reported + ' ' + experimentUnit(unit) : reported
})
const converted = computed(() => {
  const value = object.value
  const unit = value?.normalized_unit || value?.unit_canonical
  const numbers = value?.normalized_value
  if (numbers == null || !unit) return ''
  if (typeof numbers === 'number') return experimentValue({ value: numbers, unit, operator: value.operator })
  return numbers.minimum != null && numbers.maximum != null ? experimentValue({ ...numbers, unit }) : ''
})
const quantityContext = computed(() => Object.fromEntries(pairs.value.filter(([key]) => !quantityFields.has(key))))

/** 标量、带量值的对象和简单列表各自对应一行。 */
function isLinkedRow(key, value) {
  if (props.field === 'source' && key === 'figure') return true
  if (fieldBindings.value) return Boolean(bindingAt(key))
  if (Array.isArray(value)) return value.every(item => item == null || typeof item !== 'object')
  return typeof value !== 'object' || isQuantity(value)
}

/** 本行的证据优先于上层，关联编号按页面所显示的名称定位。 */
function selectRow(field, value) {
  const key = typeof field === 'number' ? props.field : field
  const originals = props.parameters?.original_values || {}
  const modified = Object.hasOwn(originals, recordPointer(field))
  const original = modified ? originals[recordPointer(field)] : value
  const referenceIds = isReference(key) ? [original].flat() : []
  const binding = bindingAt(field)
  emit('source', {
    id: rowId(field), field: key, parentField: props.field, label: rowLabel(key),
    metric: key === 'value' ? props.parameters?.original_values?.[recordPointer('metric_id')] ?? object.value?.metric_id : key,
    value: referenceIds.length ? referenceIds.map(id => props.names.get(id)).filter(Boolean) : original,
    evidenceIds: binding?.evidence_ids || value?.evidence_ids || scopeIds.value,
    binding, modified,
    referenceIds
  })
}

function clickRow(event, field, value) {
  if (isLinkedRow(field, value) && event.target.closest('.fact-row') === event.currentTarget && !event.target.closest('button, a, summary')) selectRow(field, value)
}

/** 只呈现有值的字段，引用使用同一修订的记录名称。 */
function visible(value, key = '') {
  if (value == null) return false
  if (typeof value === 'string') return Boolean(isReference(key) ? props.names.get(value) : value.trim())
  if (Array.isArray(value)) return value.some(item => visible(item, key))
  if (typeof value === 'object') return Object.entries(value).some(([name, item]) => !internal.has(name) && visible(item, name))
  return true
}

function wording(value, key) {
  if (isReference(key)) return props.names.get(value) || ''
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number' && key.endsWith('_percent')) return value + '%'
  return categories.has(key) ? experimentLabel(value) : String(value)
}

const list = computed(() => Array.isArray(props.value) && props.value.some(item => typeof item === 'object' && item !== null)
  ? props.value.map((item, index) => [item, index]).filter(([item, index]) => visible(item, props.field) || hasCustomAt(index)) : [])
const pairs = computed(() => object.value ? Object.entries(object.value).filter(([key, value]) =>
  !internal.has(key) && (visible(value, key) || hasCustomAt(key))) : [])
const customRows = computed(() => (props.parameters?.custom || []).filter(item =>
  parameterPointer(item.group) === parameterPointer(props.recordPath)))
const text = computed(() => Array.isArray(props.value) ? props.value.filter(item => visible(item, props.field))
  .map(item => wording(item, props.field)).join('、') :
  visible(props.value, props.field) && !object.value ? wording(props.value, props.field) : '')
</script>

<style scoped lang="less">
.paper-facts { --fact-columns: minmax(90px, 145px) minmax(0, 1fr); margin: 0; }
.fact-row { display: grid; grid-template-columns: var(--fact-columns); border-bottom: 1px solid var(--gray-150); }
.fact-row > dt, .fact-row > dd { margin: 0; padding: 6px 0; overflow-wrap: anywhere; }
.fact-row > dt { padding-right: 12px; color: var(--color-text-secondary); }
.fact-row > dt > button { padding: 0; border: 0; background: none; color: inherit; text-align: left; cursor: pointer; }
.fact-row.has-source { cursor: pointer; }
.fact-row.has-source:hover { background: var(--gray-50); }
.fact-row.is-selected, .fact-row.is-selected:hover { background: var(--main-50); }
.fact-row.is-selected > dt { color: var(--main-color); }
.paper-facts .paper-facts { --fact-columns: minmax(80px, 125px) minmax(0, 1fr); }
.paper-facts .paper-facts > .fact-row > dt, .paper-facts .paper-facts > .fact-row > dd { padding-block: 3px; }
.paper-facts .paper-facts > .fact-row:last-child { border-bottom: 0; }
.paper-values { margin: 0; padding-left: 16px; }
.paper-values > li + li { margin-top: 7px; }
.list-source { padding: 0; border: 0; background: none; color: var(--color-text-secondary); text-align: left; cursor: pointer; }
.list-source:hover, .list-source[aria-pressed='true'] { color: var(--main-color); }
.conversion { margin-top: 3px; font-size: 12px; color: var(--color-text-secondary); }
summary { cursor: pointer; }
</style>
