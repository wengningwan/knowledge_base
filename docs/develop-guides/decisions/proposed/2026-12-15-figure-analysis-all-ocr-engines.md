# 普通 OCR 引擎放开插图解析与正文校对选项

状态：proposed

类型：feature

Owner：backend/package/yuxi/services/pdf_document_service.py

## 问题

知识库文件上传与解析弹窗中，"插图解析模型"仅在禁用OCR/OXR 引擎下显示，"正文校对模型"仅在 OXR（OCR 模式）或模型识别模式下显示。这是三层拦截的共同结果：前端 [参数收敛](../../../../web/src/utils/document_parse_params.js) 对非 `disable`/`oxr_ocr` 引擎不发送 `image_analysis_model`、仅对 `oxr_ocr` 发送 `document_review_model`；后端 [OCR 参数收敛](../../../../backend/package/yuxi/services/ocr_service.py) 对非 `disable`/`oxr_ocr` 引擎主动剥离这两个参数；[PDF 分发](../../../../backend/package/yuxi/knowledge/parser/unified.py) 的普通引擎分支只返回 markdown，没有插图提取与校对阶段。普通引擎的 `process_file_result` 默认仅产出 `ParsedDocument(markdown=...)`，无 figures/assets 结构（[解析器基类](../../../../backend/package/yuxi/knowledge/parser/base.py)）。

用户要求两个选项在任意 OCR 引擎下始终显示，且插图解析对普通引擎真实生效：插图与说明进入解析附属产物，由文件详情"图片解析"页签展示；正文 markdown 保持引擎原样。正文校对的规则比对依赖结构化 blocks 与页级定位，普通引擎不具备，本次不扩展其生效范围，只做诚实的界面标注。

## 提案

### 范围与界面

覆盖知识库 PDF 的上传弹窗与文件列表解析/重试弹窗（[FileUploadModal](../../../../web/src/components/FileUploadModal.vue)、[FileTable](../../../../web/src/components/FileTable.vue)），两处显隐逻辑当前重复实现，必须同步修改。两个选项在 OCR 模式下恒显示；插图解析描述改为"各引擎 PDF 的插图单独解析；未选择模型时保留原图，不生成图片说明"；正文校对选择器恒显示，但非生效引擎（非 OXR 且非模型识别）下置灰禁用（标签“当前引擎下不可用”），参数不发送、选择不保存。系统设置页 [默认插图模型描述](../../../../web/src/components/OCRSettingsSection.vue) 同步去掉"noOCR / OXR"限定；校对默认模型描述仍准确，不改。图片文件（单图）不涉及插图概念，参数对其行为不变。弹窗默认值继承行为保持现状：配置了默认插图解析模型后，所有引擎解析 PDF 都会执行插图提取与说明生成。文件详情图片解析页签在提取失败且无插图时显示失败横幅（[FigureAnalysisPanel](../../../../web/src/components/knowledge/FigureAnalysisPanel.vue) 新增一个条件分支），使失败区别于“真无图”。

### 实现方案

[OCR 参数收敛](../../../../backend/package/yuxi/services/ocr_service.py) 将插图参数保留条件放宽为 `image_prefix 存在且（引擎为 disable/oxr_ocr 或来源后缀为 .pdf）`：既有 disable/oxr 行为（含图片文件）完全不变，普通引擎仅对 PDF 保留 `image_analysis_model` 并继承系统默认。后缀由 [解析入口](../../../../backend/package/yuxi/services/ocr_service.py) 已计算的 suffix 传入。`document_review_model` 与视觉终裁开关的保留逻辑维持 OXR 专属；无 `image_prefix` 的临时附件与 API 调用行为不变。前端 [参数收敛](../../../../web/src/utils/document_parse_params.js) 同步放开 `image_analysis_model` 的发送条件，校对参数仍仅 OXR 发送，与后端一致。

[PDF 分发](../../../../backend/package/yuxi/knowledge/parser/unified.py) 普通引擎分支先把 `parse_pdf_async` 返回的 markdown 包装为 `ParsedDocument`，再在有 `image_prefix` 时调用新增的 `supplement_native_figures`（落点 [文档组合服务](../../../../backend/package/yuxi/services/pdf_document_service.py)）。插图提取与禁用OCR采用同一条纯渲染路径：复用 [原生图像区域](../../../../backend/package/yuxi/knowledge/parser/pdf_native.py) `read_native_image_regions` 取绘制实例区域，宽高均 ≥0.9 的全页对象（扫描页/背景图）跳过并记诊断；其余按 bbox 经 `render_pdf_region_async` 渲染成图，`normalize_document_image` 收尾；图注由 `read_native_blocks` 原生文字层按 `Figure N.` 模式邻近匹配。全页过滤同步应用于 [build_native_document](../../../../backend/package/yuxi/services/pdf_document_service.py) 构造 picture 块之前：禁用OCR 解析扫描件不再逐页生成整页插图与模型调用，这是本次有意的行为变更（豁免于"既有引擎行为不变"验收），两引擎产出由此真正一致；该路径不向区域提取传 diagnostics，保持对象数超限等既有 fail-fast 行为不变。构建的 figures/assets 与 `enrich_document` 产出同构。函数不修改 `result.markdown`、不产生 blocks，PDFium 遍历与禁用OCR 同水平（文字层 + 区域各一次），不引入 `extract_native_figures` 二次遍历。

失败边界：补充函数整体 try/except，`CancelledError` 原样传播；其他任何异常回滚本次添加的 figures/assets，写 `metadata["figure_analysis"]` 为 `status="failed"` 加失败原因并记诊断，解析正文照常发布；异常路径写入 failed 后直接返回，不进入 `schedule_figure_analysis`，避免空 figures 触发 not_requested 覆盖失败状态——提取异常场景不再伪装为 not_requested。defer 调度抽为共享函数 `schedule_figure_analysis`（enrich_document 与补充函数唯一入口）：`_defer_figure_analysis` 时标记 pending 交现有 worker（`figure_task_intent`）续跑，否则直接调用 [插图解析服务](../../../../backend/package/yuxi/services/pdf_figure_analysis_service.py)，消除两份 pending 标记逻辑。下游数据契约零改动：附属产物保存、插图 worker、模型用量视图、实验卡片均消费同构元数据；图片解析页签仅新增失败横幅分支（见范围与界面），数据契约不变。插图说明经同一 `PdfModelExecutor(stage="figures")` 登记，用量统计自动覆盖普通引擎。用量视图的适用性判定同步放宽（[document_model_usage_service](../../../../backend/package/yuxi/services/document_model_usage_service.py)）：插图解析对所有 PDF 适用；OCR 识别仅适用于实际运行了 OCR 引擎（含 OXR）的 PDF，禁用OCR 未运行引擎、不写记录也不适用，否则普通引擎文件整组环节会被误判为不适用而隐藏已有统计。OCR 识别环节的引擎标识、页数、耗时与起止时间由 [unified.py](../../../../backend/package/yuxi/knowledge/parser/unified.py) 在 OXR 与普通引擎分支统一写入 `metadata["ocr_engine"]`（此前只有 OXR 上游可选写入，其余引擎该环节自上线起即为空），用量构建器（[model_usage.py](../../../../backend/package/yuxi/services/model_usage.py)）优先读通用块、旧 OXR 附属产物回退上游 oxr 块并回填引擎标识，页签副标题展示引擎显示名与页数、不再硬编码。正文校对逻辑与产物契约完全不动。

### 多文件职责分工

`Owner` 指向插图补充与 defer 调度的事实源。其余分工：[ocr_service.py](../../../../backend/package/yuxi/services/ocr_service.py) 拥有参数保留条件；[unified.py](../../../../backend/package/yuxi/knowledge/parser/unified.py) 拥有分发挂接点、ParsedDocument 包装与 OCR 识别元数据写入；[model_usage.py](../../../../backend/package/yuxi/services/model_usage.py) 与 [document_model_usage_service.py](../../../../backend/package/yuxi/services/document_model_usage_service.py) 拥有用量构建器与环节适用性判定；[document_parse_params.js](../../../../web/src/utils/document_parse_params.js) 与两个弹窗组件、[OCRSettingsSection.vue](../../../../web/src/components/OCRSettingsSection.vue)、[FigureAnalysisPanel.vue](../../../../web/src/components/knowledge/FigureAnalysisPanel.vue)、[ModelUsagePanel.vue](../../../../web/src/components/knowledge/ModelUsagePanel.vue) 拥有前端显隐、提交收敛、文案、失败横幅与副标题展示。

## 替代方案

| 方案 | 取舍 |
| --- | --- |
| 仅 UI 恒显示，参数照旧不生效 | 选了模型无任何效果，把未就绪伪装为成功，不采用 |
| 校对选择器非生效引擎下可选中但文案标注不生效 | 经用户裁决改为置灰禁用：置灰比“可选中但不生效”更诚实，避免选了不保存的困惑；置灰方案见提案范围与界面 |
| 插图说明以文末附录追加进正文 markdown | 与图片解析页签职责重复；MinerU 类引擎正文已内嵌图片，同一插图出现两次，不采用 |
| 逐引擎接入各自版面输出的插图区域 | 7 个引擎逐个开发维护，RapidOCR 等纯文字引擎仍无图可解析，不采用 |
| 内嵌像素优先（复用 `extract_native_figures`）+ 渲染兜底 | 该原语的归属语义是"image→版面图块"，传伪块会碎片化或整组跳过；内部二次遍历对象树且与禁用OCR 纯渲染产出不一致，不采用 |
| 与禁用OCR 相同的原生区域纯渲染，下游管道原样复用 | 一套机制覆盖全部引擎、产出一致、遍历不增，页签/worker/用量零改动，采用 |
| 正文校对同期通用化（逐页视觉审新语义） | 每页一次视觉调用成本高，需新校对服务与页签契约适配，违背最小改动约束，另立项 |
| 规则比对适配无结构 markdown | 需先解决页对齐问题，各引擎无统一页标记，不可行 |

## 验收标准

以下验收均为 `Not run`。仓库已按[测试套件移除决定](../implemented/2026-11-04-remove-project-test-suites.md)清理自动化测试，本提案的 guard 级负向验证以一次性验证脚本履行并全部通过：参数收敛五场景（普通引擎 PDF 保留插图模型且剥离校对参数、图片文件剥离、OXR 双保留、无 image_prefix 剥离、disable 图片文件不变）、全页阈值 0.9 三例、提取异常降级（`status=failed` 且带原因、figures/assets 回滚、markdown 字节原样、不进入调度）、defer pending 标记、前端四引擎字段矩阵。脚本留存于本地 `docs/vibe`（gitignored）可复跑，提交时 PR 描述须附完整断言输出。真实运行证据（真实 HTTP 解析、附属产物回读、用量视图核对、页签 DOM）取得后收敛决策状态。

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
| --- | --- | --- | --- | --- | --- |
| 任意引擎下两项恒显示：插图模型可选，校对模型仅 OXR 与模型识别可选 | 条件漏改、置灰遗漏、文案失准 | 上传弹窗、解析弹窗、系统设置页 | 打开两处弹窗遍历全部 OCR 引擎：核对两项可见性、插图模型可选、校对模型在非 OXR 与模型识别下置灰禁用、标签与设置页文案 | 模型识别模式下校对模型可选，文案与现状一致 | Not run |
| 普通引擎提交并保留插图模型参数，且仅对 PDF 放开 | 后端仍剥离、图片文件行为被改变、默认值未继承 | OCR 参数收敛、前端参数收敛 | unit 断言各引擎输出字段与保留条件（含 disable/oxr 图片文件行为不变） | 非 OXR 引擎发送 `document_review_model` 仍被剥离，不进入校对 | Not run |
| 普通引擎解析含图 PDF 产出插图附属产物 | 提取异常被吞、figures 空却标完成 | 文档组合服务 | 用 rapid_ocr 真实解析含插图 PDF，回读 `assets.json` 核对 figures、图注与 `figure_analysis` 状态 | 无 `image_prefix` 的临时附件不提取插图 | Not run |
| 插图链路失败不拖垮正文且状态诚实 | 解析整体失败、失败被伪装为 not_requested | 文档组合服务、图片解析页签 | unit 层模拟 `read_native_image_regions` 抛异常，断言 `figure_analysis.status` 为 failed 且带原因、figures/assets 回滚、markdown 原样、页签显示失败横幅；再真实解析原生字符数超限 PDF（前置页树校验不覆盖该情形）验证同一降级路径 | 页面尺寸无效 PDF 在前置校验即失败，不进入补充函数；`CancelledError` 仍正常取消任务 | Not run |
| 扫描件（每页全页图）两引擎均不产生插图模型调用 | 全页图被逐页渲染并送模型，成本失控；两引擎行为分叉 | 文档组合服务 | 解析每页为单一全页图像对象的 PDF，分别用普通引擎与禁用OCR 解析，断言两者模型调用均为 0、诊断记录全页跳过、插图产出一致 | 全页判定与既有 0.9 阈值一致，不另设标准；普通引擎区域遍历仅一次，无二次对象树遍历 | Not run |
| 插图补充不修改正文 markdown | 重排或追加内容进正文 | PDF 分发 | 解析结果 markdown 与引擎单独输出的正文逐字节对比 | 补充函数失败时正文仍完整发布并记诊断 | Not run |
| KB 任务插图 pending 由 worker 续跑 | 任务不投递、状态卡 pending | 解析发布、插图任务 | 解析含图 PDF 后观察任务中心与图片解析页签到终态，核对说明写入附属档案 | worker 失败时页签显示失败且原图保留，不伪装成功 | Not run |
| 普通引擎插图解析计入用量统计 | 用量缺失或串 attempt | 插图解析执行器 | 解析后核对模型用量视图"插图解析"环节的请求数与 token，回读 `figure_analysis.execution` | 未选插图模型时状态为 not_requested 且无用量记录 | Not run |
| 校对不越界生效 | 普通引擎意外触发校对 | 正文校对服务 | unit/integration 断言非 OXR 引擎携带校对模型参数时 `review_status` 为 not_requested | 校对模型被剥离后不得残留在处理参数中误导展示 | Not run |
| 既有引擎行为不变 | 默认值变化、OXR/禁用OCR 链路回归 | 原有 OCR 路径 | 对既有 OXR 与非扫描件禁用OCR 文件重新解析，人工回归插图、校对与用量显示 | 旧产物与旧解析版本不被新链路覆盖；禁用OCR 解析扫描件不再产出整页插图、纯扫描件（无文字层）由仅整页图链接的伪装成功改为明确报错提示选择 OCR 引擎，均属本次有意变更，豁免于本行 | Not run |

## 风险

配置了默认插图解析模型后，普通引擎每次解析图文 PDF 都产生插图提取与逐图模型调用成本；全页图跳过控制住扫描件这一主场景，图文密集 PDF 的页签噪声与附属产物体积增大仍存在，属禁用OCR 已有现象在更大用户面上的放大。页签中的区域渲染图与 MinerU 类引擎正文内嵌图内容可能重叠，正文本身无重复；纯矢量图形渲染不出内嵌像素，页签效果与禁用OCR 模式完全一致（同一渲染原语与全页阈值）。图注匹配仅支持英文 `Figure N.` 模式，扫描件文字层缺失时图注为空，属禁用OCR 既有限制的延续，中文图注支持另行评估。重解析成功后旧 attempt 的 kb-images 对象保留至文档删除，为既有存储行为，普通引擎使用面扩大后占用随之放大。全页跳过的可观察性止于解析诊断，图片解析页签暂不区分"扫描件跳过"与"真无图"，页签提示作为后续增强项另行评估。正文校对的生效范围缺口保留（界面标注"不生效且不保存"），逐页视觉校对作为独立提案另行评估。实现前需重新核对工作区并行改动，本提案不构成已完成行为。
