# 50: 通过只读 MCP 查询商品与问题

**What to build:** 授权的本地 MCP 客户端可搜索商品、读取详情与问题，结果与同范围的业务界面一致。

**Blocked by:** [22: 在三栏工作区核实商品事实](./22-evidence-review.md)

**Status:** ready-for-agent

**范围：** P1 · E10 · US28 P05 P09 AC01

**设计依据：** Agent与工具调用设计、后端模块设计、MVP功能范围与优先级。

## 验收条件

- [ ] 仅暴露 search_products、get_product_detail、get_product_issues，最后一项映射内部 list_product_issues；不暴露写操作或通用查询入口。
- [ ] 复用 admin 身份与资源范围校验，检查参数、条数和分页，响应不含本地路径、凭据或无关资料。
- [ ] 权限失效、身份不明或范围错误明确拒绝，服务停用不影响核心应用。
- [ ] **自动验证：** 使用本地协议客户端枚举工具、读取一个待审商品并尝试越界与未知操作，核对返回及业务状态无变化。
