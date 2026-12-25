<template>
  <div class="default-model-settings-section">
    <div class="section-title">对话与生成</div>
    <div class="settings-panel">
      <div class="setting-row two-cols">
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('default_model', '默认对话模型') }}</div>
          <ModelSelectorComponent
            :model_spec="configStore.config?.default_model"
            placeholder="请选择默认模型"
            @select-model="saveRequiredModel('default_model', $event)"
          />
          <a-alert
            v-if="isUnavailable('default_model')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">必须选择</span>无显式选择的对话、Agent 运行与入库等生成调用均使用此模型；留空时系统回落到内置默认值，此入口不提供清空。
          </p>
        </div>
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('fast_model', '快速响应模型') }}</div>
          <ModelSelectorComponent
            :model_spec="configStore.config?.fast_model"
            placeholder="请选择模型"
            @select-model="saveRequiredModel('fast_model', $event)"
          />
          <a-alert
            v-if="isUnavailable('fast_model')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">必须选择</span>会话标题生成等轻量调用优先使用；留空时系统回落到内置默认值，此入口不提供清空。
          </p>
        </div>
      </div>
    </div>

    <div class="section-title">检索与嵌入</div>
    <div class="settings-panel">
      <div class="setting-row two-cols">
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('embed_model', '默认 Embedding 模型') }}</div>
          <EmbeddingModelSelector
            :value="configStore.config?.embed_model"
            @change="saveRequiredModel('embed_model', $event)"
          />
          <a-alert
            v-if="isUnavailable('embed_model')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">必须选择</span>新建知识库将预填此值作为向量化模型；已建知识库固定创建时的模型，不受此处影响。
          </p>
        </div>
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('reranker', '默认 Re-Ranker 模型') }}</div>
          <RerankModelSelector
            :value="configStore.config?.reranker"
            @change="saveRequiredModel('reranker', $event)"
          />
          <a-alert
            v-if="isUnavailable('reranker')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">必须选择</span>启用重排序的知识库未显式指定重排序模型时，检索实时回落到此模型（检索配置面板显示为「沿用系统默认」）；已显式设置的库不受影响。
          </p>
        </div>
      </div>
    </div>

    <div class="section-title">知识库</div>
    <div class="settings-panel">
      <div class="setting-row two-cols">
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('default_ingestion_model', '默认结构化模型') }}</div>
          <ModelSelectorComponent
            :model_spec="configStore.config?.default_ingestion_model"
            clearable
            placeholder="未设置：知识库结构化任务回落时不提供兜底"
            @select-model="configStore.setConfigValue('default_ingestion_model', $event)"
          />
          <a-alert
            v-if="isUnavailable('default_ingestion_model')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">清空=不启用回落</span>未单独设置结构化模型的知识库，实验卡片结构化任务将实时使用此模型，已显式设置的库不受影响。清空则结构化任务回落时无兜底，此类库需在库详情「配置 → 基础信息」中自行选择。
          </p>
        </div>
        <div class="col-item">
          <div class="setting-label">{{ itemLabel('default_graph_extraction_model', '默认图谱抽取模型') }}</div>
          <ModelSelectorComponent
            :model_spec="configStore.config?.default_graph_extraction_model"
            clearable
            placeholder="未设置：图谱配置需自行选择模型"
            @select-model="configStore.setConfigValue('default_graph_extraction_model', $event)"
          />
          <a-alert
            v-if="isUnavailable('default_graph_extraction_model')"
            class="unavailable-alert"
            type="warning"
            show-icon
            message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
          />
          <p class="field-desc">
            <span class="field-tag">清空=不启用回落</span>图谱构建配置未单独指定模型的知识库，抽取时自动使用此模型；已配置的库不受影响。清空则不提供兜底，此类库需在图谱构建配置中自行选择。
          </p>
        </div>
      </div>
    </div>

    <div class="section-title">文档处理</div>
    <div class="settings-panel doc-panel">
      <div class="doc-section">
        <div class="setting-label">{{ itemLabel('default_ocr_engine', '默认 OCR 解析引擎') }}</div>
        <OCRSelector
          :model-value="configStore.config?.default_ocr_engine"
          include-disable
          @update:model-value="configStore.setConfigValue('default_ocr_engine', $event)"
        />
        <p class="field-desc">上传与解析弹窗未指定引擎时的默认值；选择禁用即不启用 OCR，按原方式解析。</p>
      </div>

      <div class="doc-section">
        <div class="setting-row two-cols">
          <div class="col-item">
            <div class="setting-label">{{ itemLabel('default_image_analysis_model', '默认插图解析模型') }}</div>
            <ModelSelectorComponent
              :model_spec="configStore.config?.default_image_analysis_model"
              clearable
              placeholder="请选择支持图像输入的模型"
              @select-model="configStore.setConfigValue('default_image_analysis_model', $event)"
            />
            <a-alert
              v-if="isUnavailable('default_image_analysis_model')"
              class="unavailable-alert"
              type="warning"
              show-icon
              message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
            />
            <p class="field-desc">各引擎解析 PDF 时可单独分析插图；留空保留原图，不生成图片说明。</p>
          </div>
          <div class="col-item">
            <div class="setting-label">{{ itemLabel('default_document_review_model', '默认正文校对模型') }}</div>
            <ModelSelectorComponent
              :model_spec="configStore.config?.default_document_review_model"
              clearable
              placeholder="未选择：不启用模型校对"
              @select-model="configStore.setConfigValue('default_document_review_model', $event)"
            />
            <a-alert
              v-if="isUnavailable('default_document_review_model')"
              class="unavailable-alert"
              type="warning"
              show-icon
              message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
            />
            <p class="field-desc">OXR PDF 正文校对使用此模型，可与插图模型相同；留空不启用模型校对。</p>
          </div>
        </div>
      </div>

      <div class="doc-section">
        <div class="setting-label">{{ itemLabel('default_pdf_parse_mode', '默认 PDF 识别方式') }}</div>
        <a-radio-group
          :value="configStore.config?.default_pdf_parse_mode === 'ocr' ? 'ocr' : 'model'"
          @change="configStore.setConfigValue('default_pdf_parse_mode', $event.target.value)"
        >
          <a-radio-button value="ocr">OCR识别</a-radio-button>
          <a-radio-button value="model">模型识别</a-radio-button>
        </a-radio-group>
        <p class="field-desc">添加文件与解析弹窗未指定识别方式时的默认值；选模型识别时请同时配置下方默认文档识别模型。</p>
      </div>

      <div class="doc-section">
        <div class="setting-label">{{ itemLabel('default_document_recognition_model', '默认文档识别模型') }}</div>
        <ModelSelectorComponent
          :model_spec="configStore.config?.default_document_recognition_model"
          clearable
          placeholder="未选择：模型识别模式需每次手动选择"
          @select-model="configStore.setConfigValue('default_document_recognition_model', $event)"
        />
        <a-alert
          v-if="isUnavailable('default_document_recognition_model')"
          class="unavailable-alert"
          type="warning"
          show-icon
          message="当前模型不在可用列表，请重新选择（可能是供应商已停用或模型未启用）"
        />
        <p class="field-desc">「模型识别」解析方式未单独选择识别模型时，实时使用此视觉模型；留空则每次需在上传弹窗中手动选择。</p>
      </div>

      <div class="doc-section">
        <div class="settings-switch-row">
          <div class="setting-label">
            {{ itemLabel('default_document_review_vision_final_authority', '正文校对视觉终裁与自动处置') }}
          </div>
          <a-switch
            :checked="Boolean(configStore.config?.default_document_review_vision_final_authority)"
            checked-children="自动应用"
            un-checked-children="人工确认"
            @change="configStore.setConfigValue('default_document_review_vision_final_authority', $event)"
          />
        </div>
        <p class="field-desc">
          仅对 OXR 校对生效：程序校验通过的模型修改自动应用；开启时其余差异按证据自动处置，少留人工；关闭时其余差异逐条转人工。默认开启。
        </p>
      </div>

      <div class="doc-section">
        <div class="setting-label">文档模型请求并发数（每端点与模型共享）</div>
        <div class="concurrency-row">
          <a-input-number v-model:value="modelConcurrency" :min="1" :precision="0" :disabled="savingConcurrency" />
          <a-button :loading="savingConcurrency" @click="saveConcurrency">保存</a-button>
        </div>
        <p class="field-desc">
          仅约束文档处理链路（PDF 模型识别、正文校对、插图解析、论文结构化提取），跨 API 与 worker 全局生效；不约束对话、入库、标题生成与评估。默认
          2，实际并行能力取决于模型服务。
        </p>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { configApi, modelProviderApi } from '@/apis/system_api'
import { useConfigStore } from '@/stores/config'
import ModelSelectorComponent from '@/components/ModelSelectorComponent.vue'
import EmbeddingModelSelector from '@/components/EmbeddingModelSelector.vue'
import RerankModelSelector from '@/components/RerankModelSelector.vue'
import OCRSelector from '@/components/OCRSelector.vue'

const configStore = useConfigStore()
const items = computed(() => configStore.config?._config_items || {})

/** 字段展示标签：优先读服务端元数据，缺失时用中文兜底。 */
const itemLabel = (key, fallback) => items.value?.[key]?.des || fallback

const FIELD_TYPE_BY_KEY = {
  default_model: 'chat',
  fast_model: 'chat',
  embed_model: 'embedding',
  reranker: 'rerank',
  default_ingestion_model: 'chat',
  default_graph_extraction_model: 'chat',
  default_image_analysis_model: 'chat',
  default_document_review_model: 'chat',
  default_document_recognition_model: 'chat'
}

/** 三类已启用模型 spec 集合；null 表示目录未加载，不参与警示判定。 */
const availableSpecs = ref({ chat: null, embedding: null, rerank: null })

/** 加载模型目录供不可用警示判定；任一类型失败保持未加载态，静默降级不阻塞编辑。 */
const loadModelCatalogs = async () => {
  await Promise.all(
    Object.keys(availableSpecs.value).map(async (type) => {
      try {
        const response = await modelProviderApi.getV2Models(type)
        if (!response?.success) throw new Error('模型目录请求失败')
        const specs = new Set()
        for (const [providerId, providerData] of Object.entries(response.data || {})) {
          for (const model of providerData.models || []) {
            specs.add(model.spec || `${providerId}:${model.model_id}`)
          }
        }
        availableSpecs.value[type] = specs
      } catch {
        availableSpecs.value[type] = null
      }
    })
  )
}

/** 生效值非空且不在已启用列表时判为不可用；空值是文档字段的设计默认，不警示。 */
const isUnavailable = (key) => {
  const spec = String(configStore.config?.[key] || '')
  if (!spec) return false
  const specs = availableSpecs.value[FIELD_TYPE_BY_KEY[key]]
  return specs !== null && !specs.has(spec)
}

/** 基础模型字段必须选择：空值不入库，与后端非空校验语义一致。 */
const saveRequiredModel = (key, spec) => {
  if (typeof spec === 'string' && spec) {
    configStore.setConfigValue(key, spec)
  }
}

/** 并发数沿用 OCR 配置页的校验与保存交互，两入口写同一配置键。 */
const modelConcurrency = ref(Number(configStore.config?.document_model_concurrency ?? 2))
const savingConcurrency = ref(false)
watch(
  () => configStore.config?.document_model_concurrency,
  (value) => {
    modelConcurrency.value = Number(value ?? 2)
  }
)
const saveConcurrency = async () => {
  if (!Number.isSafeInteger(modelConcurrency.value) || modelConcurrency.value < 1) {
    message.error('并发数必须是正整数')
    return
  }
  savingConcurrency.value = true
  try {
    await configApi.updateConfig('document_model_concurrency', modelConcurrency.value)
    await configStore.refreshConfig()
    message.success('并发配置已保存')
  } catch (error) {
    message.error(error.message || '保存并发配置失败')
  } finally {
    savingConcurrency.value = false
  }
}

onMounted(loadModelCatalogs)
</script>

<style lang="less" scoped>
.default-model-settings-section {
  .section-title {
    margin: 22px 0 10px;
    color: var(--gray-900);
    font-size: 15px;
    font-weight: 600;

    &:first-of-type {
      margin-top: 4px;
    }
  }

  .settings-panel {
    padding: 16px;
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    background: var(--gray-0);
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  /* 文档处理组合并为单卡片，四个区块用分隔线区隔 */
  .doc-panel {
    gap: 0;
    padding: 2px 16px;
  }

  .doc-section {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 14px 0;

    & + .doc-section {
      border-top: 1px solid var(--gray-150);
    }
  }

  .setting-row {
    display: flex;
    flex-direction: column;
    gap: 8px;

    &.two-cols {
      flex-direction: row;
      gap: 20px;
    }

    .col-item {
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 6px;
      min-width: 0;

      > * {
        width: 100%;
      }
    }
  }

  .setting-label {
    font-size: 13px;
    font-weight: 500;
    color: var(--gray-700);
  }

  .field-desc {
    margin: 0;
    color: var(--color-text-secondary);
    font-size: 12px;
    line-height: 1.6;
  }

  .field-tag {
    display: inline-block;
    margin-right: 4px;
    padding: 0 6px;
    border-radius: 4px;
    background: var(--gray-100);
    color: var(--gray-600);
    font-size: 11px;
  }

  .unavailable-alert {
    margin-top: 2px;
  }

  .settings-switch-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .concurrency-row {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  @media (max-width: 720px) {
    .setting-row.two-cols {
      flex-direction: column;
      gap: 14px;
    }
  }
}
</style>
