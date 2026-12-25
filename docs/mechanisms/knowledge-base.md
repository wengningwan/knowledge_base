# 知识库机制

本页说明文档怎样从上传走到可检索状态，以及 PostgreSQL、MinIO、Milvus、Neo4j、Durable Task 和 Agent 工具各自负责什么。第一次操作知识库请看[创建并使用知识库](../intro/knowledge-base.md)，解析器配置见[文档处理与 OCR](../advanced/document-processing.md)。

## 能力边界

Yuxi 通过 `KnowledgeBaseManager` 读取知识库配置、解析权限并选择 executor：

- `milvus` 是文档型知识库，支持上传、解析、分块、向量索引、预览和检索，也可以构建知识图谱；
- `dify` 和 `notion` 是只读连接器，只保存外部连接信息并执行 Query，不承载 Yuxi 的上传、解析、索引、文件树和全文预览。

前端按钮只反映 executor 的能力，最终判断由后端完成。只读连接器收到不支持的操作时会明确报错。

## 两条链路

管理链路改变知识库事实，Agent 链路消费当前用户和当前 Agent 可见的知识库：

```mermaid
flowchart LR
    UI["Web / API"] --> Router["路由：认证和输入校验"]
    Router --> Task["PostgreSQL Task"]
    Task --> Worker["ARQ worker"]
    Worker --> Manager["KnowledgeBaseManager"]
    Manager --> MilvusKB["Milvus executor"]
    Manager --> Connector["Dify / Notion 只读 executor"]
    MilvusKB --> PG[("PostgreSQL")]
    MilvusKB --> Object[("MinIO")]
    MilvusKB --> Vector[("Milvus")]
    MilvusKB --> Graph[("Neo4j，可选")]
    Connector --> External["外部检索 API"]

    Context["Agent Context.knowledges"] --> Visible["用户权限 ∩ Agent 选择"]
    Visible --> Skill["knowledge-base Skill"]
    Skill --> Tools["知识库工具"]
    Tools --> Manager
```

路由只接收请求并提交任务；Manager 负责配置和 executor 选择；具体 executor 负责解析、索引和检索。知识库配置的最终值在 PostgreSQL，Redis 只缓存最小运行配置，未命中或异常时回源数据库。

## 文档状态机

上传、解析和索引是三个可以分别观察的动作：

```mermaid
stateDiagram-v2
    [*] --> uploaded: 原文件已保存，文件记录已创建
    uploaded --> parsing: 条件抢占
    error_parsing --> parsing: 重试解析
    parsed --> indexing: 条件抢占
    error_indexing --> indexing: 重试索引
    indexed --> indexing: 重新索引
    parsing --> parsed: Markdown 已保存
    parsing --> error_parsing: 解析失败或取消
    indexing --> indexed: chunk 和向量完成（无结构化环节）
    indexing --> error_indexing: 索引失败或取消
    indexing --> uploaded: 缺少 Markdown 产物
    indexing --> indexed: 实验卡片结构化成功（paper）
    indexing --> error_indexing: 实验卡片结构化失败或取消（paper）
    error_indexing --> indexed: 结构化续跑成功
```

paper 策略文件的 `indexed` 由结构化收敛写入：入库向量化完成后文件保持 `indexing`（列表显示「入库中」）直到实验卡片抽取成功或失败，状态不会从 `indexed` 倒退回 `error_indexing`。

历史 `failed`、`done` 状态只作为兼容输入。`parsing` 和 `indexing` 表示当前动作已经抢到执行权；没有抢到允许状态的并发请求会失败，同一文件不会由两个动作同时推进。

- `uploaded`：原文件和文件记录存在，尚未完成解析；
- `parsed`：解析后的 Markdown 路径已写入文件记录；
- `indexed`：本次分块、向量写入和统计更新已完成；paper 策略文件的实验卡片结构化已成功，其余文件无结构化环节；
- `error_parsing`：解析阶段失败或取消，并保存错误信息；
- `error_indexing`：分块、嵌入、存储失败，或入库成功后的实验卡片结构化失败或取消；错误信息前缀「结构化失败」「结构化已取消」区分两类来源。

任务接口的响应和 Durable Task 状态只表示编排结果。验收时重新读取文件状态，并按需核对 Markdown、chunk、向量和图谱数据。

图谱的实体与关系按知识库、文件归属持久化。PostgreSQL 的约束要求关系两端及分块引用属于同一文件，Neo4j 路径在文件范围内展开，Milvus 图向量按同一文件身份写入。整库查看和图增强检索读取各论文的独立图。构建、失败样本和向量修复以所选范围统计，任务去重和维护锁仍以知识库为范围。页面操作见[图谱运维](../advanced/knowledge-base-graph.md)。

## 各存储负责什么

| 存储 | 拥有的事实 | 不拥有的事实 |
| --- | --- | --- |
| PostgreSQL | 知识库配置、权限、文件元数据和状态、chunk 正文、图谱处理状态、Task 执行意图与 lease | 原文件字节、向量索引 |
| MinIO | 上传原件、解析 Markdown、解析图片 | 文件当前状态、用户权限 |
| Milvus | chunk 向量、BM25/混合检索字段、图实体和关系向量 | 权限、文件状态 |
| Neo4j | 可选的实体、关系和 chunk 关联 | 原文件、权限和检索排序 |
| Redis / ARQ | Task 投递与 worker 唤醒、知识库最小运行配置缓存 | Task 最终状态、配置最终值、文件状态 |

Milvus 索引会把 chunk 写入 PostgreSQL 和 Milvus。它不是跨存储事务：任一侧失败时会尝试补偿并把文件置为 `error_indexing`，排查时需要同时查看两侧。

chunk 的 `source_metadata` 随正文保存在 PostgreSQL，记录解析正文指纹、切分版本、章节和显式原文范围。论文策略直接生成多个来源范围，检索正文保留相关公式定义和图表说明；实验语义关联由独立结构化任务拥有。精确匹配的通用策略块也可以拥有来源。旧块字段为空，重新索引后生成。PDF 页码仅来自同次解析、唯一逐字对应的版面块。

查询命中后按知识库、文件、chunk 标识、顺序和正文核对 PostgreSQL 当前事实，再回填来源。已删除或与 PG 正文不一致的向量命中不返回，避免旧索引文字获得新来源。内容响应另带当前 Markdown 指纹，预览只对版本一致的来源开放定位；无可靠来源时完整正文仍可查看。

## Durable Task 和恢复

上传原文件是同步对象存储操作；批量添加、解析、索引和图谱构建把 `task_type`、Handler 版本和可序列化 payload 保存到 PostgreSQL。提交后 API 只发布 `task_id`，ARQ worker 从 registry 加载领域 Handler。

worker 用唯一 attempt token claim Task 并续租 lease；重复投递和失权 worker 的迟到写入会被 PostgreSQL 拒绝。首次发布失败时，pending Task 保留，启动和周期 publisher 会补发。所有 Durable Task 在 owner 中断或 lease 过期后都会明确失败，不自动重放未知外部副作用。

批量“待解析”和“待入库”入口按状态筛选文件，并通过数据库 dedupe key 拒绝活跃重复任务。取消运行中任务时先保存 `cancel_requested`，由 worker 在控制点收敛。重试前保留故障现场，检查文件记录、MinIO、chunk、Milvus 和 Neo4j，再选择重新解析、重新索引或图谱修复。

## 解析产物与校对

文档主结果和独立附属结果归属于同一次 attempt。主 Markdown 用于预览、下载和后续分块；附属 JSON 保存版面块、图片解释、原生候选、局部修订、未决项和诊断。两者先保存在不可变对象目录，通过知识文件的 markdown_file 和 parse_assets_file 一起发布；未发布的 attempt 只清理自身前缀。旧文件缺少附属指针时，接口返回明确的 legacy 状态，不从旧 Markdown 猜测模型解释。

PDF 识别方式由应用服务入口解析。`pdf_parse_mode=model` 使用显式选择的 `document_recognition_model` 逐页读取原图。启用 `document_review_model` 时，每页独立校对，确定的修改应用到本页块，未决项携带原图裁图发布。相邻页检查正文和引文续接后，程序按页码和页内阅读顺序渲染 Markdown。 [正文校对服务](../../backend/package/yuxi/services/pdf_recognition_review_service.py)

PDFium 用原生对象定位插图。唯一匹配的 Form XObject 按完整对象渲染，独立位图按对象读取，分散绘图需要图注和原生版面支持。模型将多联图拆开时，解析器核对同一 Form 内的连续子图和总图注，确认归属后只发布一次完整插图。Markdown 和插图解析读取同一份图像资产，附属 JSON 保留已导出图片的来源。 [PDF 原生插图决策](../develop-guides/decisions/implemented/2026-12-14-pdf-native-figure-objects.md) · [组合插图归属与页眉边界](../develop-guides/decisions/implemented/2026-12-14-pdf-form-panels.md)

识别服务复用同页印刷文字[校准编号图注的位置](../develop-guides/decisions/implemented/2026-12-14-pdf-native-caption-alignment.md)，并核对同栏标题和正文的[实际印刷边界](../develop-guides/decisions/implemented/2026-12-15-pdf-figure-text-boundaries.md)。图框和图注一起上下偏移时，解析器可按[图注位移校准图框](../develop-guides/decisions/implemented/2026-12-15-pdf-figure-caption-offset.md)，仅在唯一匹配图注上方的完整 Form 或独立位图时采用。插图旁有[编号公式或额外文字](../develop-guides/decisions/implemented/2026-12-15-pdf-figure-neighboring-equations.md)时，解析器核对公式对象的位置和文字对成图的影响。校准位置只用于取图。

单张页级位图与其他对象重叠时，PDFium 对照隐藏这些对象前后的画面，确认底色等对象不改变图像后保留完整位图。位图下方单独印刷的[成对子图标注](../develop-guides/decisions/implemented/2026-12-16-pdf-bitmap-ownership.md)经核实后与原图一起渲染，总图注仍在正文中独立显示。

初次提取失败的图位按页合并，由文档识别模型[二次定位](../develop-guides/decisions/implemented/2026-12-14-pdf-figure-relocation.md)。每页至多一次，计入视觉识别用量。图位身份校验通过后，坐标按图位分别校验，PDFium 用原生对象确定最终边界，并检查成图是否带入已核实的正文行。整页只作为定位输入。

模型识别仍未取得插图时，文档组合服务按首次识别的坐标[裁剪原 PDF](../develop-guides/decisions/implemented/2026-12-24-pdf-model-figure-region-fallback.md)。图注辅助补全宽度，正文和图注限制四边外扩。服务在渲染前[检查同页重叠](../develop-guides/decisions/implemented/2026-12-25-pdf-figure-crop-boundaries.md)，优先保留原生图和二次定位成功图。裁剪成功的图片标记为 `declared_region_fallback`。近整页、重叠冲突或渲染失败的图位保留页码，附属 JSON 的 `figure_source_unresolved` 记录原因，这些图位不参与插图分析。

模型识别的单页及跨页复核在整份回执通过格式与目标校验后才应用。格式不合约定、连接失败、供应商超时或暂时不可用时，当前复核项最多重试一次。失败耗尽后保留识别正文，复核标记为 `incomplete`。插图说明遇到供应商限流时可等待后重试当前图片一次，失败后保留原图。每次实际调用单独记录，退避期间释放共享请求槽并检查任务取消与归属。 [有限重试决策](../develop-guides/decisions/implemented/2026-11-18-pdf-review-and-figure-retries.md)

页级模型请求复用现有共享并发配置，不设单页固定时限；取消、文件 owner 和 Task lease 继续约束调用与发布。任一页识别最终失败则不发布新正文，原有失败路径收敛文件状态并保留旧正文指针。全部页面返回后才保存同次解析的 Markdown、块及原图，再沿现有事务发布附属图片任务。局部无法辨认记为 `needs_review`，沿用自动入库暂停语义；页级结果、请求身份和用量保存在附属元数据中。模型回执与结构检查不能证明文字完全准确，部署验收仍需逐页对照原 PDF。

OXR 适配器拥有表单协议、提交编号和有界查询。知识文件的 parse_runtime 只保存单文件恢复点，处理参数快照不承担运行时状态。已知远端提交编号使用短事务保存，即使收到取消也保留已经发生的远端副作用；恢复点写入仍需有效 Task lease 和文件 owner。正文发布继续检查取消标志和 owner，失权执行不能覆盖当前正文。具体配置与模型选择见[文档处理与 OCR](../advanced/document-processing.md)。

文件级 PostgreSQL advisory lock 串行化解析抢占、发布清理、索引和删除；OXR 等待、原生提取和 PDF 模型调用在文件锁外进行。图谱构建、重置、向量协调和整库删除使用独占维护边界，拒绝仍有处理中 PDF 的知识库；文件变更共享该边界，维护期间等待。已启动的对象写入或外部索引写删在取消时完成清理边界后才释放操作锁，防止旧执行线程在新版本发布后继续写入。

重新解析在新产物准备成功后，清理旧分块、向量、统计和图谱，再原子更新两个产物指针并进入 parsed。外部清理失败时保留旧正文指针供排查；图谱引用删除在外部清理成功后提交，以保留可重试的待删归属。正常入库动作仍对当前正文分块，不隐式触发正文重新识别。文档删除清理该文件全部 attempt 的正文、附属 JSON、图片和预览，存储清理失败保留元数据供重试。

正文和附属 JSON 使用相同知识库 read 权限；文件 ID 必须属于该知识库。前端仅在内容接口与附属接口的 attempt_id 一致时共同展示，版本变化会重读，避免相邻请求串用。下载读取当前正文并通过知识库图片鉴权接口内嵌原图；正文或必要图片读取失败时显式停止导出。

OXR 正文首先执行有精确区域证据的规则，未决才进入完整问题队列的局部模型复核。原始 OCR 与原生证据摘要、规则版本、修复来源和实际用量统计保留在附属产物，正文从修复后的 blocks 重新渲染。原生文字不能单独证明数值/单位等关键内容正确。

正文遗漏检查使用区域类型和版面证据区分出版元素。明确的页眉页脚、页边版权行、相邻页同位置递进页码，以及有同位置重复或版权邻接证据的独立页边 DOI 记为出版元素，保留原生候选与区域证据，并排除待核对计数。正文数字、参考文献 DOI、作者联系信息和 SI 保持原有核对语义；缺少版面佐证的独立数字或 DOI 继续保留。已保存的校对记录需重新解析后重建，刷新页面只读取现有记录。分类取舍与验证见 [PDF 出版区域与正文遗漏分离](../develop-guides/decisions/implemented/2026-11-04-pdf-publication-regions.md)。

普通词可在含公式的段落中独立核对，规则只应用具有唯一邻词对齐和局部逐字几何证据的拼写修正。模型目标扩展为完整词或数学原子；同一位置的一致建议合并应用，互斥建议保留失败记录。完整块重建后检查新增数学损坏、脚本作用范围、词间分隔和意外强调。等价排印保留原字符串；脚本降级及原文标点改变需要独立原生依据，无法证明时保留原文待核。出版元数据、标题层级、浮图续接和参考条目边界由结构规则处理，不能用逐字回执代替。

知识库持久解析在发布正文的同一 Task lease 事务内创建 `knowledge_figure_analysis` intent，事务提交后投递，publisher 可补发。图片 Handler 使用自己的 Task lease，独立于文件已结束的 parsing 状态；只从该文件/attempt 的鉴权原图读取。结果写成同一 attempt 目录内的新附属 revision，经文件锁及正文指针/旧附属指针 CAS 发布，不修改 Markdown、块、校对和索引。提交确认不确定时重读实际指针，无法确认则保留对象，防止删除已发布结果。失败或取消通过任务状态只读投影到图片页签，不把正文变成解析失败。

PDF模型执行模块对同端点/模型使用Redis原子计数和持有者续租，文档内部并发与跨worker额度共同生效。配置拥有者为PostgreSQL；短暂的共享配置行锁覆盖准入而不覆盖模型等待，避免缓存失效失败时继续放行旧额度。PDF调用不设置单次或篇级时限，现有worker/任务取消机制仍控制执行。

回执必须逐问题明确，技术失败不计已核对。目标、快照、原文及证据全部校验通过后，无实际修改的回执按unchanged解释；可靠登记候选仍冲突时进入针对局部字形的复核，仍未消除则保留未决。部分修改通过但其他目标仍冲突时，保留已验证的修改、记录剩余目标并显示待核；不将部分结果写成完整核验缓存。裁图沿真实原生行补邻近文字并避开邻栏、图表，附属证据保存实际裁图区域。重试携带逐问题拒绝代码，校对记录分别保存每次模型建议、实际应用标记和最终拒绝原因。缓存使用当前提示与契约版本，读取后仍执行完整校验。

主解析产物与 `review_status` 分开：`needs_review` 与 `incomplete` 都阻止自动入库，Task 结果分别记录待人工核对与复核未完成的数量；已发布正文不因此判为主解析失败，OCR 或发布失败继续按失败处理。暂不自动入库的提示仅在本次启用自动入库时显示。人工显式入库维持既有操作语义。模型调用先保留服务 usage 再验证正文，已知 token 与未知用量的请求分别汇总，本地缓存不重复计量。详见[文档处理与 OCR](../advanced/document-processing.md)。

知识库管理者可在校对页编辑完整段落，采用 PDF 提取文字后再人工检查，或保留正文并确认。整段确认同时解决该段的相关问题；疑似遗漏需要用户明确选择补入位置，补入的段落保存身份以便再次编辑。人工回执保留原机器记录，已经人工确认的项目不再计入待核对或复核未完成。

人工保存由 `knowledge_review_service` 在同文件操作锁内读取当前 MD 与附属产物，校验 attempt、人工修订版本和正文指纹。正文与结构不一致时要求重新解析，不猜测替换位置。新 MD 与回执写成同 attempt 下的不可变对象，repository 在同一 PostgreSQL 事务比较当前指针和文件状态后一起发布。正文变化时先清理旧分块、向量及图谱，文件回到待入库；确认操作不自动发起入库。清理或发布失败保留旧正文指针，索引清理已发生时可重新入库恢复。后台图片任务在同 attempt 发布时合并最新附属快照，只更新图片字段，保留人工正文与回执。

## 模型用量口径

文档详情的「用量」视图按环节显示模型调用次数、输入 token、输出 token 与调用耗时，覆盖 OCR 识别、OCR 模型复核、视觉识别、三次校对、插图解析、语义分块向量化、入库向量化、实验卡片结构化与图谱抽取。数值只取供应商在响应里回报的用量：缺失、被限流、超时、连接失败或在途取消的请求计为未知，不写成 0，也不按字符数估算；全部未知时显示「未知」，部分未知时已知合计带「≥」。请求数等于响应数加失败数，收到的响应再分为正常返回、被截断与未通过校验三类；重试逐次计数，文档处理路径关闭 SDK 的隐式重试。OCR 识别由远端服务完成，不调用大模型，只显示耗时与页数。

用量保存在 PostgreSQL：解析类环节、语义分块与入库向量化在 `knowledge_files.model_usage`，并绑定当前解析尝试；结构化在 `knowledge_structure_revisions.model_usage`，绑定结构化版本；图谱抽取在各分块的 `graph_extraction_details.usage`，是自上次重置以来的累计值。读取接口只查数据库，不读取对象存储里的解析产物。最近一次失败或取消的解析用量保存在 `last_unpublished_parse`，更早的未发布尝试中已发出请求的环节归入 `parse_history`。用量面板将这些环节列在历史尝试中并计入文档合计。复用页和批次单独计数，继续执行时只累计新发出的请求和供应商回报的用量。进程被强制终止时未落库的部分丢失，进行中的记录超过任务超时上限 6 小时再加 1 小时仍未更新时按中断显示。本功能上线之前产生的用量不回填；图谱向量化按知识库分批处理，不按单篇文档统计；人工校对改变正文会清除入库向量化的记录，图谱记录随分块删除。

## 实验卡片机器草稿

PDF 使用 `paper` 策略完成分块和向量入库时，[结构化用例](../../backend/package/yuxi/services/knowledge_structure_service.py)在同一 PostgreSQL 事务发布入库完成与 `knowledge_structure` Task 意图，提交后投递；pending publisher 负责补发。自动入库和单独入库共用这个接续点。原文索引与卡片生成是两个阶段：入库完成后文件保持 `indexing`，结构化成功置 `indexed`，失败或取消落 `error_indexing`（错误信息带「结构化失败」「结构化已取消」前缀）；结构化期间原文检索仍可用，重试入库后的意图创建会继承上一版兼容的已保存批次。

[抽取模块](../../backend/package/yuxi/knowledge/structure.py)从冻结 Markdown、同版 Paper 分块位置及同次解析的附属数据生成机器 JSON。不同主题共用论文、样品、制备、实验、曲线和结果栏目，技术名、实验名、指标名和单位取自原文。实验保留实际报告的仪器、方法、公共条件、计算设置和拟合参数。有定义而缺数值的参数保留定义和缺失原因。题录未报告的 DOI、期刊或日期省略，没有物理样品或制备时使用空集合与空关联。

程序从 Markdown 字符范围回填原文出处，从同次解析块或同版分块的确定位置回填 PDF 物理页码。印刷页范围需能从首页题录和同次解析的连续页序核对。缺少可核对的物理或印刷页码时，相应证据页码为 `null`，仍可通过 Markdown 章节、行号或数表位置回读。

程序在分组前登记可读原文、正文量值位置、表格网格和样品列。模型根据 Markdown 原文和表格摘要登记主实验、子项和出处，可按原因排除纯背景、引用或重复段落。程序对照位置索引，只把未分配且未明确排除的正文、图表和公式交给局部补读。模型可给已有实验追加出处、补充独立实验或说明排除原因。实验卡片可在任务运行中查看和下载 Markdown 清单。

共用资料请求登记题录、材料、样品和制备。程序把表题唯一对应的网格补入共用资料、做法和结果。大表提供代表行，带明确样品列的表另向共用资料提供完整行标签。模型确认整表为本文同一材料的独立配方后，程序按列号从规则表的原格逐行读取原值，补入缺少的批次、配方变量和状态。已登记对象沿用原编号。无法确认的映射保留诊断。本文样品表中未匹配的标签、同名配方歧义及与原格矛盾的配方值按表合并校对。

模型按子实验登记制备变量、测试条件、对照和指标，声明表格各列及单元格中各分量的用途、顺序和样品归属。程序按原行列、分隔符、标签和目录编号展开。表头关键词只提供索引线索。模型明确给出的变量名、单位、分量和别名以该篇论文为准。

V26 在阶段校验前保存可持久化的模型 JSON 对象。每条观测按批次、尝试次数、原数组位置和成员下标分配内部编号。缓存命中沿用同一套校验。程序独立清点原文量值和表格位置，首轮提交数量不能作为应提取数的分母。 模型在首次读取结果时可以用 non_result_values 标记条件、引用、重复或背景数字。对照首轮清单时，明确拒绝且无其他落点的原提交单列为 excluded，不计入已提取数。

同一主实验的做法和结果在子项编号一致、不超过三个子项且原文、图和量值数量允许时合读，其他情况拆读。两种方式共用写入器。模型可以直接把样品基线填到 `baseline_measurements` 并用 `field_sources` 指定行列。配方列按模型指定的列号读取，矩阵按命名模板、路线及两个轴的实际填值格展开。程序检查坐标、同一状态的数值与单位，遇到同名样品不跨状态搬移。共享表中尚未覆盖的数值格可单独送审。

局部复核每批最多十处目标，按需要补入候选直接引用的出处及少量对象说明和表格上下文。模型可将本批实际看到的出处关联多个子实验，新增结果必须引用目标出处。模型完整核实实验参与样品后，可以用完整清单替换初始范围。普通补录只追加已登记的对象。

`ReviewWriter` 按提交编号写入实验字段、正文成员和表格原格。相同实验、原格与完全相同的展开指令共用落点。首次写入按成员独立保存，不按名称、条件相似度或数值相等合并结果。未落实的成员、需要判断是否重复的读数和原文缺口进入局部复核。格式不完整但有有效出处的观测可以携带原始提交编号送修。模型可确认、纠正、合并、拒绝、标记冲突或转人工。只有明确拒绝或成功改判的原成员才撤换。相同范围的表格增量可继承唯一底稿中未改的分量规则，曲线表格点按最终保留的绑定落位。

模型裁决语义归属，可以确认本实验漏挂的已登记样品和物质。程序检查编号、证据范围、原值、单位和明示矛盾。混合出处中的本文数值须单独确认。无正文位置时按原格或连续引文核对，图像分析还须由模型明确确认是直接标注。曲线估读不能当作报告值。原格合并后仍可回查原提交。设计取舍见[论文复核结果的独立写入](../develop-guides/decisions/implemented/2026-12-19-paper-review-writer.md)。

补充引文仍覆盖原读数时沿用原位置。跨段引文须从主出处开始，所用片段之间只能有空白。定量成员更换出处且没有提交新量值时，从新位置读取，无法区分的多个读数保留待核。合并时显式提交的 `conditions` 替换整组条件，空对象清空条件。`series_set_id` 为 `null` 时解除曲线关联。更正只影响指定成员。完整样品清单与同阶段其他批次明确补充的样品共同确定实验范围。已写入的组条件、成员明细和表格坐标可在同版修订回查，`publication` 的 `missing` 也包括本应清除却仍残留的字段。

成功保存的修订在 `coverage.fact_index.original_submissions` 中保留原始提交，在 `coverage.fact_index.submissions` 中记录去向。可按 `submission_key` 回查原始数组，按 `destination` 和从零开始的 `destination_member` 定位最终观测及成员。合并、分开保存和原位修复会保留对应关系。表格映射按原格、分量和条件列回查。每条提交的 `fields` 和组内的 `group_fields` 记录原字段路径。相同值记为 `unchanged`，同路径变更为 `changed`，没有直接对应字段为 `not_direct`。原始身份、位置和映射指令本身也可能属于最后一类。按 `publication_indices` 查同版 `fact_index.publication`，可见复核实际写入的位置、原格、部分缺失和失败原因。路径相对修订的 `canonical`。首次下载转换会将部分结果组转为 V5 具名字段，路径对应关系可在 `coverage.source_check.initial_export.field_paths` 查找，转换时逐项比对原值。无法解码的响应、请求失败和未保存的修订没有这份完整记录。内部诊断不进入 V5 下载。

轮次表中的递增整数可用于提示缺口。`coverage.source_check.missing_cycle_states` 列出轮次系列与最终目录的差额。独立取样由模型判断。只有同一子实验的独立候选需复核时，可仅请求候选意见和原文冲突。

修订的 `coverage.source_check` 中，`observation_outcomes` 按原始观测成员统计，包含重试提交。`candidate_count` 统计疑点，`scheduled_candidates` 统计编入复核批次的数量，实际调用另看 `audit_usage`。`unreviewed_candidates` 列出未获有效裁决的编号，`confirmed_not_published` 列出返回确认、纠正或合并意见却无法在结果回查的候选编号。先查同版 `fact_index.decisions` 的 `check_failure`，再按原始提交核对格式不完整的答复。该清单只统计未整批作废的编号裁决。`confirmed_fields_missing` 统计已发出写入后在最终字段回读中缺失或不同的路径数。`write_failures` 统计最终仍有失败或部分缺失的键数，原始失败尝试仍保留在写入明细中。需结合 `publication_outcomes`、未通过阶段契约的提交、未送审候选及拟合汇总查看，三项均为零也无法证明原文零遗漏。逐篇覆盖率与正确率仍由独立标注计分。

样品独有的基线量值写入 `sample_states[].baseline_measurements`，物质参数由模型直接写入 `chemical_entities[].custom_parameters`。同名只作为复核线索。模型声明的完整样品范围须容纳现存观测和曲线引用。只有图片且没有报告坐标时保留 `figure_only_not_digitized`。

局部复核分开处理表格和正文。表格复核以映射和实验关联为主，存在独立成员疑点或修复项时一并裁决，程序重读原格。首轮装配只执行一次。复核按实际受影响的原格、实验字段和观测成员写入。任务截止前预留 30 秒收尾。以前序已知总 token 为参考量，按平均调用量为在途请求预留额度。前序全部命中缓存或没有已知用量时不按 token 停止。实际消耗仍可能超过参考量。卡片详情的 `coverage.source_check.audit_usage` 记录各组耗时、已知 token、未知用量标记和正式数值净增，`audit_deferred` 记录延期组。净增只表示数量变化。默认下载前的转换也会在草稿发布前执行，校验字段、引用、记录身份及观测归属。真实质量须按[逐篇计分操作](../develop-guides/decisions/proposed/2026-12-15-paper-sample-coverage-and-cost.md#逐篇计分操作)对照人工清单和下载文件。

程序按原表位置回查读数。复核可以改正归属、量名和条件。复核通过的原格替换首次展开的同位置成员，保留同行其他列并整理引用。数值条件和结果互相矛盾、目标不唯一或复核预算不足时，保留诊断。

已完成的同版插图解释优先复用。当前结构化模型支持图片输入时，程序可读取图注前同页连续的内嵌 PNG 或 JPEG，提取轴、单位、图例和直接标注。模型不支持图片、图号冲突或读取失败时可继续处理文字，见 `coverage.source_check.figure_readings`。图像识别与正文异号时需核对对象和符号约定。曲线坐标仅从 Markdown 正文或同源数表读取。

`quantitative_measurement` 保存原文指标、标量或范围、已报告单位、对象关联、差异条件和出处。`reported_result` 保存定性结果的连续原文。实验、样品和条件一致的多项结果可放入 `result_group`，每项保存自己的值或文字结果及证据。未知单位使用 `null`，原文小数分组保留在 `raw_text`。规则表格从指标、样品名或登记变量和数值的唯一交点核对数量及单位。样品及物种必须已在相应实验中声明。审核卡片合并实验公共条件和观测差异条件，分别保留出处。无样品关联的结果保存在规范 JSON。覆盖摘要以实际整理结果汇总各实验的覆盖情况。

曲线通过 `observation_ids` 关联有效观测。从数表生成曲线坐标时，两轴取值对应同一原文数据行。跨实验前后状态的运行序列保留实验归属，确实逐行区分样品状态时用原文状态变量核对。只有图片时保存图号、可查到的轴与图例及数据可用性，`data_points` 为 `null`。图内文字使用同次解析中与图注唯一匹配的识别结果。未能细化定位的轴单位保留并提示校对。程序在 `validation_issues` 中保留无法核对的来源与归属说明。

证据依原文及上下文登记本文研究、引用研究、混合来源或未知归属。机理解释保留作者的限定语，用于解释的引用背景数据随解释保存。`missing_information` 关联受影响的记录和缺失原因，区分原文未报告、外部资料不可用和待核对。科学归属、因果关系和完整覆盖仍需阅读原文核对。

Worker 日志按 `task_id`、`batch_id` 和 `request_id` 记录阶段耗时、模型输入规模、排队与调用耗时。revision coverage 保存实验清单、做法和结果的完成状态、局部复核组数、最终待办数、结构化总耗时及用量统计。并发请求的调用与排队耗时为各请求累计值，端到端耗时以结构化任务为准。可按文件[临时采集模型交互](../advanced/document-processing.md#临时采集某个文件的模型交互)。已有草稿继续可读；PDF 重新以 Paper 入库后，输入兼容时继承已保存批次，否则按当前抽取提示重新生成。

修订的 `coverage.source_check` 保存原文范围统计、补读与排除位置、剩余量值线索及未匹配标签。它只反映程序能检查的范围。真实覆盖率和正确率须用独立原文清单逐项比对。下载 JSON 保持[既有字段契约](../../backend/package/yuxi/knowledge/adsorption_schema.json)，沿用 `validation_issues` 保留诊断及需人工确认的事项。实验范围补读的回复重试后仍无法校验时保留诊断并继续抽取，其他必需阶段无法校验时任务失败。同一结果列有多个已核实原值且只待确认共同样品时，页面显示一个样品归属待办，保存后各结果仍按自己的原表单元格关联出处。页面按全部未解决项显示数量。已发布修订的历史待办沿用生成时的读取规则。最终 JSON 校验完整字段契约和引用关系。

供应商临时错误在当前小任务内重试一次。修订的 `coverage.resume_input` 固定实际模型、提示与结构版本、分块位置及读取的附属文件。通过阶段校验且无告警、未截断的请求结果写入 `coverage.stage_results`。失败或取消后文件进入「重试入库」：错误信息带「结构化失败」「结构化已取消」前缀时分块与向量完好，可在实验卡片直接点「继续结构化」只补抽取，成功后文件恢复已入库；无前缀的入库环节失败必须重试入库。重试入库后的新修订在正文与规则版本一致且模型兼容时继承同版结果，重新校验每个批次，按需补做并重新合并、核验证据和检查导出。库显式配置了不同的入库模型即视为换模型，重试入库放弃批次、按库模型全新抽取；库未配置入库模型时沿用已固定的实际模型续跑。文件仍为已入库状态时，也可在实验卡片中点「继续结构化」按已固定模型续跑，该路径不受库或系统默认模型变更影响。

主动「重新结构化」从头抽取；重新入库在输入兼容时继承上一版已保存批次，库模型显式变化、分块配置或附属数据变化时转全新抽取并记录日志。保存候选时仍保留恢复数据，任务成功发布草稿后清除该修订的恢复数据。卡片详情和规范 JSON 都不返回内部回执。必需阶段最终失败、缺少可引用的 Markdown、题录无法核对或最终 JSON 未通过校验时，Task 和 revision 进入失败状态，并把文件标记为「重试入库」。实验卡片显示失败阶段和可确认的模型请求原因，原文索引仍可用。模型请求通过[文档模型共享额度](../advanced/document-processing.md#完整复核与模型并发)准入，记录请求阶段、等待时间、耗时和供应商用量。

各组按返回的原文及实体编号合并，制备操作输出已登记样品时复用该身份。Worker 按完成的工作组数更新进度，所有模型复核和证据检查结束后生成质量汇总。`[knowledge_structure]` 日志记录阶段和每分钟的模型等待时长。

批次因素和操作条件通过 `raw_text`、`value`、`unit` 保存原文参数，制备操作保留实际输入、产物、试剂与条件，未报告参数省略。科学计数法按完整指数定位所引数值，原始单位保留大小写，不能把 `mV` 与 `MV` 等同。卡片保留实验方法及已声明物种，样品摘要读取实际因素；程序不依据指标名称猜测方法或补充单位换算。

机器 JSON 与样品卡和原文证据随同一 revision 保存，Task 终态发布后才能读取。Task 执行和保存核对操作者权限、文档归属、正文版本与 lease。文件详情的「实验卡片」提供「下载结构化 JSON」。结果覆盖不完整或有候选被剔除时，机器记录保留部分完成状态，页面通过「人工校对」显示待处理数量，已发布的部分结果仍可下载。下载读取当前已发布版本的 JSON 根对象，校验请求的 revision 和正文指纹，文件名使用 `paper-structure-` 前缀。

新草稿的内部 revision 版本为 `5`，外部 JSON 根对象省略 `schema_id` 和 `schema_version`。根 `record_id` 使用文件的 `file_id`，引用整份记录时使用同一编号。`extraction_metadata.created_on` 保存生成时的 UTC 日期。已发布的内部版本 `2`、`3` 和 `4` 沿用历史读取规则。跨主题内容、原文冲突、表格坐标及旧记录兼容的部署验收均为 `Not run`。 [导出契约提案](../develop-guides/decisions/proposed/2026-11-26-paper-structure-export-contract.md) · [字段验收](../develop-guides/paper-structure-export-fields.md#验收)

实验卡片的栏目从当前 revision 的结构化结果显示有值的内容。宽屏下，左侧栏目、中间记录和右侧原文并排显示，中间和右侧可独立滚动。「观测与结果」按实验选择一条记录显示详情。数值使用原文写法和单位，文件同时保存换算数值及其单位时可以展开查看。结构化方法和公式中的数学记号通过 KaTeX 排版，DOI 按原字符串显示。「图与曲线」点击标题后在右栏显示关联原图、图注及引用该图的关联正文，数值曲线及数值表使用文件保存的坐标。 [栏目工作台提案](../develop-guides/decisions/proposed/2026-11-30-paper-experiment-workspace.md)

点击有字段证据的数据行可在右栏查看对应引文和页码。新修订通过 `field_evidence` 定位字段，数表证据可携带逻辑行列，跨行或跨列的表头仍按原表显示。多个证据可以切换。历史修订可从最近上级的出处定位匹配文字或原表格。 [表格归属与校对提案](../develop-guides/decisions/proposed/2026-11-23-paper-table-grounding-and-review-queue.md)

题录通过 `document.field_evidence` 关联当前 Markdown 中核实的摘录。右栏显示该字段的原文和页码，匹配到字面值时高亮。结构化归类和步骤顺序根据适用的原文线索展示。

read 权限可查看。manage 权限可在规范结果的记录标题旁点击「编辑」，按组增删改参数。未保存的删除可以撤销，切换栏目后可继续编辑同一记录。保存按当前正文、结构化修订和校对版本校验。标准参数的名称调整用于页面展示，取值及可选字段的删除进入下载 JSON，自定义参数随所属记录导出。右栏仍可核对 JSON 中保存的原始证据。 [记录内参数编辑](../develop-guides/decisions/proposed/2026-12-07-paper-parameter-editing.md)

manage 权限还可处理校对任务并重试当前失败或取消版本。人工校对保存校验样品和核心实验字段完整、所选出处属于当前版本。修改记录以 edited 状态参与结果展示和搜索。历史草稿沿用实验记录编辑。独立补录校验样品、核心实验字段及操作或结果能在所选引文中定位，确认后以 confirmed 状态参与结果展示。

审核业务校验拒绝字段内容、记录身份或出处时，接口返回 HTTP 400，detail 使用 code/message 对象，编辑表单显示固定的具体原因并保留输入。新增确认选择的引文没有样品名时提示「所选出处中找不到填写的样品名」；样品名匹配而核心操作或结果无法定位时提示保留原文字面写法。预期业务错误使用专门异常，底层读取和解析错误沿用通用提示；请求模型校验失败仍返回 HTTP 422。边界与人工验收见[审核校验提示提案](../develop-guides/decisions/proposed/2026-11-17-experiment-review-validation-errors.md)。

新修订生成校对待办时，程序按正文位置逐一核对用途未明或尚未归属的量值。同一子实验中已登记的图号和能在原位核实的实验条件不再重复询问。部分量值仍不明确时，提示只列剩余数量和原值示例。多个实验共用段落时保留提示。原始扫描统计仍包含核对前的位置，独立的候选错配、表格缺项和原文冲突照常处理。此步骤不调用模型，打开历史修订不会重算待办。见[人工校对与证据复用](../develop-guides/decisions/implemented/2026-12-17-paper-review-positions.md)。

程序还会复用本次任务的逐项复核意见。已通过最终回查的结果，只有在原句位置、实验、量名、对象、条件和原值都能对应时，才取消重复提示。旧称谓还需对应清单中实际通过的修正。拒绝、转人工和回查未通过的意见可作为待办的补充理由。样品列中其他行已核实的归属只作为参考。

规范结果通过导出校验后，服务在同实验、同修订的本文正文证据中定位字段名或候选原值。只有唯一命中的摘录才提供查看提示。引文提示不自动修改字段或形成回执，无法定位时保留待办。执行情况见 `coverage.source_check.review_advice`。定位引文、打开、编辑和撤销均不调用模型。

左侧「人工校对」显示待办总数及「校验疑点」「缺失说明」各自的待处理数量。同一条缺失记录关联的任务只计一次。按优先级、问题类别或关键词筛选，宽屏可直接切换任务。原文栏默认显示优先匹配的三条出处，展开可看其余内容，折叠不改变已选出处。字段差异并列显示当前登记和补充说法，历史版本没有保存的候选内容无法追补。查看同实验、同指标记录后再决定是否补录。需要修改现有参数时先打开对应记录，保存后返回校对页，按最新值核对。

「已核对，保留现状」只保存回执和出处。「不采用此项」关闭未保存候选。「排除已存记录」会从当前结果和下载中移除对应的人工数据。「暂时跳过」保留待办。同一用户和修订的未提交编辑保存在当前浏览器会话中。新提交可查看处理记录，并可撤销本任务最近一次尚未撤销的处理。撤销恢复该次提交前的人工记录和回执，重新生成工作台和下载投影。没有快照的旧提交无法撤销。已被单独编辑、另有引用或会导致已保存参数丢失时拒绝撤销。

待确认的资料缺口打开即显示填写字段，测量结果或制备操作置顶，原文出处在右栏选择。正文摘录按填写的字面结果及条件高亮，也可以用唯一的指标相关原句定位。保存、原文未提供和不采用由校对接口分别记录。已处理事项先展示回执，可通过「修改」重新填写。

人工记录和任务回执随当前正文版本保存。同一文件锁与 PostgreSQL 事务同时写入人工记录、回执和审核版本，正文指纹和人工版本拒绝过期或并发覆盖。下载将已保存的人工结果与抽取底稿合并，并保留已处理疑点和处理结论。同任务再次保存更新原人工记录，待处理数按未完成事项统计。文件详情与[实验记录问答](#实验记录问答)读取当前审核状态。验收及负向案例见[校对队列提案](../develop-guides/decisions/proposed/2026-11-10-experiment-correction-queue.md)和[直接修改提案](../develop-guides/decisions/proposed/2026-11-10-experiment-direct-edit.md)。

管理者手动入库时，实验任务可使用尚有校对待办的已发布正文。上传后自动入库仍由解析结果的校对状态决定是否继续。

knowledge schema 4→5 只由 `storage-migrator` 创建三个结构化表。PDF 使用 Paper 重新入库成功后生成新修订，正文和模型一致的排队或运行任务可以合并。结构化版本用于标记修订和模型批次缓存。人工校对关联提交时的修订。其他文件类型保留原文索引。部署电脑仍需回读 PostgreSQL、Task、对应 Markdown 和下载 JSON，验证模型输出、权限、取消与版本冲突。

## Agent 如何看到知识库

运行时准备阶段先按用户权限读取知识库，再与 Agent 的 `Context.knowledges` 求交集，结果保存为 `_visible_knowledge_bases`。存在可用知识库时，本次 Context 选择并预加载 `knowledge-base` Skill，依赖仍经 Skill runtime 的授权解析，Agent 的持久配置保留。每次知识库工具执行重新解析用户读取权限，并保留本次 Agent 已启用范围，撤权后的后续读取被拒绝。

知识库工具由内置 `knowledge-base` Skill 提供。模型读取该 Skill 的 `SKILL.md` 后，才会看到：

```text
list_kbs、query_kb、find_kb_document、open_kb_document、
get_mindmap、search_file、download_kb_file、read_paper_experiments
```

资料问题的操作顺序由 Skill 拥有：列出可见知识库 → 检索相关论文 → 实验问题读取当前卡片 → 按需打开或定位原文 → 附出处回答。`download_kb_file` 会把有权访问的原始二进制写入当前 Project 的 `outputs`，供后续工具处理。知识库不会映射为 `/home/gem/kbs` 沙盒目录。

## 实验记录问答

用户直接提问，模型通过 `query_kb` 查找相关论文，再以检索返回的 `(kb_id, file_id)` 读取候选论文的实验记录，按需查找原文。运行时沿用已有请求、FIFO 与 worker 链路，论文身份来自工具结果，不增加用户选择或请求范围协议。不同论文的样品、条件和结果保留各自来源。

`knowledge_paper_service` 复用结构化读取的正文指纹检查和记录投影，按样品与分页返回生成及用户修改后的有效记录、证据和修订号。生成即用；内部 `draft` 对应已完成抽取，问答返回 `available`，不要求额外确认。用户修改覆盖原值，已排除记录只返回不含旧值的身份，未采用候选不参与回答。当前卡片缺失、失败、过期或部分完成时保留状态说明，继续从原文查证；卡片为空不等于原文未报告。

分页实验读取与原文读取工具保留原始结果，不转存沙盒，以保留模型输入和来源列表中的记录及引文。工具返回的 `source_url` 用于回答中的论文出处链接。聊天拦截本站 `/knowledge-source` 链接，通过已有文件详情读取接口打开论文；来源列表保留实际工具返回的原文片段。预览继续校验当前用户的读取权限，不使用 MinIO 地址作为凭据。历史回答与工具引用保留当时内容，用户编辑后新回答读取更新记录。

原文召回不保证覆盖整个知识库，问题仅包含卡片中新加的名称或数值时可能遗漏原文没有相应词语的论文。本入口不承诺全库结构化穷尽筛选；范围、取舍和人工负向案例见[知识库实验问答提案](../develop-guides/decisions/proposed/2026-11-17-knowledge-experiment-chat.md)。

## 权限

知识库的最终授权由后端依赖、Manager 可见性查询和具体工具目标校验共同完成：

- 读取、检索、打开和下载需要 read 权限；
- 创建、更新、添加文件、解析、索引、删除和图谱写操作需要 manage 权限；
- 原文件上传入口要求管理员，并在传入 `kb_id` 时继续检查该知识库的 manage 权限；
- 前端守卫、按钮隐藏、Agent 配置和提示词只控制呈现或缩小范围，不能授予权限。

Agent 的 `knowledges` 只能缩小用户已有权限。子智能体使用自己的配置，但仍沿用发起用户的身份。私有解析图片通过带知识库权限校验的 API 读取，MinIO 对象 URL 不是授权凭证。

## 失败和重试

- 解析失败或取消时，文件进入 `error_parsing`。模型 PDF 的识别、单页校对、相邻页接续、图位补定位和成稿终审分别写入 PostgreSQL 的 `knowledge_parse_checkpoints`。接续以左页定位。OXR 在 `parse_runtime` 中保存远端提交状态，PDF 的正文校对按疑点保存，公式草稿按公式簇保存。文件列表只返回本次版本、提交状态和各阶段计数。
- 管理者继续或放弃进度都要提交当前尝试 ID。抢占文件时再次核对版本。发布、显式重做或删除文件时清理该文件的检查点。
- 「继续解析」重读原件，重建正文和证据，对照模型、提示、实际输入及有序图片重验回复，只补缺失和无效的单元。OXR 只续查与原件、服务匹配的任务。未取得编号或远端已失败时需要主动重做。继续成功后手动入库。批量待解析入口只扫描 `uploaded`。
- 索引失败或取消：文件进入 `error_indexing`，检查分块、嵌入和存储后重新入库；批量待入库入口扫描 `parsed` 和 `error_indexing`。
- 索引缺少 Markdown：文件回到 `uploaded`，必须重新解析，不会生成空索引。
- Durable Task 失败、取消或 lease 过期：只能说明后台动作未完成，不能推断外部存储没有部分写入；知识任务不会在未知副作用上自动重放。
- Redis 缓存异常：Manager 回源 PostgreSQL；不支持的知识库类型或 executor 初始化失败会明确阻止操作。

## 源码定位与验证

- [知识库路由](https://github.com/xerrors/Yuxi/blob/main/backend/server/routers/knowledge_router.py)：权限、上传、任务和状态筛选
- [KnowledgeBaseManager](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/knowledge/manager.py)：配置回源、可见性和 executor 调度
- [知识库基类](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/knowledge/base.py)：文件状态和解析流程
- [Milvus executor](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/knowledge/implementations/milvus.py)：分块、双写、检索和重索引
- [只读连接器](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/knowledge/implementations/read_only_connectors.py)：Dify/Notion 能力边界
- [Durable Task runtime](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/services/task_service.py)：任务持久化、claim、lease 和恢复结局
- [Task Handler registry](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/services/task_registry.py)：领域 Handler 注册和惰性加载
- [知识库工具](https://github.com/xerrors/Yuxi/blob/main/backend/package/yuxi/agents/toolkits/kbs/tools.py)：Agent 目标校验和工具实现

修改状态、权限、存储或 Agent 工具链路时，由用户在部署电脑通过真实 HTTP 人工操作完整流程，并从 PostgreSQL、MinIO、Milvus 或 Neo4j 回读最终结果。
