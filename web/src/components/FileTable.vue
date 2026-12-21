<template>
  <div class="file-table-container">
    <!-- 解析/批量解析/重试解析参数配置模态框 -->
    <a-modal
      v-model:open="parseConfigModalVisible"
      :title="parseConfigModalTitle"
      :confirm-loading="parseConfigModalLoading"
      width="560px"
      @cancel="handleParseConfigCancel"
    >
      <template #footer>
        <a-button key="back" @click="handleParseConfigCancel">取消</a-button>
        <a-button key="submit" type="primary" :loading="parseConfigModalLoading" @click="handleParseConfigConfirm">
          {{ discardAttempts ? '放弃进度并重新解析' : '开始解析' }}
        </a-button>
      </template>
      <div class="parse-params">
        <a-alert
          v-if="discardAttempts"
          type="warning"
          show-icon
          :message="discardOXR
            ? '重新解析会放弃原 OXR 任务和校对进度。原任务可能仍在运行，再次提交可能重复计费。'
            : '重新解析会清除已保存的识别、校对、跨页接续、图位定位和终审进度。'"
        />
        <a-alert
          v-if="isPendingParseOperation"
          class="parse-pending-alert"
          type="info"
          show-icon
          :message="`将提交 ${pendingParseTotalText} 个待解析文件，任务会在后台按批处理，可在任务中心查看进度。`"
        />
        <div v-if="canChoosePdfRecognition" class="setting-item">
          <div class="setting-label">识别方式</div>
          <div class="setting-content">
            <a-radio-group v-model:value="parseParams.pdf_parse_mode" :disabled="parseConfigModalLoading">
              <a-radio-button value="ocr">OCR识别</a-radio-button>
              <a-radio-button value="model">模型识别</a-radio-button>
            </a-radio-group>
          </div>
        </div>
        <a-alert
          v-if="isParseModelRecognition"
          type="info"
          show-icon
          message="模型识别仅应用于PDF，其他文件按原方式解析"
        />
        <div class="setting-item" v-if="!isParseModelRecognition">
          <div class="setting-label">OCR 引擎（仅应用于 PDF/图片文件）</div>
          <div class="setting-content">
            <OCRSelector
              v-model="parseParams.ocr_engine"
              :disabled="parseConfigModalLoading"
              include-disable
              @options-loaded="handleOcrOptionsLoaded"
            />
          </div>
          <p class="param-description">选择用于识别 PDF 和图片中文字的 OCR 引擎</p>
        </div>
        <div class="setting-item" v-if="isParseModelRecognition">
          <div class="setting-label">文档识别模型（必选）</div>
          <div class="setting-content">
            <ModelSelectorComponent
              :model_spec="parseParams.document_recognition_model"
              :disabled="parseConfigModalLoading"
              placeholder="选择支持图像输入的识别模型"
              display-name="short"
              clearable
              @select-model="(value) => (parseParams.document_recognition_model = value)"
            />
          </div>
        </div>
        <div class="setting-item">
          <div class="setting-label">插图解析模型（可选，仅用于 PDF 插图）</div>
          <div class="setting-content">
            <ModelSelectorComponent
              :model_spec="parseParams.image_analysis_model"
              placeholder="选择支持图像输入的模型"
              display-name="short"
              clearable
              @select-model="(value) => (parseParams.image_analysis_model = value)"
            />
          </div>
          <p class="param-description">
            {{ isParseModelRecognition ? '可与文档识别模型相同；' : '各引擎 PDF 的插图单独解析；' }}未选择模型时保留原图，不生成图片说明
          </p>
        </div>
        <div class="setting-item">
          <div>
            <div class="setting-label">{{ isParseModelRecognition || isParseOxrEnabled ? '正文校对模型（可选）' : '正文校对模型（当前引擎下不可用）' }}</div>
            <div class="setting-content">
              <ModelSelectorComponent
                :model_spec="parseParams.document_review_model"
                :disabled="parseConfigModalLoading || (!isParseModelRecognition && !isParseOxrEnabled)"
                placeholder="未选择：不启用模型校对"
                display-name="short"
                clearable
                @select-model="(value) => (parseParams.document_review_model = value)"
              />
            </div>
            <p class="param-description">{{ isParseModelRecognition ? '合并前逐页对照原图校对。' : (isParseOxrEnabled ? 'OXR 自动比对 PDF 文字层。' : '正文校对仅 OXR 与模型识别模式支持。') }}</p>
            <p v-if="isParseModelRecognition || isParseOxrEnabled" class="param-description">免费远端服务会接收文档，服务稳定性不作保证。</p>
          </div>
        </div>

      </div>
    </a-modal>

    <!-- 继续解析：仅可更换正文校对模型 -->
    <a-modal
      v-model:open="resumeModalVisible"
      title="继续解析"
      :confirm-loading="parseConfigModalLoading"
      width="560px"
      @cancel="closeResumeModal"
    >
      <div v-if="resumeModalFile">
        <p class="param-description">
          已保存识别 {{ resumeModalFile.parse_resume.saved }}/{{ resumeModalFile.parse_resume.total }} 页、校对
          {{ resumeModalFile.parse_resume.stages?.review || 0 }} 页、跨页接续
          {{ resumeModalFile.parse_resume.stages?.seam || 0 }} 处、终审
          {{ resumeModalFile.parse_resume.stages?.final || 0 }} 页，将继续使用，只补缺失和失败的部分。
        </p>
        <div class="setting-item">
          <div>
            <div class="setting-label">正文校对模型</div>
            <div class="setting-content">
              <ModelSelectorComponent
                :model_spec="resumeReviewModel"
                :disabled="parseConfigModalLoading"
                placeholder="未选择：不启用模型校对"
                display-name="short"
                clearable
                @select-model="(value) => (resumeReviewModel = value)"
              />
            </div>
            <p class="param-description">
              更换模型将清除已保存的校对、接续和终审进度并按新模型重跑；识别与图位进度保留。与当前模型相同时直接沿用。
            </p>
          </div>
        </div>
      </div>
      <template #footer>
        <a-button key="back" @click="closeResumeModal">取消</a-button>
        <a-button key="submit" type="primary" :loading="parseConfigModalLoading" @click="confirmResume">继续解析</a-button>
      </template>
    </a-modal>

    <!-- 入库/重新入库参数配置模态框 -->
    <a-modal
      v-model:open="indexConfigModalVisible"
      :title="indexConfigModalTitle"
      :confirm-loading="indexConfigModalLoading"
      width="600px"
      @cancel="handleIndexConfigCancel"
    >
      <template #footer>
        <a-button key="back" @click="handleIndexConfigCancel">取消</a-button>
        <a-button key="submit" type="primary" @click="handleIndexConfigConfirm">确定</a-button>
      </template>
      <div class="index-params">
        <a-alert
          v-if="isPendingIndexOperation"
          class="index-pending-alert"
          type="info"
          show-icon
          :message="`将提交 ${pendingIndexTotalText} 个待入库文件，任务会在后台按批处理，可在任务中心查看进度。`"
        />
        <ChunkParamsConfig
          :temp-chunk-params="indexParams"
          :show-qa-split="true"
          :show-chunk-size-overlap="true"
          :show-preset="true"
          :allow-preset-follow-default="true"
          :database-preset-id="store.database?.additional_params?.chunk_preset_id || 'general'"
        />
      </div>
    </a-modal>

    <!-- 重新结构化弹窗 -->
    <RestructureExperimentModal
      v-model:open="restructureModalVisible"
      :kb-id="store.kbId"
      :file-id="restructureFileId"
      :source-sha256="restructureSnapshot?.source_sha256 || ''"
      :prefill-model="restructurePrefillModel"
    />

    <!-- 新建文件夹模态框 -->
    <a-modal
      v-model:open="createFolderModalVisible"
      title="新建文件夹"
      :confirm-loading="createFolderLoading"
      @ok="handleCreateFolder"
    >
      <a-input
        v-model:value="newFolderName"
        placeholder="请输入文件夹名称"
        @pressEnter="handleCreateFolder"
      />
    </a-modal>

    <a-modal
      v-model:open="renameFolderModalVisible"
      title="重命名文件夹"
      :confirm-loading="renameFolderLoading"
      @ok="handleRenameFolder"
    >
      <a-input
        v-model:value="renamedFolderName"
        aria-label="文件夹名称"
        placeholder="请输入文件夹名称"
        @pressEnter="handleRenameFolder"
      />
    </a-modal>

    <FileBrowserTable
      class="knowledge-file-browser"
      :rows="files"
      :columns="columnsCompact"
      row-key="file_id"
      :breadcrumbs="fileBreadcrumbItems"
      :loading="store.fileBrowser.loading"
      :pagination="tablePagination"
      :selection="tableSelection"
      :scroll="{ x: 780 }"
      :empty-text="emptyText"
      refreshable
      :refreshing="refreshing"
      :breadcrumb-droppable="canUseFileMutations"
      @refresh="handleRefresh"
      @open-row="handleOpenRow"
      @breadcrumb-click="handleBreadcrumbPayloadClick"
      @breadcrumb-drop="handleBreadcrumbDrop"
      @page-change="handleTablePageChange"
    >
      <template #breadcrumb-suffix>
        <span v-if="isFilteredView" class="file-breadcrumb-filter">筛选结果</span>
      </template>

      <template #toolbar-actions>
        <div class="panel-actions">
          <button
            type="button"
            class="lucide-icon-btn extension-panel-action extension-panel-action-secondary file-table-mindmap-button"
            @click="emit('mindmap')"
          >
            <MapIcon :size="14" />
            <span>思维导图</span>
          </button>
          <button
            type="button"
            class="lucide-icon-btn extension-panel-action extension-panel-action-secondary file-table-search-button"
            @click="emit('search')"
          >
            <Search :size="14" />
            <span>搜索文件</span>
          </button>

          <div class="panel-actions-default">
            <a-dropdown trigger="click">
              <a-button
                type="text"
                class="panel-action-btn"
                :class="{ active: statusFilter !== 'all' }"
                title="筛选状态"
              >
                <template #icon><Filter size="16" /></template>
              </a-button>
              <template #overlay>
                <a-menu :selectedKeys="[statusFilter]" @click="handleStatusMenuClick">
                  <a-menu-item key="all">全部状态</a-menu-item>
                  <a-menu-item v-for="opt in statusOptions" :key="opt.value">
                    {{ opt.label }}
                  </a-menu-item>
                </a-menu>
              </template>
            </a-dropdown>

            <a-button
              type="text"
              v-if="!readonly"
              @click="toggleSelectionMode"
              title="多选"
              class="panel-action-btn"
              :class="{ active: isSelectionMode }"
            >
              <template #icon><CheckSquare size="16" /></template>
            </a-button>
          </div>

          <a-dropdown
            trigger="click"
            v-model:open="overflowMenuOpen"
            :overlayStyle="{ minWidth: '220px' }"
            overlayClassName="panel-overflow-popover"
          >
            <a-button type="text" class="panel-action-btn overflow-trigger" title="更多">
              <template #icon><MoreHorizontal size="16" /></template>
            </a-button>
            <template #overlay>
              <div class="overflow-menu-panel" @click.stop>
                <div class="overflow-actions">
                  <div
                    class="overflow-action-item"
                    :class="{ 'is-loading': refreshing }"
                    @click="handleRefresh"
                  >
                    <ListRestart size="16" :class="{ spin: refreshing }" />
                    <span>刷新</span>
                  </div>

                  <a-dropdown trigger="click" placement="bottomLeft">
                    <div class="overflow-action-item" :class="{ active: statusFilter !== 'all' }">
                      <Filter size="16" />
                      <span>筛选</span>
                      <span class="overflow-action-hint">{{ currentStatusLabel }}</span>
                    </div>
                    <template #overlay>
                      <a-menu :selectedKeys="[statusFilter]" @click="handleStatusMenuClick">
                        <a-menu-item key="all">全部状态</a-menu-item>
                        <a-menu-item v-for="opt in statusOptions" :key="opt.value">
                          {{ opt.label }}
                        </a-menu-item>
                      </a-menu>
                    </template>
                  </a-dropdown>

                  <div
                    class="overflow-action-item"
                    :class="{ active: isSelectionMode }"
                    v-if="!readonly"
                    @click="toggleSelectionMode"
                  >
                    <CheckSquare size="16" />
                    <span>多选</span>
                  </div>
                </div>
              </div>
            </template>
          </a-dropdown>
        </div>
      </template>

      <template #before-table>
        <div class="batch-actions" v-if="!readonly && isSelectionMode">
          <div class="batch-info">
            <a-checkbox
              :checked="isAllSelected"
              :indeterminate="isPartiallySelected"
              @change="onSelectAllChange"
              style="margin-right: 8px"
            />
            <span>{{ selectedRowKeys.length }} 项</span>
          </div>
          <div style="display: flex; gap: 2px">
            <a-button
              v-if="resumableRows.length"
              type="link"
              :loading="batchParsing"
              :disabled="lock"
              @click="resumeFiles(resumableRows, true)"
            >
              继续解析（{{ resumableRows.length }}）
            </a-button>
            <a-button
              type="link"
              @click="handleBatchParse"
              :loading="batchParsing"
              :disabled="!canBatchParse"
              :icon="h(FileText, { size: 16 })"
            >
              批量解析
            </a-button>
            <a-button type="link" @click="handleBatchReparse" :disabled="lock || !canBatchReparse" :icon="h(RotateCw, { size: 16 })">
              批量重新解析
            </a-button>
            <a-button
              type="link"
              @click="handleBatchIndex"
              :loading="batchIndexing"
              :disabled="!canBatchIndex"
              :icon="h(Database, { size: 16 })"
            >
              批量入库
            </a-button>
            <a-button
              type="link"
              danger
              @click="handleBatchDelete"
              :loading="batchDeleting"
              :disabled="!canBatchDelete"
              :icon="h(Trash2, { size: 16 })"
            >
              批量删除
            </a-button>
          </div>
        </div>
      </template>

      <template #name="{ row }">
        <span
          class="file-name-cell"
          :class="{
            'is-dragging': draggedRecord?.file_id === row.file_id,
            'is-drop-target': dragOverFolderId === row.file_id
          }"
          :draggable="canDragRow(row)"
          @dragstart="handleDragStart($event, row)"
          @dragover="handleDragOver($event, row)"
          @dragleave="handleDragLeave($event, row)"
          @drop.stop="handleDrop($event, row)"
          @dragend="resetDragState"
        >
          <template v-if="row.is_folder">
            <span class="folder-row" :title="row.filename" @click.stop="openFolder(row)">
              <FileTypeIcon is-dir :size="16" :style="{ marginRight: '8px' }" />
              <span class="file-name-text">{{ row.filename }}</span>
            </span>
          </template>
          <a-button
            v-else
            class="main-btn"
            type="link"
            :title="row.displayName || row.filename"
            @click.stop="openFileDetail(row)"
          >
            <FileTypeIcon
              :name="row.displayName || row.filename"
              :size="16"
              :style="{ marginRight: '8px' }"
            />
            <span class="file-name-text">{{ row.displayName || row.filename }}</span>
          </a-button>
        </span>
      </template>

      <template #status="{ row, text }">
        <div class="file-status-cell">
          <template v-if="!row.is_folder">
            <button
              v-if="!readonly && hasStatusAction(row)"
              type="button"
              class="file-status-pill file-status-action"
              :disabled="lock || batchParsing"
              :title="getStatusActionTitle(row)"
              @click.stop="handleStatusAction(row)"
            >
              <span v-if="getStatusIcon(text)" :class="['file-status-icon', getStatusTone(text)]">
                <component :is="getStatusIcon(text)" />
              </span>
              <span>{{ hasParseAttempt(row) ? getFilePrimaryAction(row).label : getStatusText(text) }}</span>
            </button>
            <span v-else class="file-status-pill file-status-static">
              <span v-if="getStatusIcon(text)" :class="['file-status-icon', getStatusTone(text)]">
                <component :is="getStatusIcon(text)" />
              </span>
              <span>{{ getStatusText(text) }}</span>
            </span>
            <span v-if="row.parse_resume" class="saved-pages" :title="parseProgressTitle(row.parse_resume)">
              {{ parseProgressLabel(row.parse_resume) }}
            </span>
          </template>
        </div>
      </template>

      <template #cell-file_size="{ row }">
        <span v-if="row.is_folder" class="file-size-cell">-</span>
        <span v-else class="file-size-cell">{{ formatFileSize(row.file_size) }}</span>
      </template>

      <template #cell-created_by="{ row }">
        <span v-if="row.is_virtual_folder || !row.created_by" class="file-creator-empty">-</span>
        <a-tooltip v-else :title="row.created_by_name || row.created_by">
          <span class="file-creator">
            <FallbackAvatar
              :src="row.created_by_avatar"
              :default-src="generatePixelAvatar(row.created_by)"
              :name="row.created_by_name || row.created_by"
              :seed="row.created_by"
              kind="user"
              :size="24"
              :alt="row.created_by_name || row.created_by"
            />
            <span class="file-creator-name">{{ row.created_by_name || row.created_by }}</span>
          </span>
        </a-tooltip>
      </template>

      <template #cell-created_at="{ row, text }">
        <span class="file-time-cell">
          {{ row.is_virtual_folder ? '-' : formatFileTableTime(text) }}
        </span>
      </template>

      <template #row-actions="{ row }">
        <div class="table-row-actions">
          <a-popover
            v-if="!row.is_virtual_folder"
            placement="bottomRight"
            trigger="click"
            overlayClassName="file-action-popover"
            v-model:open="popoverVisibleMap[row.file_id]"
          >
            <template #content>
              <div class="file-action-list">
                <template v-if="row.is_folder">
                  <a-button
                    v-if="canUseFileMutations"
                    type="text"
                    block
                    @click="showRenameFolderModal(row)"
                  >
                    <template #icon><component :is="h(Pencil)" size="14" /></template>
                    重命名
                  </a-button>
                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    @click="showCreateFolderModal(row.file_id)"
                  >
                    <template #icon><component :is="h(FolderPlus)" size="14" /></template>
                    新建子文件夹
                  </a-button>
                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    danger
                    @click="handleDeleteFolder(row)"
                  >
                    <template #icon><component :is="h(Trash2)" size="14" /></template>
                    删除文件夹
                  </a-button>
                </template>
                <template v-else>
                  <a-button
                    v-if="row.status === 'indexed' || row.status === 'done'"
                    type="text"
                    block
                    @click="openFileGraph(row)"
                  >
                    <template #icon><component :is="h(Network)" size="14" /></template>
                    知识图谱
                  </a-button>

                  <a-button
                    type="text"
                    block
                    @click="handleDownloadFile(row)"
                    :disabled="lock || !canDownloadFile(row)"
                  >
                    <template #icon><component :is="h(Download)" size="14" /></template>
                    下载文件
                  </a-button>

                  <!-- Parse Action -->
                  <a-button
                    v-if="!readonly && canParseFile(row)"
                    type="text"
                    block
                    @click="handleParseFile(row)"
                    :disabled="lock || batchParsing"
                  >
                    <template #icon><component :is="h(FileText)" size="14" /></template>
                    {{ getFilePrimaryAction(row)?.label || '解析文件' }}
                  </a-button>

                  <a-button
                    v-if="!readonly && (canReparseFile(row) || canResumeParse(row))"
                    type="text"
                    block
                    @click="handleReparseFile(row)"
                    :disabled="lock"
                  >
                    <template #icon><component :is="h(RotateCw)" size="14" /></template>
                    重新解析
                  </a-button>

                  <!-- Index Action -->
                  <a-button
                    v-if="!readonly && getFilePrimaryAction(row)?.type === FILE_ACTIONS.INDEX"
                    type="text"
                    block
                    @click="handleIndexFile(row)"
                    :disabled="lock"
                  >
                    <template #icon><component :is="h(Database)" size="14" /></template>
                    {{ getFilePrimaryAction(row)?.label || '入库' }}
                  </a-button>

                  <!-- Reindex Action -->
                  <a-button
                    v-if="!readonly && canReindexFile(row)"
                    type="text"
                    block
                    @click="handleReindexFile(row)"
                    :disabled="lock"
                  >
                    <template #icon><component :is="h(RotateCw)" size="14" /></template>
                    重新入库
                  </a-button>

                  <!-- Restructure Action -->
                  <a-button
                    v-if="!readonly && canRestructureFile(row)"
                    type="text"
                    block
                    @click="handleRestructureFile(row)"
                    :disabled="lock"
                  >
                    <template #icon><component :is="h(FlaskConical)" size="14" /></template>
                    重新结构化
                  </a-button>

                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    danger
                    @click="handleDeleteFile(row.file_id)"
                    :disabled="!canDeleteFile(row, lock)"
                  >
                    <template #icon><component :is="h(Trash2)" size="14" /></template>
                    删除文件
                  </a-button>
                </template>
              </div>
            </template>
            <a-button type="text" :icon="h(Ellipsis)" class="action-trigger-btn" />
          </a-popover>
          <span v-else class="action-placeholder"></span>
        </div>
      </template>
    </FileBrowserTable>
  </div>
</template>

<script setup>
import { ref, computed, h, watch } from 'vue'
import { useDatabaseStore } from '@/stores/database'
import { useConfigStore } from '@/stores/config'
import OCRSelector from '@/components/OCRSelector.vue'
import ModelSelectorComponent from '@/components/ModelSelectorComponent.vue'
import RestructureExperimentModal from '@/components/knowledge/RestructureExperimentModal.vue'
import { resolveDocumentParseParams, buildDocumentParseParams } from '@/utils/document_parse_params'
import { message, Modal } from 'ant-design-vue'
import { documentApi } from '@/apis/knowledge_api'
import {
  FILE_ACTIONS,
  FILE_STATUS_FILTER_OPTIONS,
  canDeleteFile,
  canDownloadFile,
  canIndexFile,
  canOpenFileDetail,
  canParseFile,
  canReindexFile,
  canReparseFile,
  canResumeParse,
  hasParseAttempt,
  canRestructureFile,
  canSelectFile,
  getFilePrimaryAction,
  getFileStatusSortWeight,
  getFileStatusView
} from '@/utils/knowledge_file_policy'
import {
  canDragKnowledgeFile,
  canDropKnowledgeFileIntoFolder,
  canMutateKnowledgeFiles
} from '@/utils/knowledgeFileMutations'
import {
  CheckCircleFilled,
  HourglassFilled,
  CloseCircleFilled,
  ClockCircleFilled,
  FileTextFilled
} from '@ant-design/icons-vue'
import {
  Trash2,
  Download,
  RotateCw,
  ListRestart,
  Ellipsis,
  FolderPlus,
  CheckSquare,
  FileText,
  FlaskConical,
  Database,
  Filter,
  MoreHorizontal,
  Network,
  Pencil,
  Search,
  Map as MapIcon
} from '@lucide/vue'

const store = useDatabaseStore()

const emit = defineEmits(['mindmap', 'search', 'open-graph'])

const props = defineProps({
  readonly: { type: Boolean, default: false }
})

const readonly = computed(() => props.readonly)

const applyFilters = async (overrides = {}) => {
  const nextStatus = overrides.status ?? statusFilter.value
  const recursive = nextStatus !== 'all'
  const currentFolder = folderBreadcrumbs.value[folderBreadcrumbs.value.length - 1]
  const isVirtualFolder = Boolean(currentFolder?.is_virtual_folder)
  const parentId = isVirtualFolder
    ? currentFolder?.parent_id || null
    : currentFolder?.file_id || null
  const pathPrefix = isVirtualFolder ? currentFolder?.path_prefix || '' : ''
  await store.loadDocumentFiles({
    page: 1,
    parentId: recursive ? null : parentId,
    pathPrefix: recursive ? '' : pathPrefix,
    status: nextStatus,
    recursive
  })
}

const handleStatusMenuClick = async (e) => {
  statusFilter.value = e.key
  await applyFilters({ status: e.key })
}

const statusIconMap = {
  success: CheckCircleFilled,
  progress: HourglassFilled,
  error: CloseCircleFilled,
  clock: ClockCircleFilled,
  file: FileTextFilled
}

const getStatusText = (status) => getFileStatusView(status).label

const getStatusTone = (status) => getFileStatusView(status).tone

const getStatusIcon = (status) => {
  const icon = getFileStatusView(status).icon
  return statusIconMap[icon] || null
}

const hasStatusAction = (record) => {
  return Boolean(getFilePrimaryAction(record))
}

/** 文件列表展示可核实的本地进度或远端提交状态。 */
const parseProgressLabel = ({ oxr, stages, saved, total }) => {
  if (!oxr) return `已存 ${saved}/${total} 页`
  if (oxr === 'failed') return 'OXR 已失败'
  if (oxr === 'unknown') return '提交待确认'
  const count = stages.issue + stages.formula
  return count ? `已存 ${count} 项` : 'OXR 已提交'
}

/** 按实际处理单元说明已保存成果，远端任务编号留在服务端。 */
const parseProgressTitle = ({ oxr, stages, saved, total }) => {
  if (oxr === 'unknown') return '未收到 OXR 任务编号，请先确认远端是否已接收文件'
  if (oxr === 'failed') return 'OXR 已报告失败，请检查服务后重新解析'
  if (oxr) return `可续查原 OXR 任务，已保存校对 ${stages.issue} 项、公式草稿 ${stages.formula} 项`
  return `已保存识别 ${saved}/${total} 页、校对 ${stages.review} 页、跨页接续 ${stages.seam} 处、图位定位 ${stages.location} 页、终审 ${stages.final} 页`
}

const getStatusActionTitle = (record) => {
  const action = getFilePrimaryAction(record)
  if (hasParseAttempt(record)) return parseProgressTitle(record.parse_resume)
  if (action) return action.label
  return getStatusText(record.status)
}

const files = computed(() => store.documentFiles || [])
const folderBreadcrumbs = computed(() => store.folderBreadcrumbs || [])
const fileBreadcrumbItems = computed(() =>
  folderBreadcrumbs.value.map((item, index) => ({
    ...item,
    key: item.file_id || `root-${index}`,
    name: item.filename || '全部文件',
    dropDisabled: Boolean(item.is_virtual_folder)
  }))
)
const isFilteredView = computed(() => Boolean(store.fileBrowser.recursive))
const isVirtualPathView = computed(() => Boolean(store.fileBrowser.pathPrefix))
const refreshing = computed(() => store.state.databaseLoading || store.fileBrowser.loading)
const lock = computed(() => store.state.lock)
const batchDeleting = computed(() => store.state.batchDeleting)
const batchParsing = computed(() => store.state.chunkLoading)
const batchIndexing = computed(() => store.state.chunkLoading)
const selectedRowKeys = computed({
  get: () => store.selectedRowKeys,
  set: (keys) => (store.selectedRowKeys = keys)
})

const isSelectionMode = ref(false)
const overflowMenuOpen = ref(false)

const currentStatusLabel = computed(() => {
  if (statusFilter.value === 'all') return ''
  const opt = statusOptions.find((o) => o.value === statusFilter.value)
  return opt ? opt.label : ''
})

const allSelectableFiles = computed(() =>
  files.value.filter((file) => canSelectFile(file, lock.value))
)

const isAllSelected = computed(() => {
  const selectableIds = allSelectableFiles.value.map((f) => f.file_id)
  if (selectableIds.length === 0) return false
  return selectableIds.every((id) => selectedRowKeys.value.includes(id))
})

const isPartiallySelected = computed(() => {
  const selectableIds = allSelectableFiles.value.map((f) => f.file_id)
  const selectedCount = selectableIds.filter((id) => selectedRowKeys.value.includes(id)).length
  return selectedCount > 0 && selectedCount < selectableIds.length
})

const onSelectAllChange = (e) => {
  if (e.target.checked) {
    selectedRowKeys.value = allSelectableFiles.value.map((f) => f.file_id)
  } else {
    selectedRowKeys.value = []
  }
}

const popoverVisibleMap = ref({})
const closePopover = (fileId) => {
  if (fileId) {
    popoverVisibleMap.value[fileId] = false
  }
}

/** 从文件行打开对应的单篇图谱。 */
const openFileGraph = (file) => {
  closePopover(file.file_id)
  emit('open-graph', file)
}

// 新建文件夹相关
const createFolderModalVisible = ref(false)
const newFolderName = ref('')
const createFolderLoading = ref(false)
const currentParentId = ref(null)

const showCreateFolderModal = (parentId = null) => {
  if (typeof parentId === 'string') {
    closePopover(parentId)
  }
  newFolderName.value = ''
  // 如果是事件对象（来自顶部按钮点击），则设为null
  if (parentId && typeof parentId === 'object') {
    parentId = store.fileBrowser.parentId
  }
  currentParentId.value = parentId ?? store.fileBrowser.parentId
  createFolderModalVisible.value = true
}

defineExpose({
  showCreateFolderModal,
  applyStatusFilter: async (status) => {
    statusFilter.value = status
    await applyFilters({ status })
  },
  startPendingIndex: (count) => startPendingIndex(count),
  startPendingParse: (count) => startPendingParse(count),
  getCurrentFolderId: () => store.fileBrowser.parentId,
  refresh: () => handleRefresh()
})

const openFolder = async (record) => {
  statusFilter.value = 'all'
  await store.enterFolder(record)
}

const toggleSelectionMode = () => {
  isSelectionMode.value = !isSelectionMode.value
  if (!isSelectionMode.value) {
    selectedRowKeys.value = []
  }
}

const refreshAfterMutation = async () => {
  try {
    await handleRefresh()
  } catch (error) {
    console.error(error)
    message.warning('操作已完成，但列表刷新失败，请手动刷新')
  }
}

const handleCreateFolder = async () => {
  if (!newFolderName.value.trim()) {
    message.warning('请输入文件夹名称')
    return
  }

  createFolderLoading.value = true
  try {
    await documentApi.createFolder(store.kbId, newFolderName.value, currentParentId.value)
    message.success('创建成功')
    createFolderModalVisible.value = false
    await refreshAfterMutation()
  } catch (error) {
    console.error(error)
    message.error('创建失败: ' + (error.message || '未知错误'))
  } finally {
    createFolderLoading.value = false
  }
}

const renameFolderModalVisible = ref(false)
const renameFolderLoading = ref(false)
const renamedFolderName = ref('')
const folderBeingRenamed = ref(null)

const showRenameFolderModal = (record) => {
  if (!canUseFileMutations.value || record.is_virtual_folder) return
  closePopover(record.file_id)
  folderBeingRenamed.value = record
  renamedFolderName.value = record.filename || ''
  renameFolderModalVisible.value = true
}

const handleRenameFolder = async () => {
  if (!canUseFileMutations.value || !folderBeingRenamed.value) return
  const folderName = renamedFolderName.value.trim()
  if (!folderName) {
    message.warning('请输入文件夹名称')
    return
  }

  renameFolderLoading.value = true
  try {
    await documentApi.renameFolder(store.kbId, folderBeingRenamed.value.file_id, folderName)
    renameFolderModalVisible.value = false
    message.success('重命名成功')
    await refreshAfterMutation()
  } catch (error) {
    console.error(error)
    message.error('重命名失败: ' + (error.message || '未知错误'))
  } finally {
    renameFolderLoading.value = false
  }
}

const draggedRecord = ref(null)
const dragOverFolderId = ref(null)

const canUseFileMutations = computed(() =>
  canMutateKnowledgeFiles({
    readonly: readonly.value,
    locked: lock.value,
    filtered: isFilteredView.value,
    virtualPath: isVirtualPathView.value
  })
)

const canDragRow = (record) =>
  canDragKnowledgeFile({
    enabled: canUseFileMutations.value,
    record,
    breadcrumbs: fileBreadcrumbItems.value,
    files: files.value
  })

const canDropInto = (target) => canDropKnowledgeFileIntoFolder(draggedRecord.value, target)

const resetDragState = () => {
  draggedRecord.value = null
  dragOverFolderId.value = null
}

const handleDragStart = (event, record) => {
  if (!canDragRow(record)) {
    event.preventDefault()
    return
  }
  draggedRecord.value = record
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('text/plain', record.file_id)
}

const handleDragOver = (event, target) => {
  if (!canDropInto(target)) return
  event.preventDefault()
  event.dataTransfer.dropEffect = 'move'
  dragOverFolderId.value = target.file_id
}

const handleDragLeave = (event, target) => {
  if (event.currentTarget.contains(event.relatedTarget)) return
  if (dragOverFolderId.value === target.file_id) dragOverFolderId.value = null
}

const moveDocument = async (record, targetFolderId) => {
  if (!canUseFileMutations.value || !record || record.is_virtual_folder) return
  try {
    await documentApi.moveDocument(store.kbId, record.file_id, targetFolderId)
    message.success(`已将“${record.filename}”移动到目标文件夹`)
    await refreshAfterMutation()
  } catch (error) {
    console.error(error)
    message.error('移动失败: ' + (error.message || '未知错误'))
  }
}

const handleDrop = async (event, target) => {
  if (!canDropInto(target)) return
  event.preventDefault()
  const record = draggedRecord.value
  resetDragState()
  await moveDocument(record, target.file_id)
}

const handleBreadcrumbDrop = async ({ item }) => {
  if (!draggedRecord.value || item.dropDisabled) return
  const record = draggedRecord.value
  resetDragState()
  await moveDocument(record, item.file_id || null)
}

// 入库/重新入库参数配置相关
const indexConfigModalVisible = ref(false)
const indexConfigModalLoading = computed(() => store.state.chunkLoading)
const indexConfigModalTitle = ref('入库参数配置')

// 解析/批量解析/重试解析参数配置相关
const DEFAULT_OCR_ENGINE = 'disable'
const configStore = useConfigStore()

const parseConfigModalVisible = ref(false)
const parseConfigModalLoading = computed(() => store.state.chunkLoading)
const parseConfigModalTitle = ref('解析参数配置')
const currentParseFileIds = ref([])
const isBatchParseOperation = ref(false)
const isPendingParseOperation = ref(false)
const pendingParseTotal = ref(0)
const defaultOcrEngine = ref('')

const isReparseOperation = ref(false)
const discardAttempts = ref(null)
const discardOXR = ref(false)
const canChoosePdfRecognition = ref(true)
const isParseModelRecognition = computed(() => parseParams.value.pdf_parse_mode === 'model')
const isParseOxrEnabled = computed(() => !isParseModelRecognition.value && parseParams.value.ocr_engine === 'oxr_ocr')
const parseParams = ref(resolveDocumentParseParams({}, configStore.config, defaultOcrEngine.value))

const pendingParseTotalText = computed(() =>
  Number(pendingParseTotal.value || 0).toLocaleString('zh-CN')
)

const handleOcrOptionsLoaded = (data) => {
  defaultOcrEngine.value = data?.default_engine || DEFAULT_OCR_ENGINE
  if (!parseParams.value.ocr_engine) {
    parseParams.value.ocr_engine = configStore.config?.default_ocr_engine || defaultOcrEngine.value
  }
}

const resetParseParams = (processingParams = null, allowModelRecognition = true) => {
  canChoosePdfRecognition.value = allowModelRecognition
  const saved = allowModelRecognition ? processingParams || {} : { ...processingParams, pdf_parse_mode: 'ocr' }
  parseParams.value = resolveDocumentParseParams(saved, configStore.config, defaultOcrEngine.value)
}

const createDefaultIndexParams = () => ({
  chunk_preset_id: DEFAULT_CHUNK_PRESET_ID,
  chunk_parser_config: {}
})

const indexParams = ref(createDefaultIndexParams())

const buildIndexParamsPayload = () => {
  return buildChunkParamsPayload(indexParams.value, {
    includeSizeOverlap: true
  })
}
const currentIndexFileIds = ref([])
const isBatchIndexOperation = ref(false)
const isPendingIndexOperation = ref(false)
const pendingIndexTotal = ref(0)
const pendingIndexTotalText = computed(() =>
  Number(pendingIndexTotal.value || 0).toLocaleString('zh-CN')
)

const pageSizeOptions = ['100', '300', '500']

// 表格分页配置
const tablePagination = computed(() => ({
  current: store.fileBrowser.page,
  pageSize: store.fileBrowser.pageSize,
  total: store.fileBrowser.total,
  showSizeChanger: true,
  showTotal: (total) => `共 ${total} 项`,
  pageSizeOptions,
  hideOnSinglePage: true
}))

// 处理页码和每页条数切换
const handleTablePageChange = ({ page, pageSize }) => {
  store.loadDocumentFiles({
    page,
    pageSize
  })
}

const statusFilter = ref('all')
const statusOptions = FILE_STATUS_FILTER_OPTIONS

// 紧凑表格列定义
const columnsCompact = [
  {
    title: '文件名',
    dataIndex: 'filename',
    key: 'filename',
    ellipsis: true,
    sorter: (a, b) => {
      if (a.is_folder && !b.is_folder) return -1
      if (!a.is_folder && b.is_folder) return 1
      return (a.filename || '').localeCompare(b.filename || '')
    },
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '大小',
    dataIndex: 'file_size',
    key: 'file_size',
    width: 114,
    sorter: (a, b) => Number(a.file_size || 0) - Number(b.file_size || 0),
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '创建人',
    dataIndex: 'created_by',
    key: 'created_by',
    width: 120
  },
  {
    title: '状态',
    dataIndex: 'status',
    key: 'status',
    width: 110,
    sorter: (a, b) => {
      return getFileStatusSortWeight(a) - getFileStatusSortWeight(b)
    },
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '时间',
    dataIndex: 'created_at',
    key: 'created_at',
    width: 160,
    sorter: (a, b) => new Date(b.created_at || 0) - new Date(a.created_at || 0),
    sortDirections: ['ascend', 'descend']
  },
  { title: '操作', key: 'action', dataIndex: 'file_id', width: 64, align: 'center' }
]

// 空状态文本
const emptyText = computed(() => {
  return '暂无文件'
})

// 计算是否可以批量删除
const canBatchDelete = computed(() => {
  return selectedRowKeys.value.some((key) => {
    const file = files.value.find((f) => f.file_id === key)
    return canSelectFile(file, lock.value)
  })
})

// 计算是否可以批量解析
const canBatchParse = computed(() => {
  return selectedRowKeys.value.some((key) => {
    const file = files.value.find((f) => f.file_id === key)
    return !lock.value && canParseFile(file) && !hasParseAttempt(file)
  })
})

// 计算是否可以批量入库
const canBatchIndex = computed(() => {
  return selectedRowKeys.value.some((key) => {
    const file = files.value.find((f) => f.file_id === key)
    return !lock.value && canIndexFile(file)
  })
})

const handleRefresh = async () => {
  await Promise.all([
    store.getDatabaseInfo(undefined, true, true),
    store.loadDocumentFiles({ isBackground: true })
  ])
}

const handleBreadcrumbClick = async (index) => {
  statusFilter.value = 'all'
  await store.goToFolder(index)
}

const handleBreadcrumbPayloadClick = async ({ index }) => {
  await handleBreadcrumbClick(index)
}

const handleOpenRow = (record) => {
  if (record.is_folder) {
    openFolder(record)
    return
  }
  openFileDetail(record)
}

const onSelectChange = (keys, selectedRows) => {
  // 只保留非文件夹的文件ID
  const fileKeys = selectedRows.filter((row) => !row.is_folder).map((row) => row.file_id)

  selectedRowKeys.value = fileKeys
}

const getCheckboxProps = (record) => ({
  disabled: !canSelectFile(record, lock.value)
})

const tableSelection = computed(() => {
  if (readonly.value || !isSelectionMode.value) return null
  return {
    selectedRowKeys: selectedRowKeys.value,
    onChange: onSelectChange,
    getCheckboxProps
  }
})

const handleDeleteFile = (fileId) => {
  if (readonly.value) return
  store.handleDeleteFile(fileId)
  closePopover(fileId)
}

const handleDeleteFolder = (record) => {
  if (readonly.value) return
  closePopover(record.file_id)
  Modal.confirm({
    title: '删除文件夹',
    content: `确定要删除文件夹 "${record.filename}" 及其包含的所有内容吗？`,
    okText: '确认',
    cancelText: '取消',
    onOk: async () => {
      try {
        await store.deleteFile(record.file_id)
        message.success('删除成功')
      } catch {
        // Error handled in store but we can add extra handling if needed
      }
    }
  })
}

const handleBatchDelete = () => {
  if (readonly.value) return
  store.handleBatchDelete()
}

const resumableRows = computed(() =>
  files.value.filter((row) => canResumeParse(row) && selectedRowKeys.value.includes(row.file_id))
)

const resumeModalVisible = ref(false)
const resumeModalFile = ref(null)
const resumeReviewModel = ref('')

/** 打开继续解析弹窗，预填当前校对模型。 */
const openResumeModal = (record) => {
  if (readonly.value || lock.value || !canResumeParse(record)) return
  resumeModalFile.value = record
  resumeReviewModel.value = record.parse_resume.review_model || ''
  resumeModalVisible.value = true
}

const closeResumeModal = () => {
  resumeModalVisible.value = false
  resumeModalFile.value = null
  resumeReviewModel.value = ''
}

/** 校对模型不变时沿用原参数；变化时仅提交校对模型，由后端清除校对进度。 */
const confirmResume = async () => {
  const record = resumeModalFile.value
  if (!record) return
  const nextModel = (resumeReviewModel.value || '').trim()
  const params = nextModel && nextModel !== (record.parse_resume.review_model || '')
    ? { document_review_model: nextModel }
    : {}
  resumeModalVisible.value = false
  resumeModalFile.value = null
  await resumeFiles([record], false, params)
  resumeReviewModel.value = ''
}

/** 提交选中失败文件的当前版本，保留原参数。 */
const resumeFiles = async (rows, batch = false, params = {}) => {
  if (readonly.value || lock.value || batchParsing.value || !rows.length) return
  const versions = Object.fromEntries(rows.map((row) => [row.file_id, row.parse_resume.attempt_id]))
  const submitted = await store.parseFiles(Object.keys(versions), params, false, versions)
  if (submitted && batch) selectedRowKeys.value = []
  if (!submitted) await store.loadDocumentFiles({ isBackground: true })
}

const canBatchReparse = computed(() => selectedRowKeys.value.some((key) =>
  canReparseFile(files.value.find((file) => file.file_id === key))))

const handleBatchReparse = () => {
  if (readonly.value || lock.value) return
  const ids = selectedRowKeys.value.filter((key) => canReparseFile(files.value.find((file) => file.file_id === key)))
  if (!ids.length) return
  currentParseFileIds.value = ids
  isReparseOperation.value = true
  isBatchParseOperation.value = true
  isPendingParseOperation.value = false
  pendingParseTotal.value = 0
  parseConfigModalTitle.value = '批量重新解析参数配置'
  resetParseParams()
  parseConfigModalVisible.value = true
}

const handleReparseFile = async (record) => {
  if (readonly.value || lock.value || !(canReparseFile(record) || canResumeParse(record))) return
  await handleParseFile(record, true)
}

const handleBatchParse = async () => {
  isReparseOperation.value = false
  if (readonly.value) return
  const validKeys = selectedRowKeys.value.filter((key) => {
    const file = files.value.find((f) => f.file_id === key)
    return canParseFile(file) && !hasParseAttempt(file)
  })

  if (validKeys.length === 0) {
    message.warning('没有可解析的文件')
    return
  }

  currentParseFileIds.value = [...validKeys]
  isBatchParseOperation.value = true
  isPendingParseOperation.value = false
  pendingParseTotal.value = 0
  parseConfigModalTitle.value = '批量解析参数配置'
  resetParseParams()
  parseConfigModalVisible.value = true
}

const startPendingParse = (count = 0) => {
  isReparseOperation.value = false
  if (lock.value) {
    message.warning('当前有文件处理中，请稍后再试')
    return false
  }

  const total = Number(count || 0)
  if (total <= 0) {
    message.info('没有待解析文档')
    return false
  }

  currentParseFileIds.value = []
  isBatchParseOperation.value = false
  isPendingParseOperation.value = true
  pendingParseTotal.value = total
  parseConfigModalTitle.value = '待解析文件参数配置'
  resetParseParams()
  parseConfigModalVisible.value = true
  return true
}

const handleBatchIndex = async () => {
  const validKeys = selectedRowKeys.value.filter((key) => {
    const file = files.value.find((f) => f.file_id === key)
    return canIndexFile(file)
  })

  if (validKeys.length === 0) {
    message.warning('没有可入库的文件')
    return
  }

  currentIndexFileIds.value = [...validKeys]
  isBatchIndexOperation.value = true
  isPendingIndexOperation.value = false
  pendingIndexTotal.value = 0
  indexConfigModalTitle.value = '批量入库参数配置'
  indexConfigModalVisible.value = true
}

const startPendingIndex = (count = 0) => {
  if (lock.value) {
    message.warning('当前有文件处理中，请稍后再试')
    return false
  }

  const total = Number(count || 0)
  if (total <= 0) {
    message.info('没有待入库文档')
    return false
  }

  currentIndexFileIds.value = []
  isBatchIndexOperation.value = false
  isPendingIndexOperation.value = true
  pendingIndexTotal.value = total
  indexConfigModalTitle.value = '待入库文件参数配置'
  resetIndexParams()
  indexConfigModalVisible.value = true
  return true
}

const openFileDetail = (record) => {
  if (!canOpenFileDetail(record)) {
    message.error('文件未处理完成，请稍后再试')
    return
  }
  store.openFileDetail(record.file_id)
}

const handleDownloadFile = async (record) => {
  closePopover(record.file_id)
  const kbId = store.kbId
  if (!kbId) {
    console.error('无法获取数据库ID，数据库ID:', store.kbId, '记录:', record)
    message.error('无法获取数据库ID，请刷新页面后重试')
    return
  }

  console.log('开始下载文件:', { kbId, fileId: record.file_id, record })

  try {
    const response = await documentApi.downloadDocument(kbId, record.file_id)

    const contentDisposition = response.headers.get('content-disposition')
    const filename = parseDownloadFilename(contentDisposition) || record.filename
    // 创建blob并下载
    const blob = await response.blob()
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    link.style.display = 'none'
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(url)
  } catch (error) {
    console.error('下载文件时出错:', error)
    const errorMessage = error.message || '下载失败，请稍后重试'
    message.error(errorMessage)
  }
}

const handleParseFile = async (record, reparse = false) => {
  closePopover(record.file_id)
  if (!reparse && canResumeParse(record)) return openResumeModal(record)
  isReparseOperation.value = reparse || hasParseAttempt(record)
  discardOXR.value = Boolean(record.parse_resume?.oxr)
  discardAttempts.value = hasParseAttempt(record)
    ? { [record.file_id]: record.parse_resume.attempt_id }
    : null
  currentParseFileIds.value = [record.file_id]
  isBatchParseOperation.value = false
  isPendingParseOperation.value = false
  pendingParseTotal.value = 0
  parseConfigModalTitle.value = isReparseOperation.value
    ? '重新解析参数配置'
    : record.status === 'error_parsing' ? '重试解析参数配置' : '解析参数配置'

  const { file_type: fileType, filename, processing_params: processingParams } = await loadRecordMetadata(record)
  const isPdf =
    fileType == null ? filename?.toLowerCase().endsWith('.pdf') === true : fileType.toLowerCase() === 'pdf'
  resetParseParams(processingParams, isPdf)

  parseConfigModalVisible.value = true
}

const handleParseConfigConfirm = async () => {
  try {
    const params = buildDocumentParseParams(parseParams.value)
    const result = isPendingParseOperation.value
      ? await store.parsePendingFiles(params, pendingParseTotal.value)
      : await store.parseFiles(currentParseFileIds.value, params, isReparseOperation.value, discardAttempts.value)
    if (result) {
      discardAttempts.value = null
      currentParseFileIds.value = []
      pendingParseTotal.value = 0
      if (isBatchParseOperation.value || isPendingParseOperation.value) {
        selectedRowKeys.value = []
      }
      parseConfigModalVisible.value = false
      isBatchParseOperation.value = false
      isPendingParseOperation.value = false
      resetParseParams()
    }
  } catch (error) {
    console.error('解析失败:', error)
    const errorMessage = error.message || '解析失败，请稍后重试'
    message.error(errorMessage)
  }
}

const handleParseConfigCancel = () => {
  discardAttempts.value = null
  isReparseOperation.value = false
  parseConfigModalVisible.value = false
  currentParseFileIds.value = []
  isBatchParseOperation.value = false
  isPendingParseOperation.value = false
  pendingParseTotal.value = 0
  resetParseParams()
}

const handleStatusAction = async (record) => {
  if (lock.value || !hasStatusAction(record)) return

  const action = getFilePrimaryAction(record)
  if (action?.type === FILE_ACTIONS.PARSE) {
    await handleParseFile(record)
    return
  }

  if (action?.type === FILE_ACTIONS.INDEX) {
    await handleIndexFile(record)
  }
}

const resetIndexParams = (processingParams = null) => {
  if (!processingParams) {
    indexParams.value = createDefaultIndexParams()
    return
  }

  const chunkParserConfig = processingParams.chunk_parser_config
  indexParams.value = {
    chunk_preset_id: processingParams.chunk_preset_id || DEFAULT_CHUNK_PRESET_ID,
    chunk_parser_config: isPlainObject(chunkParserConfig) ? { ...chunkParserConfig } : {}
  }
}

const loadRecordMetadata = async (record) => {
  const detail = await documentApi.getDocumentBasicInfo(store.kbId, record.file_id)
  return detail?.meta || record
}

const handleIndexFile = async (record) => {
  closePopover(record.file_id)
  currentIndexFileIds.value = [record.file_id]
  isBatchIndexOperation.value = false
  isPendingIndexOperation.value = false
  pendingIndexTotal.value = 0
  indexConfigModalTitle.value = '入库参数配置'

  const { processing_params: processingParams } = await loadRecordMetadata(record)
  resetIndexParams(
    record.status === 'parsed'
      ? { ...processingParams, chunk_preset_id: DEFAULT_CHUNK_PRESET_ID }
      : processingParams
  )

  indexConfigModalVisible.value = true
}

const handleReindexFile = async (record) => {
  closePopover(record.file_id)
  currentIndexFileIds.value = [record.file_id]
  isBatchIndexOperation.value = false
  isPendingIndexOperation.value = false
  pendingIndexTotal.value = 0
  indexConfigModalTitle.value = '重新入库参数配置'

  const { processing_params: processingParams } = await loadRecordMetadata(record)
  resetIndexParams(processingParams)

  indexConfigModalVisible.value = true
}

// 重新结构化相关
const restructureModalVisible = ref(false)
const restructureFileId = ref(null)
const restructureSnapshot = ref(null)
const restructurePrefillModel = ref('')

/** 两段式检查：行级便宜先判，论文预设与快照核对在点击时做，最终由后端裁决。 */
const handleRestructureFile = async (record) => {
  if (readonly.value || lock.value || !canRestructureFile(record)) return
  closePopover(record.file_id)
  const meta = await loadRecordMetadata(record)
  const preset = meta?.processing_params?.chunk_preset_id
  if (preset && preset !== 'paper') {
    message.info('仅论文分块的 PDF 支持重新结构化')
    return
  }
  const snapshot = await documentApi.getExperimentCards(store.kbId, record.file_id)
  if (['pending', 'running'].includes(snapshot.status)) {
    message.info('已有结构化任务进行中，请等待完成或先取消')
    return
  }
  if (snapshot.status === 'stale') {
    message.warning('正文已变化，请重新入库后再结构化')
    return
  }
  if (!snapshot.source_sha256) {
    message.warning('正文读取失败，请刷新后重试')
    return
  }
  restructureFileId.value = record.file_id
  restructureSnapshot.value = snapshot
  restructurePrefillModel.value =
    snapshot.model_spec || store.database?.llm_model_spec || configStore.config?.default_ingestion_model || ''
  restructureModalVisible.value = true
}

// 入库确认 (统一处理 Index 和 Reindex)
const handleIndexConfigConfirm = async () => {
  try {
    const params = buildIndexParamsPayload()
    const result = isPendingIndexOperation.value
      ? await store.indexPendingFiles(params, pendingIndexTotal.value)
      : await store.indexFiles(currentIndexFileIds.value, params)
    if (result) {
      currentIndexFileIds.value = []
      pendingIndexTotal.value = 0
      // 清空选择
      if (isBatchIndexOperation.value || isPendingIndexOperation.value) {
        selectedRowKeys.value = []
      }
      // 关闭模态框
      indexConfigModalVisible.value = false

      isBatchIndexOperation.value = false
      isPendingIndexOperation.value = false
      resetIndexParams()
    } else {
      // message.error(`入库失败: ${result.message}`); // store already shows message
    }
  } catch (error) {
    console.error('入库失败:', error)
    const errorMessage = error.message || '入库失败，请稍后重试'
    message.error(errorMessage)
  }
}

// 入库取消
const handleIndexConfigCancel = () => {
  indexConfigModalVisible.value = false
  currentIndexFileIds.value = []
  isBatchIndexOperation.value = false
  isPendingIndexOperation.value = false
  pendingIndexTotal.value = 0
  resetIndexParams()
}

watch(
  () => store.kbId,
  async (nextKbId) => {
    if (!nextKbId) return
    statusFilter.value = 'all'
    store.resetFileBrowser()
    await store.loadDocumentFiles({ kbId: nextKbId, page: 1 })
  },
  { immediate: true }
)

const formatFileTableTime = (value) => {
  const parsed = parseToShanghai(value)
  if (!parsed) return '-'

  const oneYearAgo = parseToShanghai(Date.now()).subtract(1, 'year')
  if (parsed.isAfter(oneYearAgo)) {
    return parsed.format('MM月DD日 HH:mm:ss')
  }

  return parsed.format('YYYY年MM月DD日')
}

// 导入工具函数
import { parseToShanghai } from '@/utils/time'
import { buildChunkParamsPayload, DEFAULT_CHUNK_PRESET_ID, isPlainObject } from '@/utils/chunkUtils'
import { parseDownloadFilename, formatFileSize } from '@/utils/file_utils'
import ChunkParamsConfig from '@/components/ChunkParamsConfig.vue'
import FileBrowserTable from '@/components/common/FileBrowserTable.vue'
import FileTypeIcon from '@/components/common/FileTypeIcon.vue'
import FallbackAvatar from '@/components/common/FallbackAvatar.vue'
import { generatePixelAvatar } from '@/utils/pixelAvatar'
</script>

<style scoped lang="less">
@import '@/assets/css/extensions.less';

.file-table-container {
  display: flex;
  flex-grow: 1;
  flex-direction: column;
  max-height: 100%;
  background: var(--gray-0);
  overflow: hidden;
  border-radius: 12px;
  border: 1px solid var(--gray-150);
  container-type: inline-size;
  container-name: file-table;
}

.knowledge-file-browser {
  flex: 1 1 auto;
  min-height: 0;
}

.file-table-search-button,
.file-table-mindmap-button {
  font-size: 12px;
}

.file-breadcrumb-filter {
  color: var(--main-color);
  font-size: 13px;
  line-height: 24px;
  white-space: nowrap;
}

.panel-actions {
  display: flex;
  align-items: center;
  gap: 8px;

  .panel-actions-default {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .overflow-trigger {
    display: none;
  }
}

@container file-table (max-width: 480px) {
  .panel-actions {
    .panel-actions-default {
      display: none;
    }

    .overflow-trigger {
      display: flex;
    }
  }
}

.batch-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 12px;
  background-color: var(--main-10);
  border-radius: 4px;
  margin-bottom: 4px;
  flex-shrink: 0;
}

.batch-info {
  display: flex;
  align-items: center;
  gap: 8px;
}

.batch-info span {
  font-size: 12px;
  font-weight: 500;
  color: var(--gray-700);
}

.batch-actions .ant-btn {
  font-size: 12px;
  padding: 4px 8px;
  height: auto;
  border-radius: 4px;
  display: flex;
  align-items: center;
  gap: 4px;

  svg {
    width: 14px;
    height: 14px;
  }
}

.index-pending-alert {
  margin-bottom: 12px;
}

.parse-params {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.parse-pending-alert {
  margin-bottom: 4px;
}

.setting-item {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.setting-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--gray-700);
}

.param-description {
  font-size: 12px;
  color: var(--gray-400);
  margin: 4px 0 0 0;
  line-height: 1.4;
}

.file-name-cell,
.folder-row,
.main-btn {
  align-items: center;
  min-width: 0;
  max-width: 100%;
}

.file-name-cell {
  display: inline-flex;
  vertical-align: middle;
  width: auto;
  border-radius: 4px;
  transition:
    background-color 0.12s ease,
    box-shadow 0.12s ease,
    opacity 0.12s ease;

  &[draggable='true'] {
    cursor: grab;
  }

  &.is-dragging {
    opacity: 0.45;
  }

  &.is-drop-target {
    background: var(--main-10);
    box-shadow: 0 0 0 2px var(--main-200);
  }
}

.main-btn {
  display: inline-flex;
  justify-content: flex-start;
  padding: 0;
  height: auto;
  line-height: 1.4;
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text);
  text-decoration: none;
}

.folder-row {
  display: inline-flex;
}

.file-name-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.main-btn:hover {
  cursor: pointer;
  color: var(--main-color);
}

.table-row-actions {
  display: flex;
}

.table-row-actions button {
  display: flex;
  align-items: center;
}

.table-row-actions button svg {
  width: 16px;
  height: 16px;
}

.saved-pages {
  color: var(--color-text-secondary);
  font-size: 12px;
}

.file-status-cell {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  color: var(--gray-700);
  white-space: nowrap;
}

.file-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-sizing: border-box;
  min-height: 24px;
  max-width: 100%;
  padding: 0 6px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--gray-700);
  font-family: inherit;
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  appearance: none;
}

.file-status-action {
  cursor: pointer;
}

.file-status-action:hover:not(:disabled) {
  background: var(--gray-100);
  border-color: var(--gray-200);
  color: var(--gray-900);
}

.file-status-action:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.file-status-icon {
  display: inline-flex;
  align-items: center;
}

.status-success {
  color: var(--color-success-500);
}

.status-error {
  color: var(--color-error-500);
}

.status-info {
  color: var(--color-info-500);
}

.status-warning {
  color: var(--color-warning-500);
}

.status-primary {
  color: var(--color-primary-500);
}

.file-time-cell {
  color: var(--gray-600);
  white-space: nowrap;
}

.file-size-cell {
  color: var(--gray-600);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.file-creator {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: 100%;
  min-width: 0;
  vertical-align: middle;
}

.file-creator-name {
  min-width: 0;
  overflow: hidden;
  color: var(--gray-700);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-creator-empty {
  color: var(--gray-400);
}

.panel-action-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 6px;
  padding: 4px;
  color: var(--gray-600);
  background-color: var(--gray-0);
  box-shadow: 0 0 0 1px var(--shadow-1);
  transition: all 0.1s ease;
  font-size: 12px;
  width: auto;
  height: auto;

  &.expand {
    transform: scaleX(-1);
  }

  &.expanded {
    transform: scaleX(1);
  }
}

.panel-action-btn.auto-refresh-btn.ant-btn-primary {
  background-color: var(--main-color);
  border-color: var(--main-color);
  color: var(--gray-0);
}

.panel-action-btn:hover {
  background-color: var(--gray-50);
  color: var(--main-color);
  /* border: 1px solid var(--main-100); */
}

.panel-action-btn.active {
  color: var(--main-color);
  background-color: var(--main-10);
  font-weight: 600;
  box-shadow: 0 0 0 1px var(--main-200);
}

.action-trigger-btn {
  padding: 0;
  width: 24px;
  height: 24px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 4px;
  color: var(--gray-500);
  transition: all 0.2s;

  &:hover {
    background-color: var(--gray-100);
    color: var(--main-color);
  }

  svg {
    width: 16px;
    height: 16px;
  }
}

.folder-row {
  cursor: pointer;

  &:hover {
    color: var(--main-color);
  }
}
</style>

<style lang="less">
.file-action-popover {
  .ant-popover-inner {
    padding: 4px;
  }

  .ant-popover-inner {
    border-radius: 8px;
    border: 1px solid var(--gray-150);
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
    overflow: hidden;
  }

  .ant-popover-arrow {
    display: none;
  }
}

.file-action-list {
  display: flex;
  flex-direction: column;
  gap: 2px;

  .ant-btn {
    text-align: left;
    height: 30px;
    font-size: 14px;
    display: flex;
    align-items: center;
    border-radius: 6px;
    padding: 0 8px;
    border: none;
    box-shadow: none;

    &:hover {
      background-color: var(--gray-50);
      color: var(--main-color);
    }

    &.ant-btn-dangerous:hover {
      background-color: var(--color-error-50);
      color: var(--color-error-500);
    }

    .anticon,
    .lucide {
      margin-right: 10px;
    }

    span {
      font-size: 13px;
    }
  }

  .ant-btn:disabled {
    background-color: transparent;
    color: var(--gray-300);
    cursor: not-allowed;
  }
}

.panel-overflow-popover {
  .ant-popover-inner {
    padding: 0;
    border-radius: 8px;
    border: 1px solid var(--gray-150);
    background: var(--gray-0);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12);
    overflow: hidden;
  }

  .ant-popover-arrow {
    display: none;
  }
}

.overflow-menu-panel {
  width: 160px;
  background: var(--gray-0);
  border: 1px solid var(--gray-150);
  border-radius: 8px;

  .overflow-actions {
    display: flex;
    flex-direction: column;
    padding: 4px;
  }

  .overflow-action-item {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 12px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
    color: var(--gray-700);
    transition: background-color 0.1s ease;

    &:hover {
      background-color: var(--gray-50);
      color: var(--main-color);
    }

    &.active {
      color: var(--main-color);
      background-color: var(--main-10);
      font-weight: 500;
    }

    .overflow-action-hint {
      margin-left: auto;
      font-size: 12px;
      color: var(--gray-400);
    }

    .spin {
      animation: spin 1s linear infinite;
    }
  }
}

@keyframes spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
