<template>
  <a-modal
    :open="open"
    title="重新结构化"
    :confirm-loading="submitting"
    :mask-closable="!submitting"
    width="560px"
    @cancel="close"
    @ok="submit"
  >
    <div class="restructure-field">
      <div class="restructure-label">结构化模型</div>
      <ModelSelectorComponent
        :model_spec="modelSpec"
        model-type="chat"
        placeholder="选择本次结构化使用的对话模型"
        @select-model="modelSpec = $event"
      />
      <p class="restructure-hint">将从头提取全部实验。如需保留失败任务的进度，请在实验卡片面板选择继续结构化。</p>
    </div>
    <a-alert v-if="submitError" type="error" show-icon :message="submitError" />
  </a-modal>
</template>

<script setup>
import { ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import ModelSelectorComponent from '@/components/ModelSelectorComponent.vue'
import { documentApi } from '@/apis/knowledge_api'

const props = defineProps({
  open: { type: Boolean, default: false },
  kbId: { type: [String, Number], required: true },
  fileId: { type: [String, Number], default: null },
  sourceSha256: { type: String, default: '' },
  prefillModel: { type: String, default: '' }
})

const emit = defineEmits(['update:open', 'submitted'])

const modelSpec = ref('')
const submitting = ref(false)
const submitError = ref('')

/** 每次打开时按最近一次使用的模型重置预填，关闭不残留错误态。 */
watch(
  () => props.open,
  (opened) => {
    if (opened) {
      modelSpec.value = props.prefillModel || ''
      submitError.value = ''
    }
  }
)

const close = () => {
  if (submitting.value) return
  emit('update:open', false)
}

const submit = async () => {
  if (submitting.value) return
  const model = (modelSpec.value || '').trim()
  if (!model) {
    submitError.value = '请选择用于本次结构化的模型'
    return
  }
  if (!props.sourceSha256) {
    submitError.value = '正文读取失败，请刷新后重试'
    return
  }
  submitting.value = true
  submitError.value = ''
  try {
    await documentApi.restructureExperimentCards(props.kbId, props.fileId, {
      source_sha256: props.sourceSha256,
      model_spec: model
    })
    message.success('结构化任务已提交，可在任务中心或实验卡片面板查看进度')
    emit('update:open', false)
    emit('submitted')
  } catch (cause) {
    submitError.value = cause.message || '提交失败，请重试'
  } finally {
    submitting.value = false
  }
}
</script>

<style scoped lang="less">
.restructure-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 16px;
}

.restructure-label {
  font-weight: 600;
}

.restructure-hint {
  margin: 0;
  font-size: 12px;
}
</style>
