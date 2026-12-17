import { experimentValue } from './experimentPresentation'

const fieldLabels = { parameter_definitions: '参数定义', conditions: '实验条件', calculation_settings: '计算设置' }

/** 将同版问题映射成可执行的操作，未识别的历史问题沿用原文核对。 */
export function reviewQuestion(task) {
  const candidate = task.candidate || {}
  const name = task.comparison?.name || candidate.name || task.fields.metric || '这项数据'
  const actions = {
    ambiguous_result_scope: ['字段差异', `「${name}」的两种说法是否适用于同一范围？`,
      '若只是在解释不同用途，可保留当前记录。需要修正时先打开实验编辑，保存后回来核对。'],
    unresolved_table_sample: ['样品归属', '这一列属于哪个样品状态？', '核对列标题和每一行。确认后会将整组值写入所选样品。'],
    unmatched_cycle_states: ['样品状态', '实测轮次与样品状态是否对应？', '按原表逐轮核对，确认哪些轮次实际取样。'],
    unmatched_sample_labels: ['样品归属', '这些名称指向已登记的样品吗？', '核对原表与样品名称，区分别名和独立样品。'],
    unresolved_curve_binding: ['图与曲线', '图轴和实验对象能否对应？', '按图注、图例和单位核对，无法确认时可暂时跳过。'],
    unclassified_source_values: ['量值用途', '这些量值是实验条件还是结果？', '先核对原文里的对象和用途。已收录或无需收录时保留现状。'],
    unassigned_source_positions: ['原文归属', '原文中还有未归属的数值吗？', '检查所列出处中的条件和结果，缺项尚未解决时请跳过。'],
    unresolved_experiment_results: ['结果缺失', '该实验是否有可记录的结果？', '对照实验方法和结果出处。仍有遗漏时请保留待办。']
  }
  const diagnostics = {
    unread_figure_image: '原图标注未读全，请核对原图。',
    incomplete_local_review: '局部复核未完成，请检查列出的出处。',
    discarded_audit_regression: '一次修改未通过核验，请检查保留下来的记录。'
  }
  if (diagnostics[task.detail]) return { level: '系统提示', type: '处理提示', title: diagnostics[task.detail],
    hint: '仅在已经核实相关数据后完成核对。' }
  let row = actions[task.detail]
  if (candidate.target === 'reported_conflict') {
    row = ['原文冲突', `「${name}」的不同报告值如何解释？`, '逐一核对出处、条件和单位。原文确有矛盾时保留两处证据，系统不会自动选值。']
  }
  if (!row && task.kind === 'missing') row = ['资料缺口', `原文是否给出了「${name}」？`, '找到时补录并选择出处。只有原文确实没有提供时才标记缺失。']
  if (!row && task.kind === 'candidate') row = ['候选数据', `是否采用「${name}」？`, '先检查是否已有对应记录。确认样品、条件和单位后再保存，重复项可不采用。']
  const [type, title, hint] = row || ['原文核对', `「${name}」的归属是否正确？`, '对照原文判断，核对无误可保留当前记录，无法判断时请跳过。']
  const advisory = ['量值用途', '原文归属', '原文核对'].includes(type) || task.comparison?.field === 'parameter_definitions'
  return { type, title, hint, level: advisory ? '建议核对' : '优先核对' }
}

/** 只显示同实验内同指标的当前记录，供人工比较，不能仅凭数值相同自动采纳。 */
export function relatedResults(task, paper) {
  const candidate = task?.candidate
  if (!candidate?.run_id || !candidate.name || task.comparison) return []
  const names = new Map((paper.sample_states || []).map(row => [row.sample_state_id, row.reported_name]))
  const rows = []
  for (const obs of paper.observations || []) {
    if (obs.run_id !== candidate.run_id) continue
    for (const member of obs.results || [obs]) {
      if (member.metric_id !== candidate.name) continue
      const value = experimentValue(member.value ?? member.result)
      const unit = member.value?.unit_raw || member.value?.unit
      const sample = names.get(obs.sample_state_id) || obs.sample_reported
      rows.push({
        id: obs.observation_id, sample,
        text: [sample, unit && !value.includes(unit) ? value + ' ' + unit : value, obs.condition_context,
          ...Object.entries(obs.conditions || {}).map(([key, condition]) => key + ' ' + experimentValue(condition))
        ].filter(Boolean).join(' · ')
      })
    }
  }
  return rows
}

/** 历史问题没有候选文本时只翻译字段，不从提示中猜测具体内容。 */
export function readableReason(task) {
  let reason = task.reason || ''
  for (const [key, label] of Object.entries(fieldLabels)) reason = reason.replaceAll(key, label)
  return reason
}
