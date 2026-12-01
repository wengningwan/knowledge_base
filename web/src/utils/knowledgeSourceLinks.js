/** 知识来源链接解析：回答中的 /knowledge-source 链接统一交由 FileDetailModal 打开。 */

/**
 * 解析论文出处链接，返回可拦截的 { kb_id, file_id }，不属于来源链接时返回 null。
 * 模型偶尔会把相对 source_url 拼成畸形绝对 URL（如 https://=/knowledge-source?...），
 * 因此按解析后的 pathname 约定识别，不限定链接书写形态；拦截后只打开本地预览，不产生导航。
 */
export function parseKnowledgeSourceLink(href, baseURL) {
  if (!href) return null
  let url
  try {
    // scheme 后三斜杠是"空主机"畸形：WHATWG 会把首段路径误读为主机，剥掉多余斜杠按相对路径解析。
    const normalized = href.replace(/^(https?):\/{3,}/, '')
    url = new URL(normalized === href ? href : normalized, baseURL)
  } catch {
    return null
  }
  if (url.pathname !== '/knowledge-source') return null
  const kbId = url.searchParams.get('kb_id')
  const fileId = url.searchParams.get('file_id')
  if (!kbId || !fileId) return null
  return { kb_id: kbId, file_id: fileId }
}
