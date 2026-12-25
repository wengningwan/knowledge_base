# 模型识别插图二次定位未通过时的声明区域兜底

状态：implemented
类型：feature
Owner：backend/package/yuxi/services/pdf_document_service.py

## 问题

模型识别模式下，插图需要同时通过原生对象提取或二次视觉定位的严格校验才能出图；Nature Catalysis「The pH-dependant stabilization and interphase coupling of Pd species during alcohol oxidation」11 页全部识别成功、识别模型声明了 6 个图位，但全部校验失败，成品只剩「【插图见原 PDF 第 N 页】」占位文字，图片分析整体未请求。同一文件 OCR 模式直接按版面框区域裁剪，8 张图全部提取且分析完成。对复合矢量绘图（矢量线条+内嵌位图+文字标注混排）为主的期刊论文，模型识别模式系统性丢图。

[视觉二次定位决策](2026-12-14-pdf-figure-relocation.md)曾以「按模型坐标直接截图仍会截断图例」拒绝过直接截图。该拒绝针对用截图替代原生证据；本决定处理二次定位也未通过、当前完全无图的最后手段，且 Nature Catalysis 案例的对照证据显示识别模型声明框与 OCR 版面检测框几乎重合（Fig.1–Fig.6 逐一比对），当时拒绝的直接依据在此场景不成立。

## 决策

### 实现方案

模型识别模式下，文档组合服务在原生提取与二次定位未取得图片时，校验声明框为四个有限数值且具正面积，按[裁剪边界与同页去重规则](2026-12-25-pdf-figure-crop-boundaries.md)修正和筛选区域。修正后宽高均达到页面九成的框不出图。合格区域复用 OCR 使用的 `render_pdf_region_async` 渲染原 PDF，实际范围写回块和插图，来源为 `declared_region_fallback`。诊断 `figure_region_fallback` 保留修正框和原始失败原因。拒绝裁剪或渲染失败时保留页码和 `figure_source_unresolved` 诊断，渲染异常记录类型名。取消继续向上传播，缺少插图坐标仍显式失败。资产沿用既有发布、图片分析与用量链路。

该策略面向模型漏掉轴标签和图例的情况。Nature Catalysis 样本同一图位两次解析的左边界相差 6.75%、右边界相差 4.29%。期刊图注与图片左右对齐时，图注可以提供补宽依据。

渲染质量与大小限制复用 PDF 原生解析的同一渲染函数与 `normalize_document_image` 上限；来源枚举与诊断语义由文档组合服务定义。

## 替代方案

- 保持现状（只留占位文字）：期刊复合矢量图系统性丢图，用户核心场景受损。
- 放宽二次定位的对象级校验（如 overlap==1 改阈值）：动既有已验证语义，影响所有路径且不能保证全部出图，风险大于收益。
- 新增解析参数开关：该取舍属技术内幕，用户无法据此决策；仓库既有自动兜底先例（外链回退 `source_crop`、普通 OCR 原生补图）均无开关。

## 后果

模型识别模式在无原生证据时多一次按需页面渲染；声明框不准的模型可能裁入少量相邻内容（当前案例仅图注首行边缘），来源标记与诊断使其可观察、可迭代。近整页声明框继续只显示页码占位。二次定位仍是首选路径，原生证据可用时兜底不触发。

## 验证

以下运行结果仅保留原有样本的历史记录。原记录中左右间隙和下方正文截停的通过结论与原实现不符，相关验收改由[裁剪边界与同页去重记录](2026-12-25-pdf-figure-crop-boundaries.md#验证)维护。

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| 原生失败时按修正框兜底出图并记录来源与范围 | 静默丢弃图位或伪装原生来源 | 文档组合服务 | `docker compose exec api python -m pytest /tmp/test_figure_region_fallback.py -q`（test/unit/services 同名文件）11/11 通过；真实 PDF 容器内调 enrich_document，6 个真实失败图位全部出图且修正框写回块、figure 与诊断 | 渲染异常时降级占位并保留 figure_source_unresolved（reason 含异常类型名），声明框不写回 | Passed |
| 原生图可用时不触发兜底 | 兜底替换或重复渲染原生资产 | 文档组合服务 | 同一测试断言零渲染调用、image_source 保持 pdf_form | 原生数据存在时未改写 image_source | Passed |
| 近整页与无效声明框不裁剪 | 整页截图混入正文或送模型分析 | 文档组合服务 | 同一测试断言零渲染调用与占位文字；判定基于修正后框 | 声明框宽高均≥0.9（含修正后）或含非有限值时不得出图 | Passed |
| 出图进入既有图片分析与发布链路 | 兜底图缺席分析或发布 | 文档组合服务与插图分析服务 | 运行级验证：6 张 PNG（69–470KB）进入 assets，markdown 6 处图片引用，figure_analysis 计入 figures 数量 | 无分析模型时状态为 not_requested 而非失败 | Passed |
| OCR 模式与其余分支零变化 | 回归破坏既有路径 | 文档组合服务 | OCR 用例、grouped_into 用例、bbox 缺失显式失败用例全部通过 | OCR else 分支按声明框原样渲染，无新诊断或来源标记 | Passed |

运行级目检（真实 PDF、真实 6 图位、真实页布局含图注与正文障碍）：Fig.1 修正后 Y 轴刻度、轴标题、图例四行、色条标签全部完整（修正前左右截断）；Fig.6 四联图完整且底边扩展使 Time (s) 标签恢复；Fig.2–5 无回归。`scripts/verify_engineering_contracts.py` 本次改动零新增错误（既有基线错误与本次无关）；`scripts.test_verify_engineering_contracts` 在当前仓库无该模块，无法执行。
