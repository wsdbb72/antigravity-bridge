# WorkBuddy Bridge（CLI 模式，v2.4）

Antigravity（规划端）⇄ MCP 桥 ⇄ **WorkBuddy Code CLI**（执行端，headless）

## 工作方式

- Antigravity 的模型调用工具 `workbuddy_run_task(type, repo_path, instruction, timeout_seconds, model)`
- 桥在 `repo_path` 下同步执行 `codebuddy -p "<任务提示词>" -y --output-format json [--model <model>]`
- CLI 执行完毕后，结果随工具调用直接返回——无轮询、无信箱
- 任务提示词按 type 模板生成（write_code → 实现+自验证；review_code → 分级评审报告；general → 自由执行）
- `model` 为可选参数，支持别名（见下），不传则用配置的默认模型

## 依赖

- `codebuddy` CLI：本机独立二进制 `~/.local/bin/codebuddy`（v2.191.3）
- 登录认证：终端运行 `codebuddy` 进入交互模式后执行 `/login`
- Antigravity MCP 配置：`~/.gemini/config/mcp_config.json` 中的 `workbuddy-bridge`（timeoutSeconds 600）
- CLI 全局设置：`~/.codebuddy/settings.json`（reasoningEffort=max、alwaysThinkingEnabled、contextWindow=1m）

## 故障分类与恢复（桥内实现，v2.1）

| 故障类型 | 识别特征 | 恢复策略 |
|---|---|---|
| 硬限流（额度/频率） | 429 / 限流 / quota / 使用量已超出（含 exit 0 的错误文本） | 沿**回退链**逐个换模型立即重试 |
| 软过载（瞬时） | overloaded / busy / 过载 / 繁忙 | 同模型延迟 5s 重试一次，仍失败再沿链换 |
| 本机网络抖动 | connection refused/reset、DNS、fetch failed、ETIMEDOUT 等 | **同模型**退避重试（3s/8s）；重试预算耗尽后**继续沿链换模型**（不同模型不同后端） |
| 认证缺失 | Authentication required / /login | 不重试，返回 auth_required 提示 |
| 其他错误 | — | 不盲目重试，如实上报 |
| 超时 | 时间预算耗尽 | 返回 timeout 并给出拆步建议 |

- **限流记忆**：被限流的模型记 10 分钟；期间"默认模型"任务直接从回退链起步，省掉一次注定失败的尝试
- 所有恢复尝试共享 `timeout_seconds` 总预算；返回值带 `attempts`（每次模型/状态/分类/耗时）与 `recovery` 汇总

## 执行台账（跨会话回执）

- 台账文件：`/Users/julao/AGENT/workbuddy-bridge/LEDGER.md`，**只追加、不改写**（O_APPEND 原子写入），由桥在每次任务结束后自动写入
- 每条记录：时间、任务类型、项目路径、实际使用的模型（含回退轨迹）、状态、耗时、session id（是否续用会话）、指令摘要、结果摘要（超 800 字截断）、完整报告路径
- 查询工具：`workbuddy_read_ledger(last_n)`，默认返回最近 5 条（最大 50），另有 total_entries 总数
- 用途：Antigravity 开新会话/恢复多步计划前先查台账，知道 WorkBuddy 之前做了什么；也是用户事后追溯"改过哪些东西"的底账
- 写入失败不影响任务返回（best-effort）

## Token / 时间效率（v2.3）

| 环节 | 机制 |
|---|---|
| 回程瘦身 | `detail` 参数：`auto`（默认）= write_code/general 返回精简摘要（前 12 行/800 字），review_code 返回全文；可显式 brief/full 覆盖。完整报告始终落盘 `reports/<ts>-<type>.md`，返回值带 `full_report_path` |
| 去程省重复理解 | `resume_session` 参数：传上次返回的 session id，CLI 以 `-r` 续用会话，执行端保留项目上下文。续用尝试失败（会话失效等）自动降级为新会话重试，再走正常故障恢复 |
| 会话链 | 返回值始终带 `resume_session`（= 本次 session_id），规划端直接透传给下一步即可 |
| 报告纪律 | 三类任务的提示词模板均强制"结论先行 + 行数上限（20-25 行）+ 不粘贴大段代码" |

## 模型配置管理

配置文件：`/Users/julao/AGENT/workbuddy-bridge/config.json`（**热加载**，改完立即生效，无需重启）

```json
{
  "default_model": "deepseek-v4.1-flash",
  "fallback_models": ["glm-5.3-flash", "kimi-k3"],
  "network_retries": 2,
  "network_backoff_seconds": [3, 8],
  "overload_retry_delay_seconds": 5,
  "rate_limit_memory_minutes": 10
}
```

也可以不碰文件，直接对话切换（Antigravity 调桥的 MCP 工具，同样支持别名）：
- `workbuddy_set_models(default_model, fallback_models)` — 持久化并立即生效
- `workbuddy_get_models` — 查看当前配置与 10 分钟内被限流的模型

## 模型别名解析

桥在调用 CLI 前会把 `model` 参数归一化为官方 ID（大小写、空格、连字符、点号不敏感）：

| 口语说法（均可） | 实际模型 |
|---|---|
| ds / deepseek / dsv41 / dsv4.1flash / deepseek-flash / deepseek-pro / dspro / 深度求索 | `deepseek-v4.1-flash`（默认） |
| glm / glm53 / chatglm / 智谱 | `glm-5.3` |
| glm-flash / 智谱flash / glm53f | `glm-5.3-flash` |
| glm52 | `glm-5.2` |
| kimi / k3 / kimi3 / 月之暗面 | `kimi-k3` |
| k2.6 / kimi26 | `kimi-k2.6` |
| k2.8 / kimi28 | `kimi-k2.8-preview` |
| gpt / openai / gpt5.5 | `gpt-5.5` |
| gpt5.4 | `gpt-5.4` |
| gpt5.6 / sol | `gpt-5.6-sol`；terra / luna 同理直连 |
| gpt6 / astra | `gpt-6-astra` |
| gemini / 谷歌 / google | `gemini-3.5-flash` |
| 混元 / hy4 | `hy4-preview` |
| auto / 默认 | 用配置的默认模型 |

注：所有 deepseek 相关外号（含 pro）统一归到 flash——pro 在价格与性能上均全面落后。`custom-local:*` 原样透传（禁用回退）；无法识别的字符串也原样透传（由 CLI 报错）。

## 执行器替换（如换 opencode 等其他 CLI）

架构不变：桥的执行层只有 `_run_once()` 一个函数与 CLI 耦合（命令构造 + JSON 事件解析，约 60 行）。换执行器只需替换该函数的命令与解析，故障分类/回退链/别名/配置管理全部复用。

## 超时与安全

- 单次工具调用最长 540s（默认 480s）；超时会返回提示而非挂死，建议拆小任务或调大 timeout
- `-y` 跳过常规权限确认（无头模式必需）；高危操作仍会拦截
- 仅在可信本机环境使用；instruction 来自 Antigravity 模型，注意不要把敏感凭据目录作为 repo_path

## 历史

- v1：文件信箱 + WorkBuddy automation 每 10 分钟轮询（WorkBuddy 桌面版无 headless API），已废弃删除
- v2：CLI 直连，同步返回
- v2.1：回退链 / 软硬限流区分 / 限流记忆 / config.json 热加载 / set_models·get_models 工具 / 别名解析
- v2.2：执行台账 LEDGER.md（每次执行自动追加）+ workbuddy_read_ledger 查询工具
- v2.3：效率优化——detail 精简返回 + 完整报告落盘、resume_session 会话续用（失效自动降级）、报告输出纪律
- v2.4：评审修复——① 故障分类加误判防护（done 状态只信任单行输出的开头 40 字符 + 首行成功标志优先，长报告里提到 429/SSL 不再误触发回退重跑）；② 空回退链不再崩溃（set_models 拒绝空链 + 手改坏配置时单次失败如实返回）；③ 超时改为击杀整个进程组（Popen + killpg，CLI 孙进程不再残留）；④ repo_path 预校验（不再误报"CLI 未安装"）、空 instruction 拒绝；⑤ stderr 中的认证提示也能识别；⑥ 报告文件名加毫秒防同秒覆盖；⑦ 限流记忆自动清理；⑧ 客户端断开（BrokenPipe）优雅退出
