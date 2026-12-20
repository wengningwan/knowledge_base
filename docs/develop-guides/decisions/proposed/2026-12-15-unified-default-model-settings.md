# 设置弹窗统一默认模型配置页

状态：proposed

类型：feature

Owner：backend/package/yuxi/config/options.py

## 问题

系统级默认配置共 9 项，全部存储于 PostgreSQL `config_options` 表的单一 `system_options` 记录，却分散在设置弹窗两个 tab 与两种权限语义中：`default_model`、`fast_model`、`embed_model`、`reranker` 在[基本设置](../../../../web/src/components/BasicSettingsSection.vue)（前端仅超管可见），`default_ocr_engine`、`default_image_analysis_model`、`default_document_review_model`、校对视觉终裁开关与 `document_model_concurrency` 在 [OCR 配置](../../../../web/src/components/OCRSettingsSection.vue)（管理员可见）。管理员无法在一处看到全部默认配置全貌，新增管理员定位字段需跨 tab 寻找。

四个工程缺口与入口分散叠加：

1. 后端对 `type == "model"` 字段[零校验](../../../../backend/package/yuxi/config/options.py)：`normalize_option_value` 只做 strip，任何管理员可通过 API 写入拼错、不存在、未启用或类型不符（如把 chat 模型配为 `embed_model`）的模型 spec，保存成功后运行时才失败或静默回落到内置默认，管理员无从知情（OCR 引擎字段已有枚举校验先例）。
2. [configStore.setConfigValue](../../../../web/src/stores/config.js) 的保存请求没有失败处理：请求失败时 UI 乐观显示新值而服务端仍为旧值，产生 unhandled rejection，重启后表现为"设置丢失"。
3. `GET /api/system/config` 返回 resolve 链（数据库值→代码内置默认；`system_options` 各字段均无 `environment` 键，实际为两级）后的生效值：基础字段被清空后页面显示内置默认模型而非空白，管理员无法分辨"自己保存的值"与"兜底值"；首次部署时内置默认模型的供应商可能未配置，页面有值但实际不可用。
4. `kb.llm_model_spec`（入库模型）与图谱构建配置的抽取模型**没有任何系统默认机制**：入库模型留空时实验卡片任务显式失败（[knowledge_structure_service.py](../../../../backend/package/yuxi/services/knowledge_structure_service.py)），图谱抽取模型留空时配置保存与构建直接报错（[extractors/llm.py](../../../../backend/package/yuxi/knowledge/graphs/extractors/llm.py)）；每个知识库都必须手动选择，图谱前端预填的系统默认只是保存时刻的快照，改默认不影响已配置的库。

用户要求：新增一个统一的默认模型设置页，置于设置弹窗「OCR 配置」菜单下方，集中全部系统级默认配置项；原有两个 tab 保持不变（叠加式入口，非迁移）；页面权限与 OCR 配置一致（管理员）；基础模型字段"必须选择、不可清空"；保存保持选择即存交互并修复失败静默。扩展范围：为入库模型与知识图谱抽取模型补充系统级默认值（清空=不启用回落，未设库维持库内 fail-fast 现状），使未单独设置的库自动回落，个体显式值永远优先。

## 提案

### 范围与界面

[SettingsModal](../../../../web/src/components/SettingsModal.vue) 新增 tab `models`（label「默认模型」，lucide `Boxes` 图标），插在 `ocr` 之后、`user` 之前，`v-if="userStore.isAdmin"`；侧边栏、移动端导航、`availableTabs`、内容区挂载与 `createAsyncPanel` 懒加载导入五处同步。内容为新组件 `DefaultModelSettingsSection.vue`，按四组组织：对话与生成（`default_model`、`fast_model`）、检索与嵌入（`embed_model`、`reranker`）、知识库（`default_ingestion_model`、`default_graph_extraction_model`）、文档处理（OCR 引擎、插图解析模型、正文校对模型、终裁开关、并发数）。

控件与语义照搬既有模式：4 个基础模型字段用 [ModelSelectorComponent](../../../../web/src/components/ModelSelectorComponent.vue)（`embed_model`/`reranker` 分别用 [EmbeddingModelSelector](../../../../web/src/components/EmbeddingModelSelector.vue)/[RerankModelSelector](../../../../web/src/components/RerankModelSelector.vue) 包装，两者不透传 `clearable` prop，天然不可清空；`default_model`/`fast_model` 不传 `clearable`），写入拒绝空值——与基本设置现状完全一致，页面文案写明"必须选择"；`reranker` 当前无运行时消费方（检索链路的 reranker 走查询参数显式传入），文案如实标注，必选语义保持；3 个文档字段保留 `clearable`（清空=不启用/保留原图），OCR 引擎用 [OCRSelector](../../../../web/src/components/OCRSelector.vue) `include-disable`；终裁开关用 `a-switch`；并发数沿用输入框+保存按钮模式。字段标签优先读 `_config_items` 元数据 `des`，缺失时中文兜底。并发数说明文案补全消费边界："仅约束文档处理链路（PDF 模型识别、正文校对、插图解析、论文结构化提取），跨 API 与 worker 全局生效；不约束对话、入库、标题生成与评估"。

不可用警示：页面加载时并行拉取 `getV2Models('chat'|'embedding'|'rerank')` 三类已启用模型集合，8 个模型字段的当前生效值**非空且不在对应类型集合**时，字段旁显示黄色提示"当前模型不在可用列表，请重新选择"，选择成功后消失（空值是文档字段的设计默认，不警示）；拉取失败时静默降级不显示警示（无数据不判定），不阻塞编辑。

「知识库」组两个字段为可清空选择器，语义与文档处理组相反——**清空=不启用回落**（未设库维持库内 fail-fast 现状），描述文案如实标注；`embed_model` 描述补充"新建知识库将预填此值"；[KnowledgeGraphSection.vue](../../../../web/src/components/KnowledgeGraphSection.vue) 图谱配置预填链改为已存值 > 默认图谱抽取模型 > 默认对话模型。

### 实现方案

前端：新组件数据源为 `configStore.config`（`GET /api/system/config` 返回 resolved 值与 `_config_items` 元数据），写入统一走 `configStore.setConfigValue`（并发数为显式保存按钮）；[stores/config.js](../../../../web/src/stores/config.js) 的 `setConfigValue` 补 `.catch`：失败时 `message.error` 展示错误信息（校验类 400 为后端中文原因），并在内层 `try/catch` 中 `refreshConfig()` 回读服务端真实值还原 UI——回读失败保持当前显示、不二次报错；`.catch` 不 rethrow（现有 7 处调用方均不 await），乐观更新语义不变。既有缺陷知情：连续快速修改两个字段存在响应乱序导致 UI 短暂回显旧值的窗口，属显示层现状问题（DB 恒正确、自愈），本次不修。该修复惠及全部现有调用方，仅失败分支行为变化。

后端：[system_router.py](../../../../backend/server/routers/system_router.py) 的 `update_config_single` 与 `update_config_batch` 两个写入口共用一个新增校验步骤（落点 [options.py](../../../../backend/package/yuxi/config/options.py)，置于 `update_option_value` 同一事务内，仅对本次提交的 model 字段增量生效）：`default_model`、`fast_model`、`embed_model`、`reranker` 空值拒绝（"必须选择"）；6 个模型字段非空时先按第一个冒号拆分（`spec.partition(":")`——provider_id 受 `_PROVIDER_ID_RE` 约束不含冒号，model_id 允许含冒号（Ollama 风格 tag），运行时以完整 spec 为缓存键），两段均非空；再调 [model_cache.get_model_info](../../../../backend/package/yuxi/models/providers/cache.py)（与运行时 `select_model`/embed 同一判定函数与同一数据源），返回空或 `model_type` 与字段预期不符（`default_model`/`fast_model`/`default_image_analysis_model`/`default_document_review_model` 要求 chat，`embed_model` 要求 embedding，`reranker` 要求 rerank）均拒绝；`default_image_analysis_model`、`default_document_review_model` 允许空值（清空=不启用）。校验失败抛 `ValueError`，两入口的 `except ValueError` 统一改为 `detail={"code": "system_option_invalid", "message": str(exc)}`（先例 [knowledge_router.py](../../../../backend/server/routers/knowledge_router.py) 的实验审核校验）：前端 [base.js](../../../../web/src/apis/base.js) 既有契约只透传该对象形态的 `message`，中文原因直达管理员而非"请求参数错误"；事务不提交。`ocr_engine`/boolean/positive_int 校验沿用 `normalize_option_value`，不重复实现。`system_options` 同步新增 `default_ingestion_model`（默认入库模型）与 `default_graph_extraction_model`（默认图谱抽取模型）：type=model、可空，纳入上述校验映射（chat 类型、允许空值）。回落设计：结构化任务 worker 对库未设入库模型的修订改用该默认（库内值与默认皆空时维持现有报错提示）；图谱构建在 async 注入点为空 `model_spec` 回填该默认（皆空维持"LLM 抽取器需要 model_spec"报错）。回落运行时实时生效，已显式设置的库永远优先。

失败边界：警示数据拉取失败仅降级警示功能；保存校验失败回读还原；两个写入口行为一致，不出现单键可过、批量被拒的分叉。Redis 模型缓存不可用与缓存键不存在时 `get_model_info` 返回同样的空值，校验不区分这两种情况，统一文案："模型 {spec} 未启用或不存在；若确认已启用，请到「模型配置」刷新模型缓存后重试"——fail-closed 与运行时同因失败（此时 `select_model` 同样解析不到）。既有边界知情：Redis 重启丢失缓存键后，provider CRUD 或手动刷新缓存才重建，期间保存与运行时同样被拒。「知识库」组清空语义为不启用回落而非不启用功能，与文档处理组相反。

### 多文件职责分工

`Owner` 拥有 `system_options` 字段定义、resolve 链与 model 校验规则。其余分工：[system_router.py](../../../../backend/server/routers/system_router.py) 拥有写入口接线与 400 转换；[SettingsModal.vue](../../../../web/src/components/SettingsModal.vue) 拥有 tab 注册与可见性；`DefaultModelSettingsSection.vue` 拥有四组布局、警示与文案；[stores/config.js](../../../../web/src/stores/config.js) 拥有保存失败回读语义；[knowledge_structure_service.py](../../../../backend/package/yuxi/services/knowledge_structure_service.py) 与 [milvus_graph_service.py](../../../../backend/package/yuxi/knowledge/graphs/milvus_graph_service.py) 拥有入库与图谱回落执行；[KnowledgeGraphSection.vue](../../../../web/src/components/KnowledgeGraphSection.vue) 拥有图谱预填链。

## 替代方案

| 方案 | 取舍 |
| --- | --- |
| 迁移式集中（从原 tab 移除字段） | 用户裁决保留原页面不变，采用叠加式入口；代价是同字段双入口并存，靠即时保存与同一 configStore 保持一致 |
| 后端区分 stored/effective 双值展示 | 需改 GET 契约与全部消费方取值逻辑，影响面大；改用字段文案说明兜底语义 |
| 基础字段清空=不启用 | 请求链"显式选择→会话→Agent 配置→系统默认"最后一环必须非空：Agent 运行时、`/api/chat/call`、知识导图、知识库描述与示例问题生成由后端直读 `default_model` 兜底，标题生成由前端读 `fast_model` 传参、缺省时后端兜底 `default_model`（[chat_router.py](../../../../backend/server/routers/chat_router.py)）；"无默认对话模型"的运行态不存在且 resolve 会自动填回内置默认，不采用 |
| 基础字段仅前端隐藏清空、后端不加校验 | API 直呼仍可存空值，违反"权限与校验在后端最终执行"，不采用 |
| 仅校验 spec 格式不校验存在性与类型 | 无效或类型不符的模型仍可入库，风险后移到运行时，不采用 |
| 校验"恰好一个冒号" | 比运行时更严：model_id 无冒号约束（Ollama 风格 tag 合法）、运行时以完整 spec 为键，会误拒合法值；改用首冒号 partition |
| 校验数据源查 `model_providers` 表 | 需重复实现缓存 rebuild 的启用过滤与 JSON 遍历，且与运行时判定分叉；改用与运行时同一判定函数 `model_cache.get_model_info` |
| 入库/图谱模型维持无默认（fail-fast 现状） | 每建一个库都要手动选模型、忘选即任务失败，与集中化管理目标冲突；采用新增系统默认字段+运行时回落，个体显式值永远优先 |
| 实体级模型设置搬入统一页 | 每库/每智能体/每会话各不相同，全局页面改不了个体值；改为新增系统默认字段+运行时回落 |
| 全部平铺不分组 | 非模型项（引擎枚举/开关/并发数）与模型混排且并发数边界不明，采用分组布局 |

## 验收标准

以下验收均为 `Not run`。仓库已按[测试套件移除决定](../implemented/2026-11-04-remove-project-test-suites.md)清理自动化测试，本提案的 guard 级负向验证以一次性验证脚本履行：写入口两路径空值拒绝、spec 形态非法（首段或尾段为空）、类型不符拒绝（chat 模型配 `embed_model`）、含冒号 model_id 的合法 spec 通过、模型未启用或不存在拒绝、`detail` 为 `{code, message}` 对象形态且 message 为具体中文原因、文档字段空值放行、入库模型回落生效（库未设 → 任务使用系统默认）、库内值与默认皆空维持现有失败提示、已显式设置入库模型的库不随默认变化、图谱空 model_spec 回落与已配置库不受影响。脚本留存于本地 `docs/vibe`（gitignored）可复跑，提交时 PR 描述附完整断言输出。真实运行证据（管理员与普通用户双身份真实 HTTP、数据库回读、页面 DOM 核对、断网保存还原）取得后收敛决策状态。

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
| --- | --- | --- | --- | --- | --- |
| 新 tab 位置与权限：admin 可见、普通用户不可见、位于 OCR 配置下方 | 五处同步遗漏、权限判断错位 | SettingsModal.vue | 以 admin 与普通用户分别登录，核对侧边栏/移动端导航/内容区挂载 | 普通用户无任何入口且直接改 tab key 不渲染内容 | Not run |
| 四组 11 项展示值与 GET 生效值逐项一致 | 字段映射错、元数据缺失标签空白 | DefaultModelSettingsSection.vue | 对照 `GET /api/system/config` 响应逐项核对显示 | `_config_items` 缺失该项时中文兜底标签仍显示 | Not run |
| 4 个基础字段页面无清空入口、写入拒绝空值 | 清空按钮泄漏、空值写入 | DefaultModelSettingsSection.vue、stores/config.js | 页面操作确认无清空控件；选择即存后重进页面值保持 | API 直发空值被后端 400，不落库 | Not run |
| 后端非空校验在两个写入口一致生效 | 单键入口有校验、批量入口漏掉 | system_router.py 校验步骤 | 一次性脚本/真实 HTTP 分别打 `/config` 与 `/config/update` 发空值，断言 400、`detail.message` 为中文原因且 DB 不变 | 合法非空值通过并落库 | Not run |
| 存在性与类型校验：非法形态/未启用模型/类型不符均 400 且 `detail.message` 为具体中文原因 | 校验判定与运行时分叉、错误文案被前端兜底文案掩盖 | options.py、stores/config.js | 真实 HTTP 发非法形态、未启用模型、chat 模型配 `embed_model` 三类值，断言 400 与对象形态 detail；发已启用同类型模型（含冒号 model_id 的合法值）断言 200 | 文档字段空值放行（清空=不启用） | Not run |
| 文档字段清空=不启用语义保持 | 清空被误拒、下游解析行为变化 | options.py、上传弹窗 | 清空 `default_document_review_model` 后 200 且 DB 为空；上传解析行为与现状一致 | OCR 引擎选 `disable` 保存通过 | Not run |
| 默认入库模型回落：未设库自动使用系统默认 | 回落误覆盖已设库、默认与库值皆空时行为漂移 | knowledge_structure_service.py | 库 A 未设入库模型、库 B 已设 X；配置默认 Y 后分别触发结构化：A 用 Y、B 仍用 X；清空默认后 A 恢复现有中文失败提示 | 库内值与默认皆空时维持现有失败提示不变 | Not run |
| 默认图谱抽取模型回落：未配置库自动使用系统默认 | configure 校验误放行、已配置库被覆盖 | milvus_graph_service.py、extractors/llm.py | 图谱配置留空保存并构建：使用系统默认；已配置 Z 的库不随默认变化；皆空时维持"LLM 抽取器需要 model_spec"报错 | 前端预填链跟随新字段 | Not run |
| 「知识库」组警示与清空语义 | 警示误报、清空语义文案误导 | DefaultModelSettingsSection.vue | 新字段配停用模型显示黄色警示；清空后无警示且描述含"清空=不启用回落"；合法模型选择后警示消失 | 描述与文档处理组语义相反处已标注 | Not run |
| 保存失败回读还原且不再静默 | unhandled rejection、UI 停留新值、回读失败二次报错 | stores/config.js | 停止后端后修改字段：出现一次错误提示且 UI 保持乐观值（回读失败不回退，无 unhandled rejection）；恢复后端后可正常保存；后端在线时提交校验失败值，提示为后端中文原因而非"请求参数错误" | 网络失败分支之外行为不变 | Not run |
| 不可用警示准确且不误报 | 列表拉取失败误报、空值误报、类型映射错 | DefaultModelSettingsSection.vue | 配置未启用模型的 spec 后页面显示黄色提示；模型列表接口失败时无警示且可编辑；文档字段为默认空值时不显示警示 | 选择可用模型后警示消失 | Not run |
| 原有两个 tab 行为不变 | 基本设置/OCR tab 回归 | BasicSettingsSection.vue、OCRSettingsSection.vue | 打开两 tab 逐项操作回归；两入口改同一 key 后显示同步 | 双入口写同一 key 最终一致（同一 configStore） | Not run |
| 并发数校验与消费边界文案准确 | 非正整数被存、文案误导适用范围 | DefaultModelSettingsSection.vue、normalize_option_value | 发 0/负数/小数断言 400；页面文案含"论文结构化提取共用"且注明不约束对话与入库 | 超出文档链路的调用不受该并发数约束（现状事实） | Not run |

## 风险

叠加式入口使同一字段存在两个可写点，依赖即时保存与全局同一 `configStore` 收敛，无事务级互斥，极端并发编辑以最后写入为准（单键即写、窗口小）。校验只保证保存时刻合法，provider 事后经管理 API 直呼停用导致默认模型失效的既有缺口不在本次范围（[模型配置文档](../../../../docs/intro/model-config.md)已声明该场景由管理员自查），新页警示提供事后可观察性。`detail` 改为对象形态仅限本接口两入口：仓库内 CLI 已证实不调用该接口，仓库外若有自建脚本按字符串解析 `detail` 需适配，PR 风险节标注。Redis 模型缓存故障期间模型字段保存被拒（fail-closed，与运行时一致）。`reranker` 当前无运行时消费方，必选语义不产生运行时效果，已由页面文案标注。首次部署时 GET 显示内置默认而对应供应商未配置的"幽灵值"依赖警示缓解，警示依赖 `getV2Models` 可用。「知识库」组两个字段的清空语义与文档处理组相反（清空=不启用回落而非不启用功能），文案已标注但认知负担存在；后端回落未落地期间两字段仅存储、无运行时效果，页面描述为目标语义，回落相关验收行保持 Not run。两字段初始值留空发布，不改变任何现有库行为；知识库列表接口不含入库模型字段，后续若做总览展示需先补列表序列化。新 tab 权限为管理员，比基本设置现状（前端仅超管）宽：后端本就允许管理员写，本次将该字段组的前端可见性与后端授权对齐，原基本设置 tab 权限与显示不变，两入口权限语义差异保留。实现前需重新核对工作区并行改动，本提案不构成已完成行为。
