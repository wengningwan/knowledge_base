<template>
  <header class="parameter-heading">
    <h3><slot name="title">{{ title }}</slot></h3>
    <a-button v-if="canManage && !draft" size="small" :disabled="busy" @click="start">编辑</a-button>
  </header>
  <template v-if="!draft">
    <slot name="preview" />
    <ExperimentStructureFields :value="value" :names="names" :active-row="activeRow" :bindings="bindings"
      :parameters="metadata" @source="emit('source', $event)" />
  </template>
  <form v-else ref="form" class="parameter-form" @submit.prevent="save">
    <section v-for="(group, index) in draft.groups" :key="index" class="parameter-group">
      <h4>{{ group.title || '基本信息' }}</h4>
      <div v-if="group.rows.length" class="parameter-columns" aria-hidden="true"><span>参数名称</span><span>参数内容</span></div>
      <div v-for="row in group.rows" :key="row.key" class="parameter-row"
        :class="{ 'is-removed': row.removed, 'is-selected': activeRow === rowId(row) }"
        @focusin="showSource(row)" @click="showSource(row)">
        <template v-if="row.removed">
          <span>{{ row.name }}</span><span>{{ removedText(row) }}</span>
          <button type="button" class="parameter-link" :disabled="busy" @click="row.removed = false">撤销</button>
        </template>
        <template v-else>
          <a-input v-model:value="row.name" :disabled="busy" :maxlength="180" aria-label="参数名称" placeholder="参数名称" />
          <a-select v-if="row.reference" v-model:value="row.selected" :disabled="busy"
            :options="referenceOptions(row)" :mode="Array.isArray(row.original) ? 'multiple' : undefined"
            show-search option-filter-prop="label" aria-label="参数内容" />
          <a-select v-else-if="typeof row.original === 'boolean'" v-model:value="row.input[0]" :disabled="busy"
            :options="booleanOptions" aria-label="参数内容" />
          <div v-else-if="row.parts?.length" class="quantity-inputs">
            <a-input v-for="(part, partIndex) in row.parts" :key="part" v-model:value="row.input[partIndex]"
              :disabled="busy" :aria-label="row.parts.length > 1 ? boundLabels[partIndex] : '参数内容'" />
            <a-input v-if="row.unitKey" v-model:value="row.unit" class="unit-input" :disabled="busy" aria-label="单位" placeholder="单位" />
          </div>
          <a-textarea v-else-if="row.multiline || row.custom" v-model:value="row.input[0]"
            :disabled="busy" :auto-size="{ minRows: 1, maxRows: 5 }" aria-label="参数内容" placeholder="参数内容" />
          <a-input v-else v-model:value="row.input[0]" :disabled="busy" aria-label="参数内容" placeholder="参数内容" />
          <button type="button" class="parameter-link delete-parameter" :disabled="busy"
            :aria-label="'删除' + row.name" @click.stop="remove(row)">删除</button>
        </template>
      </div>
      <button type="button" class="parameter-link add-parameter" :disabled="busy" @click="add(group, index)">＋ 新增参数</button>
    </section>
    <footer class="parameter-actions">
      <span v-if="draft.error" class="parameter-error" role="alert">{{ draft.error }}</span>
      <a-button size="small" :disabled="busy" @click="cancel">取消</a-button>
      <a-button type="primary" size="small" html-type="submit" :loading="busy">保存修改</a-button>
    </footer>
  </form>
</template>

<script setup>
import { computed, nextTick, ref } from 'vue'
import { experimentValue } from '@/utils/experimentPresentation'
import { parameterChanges, parameterDraft, parameterReferenceCollection, parameterSource } from '@/utils/paperParameters'
import ExperimentStructureFields from './ExperimentStructureFields.vue'

const props = defineProps({
  title: { type: String, required: true },
  value: { type: Object, required: true },
  collection: { type: String, required: true },
  recordId: { type: String, required: true },
  names: { type: Map, required: true },
  referenceChoices: { type: Object, required: true },
  activeRow: { type: String, default: '' },
  bindings: { type: Object, default: null },
  metadata: { type: Object, default: () => ({}) },
  drafts: { type: Map, required: true },
  canManage: { type: Boolean, default: false },
  busy: { type: Boolean, default: false },
  reviewVersion: { type: Number, required: true },
  saveParameters: { type: Function, required: true }
})
const emit = defineEmits(['source', 'clear-source'])
const key = computed(() => props.collection + '/' + props.recordId)
const draft = computed(() => props.canManage ? props.drafts.get(key.value) : null)
const form = ref(null)
const booleanOptions = [{ value: 'true', label: '是' }, { value: 'false', label: '否' }]
const boundLabels = ['最小值', '最大值']
const rowId = (row) => 'parameter:' + key.value + ':' + row.key

/** 草稿以记录编号为归属，切换栏目时由工作台保留。 */
function start() {
  const groups = parameterDraft(props.value, props.collection, props.names, props.metadata)
  for (const group of groups) {
    for (const row of group.rows) {
      if (row.custom) continue
      row.source = parameterSource(props.value, props.bindings, row.path, row.preview, props.names, row.name, rowId(row))
    }
  }
  props.drafts.set(key.value, { groups, error: '', nextRow: 0, reviewVersion: props.reviewVersion })
  emit('clear-source')
}

function cancel() {
  props.drafts.delete(key.value)
  emit('clear-source')
}

async function add(group, index) {
  const row = { key: 'new-' + (++draft.value.nextRow), name: '', input: [''], custom: true }
  group.rows.push(row)
  await nextTick()
  form.value?.querySelectorAll('.parameter-group')[index]?.querySelector('.parameter-row:last-of-type input')?.focus()
}

function remove(row) {
  row.removed = true
  if (props.activeRow === rowId(row)) emit('clear-source')
}

/** 已绑定的原文使用进入编辑前的原值定位。 */
function showSource(row) {
  if (row.removed || props.activeRow === rowId(row)) return
  const label = row.name || row.initialName || '新增参数'
  emit('source', row.custom ? {
    id: rowId(row), label, field: '', value: '', evidenceIds: [], referenceIds: []
  } : { ...row.source, label })
}

function referenceOptions(row) {
  return (props.referenceChoices[parameterReferenceCollection(row.path.at(-1))] || [])
    .map(value => ({ value, label: props.names.get(value) }))
}

function removedText(row) {
  return row.reference ? [row.original].flat().map(id => props.names.get(id)).filter(Boolean).join('、') :
    row.parts?.length ? experimentValue(row.original) : row.input[0]
}

async function save() {
  if (props.busy) return
  const current = draft.value
  const draftKey = key.value
  current.error = ''
  try {
    const changes = parameterChanges(current.groups)
    if (await props.saveParameters({
      collection: props.collection, record_id: props.recordId, review_version: current.reviewVersion, ...changes
    })) {
      props.drafts.delete(draftKey)
      emit('clear-source')
    }
  } catch (error) {
    current.error = error.message || '保存失败，请重试。'
  }
}
</script>

<style scoped lang="less">
.parameter-heading { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 9px 0; }
.parameter-heading h3 { margin: 0; font-size: 14px; }
.parameter-heading button { flex: none; }
.parameter-group { margin-bottom: 12px; border: 1px solid var(--gray-150); border-radius: 5px; }
.parameter-group h4 { margin: 0; padding: 8px 10px; background: var(--gray-50); font-size: 13px; }
.parameter-columns, .parameter-row { display: grid; grid-template-columns: minmax(100px, 28%) minmax(0, 1fr) auto;
  align-items: start; gap: 7px; padding: 5px 9px; }
.parameter-columns { color: var(--color-text-secondary); font-size: 12px; }
.parameter-row { border-top: 1px solid var(--gray-150); }
.parameter-row.is-selected { background: var(--main-50); }
.parameter-row.is-removed { color: var(--color-text-secondary); }
.parameter-row.is-removed > span { text-decoration: line-through; overflow-wrap: anywhere; align-self: center; }
.parameter-link { padding: 5px 4px; border: 0; background: none; color: var(--main-color); cursor: pointer; white-space: nowrap; }
.parameter-link:hover { text-decoration: underline; }
.parameter-link:disabled { opacity: .6; cursor: default; }
.delete-parameter, .parameter-error { color: var(--color-error-600, #a43131); }
.add-parameter { margin: 3px 6px; }
.quantity-inputs { display: flex; gap: 5px; min-width: 0; }
.quantity-inputs .unit-input { max-width: 100px; }
.parameter-actions { position: sticky; bottom: 0; z-index: 1; display: flex; justify-content: flex-end; align-items: center;
  gap: 8px; padding: 8px 0; background: var(--gray-0); border-top: 1px solid var(--gray-150); }
.parameter-error { margin-right: auto; font-size: 12px; }
</style>
