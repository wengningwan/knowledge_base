import { experimentLabel } from './experimentPresentation'

export const parameterPointer = (path) => path.map(key => '/' + String(key).replaceAll('~', '~0').replaceAll('/', '~1')).join('')
const referenceCollections = {
  entity: 'chemical_entities', species_entity: 'chemical_entities', numerator_entity: 'chemical_entities',
  denominator_entity: 'chemical_entities', preferential_component_entity: 'chemical_entities',
  material: 'material_identities', sample_batch: 'sample_batches', sample_state: 'sample_states',
  parent_state: 'sample_states', target_sample_state: 'sample_states', input_sample_state: 'sample_states',
  output_sample_state: 'sample_states', preparation_route: 'synthesis_routes', route: 'synthesis_routes',
  run: 'experiment_runs', input_run: 'experiment_runs', series_set: 'series_sets', observation: 'observations',
  supported_by_observation: 'observations', claim: 'mechanism_claims',
  input_intermediate: 'intermediates', output_intermediate: 'intermediates'
}
export const parameterReferenceCollection = key => /_ids?$/.test(key) ? referenceCollections[key.replace(/_ids?$/, '')] : undefined
export const isParameterReference = key => Boolean(parameterReferenceCollection(key))
export const hiddenParameterFields = new Set([
  'evidence_ids', 'assignment_evidence_ids', 'record_id', 'document_id', 'observation_id', 'claim_id', 'operation_id',
  'reagent_use_id', 'route_id', 'observation_ids', 'normalized_value', 'normalized_unit', 'unit_canonical',
  'field_evidence', 'field_sources', 'custom_parameters', 'source_cell', 'source_text', 'data_points',
  'pdf_page_to_printed_page', 'sequence', 'review_status', 'output_intermediate_id'
])
const units = ['unit_raw', 'reported_unit', 'unit']
const scalar = value => value == null || typeof value !== 'object'
const quantityParts = value => value && !scalar(value) && !Array.isArray(value)
  ? ['reported_value', 'value', 'minimum', 'maximum'].filter(key => value[key] != null && scalar(value[key]))
  : []
const identityKeys = {
  chemical_entities: 'entity_id', material_identities: 'material_id', sample_batches: 'sample_batch_id',
  sample_states: 'sample_state_id', experiment_runs: 'run_id', series_sets: 'series_set_id'
}

/** 把一条记录的现有值和自定义参数展开为可编辑的分组。 */
export function parameterDraft(value, collection, names, metadata) {
  const groups = []
  function visit(object, path, title) {
    const rows = []
    const childGroups = []
    const group = { path, title, rows }
    const partOfQuantityList = quantityParts(object).length > 0
    for (const [field, original] of Object.entries(object)) {
      if (hiddenParameterFields.has(field) || !path.length && field === identityKeys[collection]) continue
      if (partOfQuantityList && ['kind', 'raw_text'].includes(field)) continue
      if (original == null || original === '') continue
      const childPath = [...path, field]
      const key = parameterPointer(childPath)
      const name = metadata.labels?.[key] || names.get(field) || experimentLabel(field)
      if (isParameterReference(field) && ![original].flat().some(id => names.has(id))) continue
      if (Array.isArray(original) && !original.length) continue
      const parts = quantityParts(original)
      if (!scalar(original) && !(Array.isArray(original) && original.every(scalar)) && !parts.length) {
        if (Array.isArray(original)) {
          original.forEach((member, index) => {
            if (!scalar(member) && !Array.isArray(member)) {
              childGroups.push([member, [...childPath, String(index)], [title, name + ' ' + (index + 1)].filter(Boolean).join(' · ')])
            }
          })
        } else {
          childGroups.push([original, childPath, [title, name].filter(Boolean).join(' · ')])
        }
        continue
      }
      const unitKey = parts.length && units.find(part => Object.hasOwn(original, part))
      const input = parts.length ? parts.map(part => String(original[part]))
        : [Array.isArray(original) ? original.join('\n') : String(original)]
      rows.push({
        key, path: childPath, name, initialName: name, original, parts, unitKey, input,
        unit: unitKey ? original[unitKey] ?? '' : '', initialInput: [...input],
        reference: isParameterReference(field), selected: original, multiline: Array.isArray(original) || input[0].length > 80
      })
    }
    const custom = (metadata.custom || []).flatMap((item, index) => {
      if (parameterPointer(item.group) !== parameterPointer(path)) return []
      return [{ key: 'custom-' + index, name: item.name, input: [item.value], custom: true }]
    })
    rows.push(...custom)
    groups.push(group)
    for (const child of childGroups) visit(...child)
  }
  visit(value, [], '')
  return groups
}

/** 只提交用户改过的既有字段，原值类型和单位按模板保存。 */
export function parameterChanges(groups) {
  const fields = []
  const custom = []
  for (const group of groups) {
    for (const row of group.rows) {
      const label = row.name.trim()
      if (row.custom) {
        if (row.removed) continue
        const value = row.input[0].trim()
        if (!label && !value) continue
        if (!label || !value) throw new Error('请填写新增参数的名称和内容')
        custom.push({ group: group.path, name: label, value })
        continue
      }
      if (row.removed) {
        fields.push({ path: row.path, remove: true })
        continue
      }
      if (!label) throw new Error('请填写参数名称')
      const change = { path: row.path }
      if (label !== row.initialName) change.label = label
      if (row.reference) {
        if (JSON.stringify(row.selected) !== JSON.stringify(row.original)) change.value = row.selected ?? null
      } else if (row.input.some((item, index) => item !== row.initialInput[index]) ||
                 row.unitKey && row.unit !== (row.original[row.unitKey] ?? '')) {
        if (row.input.every(item => !item.trim())) {
          change.remove = true
        } else if (row.parts.length) {
          const value = { ...row.original }
          row.parts.forEach((key, index) => { value[key] = castParameter(row.input[index], row.original[key]) })
          if (row.unitKey) value[row.unitKey] = row.unit.trim() || null
          const operator = { approx: '≈', gt: '>', ge: '≥', lt: '<', le: '≤', eq: '' }[value.operator] ?? value.operator ?? ''
          value.raw_text = [operator + row.parts.map(key => value[key]).join('–'), row.unit.trim()].filter(Boolean).join(' ')
          delete value.normalized_value
          delete value.normalized_unit
          delete value.unit_canonical
          change.value = value
        } else if (Array.isArray(row.original)) {
          change.value = row.input[0].split('\n').map(item => item.trim()).filter(Boolean)
            .map(item => castParameter(item, row.original[0]))
        } else {
          change.value = castParameter(row.input[0], row.original)
        }
      }
      if (Object.keys(change).length > 1) fields.push(change)
    }
  }
  return { fields, custom }
}

/** 编辑过程中使用字段原来的取值和绑定定位原文。 */
export function parameterSource(value, bindings, row, metadata, names, id) {
  const { path, key, name: label } = row
  const modified = Object.hasOwn(metadata.original_values || {}, key)
  const preview = modified ? metadata.original_values[key] : row.original
  let object = value
  let localPath = []
  let evidenceIds = object.evidence_ids || []
  for (const part of path) {
    if (object.field_evidence) {
      bindings = object.field_evidence
      localPath = []
    }
    evidenceIds = object.evidence_ids || evidenceIds
    localPath.push(part)
    object = object[part]
  }
  const field = path.at(-1)
  const binding = modified ? metadata.original_evidence?.[key] : bindings?.[parameterPointer(localPath)]
  const referenceIds = isParameterReference(field) ? [preview].flat() : []
  return {
    id, field, parentField: path.at(-2), label, metric: field === 'value' ? value.metric_id : field,
    value: referenceIds.length ? referenceIds.map(id => names.get(id)).filter(Boolean) : preview,
    evidenceIds: binding?.evidence_ids || object?.evidence_ids || evidenceIds,
    referenceIds, binding, modified
  }
}

function castParameter(input, previous) {
  const value = input.trim()
  if (typeof previous === 'boolean') return value === 'true'
  if (typeof previous !== 'number') return value
  if (!value || !Number.isFinite(Number(value))) throw new Error('请输入有效的数值')
  return Number(value)
}
