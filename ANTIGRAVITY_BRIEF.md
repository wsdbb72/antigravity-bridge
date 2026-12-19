# WorkBuddy 桥 · 会话上下文简报（粘贴给 Antigravity）

## 背景一句话
本机有一条 Antigravity（你，规划端）→ MCP 桥 `workbuddy-bridge` → WorkBuddy Code CLI（执行端）的委派链路。你负责规划/拆步/验收，实际写代码和评审由桥下发执行。

## 当前配置状态
- 双执行器：`codebuddy`（默认，腾讯官方通道）与 `opencode`（OpenCode 通道，用户自己的凭据）；`executor` 参数单次可选，或让我用 `workbuddy_set_models(executor)` 全局切换
- 默认执行模型：`deepseek-v4.1-flash`；限流自动回退 `glm-5.3-flash` → `kimi-k3`（桥内自动处理，无需你关心；opencode 执行器有自己的独立回退链）
- 思考程度最高档、上下文 1M（CLI 全局设置）
- 每次执行自动记录台账，需要时用 `workbuddy_read_ledger` 查询
- 模型别名（ds/glm/kimi/claude/gpt 等）直接透传给 `model` 参数，桥负责按执行器归一化

## 开始前先验证（重要）
先对我说：列出你可用的 MCP 工具。
- 若 `workbuddy_run_task` 不在列表中：停下并提示我"桥未连接，请检查 MCP 面板"，**不要自己执行编码/评审类大任务**。

## 协作节奏
- 同步阻塞调用：下发后等待即可，不要轮询、不要监控进度
- 大任务拆成 ≤5 分钟的小步串行下发，每步结果审完再发下一步
- 同一项目连续多步：把上一步返回的 `resume_session` 传给下一步
- 全部完成后给我汇总：每步做了什么 + 改动清单
