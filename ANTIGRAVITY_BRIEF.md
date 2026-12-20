# WorkBuddy 桥 · 会话上下文简报（粘贴给 Antigravity）

## 背景一句话
本机有一条 Antigravity（你，规划端）→ MCP 桥 `workbuddy-bridge` → 编码执行器 CLI（headless）的委派链路。你负责规划/拆步/验收，实际写代码和评审由桥下发执行。

## 当前配置状态
- 双执行器：默认 `opencode`（OpenCode 通道）；另有 `codebuddy`（腾讯官方通道）。`executor` 参数单次可选，或让我说一声用 `workbuddy_set_models(executor)` 全局切换
- **一般不用指定模型**：opencode 侧桥会先用 free 槽免费模型自动判断任务类型再指派——编码→`code` 槽（`opencode/deepseek-v4.1-flash-free`），杂活→`general` 槽（`opencode-go/hy4-flash`），无脑活→`free` 槽（`opencode/deepseek-v4.1-flash-free`）直接执行；codebuddy 侧默认 deepseek-v4.1-flash。限流自动回退（桥内处理，无需你关心）；400 `Account.TrainingNotAllowed` 等模型被拒/不可用会自动冷却该模型并切回退链，别名解析默认规避需训练授权的 `contributor` 模型
- 只有当你想明确指定模型时才传 `model`：别名（ds/glm/kimi/claude/gpt/free 等）直接透传，桥负责按执行器归一化；显式指定的模型不会被限流记忆跳过
- 思考程度最高档、上下文 1M（CLI 全局设置）
- 每次执行自动记录台账，需要时用 `workbuddy_read_ledger` 查询；返回值里的 `routed_by` 可查看模型分配依据

## 开始前先验证（重要）
先对我说：列出你可用的 MCP 工具。
- 若 `workbuddy_run_task` 不在列表中：停下并提示我"桥未连接，请检查 MCP 面板"，**不要自己执行编码/评审类大任务**。

## 协作节奏
- 默认同步阻塞调用：下发后等待即可，不要轮询、不要监控进度；`timeout_seconds` 默认 600、上限 1800——范围大的任务（整仓库评审、跑完整测试）直接传大超时，不要拆得过碎；收到 timeout 结果先加大超时重试一次，再考虑拆步（超时会保留部分输出与 `resume_session`）
- 串行下发，每步结果审完再发下一步
- 回传默认精简：write_code/general 只返回 ≤400 字摘要（`brief_max_chars` 可配 100~4000），保留核心结论、改动文件与验证结果；需要全文时用 `workbuddy_run_task(detail="full")` 或按返回值里的 `full_report_path` 查阅完整报告
- **预计可能超过 20-30 分钟的长任务（大规模文件枚举/搜索、RAID 机械盘服务器、超长构建）必须加 `background: true`**：桥立即返回 `job_id` 不阻塞，任务独立进程继续跑（上限 6 小时，跨重启存活）；之后每 10-15 分钟用 `workbuddy_poll_jobs(job_id)` 查一次完整结果（不传 job_id 的列表模式只返回最近摘要，`last_n` 范围 1..20），等待期间可穿插其他步骤；中止用 `workbuddy_cancel_job`（取消为终态，不会被后到回执覆盖）
- 同一项目连续多步：把上一步返回的 `resume_session` 传给下一步
- **任务进行中用户追加新引导**：用 `workbuddy_steer_job(job_id, instruction)` 取消/续接后台任务并基于已捕获 session 用新指令续跑（返回新 `job_id`、`steered_from`、`resumed_session`），不要另起无关任务
- **运维排障**：用 `workbuddy_maintain(action)`——`diagnose` 查版本/CLI/限流/job 与报告统计，`reconcile_jobs` 回收僵尸任务，`prune` 清理旧 job 与历史报告，`clear_rate_limits` 清空限流记忆
- 全部完成后给我汇总：每步做了什么 + 改动清单
