# 论文题名跨紧邻原文条目的题录定位

状态：implemented
类型：bug-fix
Owner：backend/package/yuxi/knowledge/paper_sources.py

## 问题

file_14d68f（Advanced Materials 钠电硬碳论文）入库结构化在 shared 阶段连续两次校验失败后任务终止：渲染器把解析侧带内部换行的 title 块渲染成 `# 首行` 加裸文本第二行，原文索引按标题行切块后题名拆在两个条目里；shared 阶段第一道校验把题录区原文拼接压平后匹配（通过），第二道 `link_bibliography_evidence` 的 fallback 只在单个条目内定位（失败），抛出"论文题名缺少可定位的 Markdown 原文"。模型两次都正确返回完整题名，无法通过重试自救，每次失败任务白耗约 7.5 万 token 与约 8 分钟。所有多行题名 PDF 都是同一失败面。

## 决策

### 实现方案

两个事实 Owner 分工：`backend/package/yuxi/knowledge/paper_sources.py` 拥有题录定位口径，`backend/package/yuxi/knowledge/parser/pdf_structure.py` 拥有渲染折叠。定位侧新增 `_bibliography_fallback`：单条原文核对优先，未命中时由 `_contiguous_text_runs` 按 start_char 顺序产出 origin=text 且相邻间隙不超过 2 字符的 2-3 条紧邻窗口，拼接后核对 title/DOI；命中时 hint 的 evidence_ids 为窗口全部条目，摘录（ev:bibliography-*）取窗口拼接原文，行号与字符范围覆盖窗口整体。压平后完整出现仍是硬条件，幻觉题名与被段落、表格隔断的片段继续拒绝。渲染侧在 render_document 的 title 分支把块内容内部空白折叠为单行 `#` 标题，新解析产物的题名恒为单条目；已冻结 Markdown 不回填，由定位侧拼接兜底。两处校验入口（shared 阶段 validate 与结构化成功后的题录落库）走同一函数，行为一致。

## 替代方案

- 校验失败降级为 notice 保留无证据题录：题录是核心导出数据，放行未核对值违背 fail-closed 原则。
- 迁移重写历史冻结 Markdown：破坏冻结正文与 source_sha256 语义，波及全部已入库文件，只为修一个渲染缺陷不成比例。
- 只改渲染折叠：存量文件（含本例）已冻结，永远无法通过校验。

## 后果

拆块题名的存量文件可以定位入库；跨块摘录的 quote_raw 是窗口拼接文本，其 start_char/end_char 按拼接文本计，仅作展示元数据，不用于切片。渲染折叠使新解析 Markdown 的标题行空白被归一，`_parsed_spans` 两侧同用该渲染器，块对齐一致性不受影响；已按旧渲染入库且题名未拆块的文件行为不变。窗口上限 3 条与间隙阈值 2 字符是覆盖标题排版（跨行、单空行）的经验值，超过 3 块的拆分仍会失败并显式报错。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
| --- | --- | --- | --- | --- | --- |
| 跨块题名可定位并生成跨块摘录 | fallback 只搜单条目 | link_bibliography_evidence | 容器内用 file_14d68f 真实 markdown+assets 重放：修复前抛"论文题名缺少可定位的 Markdown 原文"，修复后返回 links/excerpts；单测 test_title_spanning_adjacent_sources_is_locatable 同向 | 原文无完整题名时必须抛错 | Passed |
| 多行 title 块渲染为单行标题 | 渲染保留内部换行 | render_document | 单测 test_render_collapses_multiline_title_into_single_heading：修复前断言失败，修复后通过 | 非标题块与参考文献判定不受影响 | Passed |
| 幻觉题名继续拒绝 | 拼接口径放水未核对题名 | link_bibliography_evidence | 单测 test_hallucinated_title_remains_rejected | 原文压平后无完整题名必须抛错 | Passed |
| 不相邻片段不拼接 | 窗口断开条件失效 | _contiguous_text_runs | 单测 test_non_adjacent_title_fragments_are_not_stitched | 相邻间隙超过 2 字符不得成窗 | Passed |
| 单条目定位路径不回归 | 重构破坏既有 fallback | link_bibliography_evidence | 单测 test_title_inside_single_source_stays_locatable | 单条目命中时不得产生拼接摘录 | Passed |
| 仓库门禁不因本改动新增失败 | 决策记录格式、既有基线扩大 | scripts/verify_engineering_contracts.py | 仓库根执行门禁：既有 76 个基线问题不变，本记录零新增错误 | 记录缺必需元数据即报错 | Passed |
| 真实重跑 file_14d68f 结构化成功 | worker 仍拒收跨块题名 | run_knowledge_structure | 重启 worker 后重试任务 a134627c：shared 阶段 attempt=1 即 stage_complete（修复前同一文件两次 revision 在此两次尝试均失败），任务 success、revision draft，canonical document.title 完整落库且 field_evidence.title 指向可解析的 ev:bibliography-3 | 校验不过时任务必须 failed | Passed |

测试与真实数据重放均在开发容器内执行（backend/test/unit/knowledge/test_paper_title_localization.py，pytest /tmp 挂载执行）；多块超过 3 条的极端拆分未构造真实样本。
