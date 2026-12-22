# CodeBuddy/OpenCode Go Bridge

Antigravity（规划决策）→ MCP 桥 → 编码执行器 CLI（headless）的桥接服务器。支持双执行器：**WorkBuddy Code CLI**（腾讯官方模型通道）与 **OpenCode CLI**（用户自己的 Anthropic/OpenAI/Google 等凭据）。

Antigravity 通过 MCP 工具委派编码/审码任务，桥调用本机执行器 CLI 运行，回传精简结论并记录台账。

## 功能特性

- **双执行器**：`codebuddy` 与 `opencode`，单次调用可选或全局切换；两者各自独立维护默认模型与限流回退链
- **Phanthy Code Launcher（pcl，v2.9.5）**：`phanthy_launcher_*` 模型经 `pcl opencode run --standalone` 启动（避免连本机常驻 opencode 服务导致 `ECONNREFUSED`；子进程 `PATH` 自动前置 `~/.opencode/bin` 与 `~/.local/bin`），支持 `pcl:<name>` 简写；普通 `opencode/*`、`opencode-go/*` 仍直连 `opencode` 且不加 `--standalone`；默认 5 级链 `opencode/deepseek-v4.1-flash-free` → `phanthy_launcher_compatible/deepseek-v4.1-flash-1214` → `opencode-go/deepseek-v4.1-flash` → `phanthy_launcher_compatible/glm-5.3-flash` → `opencode-go/glm-5.3-flash`
- **pcl/Phanthy 故障回退**：`Invalid model reference`、`pcl CLI not found`、Phanthy 未登录/积分不足/402、`missing_or_expired_plan`、`免费用户不支持使用 CLI`、`provider.quota` 等归为 `model_rejected`，记冷却并自动回退下一级模型；Phanthy 模型输出明确含 `ECONNREFUSED` 时跳过重试直接回退下一级
- **任务槽位路由 + 免费模型预分类**（opencode）：不传模型时先由 free 槽零成本模型判断任务真实类型再指派——编码任务 → `code` 槽（当前 `opencode/deepseek-v4.1-flash-free`），杂活 → `general` 槽（`opencode-go/hy4-flash`），无脑活 → `free` 槽（`opencode/deepseek-v4.1-flash-free`）直接执行；规划端误标类型会被自动纠偏（返回值带 `routed_by` 审计）
- **MCP stdio server**：8 个工具 —— `workbuddy_run_task` / `workbuddy_poll_jobs` / `workbuddy_cancel_job` / `workbuddy_steer_job` / `workbuddy_maintain` / `workbuddy_set_models` / `workbuddy_get_models` / `workbuddy_read_ledger`
- **同步与后台任务**：默认同步阻塞执行（`timeout_seconds` 默认 600、上限 1800）；长任务（服务器大规模枚举/搜索、超长构建）加 `background: true` 立即返回 job_id，独立进程执行（上限默认 6 小时，跨重启存活），`poll_jobs` 列表模式只返回摘要（`last_n` 限制 1..20）、指定 `job_id` 返回完整结果，`cancel_job` 杀进程组并置终态（返回值附已捕获的 `session_id`/`resume_session`）
- **中途新引导**：任务进行中用户追加新要求用 `workbuddy_steer_job`——自动取消运行中任务（或复用已终态任务的 session），基于原 session + 原 `type`/`repo_path`/`executor` + 拼接后的新指令启动续跑（默认后台，返回 `job_id`/`steered_from`/`resumed_session`）
- **运维排障**：`workbuddy_maintain(action)` 支持 `diagnose`（版本/CLI 探测/限流/job 与报告统计）、`reconcile_jobs`（回收 PID 已死的僵尸任务）、`prune`（清理旧终态 job 与过期历史报告）、`clear_rate_limits`（同步清空内存与 `rate_limits.json`）
- **故障分类恢复**：模型被拒/不可用（如 400 `Account.TrainingNotAllowed`、`trains on request data`、`Invalid model reference`、`pcl CLI not found`、Phanthy 未登录/积分不足/402、`missing_or_expired_plan`、`免费用户不支持使用 CLI`、`provider.quota` 等）记限流记忆（至少 3600s 冷却）并立即沿回退链换模型；Phanthy 模型输出明确含 `ECONNREFUSED` 时快进回退不重试；硬限流（沿回退链换模型，支持解析绝对重置时间与 `retryAfterMs`/`retryAfter`/`Retry-After` 相对冷却）、软过载（同模型延迟重试）、网络抖动（退避重试）、认证失败；超时优先按 timeout 返回并保留部分输出与 session，续用会话超时不降级重跑
- **contributor 模型规避**：opencode 模型别名尾部/模糊匹配默认过滤含 `contributor` 的模型（需训练授权，易触发 400），仅显式传入时使用
- **限流记忆与自动回切**：近期被限流/被拒的模型自动跳过（按执行器分键，默认 10 分钟、模型被拒至少 60 分钟），到期时刻持久化到同目录 `rate_limits.json` 供 MCP 主进程与后台 worker 跨进程共享；opencode 会跳过整条候选链中所有仍在冷却的模型，一旦更高优先级模型冷却到期，下次调用或重试下一轮立刻切回，不黏在低优先级回退模型；`opencode_prefer_free_when_available`（默认 `true`）开启时，目标为 `opencode-go/deepseek-v4.1-flash` 且 free 可用会自动优先 `opencode/deepseek-v4.1-flash-free`，free 再次 429 时无缝回退 ds4.1 并保留 `resume_session`
- **模型别名归一化**：`ds` / `deepseek` / `dsv41flash` 等别名自动映射；opencode 下同一套别名对实时模型列表尾部匹配
- **配置热加载**：改 `config.json` 即时生效，无需重启
- **执行台账**：`LEDGER.md` 追加式记录每次执行（执行器/模型轨迹/状态/耗时/session），跨会话可查
- **报告落盘**：完整结果存 `reports/<YYYYMMDD-HHMMSS>-<毫秒段>-<type>.md`（防同秒覆盖），回传按 `detail` 分级（brief 默认 ≤400 字，可用 `brief_max_chars` 配置 100~4000，超长单行也截断 / full 全文）
- **误判防护**：长成功报告中的 429/SSL 字样不会触发错误的模型切换；超时结果不受错误文本影响

## 安装

依赖：Python 3.8+；执行器按需安装并登录：
- WorkBuddy Code CLI（`codebuddy` 命令可用，交互模式 `/login`）
- OpenCode CLI（可选）：`curl -fsSL https://opencode.ai/install | bash`，然后 `opencode auth login`
- Phanthy Code Launcher（可选，Phanthy 模型）：安装 `pcl` 并登录（默认探测 PATH、`~/.local/bin/pcl`、`~/.local/share/node/bin/pcl`）

```bash
git clone https://github.com/wsdbb72/antigravity-bridge.git
```

无需额外 pip 依赖（仅标准库）。

## 配置

在 Antigravity（`~/.gemini/config/mcp_config.json`）中注册：

```json
{
  "mcpServers": {
    "workbuddy-bridge": {
      "command": "python3",
      "args": ["/path/to/antigravity-bridge/bridge_server.py"],
      "timeout": 600
    }
  }
}
```

`config.json` 示例（双执行器独立配置）：

```json
{
  "executor": "codebuddy",
  "default_model": "deepseek-v4.1-flash",
  "fallback_models": ["glm-5.3-flash", "kimi-k3"],
  "opencode_default_model": "opencode/deepseek-v4.1-flash-free",
  "opencode_fallback_models": [
    "phanthy_launcher_compatible/deepseek-v4.1-flash-1214",
    "opencode-go/deepseek-v4.1-flash",
    "phanthy_launcher_compatible/glm-5.3-flash",
    "opencode-go/glm-5.3-flash"
  ],
  "opencode_prefer_free_when_available": true,
  "network_retries": 2,
  "network_backoff_seconds": [3, 8],
  "overload_retry_delay_seconds": 5,
  "rate_limit_memory_minutes": 10,
  "brief_max_chars": 400
}
```

## 文档

完整协议（工具参数、任务类型、双执行器差异、故障恢复机制、委派规则模板）见 [PROTOCOL.md](PROTOCOL.md)；粘贴到 Antigravity 新会话的上下文简报见 [ANTIGRAVITY_BRIEF.md](ANTIGRAVITY_BRIEF.md)。

## 测试

```bash
python3 tests/test_bridge.py                       # 离线回归（mock CLI，不碰真实配置）
python3 tests/e2e_mcp.py /tmp list,auto,alias,badpath   # 真实 E2E（走完整 MCP stdio，会消耗少量额度）
python3 tests/e2e_mcp.py /tmp resume,codebuddy     # 会话续用 / codebuddy 通道
```

E2E 脚本在调用期间保持 stdin 开启，复现 MCP 客户端（如 Antigravity）的持久连接方式；回归测试对配置、台账、报告目录与 `rate_limits.json` 做了隔离，不会改动真实文件。

## 版本

v2.9.5
