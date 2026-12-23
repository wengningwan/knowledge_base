export const FILE_ACTIONS = {
  PARSE: 'parse',
  INDEX: 'index'
}

const STATUS_VIEW = {
  uploaded: { label: '待解析', tone: 'status-warning', icon: 'clock' },
  parsing: { label: '解析中', tone: 'status-info', icon: 'progress' },
  parsed: { label: '待入库', tone: 'status-primary', icon: 'file' },
  error_parsing: { label: '重试解析', tone: 'status-error', icon: 'error' },
  indexing: { label: '入库中', tone: 'status-info', icon: 'progress' },
  indexed: { label: '已入库', tone: 'status-success', icon: 'success' },
  error_indexing: { label: '重试入库', tone: 'status-error', icon: 'error' },
  done: { label: '已入库', tone: 'status-success', icon: 'success' },
  failed: { label: '入库失败', tone: 'status-error', icon: 'error' },
  processing: { label: '处理中', tone: 'status-info', icon: 'progress' },
  waiting: { label: '等待中', tone: 'status-warning', icon: 'clock' }
}

const STATUS_ACTION = {
  uploaded: { type: FILE_ACTIONS.PARSE, label: '解析文件' },
  error_parsing: { type: FILE_ACTIONS.PARSE, label: '重试解析' },
  parsed: { type: FILE_ACTIONS.INDEX, label: '入库' },
  error_indexing: { type: FILE_ACTIONS.INDEX, label: '重试入库' }
}

const PARSED_PREVIEW_STATUSES = new Set(['done', 'parsed', 'indexed', 'error_indexing'])
const SOURCE_ONLY_PREVIEW_STATUSES = new Set(['uploaded', 'error_parsing'])
const TABLE_SELECTION_BLOCKED_STATUSES = new Set(['processing', 'waiting', 'parsing', 'indexing'])
const DELETE_BLOCKED_STATUSES = new Set(['processing', 'parsing', 'indexing'])
const PROCESSING_STATUSES = new Set(['processing', 'waiting', 'parsing', 'indexing'])
const INDEXABLE_STATUSES = new Set(['parsed', 'error_indexing', 'done', 'indexed'])
const PARSEABLE_STATUSES = new Set(['uploaded', 'error_parsing'])
const DOWNLOADABLE_STATUSES = new Set(['done', 'indexed', 'parsed', 'error_indexing'])
const CHUNK_PREVIEW_STATUSES = new Set(['done', 'indexed', 'error_indexing'])
const STATUS_SORT_ORDER = {
  done: 1,
  indexed: 1,
  processing: 2,
  indexing: 2,
  parsing: 2,
  waiting: 3,
  uploaded: 3,
  parsed: 3,
  failed: 4,
  error_indexing: 4,
  error_parsing: 4
}

export const FILE_STATUS_FILTER_OPTIONS = [
  { label: '待解析', value: 'uploaded' },
  { label: '解析中', value: 'parsing' },
  { label: '待入库', value: 'parsed' },
  { label: '重试解析', value: 'error_parsing' },
  { label: '入库中', value: 'indexing' },
  { label: '已入库', value: 'indexed' },
  { label: '重试入库', value: 'error_indexing' }
]

export const getFileStatusView = (status) =>
  STATUS_VIEW[status] || { label: status || '', tone: '', icon: null }

/** 即使页面回执已丢失，重做也要核对失败版本。 */
export const hasParseAttempt = (record) =>
  Boolean(record && !record.is_folder && record.status === 'error_parsing' && record.parse_resume?.attempt_id)

export const canResumeParse = (record) =>
  hasParseAttempt(record) && (record.parse_resume.oxr === 'submitted' || record.parse_resume.saved > 0)

export const getFilePrimaryAction = (record) => {
  if (!record || record.is_folder) return null
  if (hasParseAttempt(record)) {
    return { type: FILE_ACTIONS.PARSE, label: canResumeParse(record) ? '继续解析' : '重新解析' }
  }
  return STATUS_ACTION[record.status] || null
}

export const canParseFile = (record) =>
  Boolean(record && !record.is_folder && PARSEABLE_STATUSES.has(record.status))

export const canIndexFile = (record) =>
  Boolean(record && !record.is_folder && INDEXABLE_STATUSES.has(record.status))

/** 已有原文件且处于稳定解析终态时，允许显式重新解析。 */
export const canReparseFile = (record) =>
  Boolean(record && !record.is_folder && INDEXABLE_STATUSES.has(record.status) &&
    record.file_type !== 'url' &&
    ('has_original_file' in record ? record.has_original_file : record.minio_url || record.path))

/** 旧文件也提供产物入口，由接口给出重新解析提示。 */
export const canPreviewParseAssets = (record) => Boolean(record && !record.is_folder &&
  (record.has_parse_assets || canPreviewParsed(record)))

export const canReindexFile = (record) =>
  Boolean(record && !record.is_folder && (record.status === 'done' || record.status === 'indexed'))

/** 已入库的 PDF 提供独立结构化入口；论文分块在点击时经详情接口与后端双重核对。 */
export const canRestructureFile = (record) =>
  Boolean(record && !record.is_folder && (record.status === 'done' || record.status === 'indexed') &&
    (record.file_type === 'pdf' || (!record.file_type && (record.filename || '').toLowerCase().endsWith('.pdf'))))

export const canDownloadFile = (record) =>
  Boolean(
    record &&
    !record.is_folder &&
    record.file_type !== 'url' &&
    DOWNLOADABLE_STATUSES.has(record.status)
  )

export const canSelectFile = (record, locked = false) =>
  Boolean(
    record && !record.is_folder && !locked && !TABLE_SELECTION_BLOCKED_STATUSES.has(record.status)
  )

export const canDeleteFile = (record, locked = false) =>
  Boolean(record && !record.is_folder && !locked && !DELETE_BLOCKED_STATUSES.has(record.status))

export const isProcessingFile = (record) =>
  Boolean(record && PROCESSING_STATUSES.has(record.status))

export const getFileStatusSortWeight = (record) => STATUS_SORT_ORDER[record?.status] || 5

export const canPreviewParsed = (record) => {
  if (!record || record.is_folder) return false
  if ('has_parsed_markdown' in record) return Boolean(record.has_parsed_markdown)
  return PARSED_PREVIEW_STATUSES.has(record.status)
}

export const canPreviewOriginal = (record) => {
  if (!record || record.is_folder || record.file_type === 'url') return false
  if ('has_original_file' in record) return Boolean(record.has_original_file)
  return true
}

export const canPreviewChunks = (record) =>
  Boolean(record && !record.is_folder && CHUNK_PREVIEW_STATUSES.has(record.status))

export const canOpenFileDetail = (record) =>
  canPreviewParsed(record) ||
  canPreviewParseAssets(record) ||
  Boolean(record && SOURCE_ONLY_PREVIEW_STATUSES.has(record.status) && canPreviewOriginal(record))

export const getDefaultDetailView = (record) => {
  if (!canPreviewParsed(record) && canPreviewOriginal(record)) return 'source'
  return 'markdown'
}

/** 问答引用场景只开放源文件与 Markdown 页签，解析中间产物不对外暴露。 */
export const QA_VISIBLE_VIEW_MODES = ['source', 'markdown']
