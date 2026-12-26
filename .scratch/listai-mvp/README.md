# ListAI 本地开发任务

54 项独立任务，按直接依赖编号。01–45 为 P0；46–54 为 P1，主流程完成后按需启用。这里登记的是待实现行为，不是测试通过记录。

## 如何领取

1. 首次只领取 **01**。以后只领取所有直接前置都已验收的任务；编号较小但未列为依赖的任务不阻塞。`ready-for-agent` 表示任务说明可执行，不表示已解除阻塞。
2. 点开任务，按业务目标和验收条件开发。有本地设计资料时，按“设计依据”查阅相应专题；[项目说明](../../README.md)列出公开范围。先核对[协作约定](../../CLAUDE.md)与[术语](../../GLOSSARY.md)。每次贯通必要的持久化、业务校验、交互和自动测试，避免提前实现后续任务。
3. 通过 admin 可见的页面或公开 HTTP 契约验收；故障注入仅用隔离数据库、临时私有卷和测试替身。记录实际执行结果与未测项，再勾选清单。任务文件中的 Blocked by 是依赖依据；变更时同步本索引。

默认离线回放。任务描述中的真实调用、外部追踪、远端 CI 均不构成授权。文件只存本地，Shopify 全程模拟；无图草稿通过本地校验不代表平台接受。

## 依赖与验收路径

完成 03 后可分别领取 04、05、09、14。20 可在 05 完成后验证单款任务；12 先保存待处理任务，21 再接通自动处理。工作台从 03 的空状态逐步接入 20 的失败任务、22 的待审问题、33 的最近导出。

用 A（五条实际 SKU、重量争议、蓝色大号缺价）和 B（完整对照款）联验：12–13 核对导入，22–24 核对等待与恢复，27–30 补价并审批，31–33 先单独交付 B、再完整交付 A。32 只产生内部候选文件，33 回读并登记成功后才提供下载。演示实例由 03 建立，12 装载样例，33 验证全程断网与重置隔离。

以下使用拆分后的最终编号。旧提案 18 → 18/19，23 → 24/25，29 → 31/32/33，38 → 42/43，39 → 44/45。

## E01 · 基础应用与会话

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [01 本地启动与运行状态检查](issues/01-project-bootstrap.md) | — | 02 |
| [02 admin 登录与会话撤销](issues/02-admin-session.md) | 01 | 03 |
| [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md) | 02 | 04、05、09、14 |

## E02 · 供应商与商品中心

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [04 维护供应商与停用状态](issues/04-supplier-management.md) | 03 | 08、11 |
| [05 创建、查找与归档标准商品](issues/05-product-management.md) | 03 | 06、07、20、38 |
| [06 登记实际 SKU 与销售选项](issues/06-sku-management.md) | 05 | 08、10、26 |
| [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md) | 05 | 12、17、26 |
| [08 关联货源规格并保留供货修订](issues/08-supplier-links.md) | 04、06 | 12 |

## E03 · 私有资料与导入

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [09 上传与受控预览本地资料](issues/09-private-assets.md) | 03 | 10、11、34 |
| [10 关联商品图片并检查质量](issues/10-product-images.md) | 06、09 | 12、17 |
| [11 解析报价表并复用人工映射](issues/11-excel-mapping.md) | 04、09 | 12、15 |
| [12 预检并确认五步商品导入](issues/12-import-confirmation.md) | 07、08、10、11 | 13、16、46 |
| [13 识别重复资料与增量更新](issues/13-reimport-diff.md) | 12 | 22 |

## E04 · 模型与商品理解

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [14 配置火山方舟并回放一次文本提取](issues/14-model-modes.md) | 03 | 15、16、17、36、38 |
| [15 为陌生表头提供 AI 映射建议](issues/15-mapping-suggestions.md) | 11、14 | — |
| [16 提取带原文定位的属性候选](issues/16-text-candidates.md) | 12、14 | 18 |
| [17 理解详情图片与规格参数表](issues/17-vision-candidates.md) | 07、10、14 | 18 |
| [18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md) | 16、17 | 19 |
| [19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md) | 18 | 21、41 |

## E05 · 异步工作流与人工审核

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md) | 05 | 21、25 |
| [21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md) | 19、20 | 22 |
| [22 在三栏工作区核实商品事实](issues/22-evidence-review.md) | 13、21 | 23、50 |
| [23 人工等待后安全恢复原工作流](issues/23-human-resume.md) | 22 | 24、28、44 |
| [24 按商品隔离批量执行与重试](issues/24-batch-processing.md) | 23 | 40 |
| [25 实时查看任务进度并断线恢复](issues/25-task-events.md) | 20 | 53 |

## E06 · 模拟刊登与本地交付

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md) | 06、07 | 27、28 |
| [27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md) | 26 | 30 |
| [28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md) | 23、26 | 29 |
| [29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md) | 28 | 30、40 |
| [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md) | 27、29 | 31、39 |
| [31 本地模拟预览与整款导出预检](issues/31-local-preview.md) | 30 | 32 |
| [32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md) | 31 | 33 |
| [33 回读校验、历史下载与失败恢复](issues/33-verified-download.md) | 32 | 45、52 |

## E07 · 知识库与检索

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [34 导入本地知识并核对结构化片段](issues/34-knowledge-documents.md) | 09 | 35 |
| [35 激活知识版本并按关键词检索](issues/35-keyword-retrieval.md) | 34 | 36 |
| [36 双语向量检索与 RRF 融合](issues/36-hybrid-retrieval.md) | 14、35 | 37 |
| [37 按证据回答规则问题并核查引用](issues/37-cited-answers.md) | 36 | 39、42 |

## E08 · 运营助手

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [38 在全局助手查询商品与详情](issues/38-assistant-search.md) | 05、14 | 39、40 |
| [39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md) | 30、37、38 | 43、53 |
| [40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md) | 24、29、38 | 43、53 |

## E09 · 评测与追踪

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) | 19 | 45 |
| [42 运行 50 题检索与引用评测](issues/42-retrieval-evaluation.md) | 37 | 45、47、48 |
| [43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md) | 39、40 | 45 |
| [44 追踪单款执行与模型用量](issues/44-local-tracing.md) | 23 | 45、49 |
| [45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) | 33、41、42、43、44 | 51、54 |

## E10 · 可选增强

| 任务 | 直接前置 | 直接依赖本项的任务 |
| --- | --- | --- |
| [46 按货号批量导入 ZIP 图片](issues/46-zip-import.md) | 12 | — |
| [47 对照 VikingDB 可选重排序](issues/47-rerank-experiment.md) | 42 | — |
| [48 评测跨语言查询改写](issues/48-query-rewrite.md) | 42 | — |
| [49 可选接入 Langfuse 脱敏追踪](issues/49-langfuse-tracing.md) | 44 | — |
| [50 通过只读 MCP 查询商品与问题](issues/50-readonly-mcp.md) | 22 | — |
| [51 按样本比较两次实验](issues/51-experiment-comparison.md) | 45 | — |
| [52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) | 33 | — |
| [53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) | 25、39、40 | — |
| [54 自动执行离线检查与业务回归](issues/54-offline-ci.md) | 45 | — |

## 规格追溯

故事按 PRD 原序编号。每项列出负责实现或验证的任务，联合场景以相关任务均完成为准。CASE 是商品样例，WF 是故障演练，均非实测结果。

| PRD 用户故事 | 对应任务 |
| --- | --- |
| US01 | [02 admin 登录与会话撤销](issues/02-admin-session.md)、[03 工作台导航与演示实例管理](issues/03-workspace-navigation.md) |
| US02 | [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[05 创建、查找与归档标准商品](issues/05-product-management.md)、[20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md) |
| US03 | [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md) |
| US04 | [09 上传与受控预览本地资料](issues/09-private-assets.md)、[10 关联商品图片并检查质量](issues/10-product-images.md)、[11 解析报价表并复用人工映射](issues/11-excel-mapping.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[46 按货号批量导入 ZIP 图片](issues/46-zip-import.md) |
| US05 | [11 解析报价表并复用人工映射](issues/11-excel-mapping.md)、[15 为陌生表头提供 AI 映射建议](issues/15-mapping-suggestions.md) |
| US06 | [04 维护供应商与停用状态](issues/04-supplier-management.md)、[11 解析报价表并复用人工映射](issues/11-excel-mapping.md)、[15 为陌生表头提供 AI 映射建议](issues/15-mapping-suggestions.md) |
| US07 | [12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[46 按货号批量导入 ZIP 图片](issues/46-zip-import.md) |
| US08 | [04 维护供应商与停用状态](issues/04-supplier-management.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md) |
| US09 | [05 创建、查找与归档标准商品](issues/05-product-management.md)、[06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md) |
| US10 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md) |
| US11 | [10 关联商品图片并检查质量](issues/10-product-images.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md) |
| US12 | [16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) |
| US13 | [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md) |
| US14 | [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md) |
| US15 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md) |
| US16 | [21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md) |
| US17 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[44 追踪单款执行与模型用量](issues/44-local-tracing.md) |
| US18 | [13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md) |
| US19 | [28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md) |
| US20 | [29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md)、[40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md) |
| US21 | [26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md)、[27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md) |
| US22 | [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md) |
| US23 | [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md) |
| US24 | [10 关联商品图片并检查质量](issues/10-product-images.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md) |
| US25 | [31 本地模拟预览与整款导出预检](issues/31-local-preview.md)、[32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md) |
| US26 | [32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| US27 | [33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| US28 | [38 在全局助手查询商品与详情](issues/38-assistant-search.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md)、[50 通过只读 MCP 查询商品与问题](issues/50-readonly-mcp.md)、[53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) |
| US29 | [40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md)、[53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) |
| US30 | [34 导入本地知识并核对结构化片段](issues/34-knowledge-documents.md)、[35 激活知识版本并按关键词检索](issues/35-keyword-retrieval.md)、[37 按证据回答规则问题并核查引用](issues/37-cited-answers.md) |
| US31 | [35 激活知识版本并按关键词检索](issues/35-keyword-retrieval.md)、[36 双语向量检索与 RRF 融合](issues/36-hybrid-retrieval.md)、[37 按证据回答规则问题并核查引用](issues/37-cited-answers.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[42 运行 50 题检索与引用评测](issues/42-retrieval-evaluation.md)、[47 对照 VikingDB 可选重排序](issues/47-rerank-experiment.md)、[48 评测跨语言查询改写](issues/48-query-rewrite.md) |
| US32 | [14 配置火山方舟并回放一次文本提取](issues/14-model-modes.md)、[20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[25 实时查看任务进度并断线恢复](issues/25-task-events.md)、[44 追踪单款执行与模型用量](issues/44-local-tracing.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[49 可选接入 Langfuse 脱敏追踪](issues/49-langfuse-tracing.md) |
| US33 | [41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md)、[42 运行 50 题检索与引用评测](issues/42-retrieval-evaluation.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[47 对照 VikingDB 可选重排序](issues/47-rerank-experiment.md)、[48 评测跨语言查询改写](issues/48-query-rewrite.md)、[51 按样本比较两次实验](issues/51-experiment-comparison.md)、[54 自动执行离线检查与业务回归](issues/54-offline-ci.md) |
| US34 | [01 本地启动与运行状态检查](issues/01-project-bootstrap.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[14 配置火山方舟并回放一次文本提取](issues/14-model-modes.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[36 双语向量检索与 RRF 融合](issues/36-hybrid-retrieval.md)、[38 在全局助手查询商品与详情](issues/38-assistant-search.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md)、[54 自动执行离线检查与业务回归](issues/54-offline-ci.md) |
| US35 | [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[09 上传与受控预览本地资料](issues/09-private-assets.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |

| 页面 | 对应任务 |
| --- | --- |
| P01 | [02 admin 登录与会话撤销](issues/02-admin-session.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| P02 | [01 本地启动与运行状态检查](issues/01-project-bootstrap.md)、[03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md) |
| P03 | [05 创建、查找与归档标准商品](issues/05-product-management.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[38 在全局助手查询商品与详情](issues/38-assistant-search.md) |
| P04 | [09 上传与受控预览本地资料](issues/09-private-assets.md)、[11 解析报价表并复用人工映射](issues/11-excel-mapping.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[15 为陌生表头提供 AI 映射建议](issues/15-mapping-suggestions.md)、[46 按货号批量导入 ZIP 图片](issues/46-zip-import.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| P05 | [05 创建、查找与归档标准商品](issues/05-product-management.md)、[06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[10 关联商品图片并检查质量](issues/10-product-images.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[38 在全局助手查询商品与详情](issues/38-assistant-search.md)、[50 通过只读 MCP 查询商品与问题](issues/50-readonly-mcp.md) |
| P06 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[25 实时查看任务进度并断线恢复](issues/25-task-events.md)、[40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md) |
| P07 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[25 实时查看任务进度并断线恢复](issues/25-task-events.md)、[44 追踪单款执行与模型用量](issues/44-local-tracing.md)、[49 可选接入 Langfuse 脱敏追踪](issues/49-langfuse-tracing.md)、[53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) |
| P08 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md) |
| P09 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[50 通过只读 MCP 查询商品与问题](issues/50-readonly-mcp.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md)、[53 增强证据与任务卡片的跨页联动](issues/53-assistant-card-links.md) |
| P10 | [26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md)、[27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md) |
| P11 | [26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md)、[27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md)、[32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| P12 | [33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| P13 | [34 导入本地知识并核对结构化片段](issues/34-knowledge-documents.md)、[35 激活知识版本并按关键词检索](issues/35-keyword-retrieval.md) |
| P14 | [35 激活知识版本并按关键词检索](issues/35-keyword-retrieval.md)、[36 双语向量检索与 RRF 融合](issues/36-hybrid-retrieval.md)、[37 按证据回答规则问题并核查引用](issues/37-cited-answers.md)、[42 运行 50 题检索与引用评测](issues/42-retrieval-evaluation.md)、[47 对照 VikingDB 可选重排序](issues/47-rerank-experiment.md)、[48 评测跨语言查询改写](issues/48-query-rewrite.md) |
| P15 | [41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md)、[42 运行 50 题检索与引用评测](issues/42-retrieval-evaluation.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[47 对照 VikingDB 可选重排序](issues/47-rerank-experiment.md)、[48 评测跨语言查询改写](issues/48-query-rewrite.md) |
| P16 | [51 按样本比较两次实验](issues/51-experiment-comparison.md) |
| P17 | [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[04 维护供应商与停用状态](issues/04-supplier-management.md)、[09 上传与受控预览本地资料](issues/09-private-assets.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[14 配置火山方舟并回放一次文本提取](issues/14-model-modes.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[49 可选接入 Langfuse 脱敏追踪](issues/49-langfuse-tracing.md) |

| 业务验收 | 对应任务 |
| --- | --- |
| AC01 | [02 admin 登录与会话撤销](issues/02-admin-session.md)、[09 上传与受控预览本地资料](issues/09-private-assets.md)、[38 在全局助手查询商品与详情](issues/38-assistant-search.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[50 通过只读 MCP 查询商品与问题](issues/50-readonly-mcp.md) |
| AC02 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC03 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[44 追踪单款执行与模型用量](issues/44-local-tracing.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC04 | [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC05 | [27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md)、[32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC06 | [32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC07 | [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md)、[32 按冻结清单生成私有无图草稿 CSV](issues/32-draft-csv.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md) |
| AC08 | [33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| AC09 | [14 配置火山方舟并回放一次文本提取](issues/14-model-modes.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[36 双语向量检索与 RRF 融合](issues/36-hybrid-retrieval.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md)、[52 浏览器回归两款背包交付流程](issues/52-browser-regression.md)、[54 自动执行离线检查与业务回归](issues/54-offline-ci.md) |
| AC10 | [03 工作台导航与演示实例管理](issues/03-workspace-navigation.md)、[09 上传与受控预览本地资料](issues/09-private-assets.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |

| 商品案例 | 对应任务 |
| --- | --- |
| CASE-001 | [05 创建、查找与归档标准商品](issues/05-product-management.md)、[06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-002 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-003 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[26 创建模拟美国站刊登与销售变体](issues/26-listing-variants.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-004 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-005 | [06 登记实际 SKU 与销售选项](issues/06-sku-management.md)、[08 关联货源规格并保留供货修订](issues/08-supplier-links.md)、[12 预检并确认五步商品导入](issues/12-import-confirmation.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-006 | [16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-007 | [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-008 | [19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-009 | [17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-010 | [18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-011 | [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[18 统一属性单位、口径和规格范围](issues/18-normalize-candidates.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-012 | [17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-013 | [10 关联商品图片并检查质量](issues/10-product-images.md)、[17 理解详情图片与规格参数表](issues/17-vision-candidates.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-014 | [07 按背包模板校验属性草稿](issues/07-backpack-attributes.md)、[16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[19 识别语义冲突并列出待核实问题](issues/19-conflict-analysis.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-015 | [11 解析报价表并复用人工映射](issues/11-excel-mapping.md)、[15 为陌生表头提供 AI 映射建议](issues/15-mapping-suggestions.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-016 | [30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-017 | [27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[31 本地模拟预览与整款导出预检](issues/31-local-preview.md)、[39 用业务证据解释商品阻断原因](issues/39-assistant-diagnosis.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-018 | [13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-019 | [13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[28 依据已确认事实生成英文刊登稿](issues/28-listing-generation.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md) |
| CASE-020 | [16 提取带原文定位的属性候选](issues/16-text-candidates.md)、[38 在全局助手查询商品与详情](issues/38-assistant-search.md)、[41 建立商品评测集与 Prompt 对照](issues/41-product-evaluation.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md) |

| 故障演练 | 对应任务 |
| --- | --- |
| WF-001 | [09 上传与受控预览本地资料](issues/09-private-assets.md)、[13 识别重复资料与增量更新](issues/13-reimport-diff.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-002 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[25 实时查看任务进度并断线恢复](issues/25-task-events.md)、[40 预览并确认受控重新生成任务](issues/40-assistant-proposals.md)、[43 验证助手任务成功与权限边界](issues/43-assistant-evaluation.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-003 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[44 追踪单款执行与模型用量](issues/44-local-tracing.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-004 | [23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-005 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[30 核验商品声明并审批指定刊登版本](issues/30-claim-review.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-006 | [24 按商品隔离批量执行与重试](issues/24-batch-processing.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-007 | [22 在三栏工作区核实商品事实](issues/22-evidence-review.md)、[27 逐项或批量确认变体美元售价](issues/27-confirm-usd.md)、[29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-008 | [20 提交单款检查并恢复失效任务](issues/20-single-product-task.md)、[21 按款执行可恢复的商品理解工作流](issues/21-understanding-workflow.md)、[29 逐字段编辑、重生成和比较版本](issues/29-listing-revisions.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-009 | [33 回读校验、历史下载与失败恢复](issues/33-verified-download.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
| WF-010 | [23 人工等待后安全恢复原工作流](issues/23-human-resume.md)、[45 查看实验报告与业务验收结果](issues/45-evaluation-reports.md) |
