<template>
  <div v-if="quantity">
    <ExperimentText :text="quantity" :formula="formulaField" />
    <details v-if="converted" class="conversion">
      <summary>查看文件中的换算值</summary>
      <ExperimentText :text="converted" />
    </details>
    <ExperimentStructureFields v-if="Object.keys(quantityContext).length" :value="quantityContext" :names="names" />
  </div>
  <ul v-else-if="list.length" class="paper-values">
    <li v-for="(item, index) in list" :key="index">
      <ExperimentStructureFields :value="item" :names="names" :field="field" />
    </li>
  </ul>
  <dl v-else-if="pairs.length" class="paper-facts">
    <template v-for="[key, item] in pairs" :key="key">
      <dt>{{ names.get(key) || experimentLabel(key) }}</dt>
      <dd><ExperimentStructureFields :value="item" :names="names" :field="key" /></dd>
    </template>
  </dl>
  <span v-else-if="text && field === 'doi'">{{ text }}</span>
  <ExperimentText v-else-if="text" :text="text" :formula="formulaField" />
</template>

<script setup>
import { computed } from 'vue'
import { experimentLabel, experimentUnit, experimentValue } from '@/utils/experimentPresentation'
import ExperimentText from './ExperimentText.vue'

const props = defineProps({
  value: { default: null },
  field: { type: String, default: '' },
  names: { type: Map, required: true }
})
const formulaField = computed(() => /(?:equation|expression|公式|方程|表达式)/i.test(props.field))
const internal = new Set(['evidence_ids', 'record_id', 'document_id', 'observation_id', 'claim_id', 'operation_id',
  'reagent_use_id', 'route_id', 'observation_ids', 'normalized_value', 'normalized_unit', 'unit_canonical'])
const quantityFields = new Set(['kind', 'value', 'reported_value', 'raw_text', 'operator', 'unit',
  'unit_raw', 'reported_unit', 'minimum', 'maximum', 'minimum_inclusive', 'maximum_inclusive'])
const categories = new Set(['article_type', 'provenance_scope', 'extraction_origin', 'entity_class', 'material_class',
  'state', 'operation_type', 'role', 'run_type', 'technique', 'series_kind', 'data_availability', 'axis_consistency_status',
  'observation_type', 'metric_id', 'claim_type', 'causal_strength', 'status', 'data_origin', 'kind', 'basis', 'range_semantics',
  'composition_basis', 'normalization_status'])
const isReference = key => key.endsWith('_id') && key !== 'metric_id' || key.endsWith('_ids')
const object = computed(() => props.value && typeof props.value === 'object' && !Array.isArray(props.value) ? props.value : null)
const quantity = computed(() => {
  const value = object.value
  if (!value || !(value.value != null || value.reported_value != null ||
    value.minimum != null && value.maximum != null || value.raw_text != null)) return ''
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
  ? props.value.filter(item => visible(item, props.field)) : [])
const pairs = computed(() => object.value ? Object.entries(object.value).filter(([key, value]) =>
  !internal.has(key) && visible(value, key)) : [])
const text = computed(() => Array.isArray(props.value) ? props.value.filter(item => visible(item, props.field))
  .map(item => wording(item, props.field)).join('、') :
  visible(props.value, props.field) && !object.value ? wording(props.value, props.field) : '')
</script>

<style scoped lang="less">
.paper-facts { display: grid; grid-template-columns: minmax(90px, 145px) minmax(0, 1fr); margin: 0; }
.paper-facts > dt, .paper-facts > dd { margin: 0; padding: 6px 0; border-bottom: 1px solid var(--gray-150); overflow-wrap: anywhere; }
.paper-facts > dt { padding-right: 12px; color: var(--color-text-secondary); }
.paper-facts .paper-facts { grid-template-columns: minmax(80px, 125px) minmax(0, 1fr); }
.paper-facts .paper-facts > dt, .paper-facts .paper-facts > dd { padding-block: 3px; }
.paper-facts .paper-facts > dt:last-of-type, .paper-facts .paper-facts > dd:last-child { border: 0; }
.paper-values { margin: 0; padding-left: 16px; }
.paper-values > li + li { margin-top: 7px; }
.conversion { margin-top: 3px; font-size: 12px; color: var(--color-text-secondary); }
summary { cursor: pointer; }
</style>
