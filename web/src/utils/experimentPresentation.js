import DOMPurify from 'dompurify'
import { splitMathSegments, renderMathHtml } from '@/utils/documentReview'
import { highlightMarkdownText } from '@/utils/markdown_highlight'
import { createMarkdownRenderer } from '@/utils/markdown_preview'
import { isKnowledgeImageProxyPath } from '@/utils/knowledge_images'

const experimentFields = {
  schema_id: '格式标识', schema_version: '格式版本', record_id: '记录编号',
  extraction_metadata: '提取信息', document: '论文题录', evidence: '原文证据',
  chemical_entities: '化学物质', material_identities: '材料类型', sample_batches: '样品批次',
  sample_states: '样品状态', synthesis_routes: '制备路线', experiment_runs: '实验登记',
  series_sets: '曲线', observations: '实验观测', mechanism_claims: '机制解释',
  missing_information: '缺失信息', validation_issues: '校验说明', quality_summary: '覆盖摘要'
}

const labels = {
  characterization: '材料表征', equilibrium_isotherm: '平衡吸附', isotherm_model_fit: '模型拟合',
  adsorption_kinetics: '吸附动力学', kinetic_selectivity: '动力学选择性', diffusion_time_constant: '扩散时间常数',
  kinetic_uptake_curve: '吸附动力学曲线', kinetic_scalar_values: '动力学数值', species_pair: '气体对',
  mixture_prediction: '混合气预测', isosteric_heat_derivation: '等量吸附热推导',
  breakthrough: '动态穿透', computational_adsorption: '计算吸附',
  gas_physisorption: '气体物理吸附', scanning_electron_microscopy: '扫描电子显微镜',
  Raman_spectroscopy: '拉曼光谱', thermogravimetric_analysis: '热重分析',
  'X-ray_photoelectron_spectroscopy': 'X 射线光电子能谱',
  'textural.surface_area.specific': 'BET 比表面积', 'textural.pore_volume.total': '总孔容',
  'raman.I_D/I_G': '拉曼强度比 Iᴅ/Iɢ', textural_properties: '孔结构参数',
  spectral_ratio: '光谱比值', spectral_peak_assignments: '光谱峰归属',
  surface_elemental_composition: '表面元素组成', qualitative_characterization: '定性表征',
  qualitative_results: '文字观察', reported_observation: '文字观察', result_group: '成组结果',
  equilibrium_uptake: '平衡吸附量', qualitative_ordering: '定性排序',
  selectivity: '选择性', isosteric_heat: '等量吸附热', breakthrough_working_capacity: '穿透工作容量',
  dynamic_selectivity: '动态选择性', qualitative_breakthrough_behavior: '穿透行为', binding_energy: '结合能',
  C_percent: '表面碳含量', O_percent: '表面氧含量', N_percent: '表面氮含量',
  O_over_C_percent: '氧碳比', N_over_C_percent: '氮碳比',
  isotherm_shape_class_reported: '等温线类型', hysteresis_class_reported: '滞后环类型',
  hysteresis_size_qualifier: '滞后环大小', pore_structure_interpretation: '孔结构解释',
  dissolution_and_mixing: '溶解与混合', stirring: '搅拌', rotary_evaporation: '旋转蒸发',
  'rotary evaporation': '旋转蒸发', thermal_treatment: '热处理',
  acid_washing: '酸洗', washing: '洗涤', vacuum_drying: '真空干燥',
  adsorption_desorption_isotherm: '吸附／脱附等温线', pore_size_distribution: '孔径分布',
  thermogravimetric_curve: '热重曲线', pure_component_equilibrium_isotherm: '纯组分吸附等温线',
  surface_area_normalized_isotherm: '按表面积归一的等温线',
  selectivity_vs_pressure: '选择性与压力', isosteric_heat_vs_loading: '吸附热与吸附量',
  breakthrough_curve: '穿透曲线', temperature: '温度', pressure: '压力',
  activation_temperature: '活化温度', KOH_to_asphalt_mass_ratio: 'KOH/沥青质量比',
  carbonization_temperature: '碳化温度', cross_linking_temperature: '交联温度', EDA_amount: 'EDA 用量',
  voltage: '电压', flow_rate: '流量', spinning_distance: '纺丝距离',
  duration: '时长', hold_duration: '保温时长', heating_rate: '升温速率',
  atmosphere: '气氛', atmosphere_streams: '气体与流量', endpoint: '终点',
  repeat_qualifier: '重复次数', temperature_qualifier: '温度描述', pressure_qualifier: '压力描述',
  invalid_record_shape: '记录格式问题', invalid_record_reference: '编号引用问题',
  printed_page_conflict: '印刷页码有冲突', unverified_printed_pages: '印刷页码未核对',
  unverified_observation: '观测需要核对', ambiguous_peak_assignment: '峰归属有疑点',
  comparison_basis_mismatch: '比较基准不同', interpretation_scope_tension: '解释范围有差异',
  sign_convention_ambiguity: '符号定义有疑点', suspected_unit_error: '单位疑点',
  signed_value_from_figure: '图中的有符号结合能', magnitude_reported_in_prose: '正文报告的结合能大小',
  interaction_distance_from_figure: '图中的相互作用距离', data_points: '曲线数值点',
  unit_raw: '原始单位', unit: '单位', sample_mass: '样品用量', particle_size: '颗粒尺寸',
  title: '论文标题', authors: '作者', journal: '期刊', volume: '卷', year: '发表年份', pages: '页码或文章编号',
  doi: 'DOI', keywords: '关键词', article_type: '论文类型', received_date: '收稿日期', revised_date: '修回日期',
  accepted_date: '接收日期', online_date: '在线发表日期', research_article: '研究论文',
  reported_name: '原文名称', canonical_name: '统一名称', entity_class: '物质类别', formula_ascii: '化学式（普通写法）',
  display_formula: '化学式', standard_or_grade: '规格或等级', supplier: '供应商', purity: '纯度',
  reported_family_name: '原文材料名称', material_class: '材料类型', abbreviation: '简称', factor_assignments: '样品变量',
  batch_number: '报告批号', state: '样品状态', physical_form: '物理形态', sample_state_ids: '关联样品',
  sample_state_id: '样品', sample_batch_id: '样品批次', parent_state_ids: '前序样品', material_id: '材料',
  entity_id: '关联物质', species_entity_ids: '关联物质', target_sample_state_ids: '目标样品',
  input_sample_state_ids: '输入样品', output_sample_state_ids: '输出样品', preparation_route_id: '制备路线',
  route_name: '路线名称', operations: '制备步骤', sequence: '步骤顺序', operation_type: '操作类型',
  reagent_uses: '投料', role: '用途', amount: '用量', concentration: '浓度', ratio: '配比', equipment: '设备',
  input_run_ids: '前序实验或拟合', source_run_ids: '前序实验', source_model_run_ids: '使用的模型',
  run_type: '实验类型', technique: '实验技术', method: '方法', measurement_method: '测定方法', instrument: '仪器',
  sample_preparation: '测试样品制备', preconditioning: '测前处理', calculation_settings: '计算设置',
  model_name: '模型名称', equation_reported: '原文公式', parameter_definitions: '参数定义',
  model_parameters: '模型参数值', model_parameters_missing_reason: '参数缺失原因', fit_quality_summary: '拟合质量',
  conditions: '条件', condition_context: '条件说明', run_id: '实验', series_set_id: '关联曲线',
  series_set_ids: '关联曲线', series_kind: '曲线类型', series_members: '各条曲线', branches: '曲线分支',
  source: '数据来源', figure: '图号', data_availability: '数据可用情况', reported_points: '有数值点',
  figure_only_not_digitized: '只有图，未提取数值点', not_reported: '原文未报告', unavailable: '资料未提供',
  needs_review: '待核对', x: '横轴', y: '纵轴', quantity: '物理量', symbol: '符号', expression: '计算表达式',
  x_axis_reported_in_figure: '图中的横轴', x_axis_described_in_text_and_model: '正文和模型中的横轴',
  axis_consistency_status: '图轴与正文一致性', consistent: '一致', unknown: '未知',
  metric_id: '指标', observation_type: '观测类型', reported_result: '文字结果', quantitative_measurement: '数值测量',
  results: '结果', result: '结果描述', data_origin: '数据产生方式', value: '数值', kind: '数据形态', basis: '取值口径',
  result_details: '结果明细', sample_reported: '原文样品', review_status: '校对状态',
  peak_name: '峰名', binding_energy_eV: '结合能（eV）', uncertainty_eV: '不确定度（eV）',
  assignment: '归属', position: '位置',
  range_semantics: '范围含义', uncertainty: '不确定度', composition_basis: '组成计量口径',
  claim: '解释内容', claim_type: '解释类型', causal_strength: '因果确定程度', reported_order: '原文顺序',
  author_interpretation: '作者解释', correlational_interpretation: '相关性解释',
  reported_background_values: '引用的背景数值', normalization_note: '归一化说明', supported_by_observation_ids: '相关观测',
  provenance_scope: '来源归属', this_work: '本文研究', cited_work: '引用研究', mixed: '本文与引用混合',
  extraction_origin: '证据载体', text: '正文', table: '表格', figure_caption: '图注', measured: '实测',
  predicted: '模型预测', simulation: '模拟计算', derived: '计算推得', scalar: '单个数值', range: '范围',
  yield: '产率', replicate_count: '重复实验次数', operation_labels: '操作名称', input_intermediate_ids: '中间投料',
  output_intermediate_id: '中间产物', simultaneous_processes: '同时进行的操作', per_sample_values: '各样品取值',
  temperature_by_sample: '各样品温度', cooling_protocol: '冷却方式', repeat_count: '重复次数',
  endpoint_test_method: '终点判定方法', composition: '组成', probe: '探测介质', image_metadata: '图像信息',
  analysis_method: '分析方法', analysis_methods: '分析方法', excitation: '激发条件', temperature_program: '温度程序',
  high_resolution_regions: '高分辨测量范围', component_mode: '组分模式', adsorptives: '吸附质', temperatures: '各测量温度',
  free_space_measurement: '空余体积测定', ordered_species_pair: '组分比', selectivity_definition: '选择性定义', feed: '进料',
  pressure_domain: '压力范围', pressure_basis: '压力口径', pressure_max_explicit_in_results: '结果中的最高压力',
  loading_unit_reported: '负载量单位', loading_definition: '负载量定义', mass_basis: '质量基准', equilibrium_criterion: '平衡判据',
  input_temperatures: '计算所用温度', loading_domain: '负载量范围', bed_type: '床层类型', bed: '床层条件',
  flow: '流动条件', detector: '检测器', breakthrough_threshold: '穿透阈值', subject_scope: '计算对象', software: '软件',
  level_of_theory: '计算理论水平', binding_energy_definition: '结合能定义', input_files: '计算输入文件',
  method_reported: '原文所述方法', purity_value: '纯度数值', purity_unit: '纯度单位', reported_ratio_part: '原文配比',
  mole_fraction: '摩尔分数', mole_fraction_derived: '推得的摩尔分数', figure_panels: '图中分图', magnifications: '放大倍数',
  scale_bars: '比例尺', accelerating_voltage: '加速电压', working_distance: '工作距离', sample_specific_assignment: '绑定到具体样品',
  model_description: '模型说明', manufacturer: '制造商', manufacturer_reported: '原文制造商', manufacturer_normalized: '统一制造商名称',
  model: '型号', normalization_status: '名称统一状态', derived_metric: '推得指标', sign_convention: '正负号约定',
  reported_assignment: '原文归属', label: '名称', numerator_entity_id: '分子对应物质', denominator_entity_id: '分母对应物质',
  preferential_component_entity_id: '优先组分', minimum: '最小值', maximum: '最大值'
}

/** 将规范字段翻译为阅读标签，论文自定义术语沿用文件写法。 */
export function experimentLabel(key) {
  if (Object.hasOwn(experimentFields, key)) return experimentFields[key]
  if (Object.hasOwn(labels, key)) return labels[key]
  return String(key ?? '').replaceAll('_', ' ')
}

/** 统一数量概览中的单位写法。 */
export function experimentUnit(unit) {
  return String(unit ?? '').replaceAll('cm^3', 'cm³').replaceAll('mm^3', 'mm³')
    .replaceAll('m^2', 'm²').replaceAll('degC', '°C').replace(/^dimensionless$/i, '无量纲')
}

/** 概览保留数量限定词、单位和复合取值。 */
export function experimentValue(value) {
  if (value == null) return '未记录'
  if (Array.isArray(value)) return value.map(experimentValue).join(' · ')
  if (typeof value !== 'object') return experimentUnit(value)
  if (value.raw_text) return value.raw_text
  const unit = experimentUnit(value.unit_raw ?? value.reported_unit ?? value.unit ?? (value.normalized_value == null ? value.unit_canonical : null))
  if (value.reported_value != null) return [value.reported_value, unit].join(' ').trim()
  if (value.minimum != null && value.maximum != null) return (value.minimum + '–' + value.maximum + ' ' + unit).trim()
  const operator = { eq: '', '=': '', approx: '≈', gt: '>', ge: '≥', lt: '<', le: '≤' }[value.operator] ?? value.operator ?? ''
  if (value.value != null) return (operator + String(value.value) + ' ' + unit).trim()
  return Object.entries(value).map(([key, item]) => experimentLabel(key) + ' ' + experimentValue(item)).join(' · ')
}

/** HTML 转义仅用于受控的阅读片段。 */
function escapeText(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char])
}

const scriptValue = String.raw`(?:\{[^{}\n]+\}|\([\w.+/−-]+\)|[+-]?\d+|[A-Za-z]+)`
const indexedSymbol = String.raw`[A-Za-z][A-Za-z0-9]*(?:_${scriptValue}(?:\^${scriptValue})?|\^${scriptValue}(?:_${scriptValue})?)(?![\w^])`
const ratioSymbol = String.raw`(?<![\w./])\d+\/[A-Za-z](?![\w]|[./][\w])`
const mathTerm = String.raw`(?:(?:lg|ln|log)[ \t]+)?(?:${indexedSymbol}|\(?${ratioSymbol}\)?)`
const inlineNotation = new RegExp(String.raw`(?<![\w])${mathTerm}(?:[ \t]*(?:[=+−*/·-][ \t]*)?(?:${mathTerm}|\d+(?:\.\d+)?(?![\w.])))*`, 'g')

/** 补足纯文本记号的数学写法，继续由同一 KaTeX 渲染器排版。 */
function renderNotation(text) {
  const latex = text.replace(/([_^])\(([^()]+)\)/g, '$1{$2}')
    .replace(/([_^])([A-Za-z]+|[+-]?\d+)/g, '$1{$2}')
    .replace(/(\d+)\/([A-Za-z]|\d+)(?![\w.])/g, '\\frac{$1}{$2}')
    .replace(/\b(lg|ln|log)[ \t]+/g, '\\operatorname{$1} ')
    .replace(/·/g, '\\cdot ').replace(/−/g, '-')
  return renderMathHtml({ latex, displayMode: false })
}

/** 公式片段使用 KaTeX，前后说明仍为转义后的原文。 */
export function experimentTextHtml(value, formula = false) {
  return splitMathSegments(String(value ?? '')).map(part => {
    if (part.type === 'math') return renderMathHtml(part)
    const text = part.text
    if (formula && /^[\dA-Za-z \t=+−*/·^_(){}.-]+$/.test(text.trim()) &&
      /[=^_]/.test(text) && !/\b(?!(?:lg|ln|log)\b)[A-Za-z]{2,}\b/.test(text)) return renderNotation(text.trim())
    let end = 0
    const html = []
    for (const match of text.matchAll(inlineNotation)) {
      html.push(escapeText(text.slice(end, match.index)), renderNotation(match[0]))
      end = match.index + match[0].length
    }
    html.push(escapeText(text.slice(end)))
    return html.join('')
  }).join('')
}

/** 原图必须来自这条出处关联的知识库图片。 */
export function experimentSourceImage(source) {
  const path = /^!\[[^\]\n]*\]\(([^)\s]+)\)$/.exec(source.quote.trim())?.[1]
  return isKnowledgeImageProxyPath(path) ? path : ''
}

/** 将公式定界统一交给既有 Markdown 渲染器。 */
function mathMarkdown(value) {
  return splitMathSegments(value).map(part => {
    if (part.type !== 'math') return part.text
    return part.displayMode ? '\n$$\n' + part.latex + '\n$$\n' : '$' + part.latex + '$'
  }).join('')
}

/** 单元格的 HTML 上下标保留为公式，不保留其他 HTML。 */
function cellMathText(node) {
  if (node.nodeType === 3) return node.textContent
  if (node.nodeName === 'SUB') return '$_{' + node.textContent + '}$'
  if (node.nodeName === 'SUP') return '$^{' + node.textContent + '}$'
  return Array.from(node.childNodes).map(cellMathText).join('')
}

/** 原表中的未定界上下标也使用数学排版。 */
function tableCellHtml(cell) {
  const text = splitMathSegments(cellMathText(cell)).map(part => {
    if (part.type === 'math') return part.text
    return part.text.replace(/[A-Za-z][A-Za-z0-9()-]*(?:[_^](?:\{[^{}]+\}|[+-]?\d+|[A-Za-z]+)[A-Za-z0-9()-]*)+/g,
      match => '$' + match.replace(/([_^])([A-Za-z]+|[+-]?\d+)/g, '$1{$2}') + '$')
  }).join('')
  return experimentTextHtml(text)
}

/** 忽略 PDF 空白与数学排版，保留标识和数值符号。 */
function evidenceText(value, preserveCase = false) {
  const text = String(value ?? '').normalize('NFKC')
    .replace(/\\(?:mathrm|textrm|text|mathbf|mathit|left|right)\b/g, '')
    .replace(/\\%/g, '%').replace(/\\[,;! ]/g, '')
    .replace(/\\[()[\]]/g, '').replace(/[$_{}]/g, '')
    .replace(/−/g, '-').replace(/\s+/g, '')
  return preserveCase ? text : text.toLowerCase()
}

const tableMetricAliases = {
  yield: ['得率', '再生得率', '收率', 'regeneration yield'],
  C_percent: ['C', 'Carbon'], O_percent: ['O', 'Oxygen'], N_percent: ['N', 'Nitrogen'],
  O_over_C_percent: ['O/C'], N_over_C_percent: ['N/C'],
  'textural.surface_area.specific': ['S_BET', 'BET', 'BET surface area', 'Specific surface area'],
  'textural.pore_volume.total': ['Pore volume', 'Total pore volume', 'V_total'],
  'raman.I_D/I_G': ['I_D/I_G']
}
const evidenceMarkdownRenderer = createMarkdownRenderer({ themeName: 'github-light' })

/** 表头与审核指标的括号单位不参与名称匹配。 */
function tableMetricName(value) {
  return evidenceText(value).replace(/\/?%$/, '')
    .replace(/^(.+)\([^()]*\)$/, '$1').replace(/^\(([^()]+)\)$/, '$1')
}

/** 后端投影的中文指标和单位后缀对应同一个规范指标。 */
function canonicalTableMetric(metric) {
  const name = tableMetricName(metric)
  return Object.keys(tableMetricAliases).find(key =>
    name === tableMetricName(key) || name === tableMetricName(experimentLabel(key))) || metric
}

/** 指标只与完整表头匹配，避免其他指标的同值被标记。 */
function matchesMetric(header, metric) {
  const label = tableMetricName(header)
  const aliases = Object.hasOwn(tableMetricAliases, metric) ? tableMetricAliases[metric] : []
  return label && [metric, experimentLabel(metric), ...aliases]
    .some(name => tableMetricName(name) === label)
}

/** 纯十进制值只消除末尾零，其他单位和限定词保持逐字匹配。 */
function evidenceValue(value, metric) {
  let text = evidenceText(value)
  if (metric?.endsWith('_percent')) text = text.replace(/%$/, '')
  const decimal = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(text)
  if (!decimal) return text
  const integer = decimal[2].replace(/^0+(?=\d)/, '')
  const fraction = (decimal[3] || '').replace(/0+$/, '')
  return (decimal[1] === '-' ? '-' : '') + integer + (fraction ? '.' + fraction : '')
}

/** 无已校对坐标时，仅使用单元格与行列一一对应的表格。 */
function isRegularTable(rows) {
  const width = rows[0]?.cells.length
  return width && rows.every(row => row.cells.length === width &&
    Array.from(row.cells).every(cell => cell.colSpan === 1 && cell.rowSpan === 1))
}

/** 规则表格只接受样品、指标和结果的唯一交点。 */
function locateTableResult(table, record, evidenceId) {
  if (!record) return null
  const rows = Array.from(table.rows)
  if (record.table_cells) {
    const position = record.table_cells[evidenceId]
    return position ? logicalTableCell(rows, position[0], position[1]) : null
  }
  if (!record.result || !record.sample || !record.metric || !isRegularTable(rows)) return null
  const matches = []
  const sample = evidenceText(record.sample)
  const metric = canonicalTableMetric(record.metric)
  const result = evidenceValue(record.result, metric)
  for (const row of rows.slice(1)) {
    for (const cell of Array.from(row.cells).slice(1)) {
      const rowLabel = row.cells[0].textContent
      const columnLabel = rows[0].cells[cell.cellIndex].textContent
      const metricMatches = (evidenceText(columnLabel) === sample && matchesMetric(rowLabel, metric)) ||
        (evidenceText(rowLabel) === sample && matchesMetric(columnLabel, metric))
      if (metricMatches && evidenceValue(cell.textContent, metric) === result) {
        matches.push(cell)
      }
    }
  }
  return matches.length === 1 ? matches[0] : null
}

/** 使用与后端一致的展开列，定位合并表头或跨行条件后的原格。 */
function logicalTableCell(rows, targetRow, targetColumn) {
  if (!rows[targetRow]) return null
  const occupied = Array.from({ length: targetRow + 1 }, () => new Map())
  for (let rowIndex = 0; rowIndex <= targetRow; rowIndex++) {
    let column = 0
    for (const cell of rows[rowIndex].cells) {
      while (occupied[rowIndex].has(column)) column++
      if (column > targetColumn) break
      const endRow = Math.min(targetRow + 1, rowIndex + cell.rowSpan)
      const endColumn = Math.min(targetColumn + 1, column + cell.colSpan)
      for (let row = rowIndex; row < endRow; row++) {
        for (let col = column; col < endColumn; col++) occupied[row].set(col, cell)
      }
      column += cell.colSpan
    }
  }
  return occupied[targetRow].get(targetColumn) || null
}

/** 仅使用点击行中的文本或原始取值生成定位目标。 */
export function experimentFieldEvidenceTargets({ field, metric, value }) {
  return [value].flat().filter(entry => typeof entry === 'number' || typeof entry === 'string' || entry?.raw_text).map(entry => {
    if (typeof entry === 'number') return { text: String(entry), value: entry, metric }
    if (typeof entry === 'string') return { text: entry, metric, tableText: !/^[\s+−-]*\d/.test(entry), method: field === 'method' }
    return {
      text: entry.raw_text, metric, value: entry.value ?? entry.reported_value,
      unit: entry.unit_raw ?? entry.reported_unit ?? entry.unit, operator: entry.operator
    }
  })
}

/** 在 JSON 原文证据中核对题录值，保留日期在原文中的写法。 */
export function experimentBibliographyPreview(source, row, verified) {
  const excerpt = source.quote
  const targets = experimentFieldEvidenceTargets(row)
  if (row.field.endsWith('_date') && /^\d{4}-\d{2}-\d{2}$/.test(row.value)) {
    const [year, month, day] = row.value.split('-')
    const pattern = new RegExp(`\\b${year}\\s*年\\s*0?${Number(month)}\\s*月\\s*0?${Number(day)}\\s*日`)
    const original = excerpt.match(pattern)?.[0]
    if (original) targets.push({ text: original })
  }
  const preview = experimentEvidencePreview(excerpt, null, source.evidence_id, targets)
  return verified || experimentPreviewMatches(preview) ? preview : null
}

/** 表格中的限定数值沿用字面出处，等值可按数值与单位核对。 */
function exactQuantity(target) {
  return Number.isFinite(target.value) && (!target.operator || ['=', 'eq'].includes(target.operator))
}

/** 统一等式的排版记号，保留变量、运算及连接顺序。 */
function equationKey(value) {
  return value.trim().replace(/,?\s*\\(?:quad|qquad)\s*\(\d+\)\s*$/, '')
    .replace(/\\(?:tag|label)\{[^{}]+\}\s*$/, '')
    .replace(/\\(?:lg|ln|log)\b/g, match => match.slice(1))
    .replace(/\\operatorname\{(lg|ln|log)\}/g, '$1')
    .replace(/\\frac\{(\d+)\}\{([A-Za-z])\}/g, '$1/$2')
    .replace(/_\{([A-Za-z0-9]+)\}/g, '_$1')
    .replace(/\^\((\d+\/[A-Za-z])\)/g, '^{$1}')
    .replace(/\((\d+\/[A-Za-z])\)/g, '$1')
    .replace(/(?:\\cdot|[·×*])\s*(?=[A-Za-z])/g, '')
    .replace(/\s+/g, '')
}

/** 对齐原文等式时高亮完整公式；方法可定位有足够内容的原文分句。 */
function excerptTerms(target, quote) {
  if (exactQuantity(target) && target.unit) return [target.value + ' ' + target.unit, target.value + target.unit]
  const terms = [target.text]
  if (target.text.includes('=')) {
    const pieces = splitMathSegments(target.text).flatMap(part => part.type === 'math' ? [part.latex] :
      [...part.text.matchAll(inlineNotation)].map(match => match[0]))
    const equations = [target.text, ...pieces].filter(value => value.includes('=')).map(equationKey)
    for (const part of splitMathSegments(quote)) {
      if (part.type === 'math' && equations.includes(equationKey(part.latex))) terms.push('$' + part.latex.trim() + '$')
    }
  }
  if (target.method) {
    for (const clause of target.text.split(/[，,。；;\n]/)) {
      const word = clause.replace(/\s/g, '')
      if (word.length < 8) continue
      const pattern = Array.from(word, char => char.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&')).join('\\s*')
      const match = new RegExp(pattern).exec(quote)
      if (match) terms.push(match[0])
    }
  }
  return terms
}

/** 同一表格只标记指标、原始单位和取值共同定位的唯一单元格。 */
function locateCanonicalTableResults(table, targets) {
  const quantities = targets.filter(exactQuantity)
  if (!quantities.length) return []
  const rows = Array.from(table.rows)
  if (!isRegularTable(rows)) return []
  const headers = rows[0].cells

  function matchesCell(cell, header, target) {
    const label = evidenceText(header, true)
    const value = evidenceText(cell, true)
    const unit = evidenceText(target.unit, true)
    const suffix = unit && [`/${unit}`, `(${unit})`, `[${unit}]`, ...(unit === '%' ? ['%'] : [])].find(part => label.endsWith(part))
    if (!matchesMetric(suffix ? label.slice(0, -suffix.length) : label, target.metric)) return false
    const bare = unit && value.endsWith(unit) ? value.slice(0, -unit.length) : (!unit || suffix ? value : '')
    return bare && evidenceValue(bare) === evidenceValue(target.value)
  }

  const matched = []
  for (const target of quantities) {
    const cells = rows.slice(1).flatMap(row => Array.from(row.cells).slice(1).filter(cell =>
      [headers[cell.cellIndex], row.cells[0]].some(header => matchesCell(cell.textContent, header.textContent, target))))
    if (cells.length === 1) matched.push(cells[0])
  }
  return matched
}

/** 只保留实际能在预览中形成高亮的出处。 */
export function experimentPreviewMatches(preview) {
  if (preview.matched) return true
  if (!preview.highlight.length) return false
  const html = DOMPurify.sanitize(evidenceMarkdownRenderer.render(preview.content))
  const body = new DOMParser().parseFromString(html, 'text/html').body
  highlightMarkdownText(body, preview.highlight)
  return Boolean(body.querySelector('mark.markdown-text-highlight'))
}

/** 原表保留顺序和文字，定位结果与高亮共用交点规则。 */
export function experimentEvidencePreview(quote, record, evidenceId, targets = []) {
  const text = String(quote ?? '')
  let contentHtml = ''
  if (/^\s*<table\b/i.test(text)) {
    contentHtml = text
  } else if (/^(?:[^\n]*\|[^\n]*\n)\s*\|?\s*:?-{3,}:?\s*\|/m.test(text)) {
    contentHtml = DOMPurify.sanitize(evidenceMarkdownRenderer.render(text))
  }
  const table = contentHtml && new DOMParser().parseFromString(contentHtml, 'text/html').querySelector('body > table')
  if (!table) {
    const content = /^(?:\\(?:frac|ln)\b|[A-Za-z]\s*=.*\\frac\b)/.test(text.trim())
      ? '$$\n' + text + '\n$$' : mathMarkdown(text)
    const highlight = targets.length ? targets.flatMap(target => excerptTerms(target, text)) : record?.result || record?.metric || ''
    return { content, table: false, highlight }
  }
  const target = locateTableResult(table, record, evidenceId)
  const marked = new Set(record ? (target ? [target] : []) : locateCanonicalTableResults(table, targets))
  const content = '<table>' + Array.from(table.rows, (row, rowIndex) => '<tr>' +
    Array.from(row.cells, (cell, columnIndex) => {
      const tag = rowIndex === 0 || columnIndex === 0 ? 'th' : 'td'
      const content = tableCellHtml(cell)
      return '<' + tag + ' colspan="' + cell.colSpan + '" rowspan="' + cell.rowSpan + '">' +
        (marked.has(cell) ? '<mark class="markdown-text-highlight">' + content + '</mark>' : content) + '</' + tag + '>'
    }).join('') + '</tr>'
  ).join('') + '</table>'
  const highlight = targets.filter(target => target.tableText).map(target => target.text)
  return { content, table: true, matched: marked.size > 0, highlight }
}

/** 审核页复用同一份表格匹配和受控渲染。 */
export function experimentEvidenceMarkdown(quote, record, evidenceId) {
  return experimentEvidencePreview(quote, record, evidenceId).content
}
