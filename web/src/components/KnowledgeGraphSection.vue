<template>
  <div class="graph-section" v-if="isGraphSupported">
    <div class="graph-container-compact">
      <div v-if="!isGraphSupported" class="graph-disabled">
        <div class="disabled-content">
          <h4>知识图谱不可用</h4>
          <p>当前知识库类型 "{{ kbTypeLabel }}" 不支持知识图谱功能。</p>
          <p>只有 Yuxi 类型的知识库支持知识图谱。</p>
        </div>
      </div>
      <div v-else class="graph-wrapper">
        <GraphCanvas
          ref="graphRef"
          :graph-data="displayGraphData"
          @node-click="handleGraphNodeClick"
          @edge-click="handleGraphEdgeClick"
          @canvas-click="graph.handleCanvasClick"
        >
          <template #top>
            <div class="compact-actions">
              <div class="actions-left">
                <a-select
                  v-model:value="graphFileId"
                  class="graph-file-select"
                  aria-label="选择论文"
                  show-search
                  :filter-option="false"
                  :options="paperOptions"
                  :loading="papersLoading"
                  @search="searchPapers"
                  @dropdown-visible-change="onPaperDropdown"
                  @popup-scroll="loadMorePapers"
                />
                <a-button
                  class="action-btn search-action-btn"
                  @click="onSearch"
                  title="搜索"
                  aria-label="搜索"
                >
                  <component
                    :is="graph.fetching ? Loader2 : Search"
                    :size="16"
                    :class="{ spin: graph.fetching }"
                  />
                </a-button>
                <a-input
                  v-model:value="searchInput"
                  placeholder="搜索实体"
                  class="graph-search-input"
                  @keydown.enter="onSearch"
                  allow-clear
                />
                <a-button
                  class="action-btn settings-action-btn"
                  @click="toggleSettingsPanel"
                  title="图谱展示设置"
                  aria-label="图谱展示设置"
                >
                  <Settings :size="16" />
                </a-button>
              </div>
              <div v-if="isMilvus && !readonly" class="actions-right">
                <a-button
                  v-if="isMilvus && !readonly"
                  class="action-btn index-action-btn"
                  :class="{ 'has-index-label': hasPendingGraphChunks }"
                  @click="toggleBuildPanel"
                  :title="graphIndexButtonTitle"
                  :aria-label="graphIndexButtonTitle"
                >
                  <Database :size="16" />
                  <span v-if="hasPendingGraphChunks" class="index-status-label"
                    >{{ pendingGraphChunks }} 待索引</span
                  >
                  <span
                    v-if="graphIndexDotStatus"
                    class="status-dot"
                    :class="`status-dot--${graphIndexDotStatus}`"
                  ></span>
                </a-button>
              </div>
            </div>
          </template>
        </GraphCanvas>
        <ResourceEmptyState
          v-if="showGraphConfigEmpty"
          class="graph-empty-state"
          title="暂无知识图谱"
          :description="
            readonly
              ? '图谱尚未构建，请等待知识库管理员配置抽取器并索引后查看。'
              : '配置抽取器后，才能从当前知识库构建实体与关系。'
          "
          :icon="Network"
          full-height
        >
          <template v-if="!readonly" #actions>
            <a-button type="primary" class="lucide-icon-btn" @click="openGraphConfig">
              <Sparkles :size="16" />
              生成图谱
            </a-button>
          </template>
        </ResourceEmptyState>
        <ResourceEmptyState
          v-else-if="showGraphDataEmpty"
          class="graph-empty-state"
          :title="graphDataEmptyTitle"
          :description="graphDataEmptyDescription"
          :icon="Network"
          full-height
        >
          <template #actions>
            <a-button v-if="searchInput.trim()" class="lucide-icon-btn" @click="clearGraphSearch">
              <Search :size="16" />
              清空搜索
            </a-button>
            <a-button
              v-else-if="
                !readonly && !isKnowledgeBaseBusy && (hasPendingGraphChunks || vectorFailedCount)
              "
              type="primary"
              class="lucide-icon-btn"
              @click="vectorFailedCount ? retryGraphVectors() : startGraphBuild()"
            >
              <Database :size="16" />
              {{ vectorFailedCount ? '重试失败向量' : '开始索引' }}
            </a-button>
            <a-button v-else class="lucide-icon-btn" @click="loadGraph">
              <RefreshCw :size="16" :class="{ spin: graph.fetching }" />
              刷新图谱
            </a-button>
          </template>
        </ResourceEmptyState>

        <!-- 详情浮动卡片 -->
        <GraphDetailPanel
          :visible="graph.showDetailDrawer"
          :item="graph.selectedItem"
          :type="graph.selectedItemType"
          :kb-id="kbId"
          @close="graph.handleCanvasClick"
        />

        <!-- 设置浮动面板 -->
        <transition name="settings-expand">
          <div v-if="showSettings" class="floating-panel settings-panel">
            <div class="panel-header">
              <span class="panel-title">图谱展示设置</span>
            </div>
            <div class="panel-body">
              <a-form layout="vertical">
                <a-form-item label="最大节点数 (limit)">
                  <a-input-number
                    v-model:value="subgraphParams.maxNodes"
                    :min="10"
                    :max="1000"
                    :step="10"
                    style="width: 100%"
                  />
                </a-form-item>
                <a-form-item label="搜索深度 (depth)">
                  <a-input-number
                    v-model:value="subgraphParams.maxDepth"
                    :min="1"
                    :max="5"
                    :step="1"
                    style="width: 100%"
                  />
                </a-form-item>
                <div class="settings-switch-row">
                  <span class="settings-field-label">排除 Chunk 节点</span>
                  <a-switch v-model:checked="subgraphParams.excludeChunk" />
                </div>
                <div v-if="!graphFileId" class="settings-switch-row">
                  <span class="settings-field-label">合看同名项</span>
                  <a-switch v-model:checked="groupSameNames" aria-label="合看同名项" />
                </div>
                <div class="settings-actions">
                  <a-button @click="loadGraph" :disabled="graph.fetching">
                    <RefreshCw :size="14" :class="{ spin: graph.fetching }" />
                    刷新
                  </a-button>
                  <a-button type="primary" @click="applySettings">应用</a-button>
                </div>
              </a-form>
            </div>
          </div>
        </transition>

        <!-- 索引管理浮动面板 -->
        <transition name="slide-fade">
          <div v-if="isMilvus && !readonly && showBuildPanel" class="floating-panel build-panel">
            <div class="panel-header">
              <span class="panel-title">索引管理</span>
              <a-button
                v-if="graphBuildStatus?.locked && !isKnowledgeBaseBusy"
                size="small"
                type="text"
                title="修改配置"
                aria-label="修改配置"
                class="panel-config-btn"
                @click="openGraphConfig"
              >
                <Settings :size="14" />
              </a-button>
            </div>
            <div class="panel-body">
              <a-progress
                v-if="isBuildActive"
                :percent="graphBuildStatus?.build_task_progress ?? 0"
                :stroke-color="{ '0%': '#108ee9', '100%': '#87d068' }"
                size="small"
                style="margin-bottom: 10px"
              />
              <div class="stats-grid">
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.total_chunks ?? '-' }}</span>
                  <span class="stat-label">总 Chunk</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.pending_chunks ?? '-' }}</span>
                  <span class="stat-label">待构建</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.indexed_chunks ?? '-' }}</span>
                  <span class="stat-label">已构建</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.structured_chunks ?? '-' }}</span>
                  <span class="stat-label">结构完成</span>
                </div>
                <div
                  class="stat-item"
                  :class="{ 'is-clickable': extractionFailedCount > 0 }"
                  :role="extractionFailedCount > 0 ? 'button' : undefined"
                  :tabindex="extractionFailedCount > 0 ? 0 : undefined"
                  @click="openFailedChunkSamples"
                  @keydown.enter.prevent="openFailedChunkSamples"
                  @keydown.space.prevent="openFailedChunkSamples"
                >
                  <span class="stat-value">{{ extractionFailedCount }}</span>
                  <span class="stat-label">抽取失败</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ vectorPendingCount }}</span>
                  <span class="stat-label">向量待处理</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ vectorFailedCount }}</span>
                  <span class="stat-label">向量失败</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.entity_count ?? '-' }}</span>
                  <span class="stat-label">实体</span>
                </div>
                <div class="stat-item">
                  <span class="stat-value">{{ graphBuildStatus?.relationship_count ?? '-' }}</span>
                  <span class="stat-label">关系</span>
                </div>
              </div>
              <div class="build-actions">
                <a-button
                  v-if="!graphBuildStatus?.locked"
                  type="primary"
                  block
                  @click="openGraphConfig"
                >
                  配置抽取器
                </a-button>
                <a-button v-else-if="isBuildActive" type="primary" block disabled>
                  构建中 {{ graphBuildStatus?.build_task_progress ?? 0 }}%
                </a-button>
                <a-button v-else-if="isKnowledgeBaseBusy" type="primary" block disabled>
                  知识库正在处理其他图谱任务
                </a-button>
                <a-button
                  v-else-if="vectorFailedCount || isBuildFailed"
                  type="primary"
                  block
                  :disabled="!vectorFailedCount && !hasPendingGraphChunks"
                  @click="vectorFailedCount ? retryGraphVectors() : startGraphBuild()"
                >
                  {{ vectorFailedCount ? '重试失败向量' : '重试索引' }}
                </a-button>
                <a-button
                  v-else
                  type="primary"
                  block
                  :disabled="!graphBuildStatus?.pending_chunks"
                  @click="startGraphBuild"
                >
                  开始索引
                </a-button>
              </div>
            </div>
          </div>
        </transition>
      </div>
    </div>

    <a-modal
      v-model:open="showGraphConfig"
      :title="graphConfigTitle"
      width="640px"
      @cancel="showGraphConfig = false"
    >
      <a-form layout="vertical">
        <div class="form-grid model-config-grid">
          <a-form-item label="模型">
            <ModelSelectorComponent
              :model_spec="graphConfigForm.model_spec"
              :placeholder="graphModelPlaceholder"
              :follow-default-text="graphModelFollowDefaultText"
              @select-model="(spec) => (graphConfigForm.model_spec = spec)"
            />
            <div class="form-item-hint">
              沿用系统默认时实时跟随默认图谱抽取模型；本库显式选择后固定不再跟随。
            </div>
          </a-form-item>
          <a-form-item label="LLM 抽取并发数">
            <a-input-number
              v-model:value="graphConfigForm.concurrency_count"
              :min="1"
              :max="1000"
              :step="1"
              style="width: 100%"
            />
          </a-form-item>
        </div>
        <a-form-item label="Schema">
          <div v-if="isEditingGraphConfig" class="schema-description">
            修改配置仅影响后续构建；已构建的图谱不会自动重算，如需一致请重置后重新抽取。抽取器类型创建后不可修改。
          </div>
          <a-textarea
            v-model:value="graphConfigForm.schema"
            :rows="6"
            placeholder="描述实体类型、关系类型和属性约束。后端会把 Schema 拼接到固定抽取 Prompt 中。"
          />
        </a-form-item>
        <a-form-item label="单次抽取超时（秒）">
          <a-input-number
            v-model:value="graphConfigForm.timeout_seconds"
            :min="1"
            :max="600"
            :step="10"
            style="width: 100%"
          />
          <div class="form-item-hint">
            默认 60 秒。推理型抽取模型单块耗时可达数十秒，若日志出现反复超时重试，可调大至 180–300。
          </div>
        </a-form-item>
        <a-form-item label="模型参数 JSON">
          <a-input
            v-model:value="graphConfigForm.model_params_text"
            placeholder='例如 {"temperature":0.1}'
          />
          <div class="form-item-hint">
            输入的 JSON 对象会作为 model_params 传给抽取模型调用；如需设置超时，请使用上方字段。关闭百炼等模型的思考模式需写在
            extra_body 中，例如 {"extra_body":{"enable_thinking":false}}。
          </div>
        </a-form-item>
      </a-form>
      <template #footer>
        <div class="graph-config-footer">
          <a-button
            v-if="isEditingGraphConfig"
            danger
            :disabled="isKnowledgeBaseBusy"
            @click="confirmResetGraph"
          >
            {{ graphFileId ? '重置本篇图谱' : '重置整库图谱' }}
          </a-button>
          <div class="graph-config-footer-actions">
            <a-button @click="showGraphConfig = false">取消</a-button>
            <a-button type="primary" @click="configureGraphBuild">确认</a-button>
          </div>
        </div>
      </template>
    </a-modal>

    <a-modal v-model:open="showFailedChunkSamples" title="样例 Chunk" width="760px" :footer="null">
      <div v-if="failedChunkSamplesLoading" class="failed-chunk-loading">
        <Loader2 :size="18" class="spin" />
        正在加载失败 Chunk
      </div>
      <a-empty v-else-if="!failedChunkSamples.length" description="暂无抽取失败的 Chunk" />
      <a-tabs v-else v-model:activeKey="activeFailedChunkKey" class="failed-chunk-tabs">
        <a-tab-pane
          v-for="(chunk, index) in failedChunkSamples"
          :key="chunk.chunk_id"
          :tab="`样例 ${index + 1}`"
        >
          <div class="failed-chunk-meta">
            <span>Chunk {{ Number(chunk.chunk_index) + 1 }}</span>
            <span>{{ chunk.file_id }}</span>
            <span>尝试 {{ chunk.details?.attempt_count ?? '-' }} 次</span>
          </div>
          <a-alert
            type="error"
            :message="chunk.details?.last_error || '未记录失败原因'"
            show-icon
          />
          <pre class="failed-chunk-content">{{ chunk.content }}</pre>
        </a-tab-pane>
      </a-tabs>
    </a-modal>
  </div>
</template>

<script setup>
import { ref, computed, watch, nextTick, onUnmounted, reactive } from 'vue'
import { useDatabaseStore } from '@/stores/database'
import { useTaskerStore } from '@/stores/tasker'
import { useConfigStore } from '@/stores/config'
import {
  RefreshCw,
  Settings,
  Search,
  Loader2,
  Database,
  Network,
  Sparkles
} from '@lucide/vue'
import GraphCanvas from '@/components/GraphCanvas.vue'
import GraphDetailPanel from '@/components/GraphDetailPanel.vue'
import ResourceEmptyState from '@/components/shared/ResourceEmptyState.vue'
import { getKbTypeLabel } from '@/utils/kb_utils'
import { unifiedApi } from '@/apis/graph_api'
import { documentApi, graphBuildApi } from '@/apis/knowledge_api'
import { Modal, message } from 'ant-design-vue'
import ModelSelectorComponent from '@/components/ModelSelectorComponent.vue'
import { useGraph } from '@/composables/useGraph'

const GRAPH_BUILD_TASK_TYPE = 'knowledge_graph_index'
const MILVUS_KB_TYPE = 'milvus'
const GRAPH_SUPPORTED_KB_TYPES = new Set([MILVUS_KB_TYPE])

const props = defineProps({
  active: {
    type: Boolean,
    default: false
  },
  readonly: {
    type: Boolean,
    default: false
  },
  initialPaper: {
    type: Object,
    default: null
  }
})

const store = useDatabaseStore()
const taskerStore = useTaskerStore()
const configStore = useConfigStore()

const kbId = computed(() => store.kbId)
const kbType = computed(() => store.database.kb_type)
const kbTypeLabel = computed(() => getKbTypeLabel(kbType.value || 'milvus'))
const isMilvus = computed(() => kbType.value?.toLowerCase() === MILVUS_KB_TYPE)

const graphRef = ref(null)
const showSettings = ref(false)
const showBuildPanel = ref(false)
const subgraphParams = reactive({
  maxNodes: 100,
  maxDepth: 2,
  excludeChunk: true
})
const searchInput = ref('')
const graphFileId = ref(props.initialPaper?.value ?? '')
const groupSameNames = ref(true)
const paperMatches = ref([])
const selectedPaper = ref(props.initialPaper)
const papersLoading = ref(false)
const paperPageSize = 50
let paperQuery = ''
let paperPage = 0
let paperHasMore = false
let paperRequest = 0
let paperSearchTimer = null

const paperOptions = computed(() => [
  { value: '', label: '全部论文' },
  ...paperMatches.value,
  ...(selectedPaper.value && !paperMatches.value.some((paper) => paper.value === graphFileId.value)
    ? [selectedPaper.value]
    : [])
])

const loadPapers = async (request, page) => {
  const databaseId = kbId.value
  if (!databaseId) return
  papersLoading.value = true
  const offset = (page - 1) * paperPageSize
  try {
    const data = paperQuery
      ? await documentApi.searchDocuments(databaseId, {
          query: paperQuery,
          status: 'indexed',
          offset,
          limit: paperPageSize
        })
      : await documentApi.listDocuments(databaseId, {
          status: 'indexed',
          recursive: true,
          page,
          page_size: paperPageSize
        })
    if (request !== paperRequest || databaseId !== kbId.value) return
    const files = data.files || data.items || []
    const seen = new Set(paperMatches.value.map((paper) => paper.value))
    for (const file of files) {
      if (file.is_folder || seen.has(file.file_id)) continue
      paperMatches.value.push({ value: file.file_id, label: file.filename })
      seen.add(file.file_id)
    }
    paperPage = page
    paperHasMore = offset + files.length < data.total && files.length > 0
  } catch (e) {
    if (request === paperRequest && databaseId === kbId.value) {
      message.error(getErrorDetail(e, '加载论文列表失败'))
    }
  } finally {
    if (request === paperRequest) papersLoading.value = false
  }
}

const searchPapers = (query) => {
  const request = ++paperRequest
  clearTimeout(paperSearchTimer)
  paperQuery = query.trim()
  paperPage = 0
  paperHasMore = false
  paperMatches.value = []
  papersLoading.value = true
  paperSearchTimer = setTimeout(() => loadPapers(request, 1), 200)
}

const onPaperDropdown = (open) => {
  if (open) searchPapers('')
}

const loadMorePapers = (event) => {
  const { scrollTop, clientHeight, scrollHeight } = event.target
  if (paperHasMore && !papersLoading.value && scrollTop + clientHeight >= scrollHeight - 24) {
    loadPapers(paperRequest, paperPage + 1)
  }
}
const graphBuildStatus = ref(null)
const graphBuildLoading = ref(false)
const showGraphConfig = ref(false)
const showFailedChunkSamples = ref(false)
const failedChunkSamplesLoading = ref(false)
const failedChunkSamples = ref([])
const activeFailedChunkKey = ref('')
let buildStatusPollTimer = null

const isBuildActive = computed(() => {
  const s = graphBuildStatus.value?.build_task_status
  return s === 'pending' || s === 'running'
})

const isKnowledgeBaseBusy = computed(
  () => isBuildActive.value || Boolean(graphBuildStatus.value?.kb_busy)
)

const isBuildFailed = computed(() => {
  return graphBuildStatus.value?.build_task_status === 'failed'
})

const pendingGraphChunks = computed(() => {
  return Number(graphBuildStatus.value?.pending_chunks ?? 0)
})

const hasPendingGraphChunks = computed(() => pendingGraphChunks.value > 0)
const extractionFailedCount = computed(() =>
  Number(graphBuildStatus.value?.extraction_counts?.failed || 0)
)
const vectorPendingCount = computed(() => {
  const counts = graphBuildStatus.value?.vector_counts || {}
  return Number(counts.pending || 0) + Number(counts.processing || 0)
})
const vectorFailedCount = computed(() => Number(graphBuildStatus.value?.vector_counts?.failed || 0))

const isGraphIndexComplete = computed(() => {
  return (
    Boolean(graphBuildStatus.value?.locked) &&
    Number(graphBuildStatus.value?.total_chunks) > 0 &&
    !isBuildActive.value &&
    pendingGraphChunks.value === 0
  )
})

const graphIndexDotStatus = computed(() => {
  if (isBuildActive.value) return 'active'
  if (hasPendingGraphChunks.value) return 'pending'
  if (isGraphIndexComplete.value) return 'complete'
  return ''
})

const graphIndexButtonTitle = computed(() => {
  if (hasPendingGraphChunks.value) return `索引管理，${pendingGraphChunks.value} 待索引`
  if (isGraphIndexComplete.value) return '索引管理，已全部索引'
  if (isBuildActive.value) return '索引管理，索引中'
  return '索引管理'
})

const toggleBuildPanel = () => {
  showBuildPanel.value = !showBuildPanel.value
  showSettings.value = false
  if (showBuildPanel.value) graph.handleCanvasClick()
}

const toggleSettingsPanel = () => {
  showSettings.value = !showSettings.value
  showBuildPanel.value = false
  if (showSettings.value) graph.handleCanvasClick()
}

const handleGraphNodeClick = (nodeData) => {
  showSettings.value = false
  showBuildPanel.value = false
  graph.handleNodeClick(nodeData)
}

const handleGraphEdgeClick = (edgeData) => {
  showSettings.value = false
  showBuildPanel.value = false
  graph.handleEdgeClick(edgeData)
}

const isEditingGraphConfig = computed(() => Boolean(graphBuildStatus.value?.locked))

const graphConfigTitle = computed(() =>
  isEditingGraphConfig.value ? '修改图谱抽取配置' : '图谱展示配置'
)

const stopBuildStatusPoll = () => {
  if (buildStatusPollTimer) {
    clearInterval(buildStatusPollTimer)
    buildStatusPollTimer = null
  }
}

const startBuildStatusPoll = () => {
  stopBuildStatusPoll()
  buildStatusPollTimer = setInterval(() => {
    loadGraphBuildStatus()
  }, 5000)
}

watch(
  () => props.active && isKnowledgeBaseBusy.value,
  (active) => {
    if (active) {
      startBuildStatusPoll()
    } else {
      stopBuildStatusPoll()
    }
  },
  { immediate: true }
)
const DEFAULT_EXTRACTION_TIMEOUT_SECONDS = 60
const graphConfigForm = reactive({
  model_spec: '',
  schema: '',
  concurrency_count: 50,
  timeout_seconds: DEFAULT_EXTRACTION_TIMEOUT_SECONDS,
  model_params_text: ''
})

/** 图谱抽取模型未设置时实时展示系统当前默认；选择“沿用系统默认”保持空值，构建时实时回落，不固化。 */
const systemGraphModel = computed(() => String(configStore.config?.default_graph_extraction_model || '').trim())
const graphModelFollowDefaultText = computed(() =>
  systemGraphModel.value ? `沿用系统默认（${systemGraphModel.value}）` : ''
)
const graphModelPlaceholder = computed(() =>
  systemGraphModel.value ? `沿用系统默认（${systemGraphModel.value}）` : '选择抽取模型'
)

const graph = reactive(useGraph(graphRef))
const graphLoaded = ref(false)

/** 把总览中的同名同类实体画在一起，保留每条关系的原始来源。 */
const groupGraphNodes = (data) => {
  const groups = new Map()
  for (const node of data.nodes) {
    const { normalized_name: name, label, file_id: fileId } = node.properties || {}
    if (!name || !label || !fileId) continue
    const key = JSON.stringify([name, label])
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key).push(node)
  }

  const groupedNodes = []
  const displayIds = new Map()
  for (const members of groups.values()) {
    const sourceFileIds = [...new Set(members.map((node) => node.properties.file_id))]
    if (sourceFileIds.length < 2) continue
    const { id, name, type, labels } = members[0]
    groupedNodes.push({ id, name, type, labels, sourceFileCount: sourceFileIds.length, sourceFileIds })
    for (const member of members) displayIds.set(member.id, id)
  }

  if (!displayIds.size) return data
  return {
    nodes: [...data.nodes.filter((node) => !displayIds.has(node.id)), ...groupedNodes],
    edges: data.edges.map((edge) => ({
      ...edge,
      source_id: displayIds.get(edge.source_id) ?? edge.source_id,
      target_id: displayIds.get(edge.target_id) ?? edge.target_id
    }))
  }
}

const displayGraphData = computed(() =>
  !graphFileId.value && groupSameNames.value ? groupGraphNodes(graph.graphData) : graph.graphData
)

// G6 会合并同 ID 边的旧样式，切换合看时重新绘制画布。
watch(groupSameNames, graph.refreshGraph)

// 计算属性：是否支持知识图谱
const isGraphSupported = computed(() => GRAPH_SUPPORTED_KB_TYPES.has(kbType.value?.toLowerCase()))
const hasGraphNodes = computed(() => graph.graphData.nodes.length > 0)
const showGraphConfigEmpty = computed(
  () => isMilvus.value && !graphBuildStatus.value?.locked && !graphBuildLoading.value
)
const showGraphDataEmpty = computed(
  () =>
    isMilvus.value &&
    Boolean(graphBuildStatus.value?.locked) &&
    graphLoaded.value &&
    !graph.fetching &&
    !hasGraphNodes.value
)
const graphDataEmptyTitle = computed(() =>
  searchInput.value.trim() ? '未找到匹配实体' : '暂无知识图谱'
)
const graphDataEmptyDescription = computed(() => {
  if (searchInput.value.trim()) return '换个关键词或调整图谱设置后再搜索。'
  if (isBuildActive.value) return '图谱索引正在运行，完成后会展示实体与关系。'
  if (isKnowledgeBaseBusy.value) return '知识库正在处理其他图谱任务。'
  if (hasPendingGraphChunks.value) return '当前还有待索引 Chunk，完成索引后会展示实体与关系。'
  return graphFileId.value
    ? '本篇论文还没有可展示的实体与关系。'
    : '当前知识库还没有可展示的实体与关系。'
})

let pendingLoadTimer = null
let graphStatusRequestSeq = 0
let graphLoadRequestSeq = 0
let failedChunksRequestSeq = 0

const getErrorDetail = (e, fallback) => {
  return e?.response?.data?.detail || e?.response?.data?.message || e?.message || fallback
}

const loadGraphBuildStatus = async () => {
  if (!kbId.value || !isMilvus.value) return
  const requestSeq = ++graphStatusRequestSeq
  const currentDatabaseId = kbId.value
  const currentFileId = graphFileId.value
  graphBuildLoading.value = true
  try {
    const status = await graphBuildApi.getStatus(currentDatabaseId, currentFileId)
    if (
      requestSeq === graphStatusRequestSeq &&
      currentDatabaseId === kbId.value &&
      currentFileId === graphFileId.value
    ) {
      const wasBusy = isKnowledgeBaseBusy.value
      graphBuildStatus.value = status
      if (wasBusy && !isKnowledgeBaseBusy.value) scheduleGraphLoad()
    }
  } catch (e) {
    console.error('Failed to load graph build status:', e)
    if (requestSeq === graphStatusRequestSeq) message.error('加载图谱构建状态失败')
  } finally {
    if (requestSeq === graphStatusRequestSeq) {
      graphBuildLoading.value = false
    }
  }
}

const parseModelParams = () => {
  const text = graphConfigForm.model_params_text.trim()
  if (!text) return {}
  let params
  try {
    params = JSON.parse(text)
  } catch {
    throw new Error('模型参数必须是合法 JSON 对象')
  }
  if (!params || Array.isArray(params) || typeof params !== 'object') {
    throw new Error('模型参数必须是 JSON 对象')
  }
  return params
}

const fillGraphConfigForm = () => {
  const config = graphBuildStatus.value?.config
  const options = config?.extractor_options || {}
  graphConfigForm.model_spec = options.model_spec || ''
  graphConfigForm.schema = options.schema || ''
  graphConfigForm.concurrency_count = Number(options.concurrency_count || 50)
  graphConfigForm.timeout_seconds = Number(options.timeout_seconds || DEFAULT_EXTRACTION_TIMEOUT_SECONDS)
  graphConfigForm.model_params_text = options.model_params
    ? JSON.stringify(options.model_params)
    : ''
}

const openGraphConfig = () => {
  fillGraphConfigForm()
  showGraphConfig.value = true
}

const buildExtractorOptions = () => {
  return {
    model_spec: graphConfigForm.model_spec,
    schema: graphConfigForm.schema.trim(),
    concurrency_count: graphConfigForm.concurrency_count || 50,
    timeout_seconds: graphConfigForm.timeout_seconds || DEFAULT_EXTRACTION_TIMEOUT_SECONDS,
    model_params: parseModelParams()
  }
}

const configureGraphBuild = async () => {
  // 首次配置（此前未锁定）确认后自动接续构建；编辑已有配置不自动重算，与弹窗内提示语义一致。
  const wasUnlocked = !isEditingGraphConfig.value
  try {
    document.activeElement?.blur()
    await nextTick()
    await graphBuildApi.configure(kbId.value, {
      extractor_type: 'llm',
      extractor_options: buildExtractorOptions()
    })
    message.success(isEditingGraphConfig.value ? '图谱抽取配置已更新' : '图谱抽取配置已保存')
    showGraphConfig.value = false
    await loadGraphBuildStatus()
    if (!wasUnlocked) return
    await startGraphBuild()
  } catch (e) {
    console.error('Failed to configure graph build:', e)
    message.error(getErrorDetail(e, '配置图谱抽取失败'))
  }
}

const startGraphBuild = async () => {
  const registerTask = taskerStore.createTaskRegistration()
  const databaseId = kbId.value
  const fileId = graphFileId.value
  try {
    const data = await graphBuildApi.startIndex(databaseId, fileId)
    message.success(data.message || '图谱构建任务已提交')
    if (data.task_id) {
      registerTask({
        task_id: data.task_id,
        name: `图谱构建 (${databaseId})`,
        task_type: GRAPH_BUILD_TASK_TYPE,
        message: data.message,
        payload: { kb_id: databaseId, file_id: fileId || null }
      })
    }
    await loadGraphBuildStatus()
  } catch (e) {
    console.error('Failed to start graph build:', e)
    message.error(getErrorDetail(e, '提交图谱构建任务失败'))
  }
}

const retryGraphVectors = async () => {
  const registerTask = taskerStore.createTaskRegistration()
  const databaseId = kbId.value
  const fileId = graphFileId.value
  try {
    const data = await graphBuildApi.reconcile(databaseId, 'failed', fileId)
    message.success(data.message || '图谱向量索引修复任务已提交')
    if (data.task_id) {
      registerTask({
        task_id: data.task_id,
        name: `图谱向量索引修复 (${databaseId})`,
        task_type: GRAPH_BUILD_TASK_TYPE,
        message: data.message,
        payload: { kb_id: databaseId, file_id: fileId || null, reconcile_mode: 'failed' }
      })
    }
    await loadGraphBuildStatus()
  } catch (e) {
    console.error('Failed to reconcile graph vectors:', e)
    message.error(getErrorDetail(e, '提交图谱向量索引修复任务失败'))
  }
}

const openFailedChunkSamples = async () => {
  if (!extractionFailedCount.value || failedChunkSamplesLoading.value) return
  showFailedChunkSamples.value = true
  failedChunkSamplesLoading.value = true
  failedChunkSamples.value = []
  activeFailedChunkKey.value = ''
  const request = ++failedChunksRequestSeq
  const databaseId = kbId.value
  const fileId = graphFileId.value
  try {
    const data = await graphBuildApi.getFailedChunks(databaseId, 10, fileId)
    if (
      request !== failedChunksRequestSeq ||
      databaseId !== kbId.value ||
      fileId !== graphFileId.value
    ) {
      return
    }
    failedChunkSamples.value = data.samples || []
    activeFailedChunkKey.value = failedChunkSamples.value[0]?.chunk_id || ''
  } catch (e) {
    if (request === failedChunksRequestSeq) message.error(getErrorDetail(e, '加载抽取失败 Chunk 失败'))
  } finally {
    if (request === failedChunksRequestSeq) failedChunkSamplesLoading.value = false
  }
}

const confirmResetGraph = () => {
  const databaseId = kbId.value
  const fileId = graphFileId.value
  Modal.confirm({
    title: fileId ? '重置本篇论文图谱' : '重置整个知识库图谱',
    content: fileId
      ? `将清除「${selectedPaper.value?.label || fileId}」的图谱和抽取结果。`
      : '将清除整个知识库的图谱、抽取结果与图谱配置。',
    okText: '确认重置',
    cancelText: '取消',
    onOk: () => resetGraphBuild(databaseId, fileId)
  })
}

const resetGraphBuild = async (databaseId, fileId) => {
  try {
    await graphBuildApi.reset(
      databaseId,
      { clear_extraction_result: true, clear_config: !fileId },
      fileId
    )
    message.success('图谱构建状态已重置')
    if (databaseId !== kbId.value || fileId !== graphFileId.value) return
    graphLoadRequestSeq += 1
    graph.fetching = false
    showGraphConfig.value = false
    graph.clearGraph()
    graphLoaded.value = true
    await loadGraphBuildStatus()
    scheduleGraphLoad()
  } catch (e) {
    console.error('Failed to reset graph build:', e)
    message.error(getErrorDetail(e, '重置图谱构建状态失败'))
  }
}

const loadGraph = async () => {
  if (!kbId.value || !isGraphSupported.value) return

  const requestSeq = ++graphLoadRequestSeq
  const currentDatabaseId = kbId.value
  const currentFileId = graphFileId.value
  graph.fetching = true
  if (!hasGraphNodes.value) {
    graphLoaded.value = false
  }
  try {
    const res = await unifiedApi.getSubgraph({
      kb_id: currentDatabaseId,
      file_id: currentFileId,
      node_label: searchInput.value || '*',
      max_nodes: subgraphParams.maxNodes,
      max_depth: subgraphParams.maxDepth,
      exclude_chunk: subgraphParams.excludeChunk
    })

    if (
      requestSeq === graphLoadRequestSeq &&
      currentDatabaseId === kbId.value &&
      currentFileId === graphFileId.value &&
      res.success &&
      res.data
    ) {
      graph.updateGraphData(res.data.nodes, res.data.edges)
    }
  } catch (e) {
    console.error('Failed to load graph:', e)
    if (requestSeq === graphLoadRequestSeq) message.error('加载图谱失败')
  } finally {
    if (requestSeq === graphLoadRequestSeq) {
      graph.fetching = false
      graphLoaded.value = true
    }
  }
}

const applySettings = () => {
  showSettings.value = false
  loadGraph()
}

const onSearch = () => {
  loadGraph()
}

const clearGraphSearch = () => {
  searchInput.value = ''
  loadGraph()
}

const scheduleGraphLoad = (delay = 200) => {
  if (!props.active || !isGraphSupported.value || !kbId.value) {
    return
  }

  if (pendingLoadTimer) {
    clearTimeout(pendingLoadTimer)
  }
  pendingLoadTimer = setTimeout(async () => {
    pendingLoadTimer = null
    await nextTick()
    if (props.active && isGraphSupported.value && kbId.value) {
      await loadGraph()
    }
  }, delay)
}

watch(
  () => props.active,
  (active) => {
    if (active) {
      if (isMilvus.value) {
        loadGraphBuildStatus()
      }
      scheduleGraphLoad()
    }
  },
  { immediate: true }
)

watch(kbId, () => {
  paperRequest += 1
  clearTimeout(paperSearchTimer)
  paperHasMore = false
  paperMatches.value = []
  papersLoading.value = false
  selectedPaper.value = null
  graphFileId.value = ''
})

watch([kbId, graphFileId], () => {
  selectedPaper.value = paperMatches.value.find((paper) => paper.value === graphFileId.value) || null
  graphStatusRequestSeq += 1
  graphLoadRequestSeq += 1
  failedChunksRequestSeq += 1
  graphLoaded.value = false
  graph.fetching = false
  graph.clearGraph()
  graphBuildStatus.value = null
  graphBuildLoading.value = false
  showGraphConfig.value = false
  showFailedChunkSamples.value = false
  failedChunkSamplesLoading.value = false
  failedChunkSamples.value = []
  if (props.active && isGraphSupported.value) {
    loadGraphBuildStatus()
    scheduleGraphLoad()
  }
})

watch(isGraphSupported, (supported) => {
  if (!supported) {
    graphLoaded.value = false
    graph.clearGraph()
    graphBuildStatus.value = null
    return
  }
  if (isMilvus.value) {
    loadGraphBuildStatus()
  }
  scheduleGraphLoad(200)
})

onUnmounted(() => {
  paperRequest += 1
  graphStatusRequestSeq += 1
  graphLoadRequestSeq += 1
  failedChunksRequestSeq += 1
  clearTimeout(paperSearchTimer)
  if (pendingLoadTimer) {
    clearTimeout(pendingLoadTimer)
    pendingLoadTimer = null
  }
  stopBuildStatusPoll()
})
</script>

<style scoped lang="less">
.graph-section {
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
  user-select: none;
}

.graph-container-compact {
  flex: 1;
  min-height: 0;
  overflow: hidden;
  position: relative;
}

.graph-wrapper {
  height: 100%;
  width: 100%;
  position: relative;
  --graph-search-input-width: 200px;
  --graph-file-select-width: 164px;
  --graph-search-toolbar-width: calc(
    var(--graph-file-select-width) + var(--graph-search-input-width) + 78px
  );
}

.graph-empty-state {
  position: absolute;
  inset: 0;
  z-index: 30;
  pointer-events: none;

  :deep(.resource-empty-state__actions) {
    pointer-events: auto;
  }
}

.compact-actions {
  position: absolute;
  top: 10px;
  left: 10px;
  right: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  pointer-events: none; /* Let clicks pass through empty areas */

  .actions-left,
  .actions-right {
    pointer-events: auto; /* Re-enable clicks for buttons/inputs */
    display: flex;
    align-items: center;
    gap: 0;
    background: var(--color-trans-light);
    backdrop-filter: blur(12px);
    padding: 2px;
    border-radius: 8px;
    box-shadow: 0 0 4px 0px var(--shadow-2);
    border: 1px solid var(--gray-100);
  }

  :deep(.ant-input-affix-wrapper) {
    padding: 4px 11px;
    border-radius: 6px;
    border-color: transparent;
    box-shadow: none;
    background: var(--color-trans-light);

    &:hover,
    &:focus,
    &-focused {
      background: var(--main-0);
      border-color: var(--primary-color);
    }

    input {
      background: transparent;
    }
  }

  .actions-left {
    min-width: 0;
    max-width: 100%;
  }

  .graph-file-select {
    width: var(--graph-file-select-width);
    min-width: 92px;
    padding-inline: 2px;
  }

  .graph-search-input {
    width: var(--graph-search-input-width);
    min-width: 55px;
    border-radius: 0;
  }

  .search-action-btn {
    border-radius: 6px 0 0 6px;
  }

  .settings-action-btn {
    border-radius: 0 6px 6px 0;
  }

  .action-btn {
    flex-shrink: 0;
    width: 32px;
    height: 32px;
    padding: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    border: none;
    background: transparent;
    color: var(--gray-600);
    border-radius: 6px;
    box-shadow: none;
    position: relative;

    &:hover {
      background: var(--shadow-1);
      color: var(--primary-color);
    }
  }

  .index-action-btn {
    gap: 6px;
    overflow: visible;

    &.has-index-label {
      width: auto;
      min-width: 84px;
      padding: 0 22px 0 8px;
      justify-content: flex-start;
    }

    .index-status-label {
      font-size: 12px;
      line-height: 1;
      color: var(--gray-700);
      white-space: nowrap;
    }
  }

  .status-dot {
    position: absolute;
    bottom: 4px;
    right: 4px;
    width: 7px;
    height: 7px;
    border-radius: 50%;
    box-shadow: 0 0 0 1px var(--color-trans-light);
  }

  .status-dot--pending {
    background: var(--color-warning-500);
  }

  .status-dot--active {
    background: var(--color-warning-500);
    animation: blink 1.2s ease-in-out infinite;
  }

  .status-dot--complete {
    background: var(--color-success-500);
  }

  .spin {
    animation: spin 1s linear infinite;
  }
}

@keyframes blink {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.2;
  }
}

.graph-disabled {
  display: flex;
  justify-content: center;
  align-items: center;
  height: 100%;
}

.disabled-content {
  text-align: center;
  color: var(--gray-400);

  h4 {
    margin-bottom: 8px;
  }
}

.floating-panel {
  position: absolute;
  top: 60px;
  right: 10px;
  width: 300px;
  max-height: calc(100% - 60px);
  overflow-y: auto;
  z-index: 100;
  background: var(--color-trans-light);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-radius: 8px;
  border: 1px solid var(--gray-100);
  box-shadow: 0 0 4px 0px var(--shadow-2);
  font-size: 13px;

  .panel-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 10px 14px;
    border-bottom: 1px solid var(--gray-200);

    .panel-title {
      font-size: 13px;
      font-weight: 600;
      color: var(--gray-1000);
    }

    .panel-config-btn {
      padding: 2px 6px;
    }
  }

  .panel-body {
    padding: 10px 14px;
  }
}

.settings-panel {
  left: 10px;
  right: auto;
  width: min(var(--graph-search-toolbar-width), calc(100% - 20px));

  .panel-body {
    :deep(.ant-form-item) {
      margin-bottom: 12px;
    }
  }

  .settings-switch-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    min-height: 32px;
    margin: 4px 0 14px;
    color: var(--gray-800);
  }

  .settings-field-label {
    font-size: 13px;
  }

  .settings-actions {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;

    :deep(.ant-btn) {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
  }
}

.build-panel {
  .stats-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 8px;
    margin-bottom: 12px;
  }

  .stat-item {
    display: flex;
    flex-direction: column;
    align-items: center;
    padding: 6px 4px;
    border-radius: 4px;
    background: var(--gray-0);
    outline: 1px solid var(--gray-100);

    &.is-clickable {
      cursor: pointer;
      border: 1px solid var(--color-error-100);

      &:hover,
      &:focus-visible {
        background: var(--color-error-50);
        outline: none;
      }

      .stat-value,
      .stat-label {
        color: var(--color-error-700);
      }
    }

    .stat-value {
      font-size: 15px;
      font-weight: 600;
      color: var(--gray-1000);
      line-height: 1.2;
    }

    .stat-label {
      font-size: 11px;
      color: var(--gray-500);
      margin-top: 2px;
    }
  }

  .build-actions {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
}

.failed-chunk-loading {
  min-height: 180px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--gray-600);
}

.failed-chunk-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  margin-bottom: 12px;
  color: var(--gray-600);
  font-size: 12px;
}

.failed-chunk-content {
  max-height: 360px;
  overflow: auto;
  margin: 12px 0 0;
  padding: 14px;
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  background: var(--gray-50);
  color: var(--gray-900);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}

.schema-description {
  margin-bottom: 8px;
  color: var(--gray-600);
  font-size: 13px;
  line-height: 1.5;
}

.form-grid.model-config-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 180px;
  gap: 12px;

  @media (max-width: 640px) {
    grid-template-columns: 1fr;
  }
}

.form-item-hint {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--gray-600, #6b7280);
}

.graph-config-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.graph-config-footer-actions {
  display: flex;
  gap: 8px;
  margin-left: auto;
}

.settings-expand-enter-active,
.settings-expand-leave-active {
  transform-origin: top left;
  transition: transform 0.2s ease, opacity 0.2s ease;
}

.settings-expand-enter-from,
.settings-expand-leave-to {
  transform: translateY(-8px) scaleY(0.96);
  opacity: 0;
}

.slide-fade-enter-active {
  transition: all 0.25s ease-out;
}

.slide-fade-leave-active {
  transition: all 0.2s cubic-bezier(1, 0.5, 0.8, 1);
}

.slide-fade-enter-from,
.slide-fade-leave-to {
  transform: translateX(20px);
  opacity: 0;
}
</style>
